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

# S9：正文改成「直接产出 Markdown」，重试话术就换成「直接给正文」；
# 结构化 JSON 兜底路径仍在，所以两种格式都提一句 —— 让只认 JSON 的模型也知道该退回哪。
RETRY_INSTRUCTION = (
    "上一次的输出无法使用：既不像一份 Markdown 纪要，也没有可解析的结构化 JSON。"
    "这次请**直接输出 Markdown 正文**（按要求的分节与 [序号] 引用），不要任何解释性文字。"
)

# 「不像 Markdown 纪要、又不含 JSON 的花括号」的长文本，仍然当纪要收下：
# 模型偶尔会忘掉标题行，但一份 120 字以上的正经正文绝不是「我无法生成」这类拒答。
# 门槛放在这里而不是 prompts 里，是因为它只服务于本作业的「收下还是重试」判断。
PLAIN_PROSE_MIN_CHARS = 120


def _roster(rows: list[Any]) -> tuple[dict[int, str], set[str]]:
    """花名册：speaker_raw → 姓名（只收已认名的组）。第二项是 owner 白名单。"""

    name_of = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    roster: dict[int, str] = {}
    for r in rows:
        sid = str(r.speaker_id or "")
        if sid and sid in name_of:
            roster[int(r.speaker_raw)] = name_of[sid]
    return roster, set(roster.values())


def _md_or_json(
    text: str, valid_seqs: set[int], names: set[str], project_name: str
) -> tuple[str, dict[str, Any], list[str]]:
    """模型的一次输出 → (markdown, 结构化内容或 {}, 告警)。

    首选 Markdown（S9 的正路）：去掉代码块围栏 → 越界引用角标直接删掉并如实告警。
    不像纪要时再看它是不是结构化 JSON（兼容只认 JSON 输出的模型）→ 走既有
    validate + to_markdown，三条防幻觉规则一条都没少。
    两条都不成立 → 抛 LlmBadJson，交给外层带错重试一次。
    """

    md = prompts.strip_fences(text)
    if not md.strip():
        raise LlmBadJson("模型返回了空内容（完整请求与响应见「AI 交互记录」）")
    if prompts.looks_like_markdown(md) or (
        "{" not in md and len(md) >= PLAIN_PROSE_MIN_CHARS
    ):
        clean, warns = prompts.sanitize_md_cites(md, valid_seqs)
        return clean.strip(), {}, warns
    try:
        content, warns = prompts.validate(prompts.parse_json(text), valid_seqs, names)
    except LlmBadJson as exc:
        raise LlmBadJson(f"模型既没吐出一份 Markdown 纪要，也没有可解析的结构化 JSON：{exc}") from None
    return prompts.to_markdown(content, project_name), content, warns


def _asset_header(md: str, project_name: str, provider: Any, version: int) -> str:
    """纪要 md 资产的抬头：工程名 + 版本 / 来源 / 时间。

    模型常常自己就给了 H1 → 尊重它，只在 H1 与正文之间插一行来源说明；
    没给就补一个标准 H1，保证「在工程目录里双击打开这份 md，一眼知道是哪场会、谁生成的」。
    """

    import datetime

    when = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    src = f"{getattr(provider, 'name', '') or '—'} / {getattr(provider, 'model', '') or '—'}"
    meta = f"> 第 {version} 版 · 由 {src} 于 {when} 生成（VoiceScribe）"
    body = (md or "").strip()
    if body.startswith("# "):
        lines = body.splitlines()
        return "\n".join([lines[0], "", meta, *lines[1:]]).strip() + "\n"
    return f"# {project_name} · 会议纪要\n\n{meta}\n\n{body}\n"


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

    async def generate(extra: str) -> tuple[str, dict[str, Any], list[str]]:
        nonlocal chunk_count
        template = ctx.settings.notes_prompt_template
        res: ChatResult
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
                prompts.build_md_reduce_messages(partials, roster, template=template),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose="notes_reduce",
            )
            calls.append(res)
        else:
            emit(0.3, {"stage": "call"})
            res = await chat(
                prompts.build_md_messages(rows, roster, template=template, extra_instruction=extra),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose="notes_minutes",
            )
            calls.append(res)
        return _md_or_json(res.text, valid_seqs, name_whitelist, _project_name(ctx.project_id))

    try:
        try:
            md_text, content, warns = await generate("")
        except LlmBadJson as exc:
            # 规则 3：输出没法用就带错重试 1 次（钱照记，用户能在交互记录里看到两次调用）
            emit(0.85, {"stage": "retry", "reason": str(exc)})
            log.warning("纪要输出无法解析，带错重试一次 project=%s：%s", ctx.project_id, exc)
            try:
                md_text, content, warns = await generate(RETRY_INSTRUCTION)
            except LlmBadJson as exc2:
                repo_llm.update_note(note.id, status="failed")
                raise LlmBadJson(
                    f"模型连续两次都没吐出可用的纪要：{exc2}（完整输出见「AI 交互记录」）"
                ) from None
    except Exception:
        repo_llm.update_note(note.id, status="failed")
        raise

    markdown = _asset_header(md_text, _project_name(ctx.project_id), provider, note.version)
    # md 资产落盘（S9）：素材留在工程目录里，用户随时能打开、能拷走；DB 里的全文是权威副本
    try:
        ctx.files.ensure()
        ctx.files.notes_md(note.version).write_text(markdown, encoding="utf-8")
    except OSError as exc:
        log.warning("纪要 md 落盘失败（DB 里仍有全文）note=%s：%s", note.id, exc)

    last = calls[-1] if calls else None
    repo_llm.update_note(
        note.id,
        content_json=json.dumps(content, ensure_ascii=False),
        markdown=markdown,
        llm_call_id=last.call_id if last else None,
        call_ids_json=json.dumps([c.call_id for c in calls if c.call_id], ensure_ascii=False),
        version=note.version,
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
        "version": note.version,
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
