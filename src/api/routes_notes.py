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
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.storage import repo_audit, repo_llm, repo_projects, repo_utterances

log = get_logger(__name__)

router = APIRouter(tags=["notes"])


def _content_of(n: repo_llm.NoteRow) -> dict[str, Any]:
    try:
        data = json.loads(n.content_json or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _note_view(n: repo_llm.NoteRow, *, with_content: bool = True) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": n.id,
        "project_id": n.project_id,
        "provider_name": n.provider_name,
        "model": n.model,
        "template": n.template,
        "llm_call_id": n.llm_call_id,
        "status": n.status,
        "created_at": n.created_at,
        "updated_at": n.updated_at,
    }
    if with_content:
        d["content"] = _content_of(n)
        d["markdown"] = n.markdown or ""
    return d


def _require_project(pid: str) -> repo_projects.ProjectRow:
    proj = repo_projects.get_project(pid)
    if proj is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return proj


@router.post("/api/projects/{pid}/notes")
async def create_note(request: Request, pid: str, body: NoteBody | None = None) -> dict[str, Any]:
    """建一条纪要并**立即入队**生成作业（TC-142）。没配 Provider 在这里就明确报错。"""

    st = vs(request)
    proj = _require_project(pid)
    if repo_utterances.count_by_project(pid) == 0:
        raise InvalidRequest("该工程还没有逐字稿，无法生成纪要")
    b = body or NoteBody()
    provider = llm_registry.resolve(st.settings, b.provider_id)
    note = repo_llm.create_note(
        project_id=pid,
        template=b.template,
        provider_id=provider.id,
        provider_name=provider.name,
        model=provider.model,
    )
    tid = await st.orchestrator.enqueue(pid, kind=TaskKind.NOTES.value, ref_id=note.id)
    log.info("纪要入队 project=%s note=%s provider=%s", pid, note.id, provider.name)
    return ok({
        "note_id": note.id,
        "task_id": tid,
        "project": proj.name,
        # 费用要等真跑完才知道（分段数取决于逐字稿长度）→ 这里不猜，报 0
        "est_cost_yuan": 0.0,
    })


@router.get("/api/projects/{pid}/notes")
async def list_notes(request: Request, pid: str, limit: int = 20) -> dict[str, Any]:
    _require_project(pid)
    rows = repo_llm.list_notes(pid, limit=max(1, min(limit, 100)))
    return ok({"items": [_note_view(n) for n in rows], "total": len(rows)})


@router.get("/api/notes/{nid}")
async def get_note(request: Request, nid: str) -> dict[str, Any]:
    n = repo_llm.get_note(nid)
    if n is None:
        raise InvalidRequest(f"纪要不存在：{nid}")
    return ok(_note_view(n))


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
    if fields:
        repo_llm.update_note(nid, **fields)
    updated = repo_llm.get_note(nid)
    assert updated is not None
    return ok(_note_view(updated))


@router.delete("/api/notes/{nid}")
async def delete_note(request: Request, nid: str) -> dict[str, Any]:
    if not repo_llm.delete_note(nid):
        raise InvalidRequest(f"纪要不存在：{nid}")
    return ok({"deleted": nid})


@router.get("/api/projects/{pid}/export/notes.docx")
async def export_notes_docx(request: Request, pid: str) -> Response:
    """把最近一版成稿纪要导出 docx（T-131）。"""

    proj = _require_project(pid)
    notes = [n for n in repo_llm.list_notes(pid, limit=20) if n.status == "ok"]
    if not notes:
        raise InvalidRequest("该工程还没有生成成功的纪要，先点『生成纪要』")
    from src.api.routes_transcript import _download, _safe_filename
    from src.util.docxwriter import make_docx

    body = make_docx(_note_blocks(proj.name, _content_of(notes[0]), notes[0]))
    log.info("导出纪要 docx project=%s note=%s", pid, notes[0].id)
    repo_audit.record("export", target="纪要.docx", project_id=pid, detail=f"note={notes[0].id}")
    return _download(
        body, f"{_safe_filename(proj.name, pid)}-纪要.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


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
