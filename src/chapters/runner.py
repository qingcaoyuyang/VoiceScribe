"""整篇语义章节作业。

长会议采用 map-reduce：每个连续片段先识别候选议题与边界，再把所有片段摘要交给
一次全篇归纳。短会议直接做一次全篇归纳。无论走哪条路径，最终边界都会映射回真实
utterance，并由服务端补齐连续区间，绝不接受模型编造的句号。
"""

from __future__ import annotations

import math
from typing import Any

from src.chapters import prompts
from src.constants import STAGE_CHAPTERS, ProjectStatus, TaskKind
from src.llm.client import ChatResult, chat
from src.llm.registry import resolve
from src.logging_setup import get_logger
from src.pipeline.errors import ChaptersFailed, LlmBadJson
from src.pipeline.orchestrator import TaskContext
from src.storage import (
    repo_chapters,
    repo_knowledge,
    repo_projects,
    repo_speakers,
    repo_utterances,
)

log = get_logger(__name__)

MIN_CHUNK_CHARS = 4_000
MAX_CHUNK_CHARS = 10_000
OVERLAP_ROWS = 2


def chunk_chars(settings: Any) -> int:
    return max(MIN_CHUNK_CHARS, min(int(settings.notes_chunk_chars), MAX_CHUNK_CHARS))


def estimate_calls(chars: int, chunk_size: int) -> tuple[int, int]:
    """章节最少/最多模型调用数。长稿为每段 1 次 map + 1 次全篇 reduce。"""

    if chars <= chunk_size:
        return 1, 2
    chunks = max(1, math.ceil(chars / max(1, chunk_size)))
    return chunks + 1, chunks * 2 + 2


def _roster(rows: list[repo_utterances.UttRow]) -> dict[int, str]:
    name_of = {s.id: s.name for s in repo_speakers.list_speakers(include_archived=True)}
    out: dict[int, str] = {}
    for row in rows:
        sid = str(row.speaker_id or "")
        if sid and sid in name_of:
            out[int(row.speaker_raw)] = name_of[sid]
    return out


def _chunks(rows: list[repo_utterances.UttRow], limit: int) -> list[list[repo_utterances.UttRow]]:
    base: list[list[repo_utterances.UttRow]] = []
    cur: list[repo_utterances.UttRow] = []
    size = 0
    for row in rows:
        cost = len(row.text) + 28
        if cur and size + cost > limit:
            base.append(cur)
            cur, size = [], 0
        cur.append(row)
        size += cost
    if cur:
        base.append(cur)
    if len(base) <= 1:
        return base

    # 两行重叠让模型看见跨片段的转折语境；最终边界仍只接受真实 seq。
    out: list[list[repo_utterances.UttRow]] = []
    for part in base:
        lo = max(0, rows.index(part[0]) - OVERLAP_ROWS)
        hi = min(len(rows), rows.index(part[-1]) + OVERLAP_ROWS + 1)
        out.append(rows[lo:hi])
    return out


async def _call_and_parse(
    ctx: TaskContext,
    messages: list[dict[str, str]],
    *,
    provider: Any,
    purpose: str,
    parser: Any,
    valid_seqs: set[int],
    ratio: float,
) -> Any:
    result: ChatResult = await chat(
        messages,
        settings=ctx.settings,
        provider=provider,
        project_id=ctx.project_id,
        purpose=purpose,
        temperature=0.15,
        max_tokens=8192,
    )
    try:
        return parser(result.text, valid_seqs)
    except LlmBadJson as first_error:
        ctx.report(STAGE_CHAPTERS, ratio, {
            "stage": "retry",
            "reason": str(first_error),
            "purpose": purpose,
        })
        retry_messages = [
            *messages,
            {"role": "assistant", "content": result.text},
            {
                "role": "user",
                "content": (
                    "上一次输出没有通过本地校验：" + str(first_error)
                    + "。请严格按约定 JSON 重答。每个 start_seq 必须是逐字稿中真实出现的序号，"
                    "每章至少 2 条 points；不要解释，不要代码块。"
                ),
            },
        ]
        second = await chat(
            retry_messages,
            settings=ctx.settings,
            provider=provider,
            project_id=ctx.project_id,
            purpose=purpose + "_retry",
            temperature=0.05,
            max_tokens=8192,
        )
        try:
            return parser(second.text, valid_seqs)
        except LlmBadJson as second_error:
            raise ChaptersFailed(
                f"章节模型连续两次没有给出可用结构：{second_error}"
                "（完整请求与返回见「AI 交互记录」）"
            ) from None


