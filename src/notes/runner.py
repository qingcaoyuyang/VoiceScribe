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
import hashlib
import json
from dataclasses import dataclass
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
MAP_CACHE_SCHEMA = 1


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _map_fingerprint(rows: list[Any], chunk_chars: int, template: str) -> str:
    """只有逐字稿、分段方式与 map 模板都相同，缓存的中间结果才可复用。"""

    payload = {
        "schema": MAP_CACHE_SCHEMA,
        "chunk_chars": int(chunk_chars),
        "template": str(template or ""),
        "rows": [[int(r.seq), int(r.start_ms), int(r.end_ms), int(r.speaker_raw),
                  str(r.text)] for r in rows],
    }
    return _sha(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _part_fingerprint(part: list[Any], total: int, part_no: int, template: str) -> str:
    payload = {
        "schema": MAP_CACHE_SCHEMA,
        "part": int(part_no),
        "total": int(total),
        "template": str(template or ""),
        "rows": [[int(r.seq), str(r.text)] for r in part],
    }
    return _sha(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _reduce_fingerprint(
    parts: list[dict[str, Any]], template: str, kind: _MinutesKind,
    provider: Any, project_name: str,
) -> str:
    """reduce 缓存指纹：分段结果、模板、产物类型、Provider 与工程名任一变化都失效。"""

    payload = {
        "schema": MAP_CACHE_SCHEMA,
        "kind": kind.key,
        "brief": kind.brief,
        "template": str(template or ""),
        "project_name": str(project_name or ""),
        "provider_id": str(getattr(provider, "id", "") or ""),
        "model": str(getattr(provider, "model", "") or ""),
        "parts": parts,
    }
    return _sha(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


@dataclass(frozen=True)
class _MinutesKind:
    """一版纪要里的一种产物（T-202）。

    「一次生成 = 详细 + 简洁两版」是用户的明确要求：同一份最新逐字稿，配两套提示词，
    分别让大模型成稿。所以差异只有三处 —— 用哪个提示词字段、调用的 purpose、
    以及是否走简洁版的 reduce 话术。
    """

    key: str             # detail | brief
    label: str           # 出现在报错文案与 md 资产抬头里
    prompt_field: str    # Settings 上的提示词字段名
    purpose: str         # 一次成稿的 llm_calls.purpose
    reduce_purpose: str  # map-reduce 里 reduce 段的 purpose
    brief: bool


_DETAIL = _MinutesKind("detail", "详细纪要", "notes_prompt_template",
                       "notes_minutes", "notes_reduce", False)
_BRIEF = _MinutesKind("brief", "简洁纪要", "notes_brief_prompt_template",
                      "notes_brief", "notes_brief_reduce", True)
_KINDS: tuple[_MinutesKind, ...] = (_DETAIL, _BRIEF)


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


def _asset_header(md: str, project_name: str, provider: Any, version: int,
                  label: str = "会议纪要") -> str:
    """纪要 md 资产的抬头：工程名 + 版本 / 来源 / 时间。

    模型常常自己就给了 H1 → 尊重它，只在 H1 与正文之间插一行来源说明；
    没给就补一个标准 H1，保证「在工程目录里双击打开这份 md，一眼知道是哪场会、谁生成的」。
    label 区分同一版本的两份产物（详细纪要 / 简洁纪要）。
    """

    import datetime

    when = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    src = f"{getattr(provider, 'name', '') or '—'} / {getattr(provider, 'model', '') or '—'}"
    meta = f"> 第 {version} 版 · {label} · 由 {src} 于 {when} 生成（VoiceScribe）"
    body = (md or "").strip()
    if body.startswith("# "):
        lines = body.splitlines()
        return "\n".join([lines[0], "", meta, *lines[1:]]).strip() + "\n"
    return f"# {project_name} · {label}\n\n{meta}\n\n{body}\n"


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
    project_name = _project_name(ctx.project_id)

    # 补跑（T-202）：详细版已经成稿、只缺简洁版（上一次简洁版失败了）→ 只补简洁版。
    # 为什么值得单独判：长会议的 map 段要跑好几轮、按 token 计费，为了补一页纸重跑一遍纯浪费。
    kinds: list[_MinutesKind] = list(_KINDS)
    if (note.markdown or "").strip() and not (note.markdown_brief or "").strip():
        kinds = [_BRIEF]
        log.info("纪要补跑：只生成简洁版 note=%s", note.id)

    def emit(ratio: float, detail: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):   # 进度事件失败不能拖垮纪要作业
            ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, STAGE_NOTES, ratio, detail))

    emit(0.05, {"stage": "prepare", "sentences": len(rows), "chars": chars,
                "provider": provider.name, "kinds": [k.key for k in kinds]})

    calls: list[ChatResult] = []
    chunk_count = 0
    partials: list[dict[str, Any]] | None = None
    last_call_of: dict[str, str] = {}

    async def _map_partials(base: float, span: float) -> list[dict[str, Any]]:
        """分段要点（map）：两种产物共用，并按指纹跨任务复用成功的分段。"""
        nonlocal partials, chunk_count
        if partials is not None:
            return partials
        parts = prompts.split_chunks(rows, ctx.settings.notes_chunk_chars)
        chunk_count = len(parts)
        # map 两版共用，必须保持中性；详细/简洁模板只在 reduce 分叉。
        template = ""
        cache_path = ctx.files.notes_map_cache(note.version)
        fingerprint = _map_fingerprint(rows, ctx.settings.notes_chunk_chars, template)
        cached: dict[str, Any] = {}
        old = ctx.files.read_json(cache_path)
        if isinstance(old, dict) and old.get("fingerprint") == fingerprint:
            by_part = old.get("parts")
            if isinstance(by_part, dict):
                cached = {
                    str(k): v for k, v in by_part.items()
                    if isinstance(v, dict) and isinstance(v.get("partial"), dict)
                }

        acc: list[dict[str, Any]] = []
        for i, part in enumerate(parts, 1):
            part_key = _part_fingerprint(part, len(parts), i, template)
            hit = cached.get(part_key)
            if hit is not None:
                acc.append(dict(hit["partial"]))
                continue
            emit(base + span * i / max(1, len(parts)),
                 {"stage": "map", "part": i, "total": len(parts)})
            res = await chat(
                prompts.build_shared_map_messages(part, roster, i, len(parts)),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose="notes_map",
            )
            calls.append(res)
            partial = prompts.parse_json(res.text)
            acc.append(partial)
            cached[part_key] = {"partial": partial}
            # 每成功一段就落盘：后续段失败时，重试只需补没成功的段。
            with contextlib.suppress(OSError):
                ctx.files.write_json(cache_path, {
                    "schema": MAP_CACHE_SCHEMA,
                    "fingerprint": fingerprint,
                    "parts": cached,
                })
        partials = acc
        return acc

    async def _one_call(kind: _MinutesKind, base: float, span: float,
                        extra: str) -> tuple[str, dict[str, Any], list[str]]:
        template = getattr(ctx.settings, kind.prompt_field)
        res: ChatResult
        if chars > ctx.settings.notes_chunk_chars:
            pts = await _map_partials(base, span * 0.6)
            cache_path = ctx.files.notes_reduce_cache(note.version, kind.key)
            fingerprint = _reduce_fingerprint(
                pts, template, kind, provider, project_name
            )
            old = ctx.files.read_json(cache_path)
            if (
                not extra
                and isinstance(old, dict)
                and old.get("fingerprint") == fingerprint
                and isinstance(old.get("text"), str)
                and old["text"].strip()
            ):
                # 重试或补跑：复用已经成功、且输出可解析的 reduce，不再重复付费。
                clean, content, warns = _md_or_json(
                    str(old["text"]), valid_seqs, name_whitelist, project_name
                )
                return clean, content, warns
            emit(base + span * 0.8, {"stage": "reduce", "kind": kind.key})
            res = await chat(
                prompts.build_md_reduce_messages(pts, roster, template=template,
                                                 brief=kind.brief, project_name=project_name),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose=kind.reduce_purpose,
            )
            try:
                clean, content, warns = _md_or_json(
                    res.text, valid_seqs, name_whitelist, project_name
                )
            except LlmBadJson:
                # 解析失败不落缓存：下一次重试仍要重新调用，不能把坏输出当成功。
                pass
            else:
                with contextlib.suppress(OSError):
                    ctx.files.write_json(cache_path, {
                        "schema": MAP_CACHE_SCHEMA,
                        "fingerprint": fingerprint,
                        "text": res.text,
                    })
                calls.append(res)
                return clean, content, warns
        else:
            emit(base + span * 0.3, {"stage": "call", "kind": kind.key})
            res = await chat(
                prompts.build_md_messages(rows, roster, template=template,
                                          extra_instruction=extra, brief=kind.brief,
                                          project_name=project_name),
                settings=ctx.settings, provider=provider, project_id=ctx.project_id,
                purpose=kind.purpose,
            )
        calls.append(res)
        return _md_or_json(res.text, valid_seqs, name_whitelist, project_name)

    async def produce(kind: _MinutesKind, base: float, span: float) -> tuple[str, dict[str, Any], list[str]]:
        """一种产物：输出没法用就带错重试 1 次（钱照记，用户能在交互记录里看到两次调用）。"""
        try:
            return await _one_call(kind, base, span, "")
        except LlmBadJson as exc:
            emit(base + span * 0.9, {"stage": "retry", "kind": kind.key, "reason": str(exc)})
            log.warning("纪要输出无法解析，带错重试一次 project=%s kind=%s：%s",
                        ctx.project_id, kind.key, exc)
            try:
                return await _one_call(kind, base, span, RETRY_INSTRUCTION)
            except LlmBadJson as exc2:
                raise LlmBadJson(
                    f"「{kind.label}」连续两次都没吐出可用的纪要：{exc2}"
                    f"（完整输出见「AI 交互记录」）"
                ) from None

    outs: dict[str, tuple[str, dict[str, Any], list[str]]] = {}
    brief_error = ""
    span = 0.9 / max(1, len(kinds))
    for i, kind in enumerate(kinds):
        base = 0.05 + span * i
        try:
            outs[kind.key] = await produce(kind, base, span)
            if calls:
                last_call_of[kind.key] = calls[-1].call_id
        except Exception as exc:
            if not kind.brief:
                repo_llm.update_note(note.id, status="failed")
                raise
            # 详细版已经成稿、钱也花了 —— 不能因为简洁版失败把它一起丢掉：
            # 记下原因、状态降为「部分成功」，界面上可一键补生成简洁版（只花一次调用的钱）。
            brief_error = str(exc)[:500]
            log.warning("简洁纪要生成失败（详细版保留）note=%s：%s", note.id, exc)
            break

    detail_md = outs["detail"][0] if "detail" in outs else (note.markdown or "")
    content = outs.get("detail", ("", {}, []))[1]
    warns = list(outs.get("detail", ("", {}, []))[2]) + list(outs.get("brief", ("", {}, []))[2])

    if "detail" in outs:
        markdown = _asset_header(detail_md, project_name, provider, note.version, "详细纪要")
    else:
        # 补跑路径：详细版原样沿用（它自己已带抬头，再套一层会出两个标题）
        markdown = detail_md
    brief_markdown = ""
    if "brief" in outs and outs["brief"][0].strip():
        brief_markdown = _asset_header(outs["brief"][0], project_name, provider,
                                       note.version, "简洁纪要")

    # md 资产落盘（S9）：素材留在工程目录里，用户随时能打开、能拷走；DB 里的全文是权威副本
    try:
        ctx.files.ensure()
        ctx.files.notes_md(note.version).write_text(markdown, encoding="utf-8")
        if brief_markdown:
            ctx.files.notes_brief_md(note.version).write_text(brief_markdown, encoding="utf-8")
    except OSError as exc:
        log.warning("纪要 md 落盘失败（DB 里仍有全文）note=%s：%s", note.id, exc)

    # 审计：补跑时把新调用**追加**到原有 call_ids 上，早先那几次调用不能被抹掉
    prev_ids: list[str] = []
    with contextlib.suppress(Exception):
        raw_ids = json.loads(note.call_ids_json or "[]")
        if isinstance(raw_ids, list):
            prev_ids = [str(x) for x in raw_ids]
    merged_ids = list(dict.fromkeys([*prev_ids, *(c.call_id for c in calls if c.call_id)]))[-200:]
    main_call_id = last_call_of.get("detail") or (calls[-1].call_id if calls else None)
    fields: dict[str, Any] = {
        "markdown": markdown,
        "markdown_brief": brief_markdown,
        "brief_error": brief_error,
        "llm_call_id": main_call_id,
        "call_ids_json": json.dumps(merged_ids, ensure_ascii=False),
        "version": note.version,
        "provider_id": provider.id,
        "provider_name": provider.name,
        "model": provider.model,
        "status": "partial" if brief_error else "ok",
    }
    if "detail" in outs:
        # 详细版重跑才动 content_json；补跑简洁版时不动它（老的结构化纪要不能被清空）
        fields["content_json"] = json.dumps(content, ensure_ascii=False)
    repo_llm.update_note(note.id, **fields)
    cost = round(sum(c.cost_yuan for c in calls), 6)
    tokens = sum(int(c.usage.get("total_tokens") or 0) for c in calls)
    log.info("纪要完成 project=%s note=%s 产物=%s 调用=%d chunk=%d 费用=¥%.6f",
             ctx.project_id, note.id, ",".join(k.key for k in kinds), len(calls), chunk_count, cost)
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
        "kinds": [k.key for k in kinds],
        "brief_ok": bool(brief_markdown),
        "brief_error": brief_error,
        "total_tokens": tokens,
        "cost_yuan": cost,
        "warnings": warns + ([f"简洁纪要生成失败：{brief_error}"] if brief_error else []),
    }


def _project_name(pid: str) -> str:
    proj = repo_projects.get_project(pid)
    return str(proj.name) if proj else pid
