"""纪要生成作业（T-127/T-128）。

流程：逐字稿 → 花名册 → （超长则 map-reduce）→ 严格 JSON → 本地校验（三条防幻觉规则）
→ Markdown 落库。

两条硬约定：
  * 所有模型调用只能走 `src.llm.client.chat`，因此**每一次调用都会落 llm_calls**（H12），
    本文件不碰 HTTP、不碰 DB 的 llm_calls 表；
  * 作业失败只标任务失败 + 把 note 标 failed，**不改工程状态**（与复核作业同口径）。
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from src.constants import STAGE_NOTES
from src.llm import prompts
from src.llm.client import ChatResult, chat
from src.llm.registry import resolve
from src.logging_setup import get_logger
from src.pipeline.errors import LlmBadJson, NotesFailed
from src.pipeline.events import make_event
from src.pipeline.orchestrator import TaskContext
from src.storage import repo_llm, repo_projects, repo_speakers, repo_utterances

log = get_logger(__name__)

RETRY_INSTRUCTION = "上一次的输出无法被解析成 JSON。这次请**只输出 JSON 本身**，不要任何其他文字。"


def _roster(rows: list[Any]) -> tuple[dict[int, str], set[str]]:
    """花名册：speaker_raw → 姓名（只收已认名的组）。第二项是 owner 白名单。"""

    name_of = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    roster: dict[int, str] = {}
    for r in rows:
        sid = str(r.speaker_id or "")
        if sid and sid in name_of:
            roster[int(r.speaker_raw)] = name_of[sid]
    return roster, set(roster.values())


async def run(ctx: TaskContext) -> dict[str, Any]:
    """编排器作业入口（与阶段函数/recheck.run 同签名）。"""

    task = repo_projects.get_task(ctx.task_id)
    note_id = str(getattr(task, "ref_id", None) or "")
    note = repo_llm.get_note(note_id) if note_id else None
    if note is None:
        raise NotesFailed(f"纪要记录不存在：{note_id or '（任务缺 ref_id）'}")

    rows = repo_utterances.all_by_project(ctx.project_id)
    if not rows:
        repo_llm.update_note(note.id, status="failed")
        raise NotesFailed("该工程还没有逐字稿，无法生成纪要")

    provider = resolve(ctx.settings, note.provider_id)
    roster, name_whitelist = _roster(rows)
    valid_seqs = {int(r.seq) for r in rows}
    chars = sum(len(r.text) for r in rows)

    def emit(ratio: float, detail: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):   # 进度事件失败不能拖垮纪要作业
            ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, STAGE_NOTES, ratio, detail))

    emit(0.05, {"stage": "prepare", "sentences": len(rows), "chars": chars,
                "provider": provider.name})

    calls: list[ChatResult] = []
    chunk_count = 0

    async def generate(extra: str) -> tuple[dict[str, Any], list[str]]:
        nonlocal chunk_count
        template = ctx.settings.notes_prompt_template
        if chars > ctx.settings.notes_chunk_chars:
            parts = prompts.split_chunks(rows, ctx.settings.notes_chunk_chars)
            chunk_count = len(parts)
            partials: list[dict[str, Any]] = []
            for i, part in enumerate(parts, 1):
                emit(0.1 + 0.6 * i / max(1, chunk_count),
                     {"stage": "map", "part": i, "total": chunk_count})
                res = await chat(
                    prompts.build_map_messages(part, roster, i, chunk_count, template=template),
                    settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                    purpose="notes_map",
                )
                calls.append(res)
                partials.append(prompts.parse_json(res.text))
            emit(0.8, {"stage": "reduce"})
            res = await chat(
                prompts.build_reduce_messages(partials, roster, template=template),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose="notes_reduce",
            )
            calls.append(res)
        else:
            emit(0.3, {"stage": "call"})
            res = await chat(
                prompts.build_messages(rows, roster, template=template, extra_instruction=extra),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose="notes_minutes",
            )
            calls.append(res)
        content, warns = prompts.validate(prompts.parse_json(res.text), valid_seqs, name_whitelist)
        return content, warns

    try:
        try:
            content, warns = await generate("")
        except LlmBadJson as exc:
            # 规则 3：JSON 坏了带错重试 1 次（钱照记，用户能在交互记录里看到两次调用）
            emit(0.85, {"stage": "retry", "reason": str(exc)})
            log.warning("纪要 JSON 解析失败，带错重试一次 project=%s：%s", ctx.project_id, exc)
            try:
                content, warns = await generate(RETRY_INSTRUCTION)
            except LlmBadJson as exc2:
                repo_llm.update_note(note.id, status="failed")
                raise LlmBadJson(
                    f"模型连续两次都没吐出合法 JSON：{exc2}（完整输出见「AI 交互记录」）"
                ) from None
    except Exception:
        repo_llm.update_note(note.id, status="failed")
        raise

    markdown = prompts.to_markdown(content, _project_name(ctx.project_id))
    last = calls[-1] if calls else None
    repo_llm.update_note(
        note.id,
        content_json=json.dumps(content, ensure_ascii=False),
        markdown=markdown,
        llm_call_id=last.call_id if last else None,
        provider_id=provider.id,
        provider_name=provider.name,
        model=provider.model,
        status="ok",
    )
    cost = round(sum(c.cost_yuan for c in calls), 6)
    tokens = sum(int(c.usage.get("total_tokens") or 0) for c in calls)
    log.info("纪要完成 project=%s note=%s 调用=%d chunk=%d 费用=¥%.6f",
             ctx.project_id, note.id, len(calls), chunk_count, cost)
    emit(1.0, {"stage": "done"})
    return {
        "note_id": note.id,
        "provider": provider.name,
        "model": provider.model,
        "sentences": len(rows),
        "chars": chars,
        "chunks": chunk_count,
        "calls": len(calls),
        "total_tokens": tokens,
        "cost_yuan": cost,
        "warnings": warns,
    }


def _project_name(pid: str) -> str:
    proj = repo_projects.get_project(pid)
    return str(proj.name) if proj else pid