def _materialize(
    items: list[dict[str, Any]],
    rows: list[repo_utterances.UttRow],
) -> list[dict[str, Any]]:
    """把模型给出的起始句映射成连续、覆盖全篇的章节。"""

    ordered = sorted(rows, key=lambda row: int(row.seq))
    by_seq = {int(row.seq): row for row in ordered}
    position = {seq: idx for idx, seq in enumerate(by_seq)}
    first_seq = int(ordered[0].seq)
    starts = sorted(
        {int(item["start_seq"]) for item in items if int(item["start_seq"]) in by_seq},
        key=position.__getitem__,
    )
    if not starts:
        raise ChaptersFailed("章节结果没有落在真实逐字稿上的起始句")

    if starts[0] != first_seq:
        opening_rows = [row for row in ordered if int(row.seq) < starts[0]]
        opening_points = [
            " ".join(str(row.text).split())[:80]
            for row in opening_rows
            if len(" ".join(str(row.text).split())) >= 4
        ][:2]
        items = [
            {
                "start_seq": first_seq,
                "title": "开场与背景",
                "summary": opening_points[0] if opening_points else "会议开场与背景信息。",
                "points": [*opening_points, "交代会议背景与目标"][:2],
            },
            *items,
        ]
        starts = [first_seq, *starts]

    by_start = {int(item["start_seq"]): item for item in items}
    out: list[dict[str, Any]] = []
    for idx, start in enumerate(starts):
        # 不假设 seq 连续：按排序后的真实句子位置取上一句，避免删句/导入缺号时漏覆盖。
        end_row = (
            ordered[position[starts[idx + 1]] - 1]
            if idx + 1 < len(starts)
            else ordered[-1]
        )
        start_row = by_seq.get(start)
        if start_row is None or int(end_row.seq) < start:
            continue
        item = by_start[start]
        out.append({
            "start_seq": start,
            "end_seq": int(end_row.seq),
            "title": str(item.get("title") or f"第 {idx + 1} 章"),
            "summary": str(item.get("summary") or ""),
            "points": list(item.get("points") or []),
            "start_ms": int(start_row.start_ms),
            "end_ms": int(end_row.end_ms),
            "start_utterance_id": str(start_row.id),
        })
    if not out:
        raise ChaptersFailed("章节边界无法映射回逐字稿")
    return out


async def run(ctx: TaskContext) -> dict[str, Any]:
    project = repo_projects.get_project(ctx.project_id)
    if project is None:
        raise ChaptersFailed(f"工程不存在：{ctx.project_id}")
    if project.status not in {ProjectStatus.FINALIZED.value, ProjectStatus.COMPLETED_NAMED.value}:
        raise ChaptersFailed(
            "章节只会在会议完成或定稿后整理。请先处理待确认的说话人，再重新生成章节"
        )

    rows = repo_utterances.all_by_project(ctx.project_id)
    if not rows:
        raise ChaptersFailed("该工程还没有逐字稿，无法整理章节")
    task = repo_projects.get_task(ctx.task_id)
    provider = resolve(
        ctx.settings,
        str(task.ref_id) if task is not None and task.ref_id else None,
    )
    names = _roster(rows)
    valid_all = {int(row.seq) for row in rows}
    parts = _chunks(rows, chunk_chars(ctx.settings))
    chars = sum(len(row.text) for row in rows)
    ctx.report(STAGE_CHAPTERS, 0.03, {
        "stage": "prepare",
        "sentences": len(rows),
        "chars": chars,
        "parts": len(parts),
        "provider": provider.name,
        "model": provider.model,
    })

    if len(parts) <= 1:
        items = await _call_and_parse(
            ctx,
            prompts.direct_messages(rows, names, project.name),
            provider=provider,
            purpose="chapters",
            parser=prompts.parse_chapters,
            valid_seqs=valid_all,
            ratio=0.55,
        )
        method = "llm-global-v1"
    else:
        partials: list[dict[str, Any]] = []
        for idx, part in enumerate(parts, 1):
            base = 0.05 + 0.62 * (idx - 1) / len(parts)
            ctx.report(STAGE_CHAPTERS, base, {
                "stage": "map",
                "part": idx,
                "total": len(parts),
                "sentences": len(part),
            })
            parsed = await _call_and_parse(
                ctx,
                prompts.map_messages(part, names, idx, len(parts)),
                provider=provider,
                purpose="chapters_map",
                parser=prompts.parse_map,
                valid_seqs={int(row.seq) for row in part},
                ratio=base + 0.03,
            )
            partials.append(parsed)
            ctx.report(STAGE_CHAPTERS, 0.05 + 0.62 * idx / len(parts), {
                "stage": "map_done",
                "part": idx,
                "total": len(parts),
                "sections": len(parsed["sections"]),
            })
        ctx.report(STAGE_CHAPTERS, 0.76, {"stage": "reduce", "parts": len(partials)})
        items = await _call_and_parse(
            ctx,
            prompts.reduce_messages(partials, names, project.name),
            provider=provider,
            purpose="chapters_reduce",
            parser=prompts.parse_chapters,
            valid_seqs=valid_all,
            ratio=0.9,
        )
        method = "llm-map-reduce-v1"

    materialized = _materialize(items, rows)
    saved = repo_chapters.replace_chapters(ctx.project_id, materialized, method=method)
    try:
        repo_knowledge.rebuild_project(ctx.project_id)
    except Exception as exc:
        # 章节是主产物；实体索引失败只影响知识库增强，不能反把章节任务判失败。
        log.warning("章节完成后的实体索引刷新失败 project=%s：%s", ctx.project_id, exc)
    ctx.report(STAGE_CHAPTERS, 0.99, {
        "stage": "save",
        "chapters": len(saved),
        "method": method,
    })
    log.info(
        "章节整理完成 project=%s chapters=%d method=%s provider=%s",
        ctx.project_id, len(saved), method, provider.name,
    )
    return {
        "chapters": len(saved),
        "method": method,
        "provider": provider.name,
        "model": provider.model,
        "task_kind": TaskKind.CHAPTERS.value,
    }
