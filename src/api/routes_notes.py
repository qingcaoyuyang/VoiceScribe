"""纪要（T-127/T-129）：生成入队、查询、编辑、删除、导出 docx。

生成是一个**作业**（TaskKind.NOTES）而不是同步请求：一次 2h 会议的 map-reduce 可能要
几十秒到几分钟，走得通进度事件与「AI 交互记录」两条既有通道。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from src.api.schemas import NoteBody, NotePatchBody, ok, vs
from src.constants import TaskKind
from src.llm import prompts
from src.llm import registry as llm_registry
from src.llm.cost import compute_cost_yuan
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.state import AppState
from src.storage import repo_audit, repo_llm, repo_projects, repo_utterances
from src.storage.files import ProjectFiles
from src.util.mdtext import md_to_blocks

log = get_logger(__name__)

router = APIRouter(tags=["notes"])

# 估算不是报价：按字符数近似 token，再留出提示词/输出/重试的区间。
CHARS_PER_TOKEN = 1.6
PROMPT_OVERHEAD_TOKENS = 900
OUTPUT_TOKENS_PER_CALL = 1800


def _estimate_calls(chars: int, chunk_chars: int, *, kinds: int = 2) -> tuple[int, int]:
    """返回 (最少, 最多) 次调用。

    短稿一次成稿 = 每种产物 1 次；长稿 = 每个 chunk 1 次 map + 每种产物 1 次 reduce。
    最多按每种产物各带一次重试估算，避免把「模型抽风」说成免费。
    """

    if chars <= chunk_chars:
        return kinds, kinds * 2
    chunks = max(1, (chars + chunk_chars - 1) // chunk_chars)
    return chunks + kinds, chunks + kinds * 2


def estimate_note_cost(
    *, chars: int, chunk_chars: int, price_in: float, price_out: float
) -> dict[str, Any]:
    """纪要约花费的保守区间；单价为 0 时明确标成「未配置单价」。"""

    lo_calls, hi_calls = _estimate_calls(chars, chunk_chars)
    prompt_tokens = max(1, int(chars / CHARS_PER_TOKEN)) + PROMPT_OVERHEAD_TOKENS
    per_call_out = OUTPUT_TOKENS_PER_CALL
    lo = compute_cost_yuan(
        prompt_tokens=prompt_tokens * lo_calls,
        completion_tokens=per_call_out * lo_calls,
        price_in=price_in, price_out=price_out,
    )
    hi = compute_cost_yuan(
        prompt_tokens=prompt_tokens * hi_calls,
        completion_tokens=per_call_out * hi_calls,
        price_in=price_in, price_out=price_out,
    )
    return {
        "min_calls": lo_calls, "max_calls": hi_calls,
        "min_yuan": lo, "max_yuan": hi,
        "priced": bool(price_in or price_out),
        "basis": f"按 {chars} 字、分段 {chunk_chars} 字与 Provider 单价估算；实际以调用记录为准",
    }


def _content_of(n: repo_llm.NoteRow) -> dict[str, Any]:
    try:
        data = json.loads(n.content_json or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _call_ids(n: repo_llm.NoteRow) -> list[str]:
    """这一版纪要由哪几次模型调用产出（S9 审计：前端据此逐条拉「AI 交互记录」）。"""

    try:
        data = json.loads(n.call_ids_json or "[]")
    except json.JSONDecodeError:
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def _note_view(n: repo_llm.NoteRow, st: AppState, *, with_content: bool = True) -> dict[str, Any]:
    pf = ProjectFiles(st.settings.projects_dir, n.project_id)
    d: dict[str, Any] = {
        "id": n.id,
        "project_id": n.project_id,
        "provider_name": n.provider_name,
        "model": n.model,
        "template": n.template,
        "llm_call_id": n.llm_call_id,
        "version": n.version,
        "call_ids": _call_ids(n),
        # md 已落到工程目录里（用户能直接打开）—— 前端据此显示「打开文件」而不是「下载内容」
        "has_md_file": pf.notes_md(n.version).exists(),
        # T-202：一个版本两份产物（详细 notes_vN.md / 简洁 notes_vN_brief.md）
        "has_brief_md_file": pf.notes_brief_md(n.version).exists(),
        "brief_error": n.brief_error or "",
        "has_brief": bool((n.markdown_brief or "").strip()),
        "status": n.status,
        "created_at": n.created_at,
        "updated_at": n.updated_at,
    }
    if with_content:
        d["content"] = _content_of(n)
        d["markdown"] = n.markdown or ""
        d["markdown_brief"] = n.markdown_brief or ""
    return d


def _require_project(pid: str) -> repo_projects.ProjectRow:
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return proj


def _template_or_400(template: str) -> str:
    """纪要模板只有两种；预检和创建共用同一校验，避免报价与执行口径分叉。"""

    value = (template or "minutes").strip().lower()
    if value not in {"minutes", "summary"}:
        raise InvalidRequest(f"不支持的纪要模板：{template}（只能是 minutes 或 summary）")
    return value


def _estimate_for_project(
    st: AppState, pid: str, provider_id: str | None, template: str
) -> dict[str, Any]:
    """免费的纪要约估。只读 project/utterance/provider，不创建作业。"""

    proj = _require_project(pid)
    if repo_utterances.count_by_project(pid) == 0:
        raise InvalidRequest("该工程还没有逐字稿，无法估算纪要费用")
    provider = llm_registry.resolve(st.settings, provider_id)
    rows = repo_utterances.all_by_project(pid)
    chars = sum(len(r.text) for r in rows)
    estimate = estimate_note_cost(
        chars=chars,
        chunk_chars=st.settings.notes_chunk_chars,
        price_in=provider.price_in,
        price_out=provider.price_out,
    )
    return {
        "project_id": pid,
        "project": proj.name,
        "template": template,
        "chars": chars,
        "provider": {
            "id": provider.id, "name": provider.name, "model": provider.model,
            "price_in": provider.price_in, "price_out": provider.price_out,
        },
        "cost_estimate": estimate,
    }


def _sync_md_file(st: AppState, n: repo_llm.NoteRow, markdown: str | None,
                  kind: str = "detail") -> None:
    """把（可能是手工改过的）正文同步进工程目录的 notes_v<N>.md。

    落盘失败只告警：DB 里的全文才是权威副本，文件是「顺手能打开」的便利资产。
    """

    if not markdown:
        return
    try:
        pf = ProjectFiles(st.settings.projects_dir, n.project_id)
        pf.ensure()
        path = pf.notes_brief_md(n.version) if kind == "brief" else pf.notes_md(n.version)
        path.write_text(markdown, encoding="utf-8")
    except OSError as exc:
        log.warning("纪要 md 资产同步失败 note=%s：%s", n.id, exc)


@router.get("/api/projects/{pid}/notes/estimate")
async def estimate_project_note(
    request: Request,
    pid: str,
    provider_id: str | None = None,
    template: str = "minutes",
) -> dict[str, Any]:
    """生成前预检：让用户在付费前看到 Provider、字符量、调用次数和金额区间。

    这不是报价。响应刻意不创建 note、不入队、不写 llm_calls；真正生成后仍以
    `llm_calls` 中的 usage/cost 为最终账单。
    """

    return ok(_estimate_for_project(vs(request), pid, provider_id, _template_or_400(template)))


@router.post("/api/projects/{pid}/notes")
async def create_note(request: Request, pid: str, body: NoteBody | None = None) -> dict[str, Any]:
    """建一条纪要并**立即入队**生成作业（TC-142）。没配 Provider 在这里就明确报错。"""

    st = vs(request)
    b = body or NoteBody()
    template = _template_or_400(b.template)
    estimate_data = _estimate_for_project(st, pid, b.provider_id, template)
    estimate = estimate_data["cost_estimate"]
    provider = llm_registry.resolve(st.settings, b.provider_id)
    note = repo_llm.create_note(
        project_id=pid,
        template=template,
        version=repo_llm.next_note_version(pid),
        provider_id=provider.id,
        provider_name=provider.name,
        model=provider.model,
    )
    tid = await st.orchestrator.enqueue(pid, kind=TaskKind.NOTES.value, ref_id=note.id)
    log.info("纪要入队 project=%s note=%s provider=%s", pid, note.id, provider.name)
    return ok({
        "note_id": note.id,
        "task_id": tid,
        "version": note.version,
        "project": estimate_data["project"],
        # 这是「可预期的保守区间」，不是最终账单；完成后以 llm_calls 的实际费用为准。
        "est_cost_yuan": estimate["min_yuan"],
        "est_cost_max_yuan": estimate["max_yuan"],
        "est_calls": [estimate["min_calls"], estimate["max_calls"]],
        "cost_estimate": estimate,
    })


@router.get("/api/projects/{pid}/notes")
async def list_notes(request: Request, pid: str, limit: int = 20) -> dict[str, Any]:
    _require_project(pid)
    rows = repo_llm.list_notes(pid, limit=max(1, min(limit, 100)))
    st = vs(request)
    return ok({"items": [_note_view(n, st) for n in rows], "total": len(rows)})


@router.get("/api/notes/{nid}")
async def get_note(request: Request, nid: str) -> dict[str, Any]:
    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    return ok(_note_view(n, vs(request)))


def _kind_or_400(kind: str) -> str:
    """纪要产物二选一（T-202）：detail = 详细纪要，brief = 简洁纪要。"""

    k = (kind or "detail").strip().lower()
    if k not in {"detail", "brief"}:
        raise InvalidRequest(f"不支持的纪要类型：{kind}（只能是 detail 或 brief）")
    return k


@router.post("/api/notes/{nid}/retry")
async def retry_note(request: Request, nid: str) -> dict[str, Any]:
    """补跑一版没跑完的纪要（T-202）：详细版在、简洁版缺（或反过来）时只补缺的那份。

    作业内部按「哪份产物是空的」决定跑什么（见 notes/runner），所以这里只负责入队 ——
    界面上的「补生成简洁版」走的就是这条路，长会议不必为重跑 map 段再付一次钱。
    """

    st = vs(request)
    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    _require_project(n.project_id)
    repo_llm.update_note(nid, status="queued")
    tid = await st.orchestrator.enqueue(n.project_id, kind=TaskKind.NOTES.value, ref_id=nid)
    log.info("纪要补跑入队 note=%s task=%s", nid, tid)
    return ok({"note_id": nid, "task_id": tid, "version": n.version})


@router.get("/api/notes/{nid}/markdown")
async def download_note_markdown(request: Request, nid: str, kind: str = "detail") -> Response:
    """下载某一版纪要的 Markdown 资产（S9）。

    优先读工程目录里的 notes_v<N>.md（详细版）/ notes_v<N>_brief.md（简洁版，T-202）——
    用户自己打开过、可能改过的那份；文件不在（老数据 / 被清理）就回落到 DB 里的全文，
    永远不让用户拿不到东西。
    """

    from src.api.routes_transcript import _download, _safe_filename

    k = _kind_or_400(kind)
    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    pf = ProjectFiles(vs(request).settings.projects_dir, n.project_id)
    path = pf.notes_brief_md(n.version) if k == "brief" else pf.notes_md(n.version)
    fallback = (n.markdown_brief or "") if k == "brief" else (n.markdown or "")
    body = path.read_text(encoding="utf-8") if path.exists() else fallback
    if not body.strip():
        raise InvalidRequest("这一版还没有「简洁纪要」正文，先生成一次再下载" if k == "brief"
                             else "这一版纪要还没有正文，先生成一次再下载")
    proj = repo_projects.get_project(n.project_id)
    name = _safe_filename(proj.name if proj else n.project_id, n.project_id)
    label = "简洁纪要" if k == "brief" else "纪要"
    repo_audit.record("export", target=f"{label}-v{n.version}.md", project_id=n.project_id,
                      detail=f"note={nid}")
    return _download(body.encode("utf-8"), f"{name}-{label}-v{n.version}.md",
                     "text/markdown; charset=utf-8")


@router.patch("/api/notes/{nid}")
async def patch_note(request: Request, nid: str, body: NotePatchBody) -> dict[str, Any]:
    """用户手工修订纪要。改了 content 就重渲染 markdown —— 两份内容不许各说各话。"""

    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    fields: dict[str, Any] = {}
    if body.content is not None:
        proj = repo_projects.get_project(n.project_id)
        fields["content_json"] = json.dumps(body.content, ensure_ascii=False)
        fields["markdown"] = prompts.to_markdown(body.content, proj.name if proj else n.project_id)
    elif body.markdown is not None:
        fields["markdown"] = body.markdown
    if body.markdown_brief is not None:
        fields["markdown_brief"] = body.markdown_brief
        if n.brief_error:
            fields["brief_error"] = ""       # 用户亲手补上了正文 → 失败原因不再提示
    if fields:
        repo_llm.update_note(nid, **fields)
        # 手工改了正文也要把工程目录里的 md 资产同步过去，否则「打开文件」看到的是旧版
        _sync_md_file(vs(request), n, fields.get("markdown"))
        _sync_md_file(vs(request), n, fields.get("markdown_brief"), kind="brief")
    updated = repo_llm.get_note(nid)
    assert updated is not None
    return ok(_note_view(updated, vs(request)))


@router.delete("/api/notes/{nid}")
async def delete_note(request: Request, nid: str) -> dict[str, Any]:
    if not repo_llm.delete_note(nid):
        raise InvalidRequest(f"纪要不存在：{nid}")
    return ok({"deleted": nid})


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _note_docx(note: repo_llm.NoteRow, project_name: str, kind: str) -> bytes:
    """一版纪要 → docx 字节。kind=brief 走简洁版正文（T-202）。"""

    from src.util.docxwriter import make_docx

    if kind == "brief":
        md = note.markdown_brief or ""
        if not md.strip():
            raise InvalidRequest("这一版还没有「简洁纪要」正文，先生成一次再导出")
        # 简洁版正文自带 H1 与「第 N 版 · 简洁纪要」来源行（_asset_header 写的），
        # 直接按它的结构渲染即可，不再另加标题 —— 与详细版的 md 路径同一口径。
        return make_docx(md_to_blocks(md))
    content = _content_of(note)
    # S9：Markdown 路径的纪要不落结构化 content —— docx 直接按 md 的结构渲染，内容一句不丢
    blocks = _note_blocks(project_name, content, note) if content else md_to_blocks(note.markdown or "")
    if not blocks:
        raise InvalidRequest("这一版还没有正文，先生成一次再导出")
    return make_docx(blocks)


@router.get("/api/projects/{pid}/export/notes.docx")
async def export_notes_docx(request: Request, pid: str, kind: str = "detail") -> Response:
    """把最近一版成稿纪要导出 docx（T-131）。kind=brief 导出简洁版。"""

    proj = _require_project(pid)
    # 「部分成功」也算成稿：详细版是真的、能用的，不能因为简洁版失败就不给导出
    notes = [n for n in repo_llm.list_notes(pid, limit=20) if n.status in {"ok", "partial"}]
    if not notes:
        raise InvalidRequest("该工程还没有生成成功的纪要，先点『生成纪要』")
    from src.api.routes_transcript import _download, _safe_filename

    k = _kind_or_400(kind)
    body = _note_docx(notes[0], proj.name, k)
    suffix = "简洁纪要" if k == "brief" else "纪要"
    log.info("导出纪要 docx project=%s note=%s kind=%s", pid, notes[0].id, k)
    repo_audit.record("export", target=f"{suffix}.docx", project_id=pid, detail=f"note={notes[0].id}")
    return _download(body, f"{_safe_filename(proj.name, pid)}-{suffix}.docx", DOCX_MIME)


@router.get("/api/notes/{nid}/export.docx")
async def export_one_note_docx(request: Request, nid: str, kind: str = "detail") -> Response:
    """把指定版本的纪要导出 docx（T-202）：界面上「详细版 / 简洁版」两个页签各自的导出。"""

    from src.api.routes_transcript import _download, _safe_filename

    k = _kind_or_400(kind)
    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    proj = repo_projects.get_project(n.project_id)
    name = proj.name if proj else n.project_id
    body = _note_docx(n, name, k)
    suffix = "简洁纪要" if k == "brief" else "纪要"
    repo_audit.record("export", target=f"{suffix}-v{n.version}.docx",
                      project_id=n.project_id, detail=f"note={nid}")
    return _download(body, f"{_safe_filename(name, n.project_id)}-{suffix}-v{n.version}.docx",
                     DOCX_MIME)


def _note_blocks(
    name: str, content: dict[str, Any], note: repo_llm.NoteRow
) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = [("title", f"{name} · 会议纪要"), ("meta", _meta_line(note)), ("p", "")]
    if content.get("summary"):
        blocks += [("h1", "摘要"), ("p", str(content["summary"]))]
    topics = content.get("topics") or []
    if topics:
        blocks.append(("h1", "议题"))
        for t in topics:
            blocks.append(("h2", str(t.get("title") or "")))
            blocks += [("p", f"· {p.get('text', '')}{_cite_suffix(p.get('cites'))}")
                       for p in (t.get("points") or [])]
    if content.get("decisions"):
        blocks.append(("h1", "决议"))
        blocks += [("p", f"· {d.get('text', '')}{_cite_suffix(d.get('cites'))}")
                   for d in content["decisions"]]
    if content.get("actions"):
        blocks.append(("h1", "行动项"))
        for a in content["actions"]:
            owner = a.get("owner") or "（未识别负责人）"
            due = f"，截止 {a['due']}" if a.get("due") else ""
            blocks.append(("p", f"· {a.get('item', '')} — {owner}{due}{_cite_suffix(a.get('cites'))}"))
    return blocks


def _meta_line(note: repo_llm.NoteRow) -> str:
    import datetime

    when = datetime.datetime.fromtimestamp(note.created_at).strftime("%Y-%m-%d %H:%M")
    return f"由 {note.provider_name or '—'} / {note.model or '—'} 于 {when} 生成"


def _cite_suffix(cites: Any) -> str:
    return f"（引用 {('、'.join(str(c) for c in cites))}）" if cites else ""
