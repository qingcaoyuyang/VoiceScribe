"""B 迭代知识层：章节、跨工程检索结果、带引用问答与轻量实体。"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import ChapterPatchBody, EntityRebuildBody, KnowledgeAskBody, ok, vs
from src.llm import client as llm_client
from src.llm import registry
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.storage import db, repo_audit, repo_chapters, repo_knowledge, repo_projects

log = get_logger(__name__)
router = APIRouter(tags=["knowledge"])


def _chapter_view(row: repo_chapters.ChapterRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "idx": row.idx,
        "title": row.title,
        "summary": row.summary,
        "start_seq": row.start_seq,
        "end_seq": row.end_seq,
        "start_ms": row.start_ms,
        "end_ms": row.end_ms,
        "start_utterance_id": row.start_utterance_id,
        "method": row.method,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


@router.get("/api/projects/{pid}/chapters")
async def list_chapters(request: Request, pid: str) -> dict[str, Any]:
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    items = repo_chapters.list_chapters(pid)
    return ok({"items": [_chapter_view(c) for c in items], "total": len(items)})


@router.post("/api/projects/{pid}/chapters/generate")
async def generate_chapters(request: Request, pid: str) -> dict[str, Any]:
    """本地确定性分段，零模型调用、零费用；重复调用会覆盖旧章节。"""

    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    items = repo_chapters.regenerate(pid)
    repo_knowledge.rebuild_project(pid)
    repo_audit.record("chapters_generate", target=pid, project_id=pid, detail=f"{len(items)} 章")
    return ok({"items": [_chapter_view(c) for c in items], "total": len(items)})


@router.patch("/api/projects/{pid}/chapters/{chapter_id}")
async def patch_chapter(
    request: Request, pid: str, chapter_id: str, body: ChapterPatchBody
) -> dict[str, Any]:
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    row = repo_chapters.get_chapter(chapter_id)
    if row is None or row.project_id != pid:
        raise InvalidRequest(f"章节不存在：{chapter_id}")
    fresh = repo_chapters.update_chapter(chapter_id, title=body.title, summary=body.summary)
    if fresh is None:
        raise InvalidRequest(f"章节不存在：{chapter_id}")
    repo_audit.record("chapter_update", target=chapter_id, project_id=pid)
    return ok(_chapter_view(fresh))


@router.post("/api/knowledge/entities/rebuild")
async def rebuild_entities(request: Request, body: EntityRebuildBody) -> dict[str, Any]:
    if body.project_id:
        if repo_projects.get_project(body.project_id) is None:
            raise ProjectNotFound(f"工程不存在：{body.project_id}")
        pids = [body.project_id]
    else:
        pids = [
            str(r["id"])
            for r in db.query(
                "SELECT id FROM projects WHERE status<>'archived' ORDER BY created_at DESC LIMIT 100"
            )
        ]
    total_entities = 0
    total_mentions = 0
    for pid in pids:
        result = repo_knowledge.rebuild_project(pid)
        total_entities += int(result["entities"])
        total_mentions += int(result["mentions"])
    repo_audit.record(
        "entities_rebuild", target=body.project_id or "全部工程",
        project_id=body.project_id, detail=f"{len(pids)} 工程 · {total_entities} 实体",
    )
    return ok({
        "projects": len(pids), "entities": total_entities, "mentions": total_mentions,
    })


@router.get("/api/knowledge/entities")
async def list_entities(
    request: Request, project_id: str | None = None, q: str = "", limit: int = 100
) -> dict[str, Any]:
    if project_id and repo_projects.get_project(project_id) is None:
        raise ProjectNotFound(f"工程不存在：{project_id}")
    rows = repo_knowledge.list_entities(
        project_id=project_id, q=q, limit=max(1, min(limit, 300))
    )
    items = []
    for row in rows:
        items.append({
            "id": row.id,
            "kind": row.kind,
            "name": row.name,
            "mention_count": row.mention_count,
            "project_count": row.project_count,
            "mentions": repo_knowledge.mentions(
                row.id, project_id=project_id, limit=3
            ),
            "cooccurrences": repo_knowledge.cooccurrences(
                project_id=project_id, entity_id=row.id, limit=5
            ),
        })
    return ok({
        "items": items,
        "total": len(items),
        "cooccurrences": repo_knowledge.cooccurrences(project_id=project_id, limit=12),
    })


def _json_payload(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.S)
    if fenced:
        raw = fenced.group(1)
    else:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _norm(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


@router.post("/api/knowledge/ask")
async def ask_knowledge(request: Request, body: KnowledgeAskBody) -> dict[str, Any]:
    """检索增强问答；没有可核验引用时拒绝回答，而不是让模型自由发挥。"""

    st = vs(request)
    question = body.question.strip()
    pids = [pid for pid in body.project_ids if pid]
    for pid in pids:
        if repo_projects.get_project(pid) is None:
            raise ProjectNotFound(f"工程不存在：{pid}")
    evidence = repo_knowledge.evidence_for_question(question, project_ids=pids or None)
    if not evidence:
        return ok({
            "answer": "没有在逐字稿中找到足够依据回答这个问题。请换一个更具体的说法。",
            "citations": [], "evidence": [], "refused": True,
            "reason": "NO_EVIDENCE", "call_id": None, "cost_yuan": 0,
        })
    if not body.confirm:
        raise InvalidRequest("引用问答会调用一次大模型并产生费用，请确认后再提问")
    provider = registry.resolve(st.settings, body.provider_id)
    lines = []
    for item in evidence:
        lines.append(
            f"[{item['evidence_id']}] 工程《{item['project_name']}》"
            f"第 {item['seq'] + 1} 句 · {item['speaker']} · "
            f"{item['start_ms']}ms\n{item['text'][:800]}"
        )
    prompt = (
        "你是 VoiceScribe 的会议知识助手。只能依据下方证据回答，不得使用外部知识。\n"
        "每条结论都必须在句末标注证据编号，例如 [E1]。如果证据不足，必须明确说"
        "「没有足够依据」，不要猜。\n"
        "只输出 JSON，不要 Markdown 代码块：\n"
        '{"answer":"带 [E1] 引用的中文回答","citations":['
        '{"evidence_id":"E1","quote":"证据中的原文短句"}]}\n'
        "citations 至少一条；每条 quote 必须是所引证据原文的连续子串。\n\n"
        "问题：" + question + "\n\n证据：\n" + "\n\n".join(lines)
    )
    result = await llm_client.chat(
        [{"role": "user", "content": prompt}],
        settings=st.settings,
        provider=provider,
        project_id=pids[0] if len(pids) == 1 else None,
        purpose="knowledge_qa",
        temperature=0.1,
    )
    payload = _json_payload(result.text)
    answer = str(payload.get("answer") or "").strip() if payload else ""
    citations_raw = payload.get("citations") if payload else None
    by_id = {item["evidence_id"]: item for item in evidence}
    citations: list[dict[str, Any]] = []
    invalid: list[str] = []
    if isinstance(citations_raw, list):
        for raw in citations_raw:
            if not isinstance(raw, dict):
                invalid.append("citations 含非对象项")
                continue
            eid = str(raw.get("evidence_id") or "").strip()
            quote = str(raw.get("quote") or "").strip()
            proof = by_id.get(eid)
            if proof is None:
                invalid.append(f"未知证据 {eid or '(空)'}")
                continue
            if len(quote) < 3 or _norm(quote) not in _norm(proof["text"]):
                invalid.append(f"{eid} 的引用不是原文子串")
                continue
            citations.append({
                "evidence_id": eid,
                "quote": quote,
                "project_id": proof["project_id"],
                "project_name": proof["project_name"],
                "utterance_id": proof["utterance_id"],
                "seq": proof["seq"],
                "start_ms": proof["start_ms"],
                "end_ms": proof["end_ms"],
                "speaker": proof["speaker"],
            })
    if not answer or not citations or invalid:
        log.warning(
            "知识问答引用校验未通过 call=%s invalid=%s citations=%d",
            result.call_id, invalid[:3], len(citations),
        )
        return ok({
            "answer": "模型没有给出可核验的逐字稿引用，本次回答已拒绝。可以换一种问法再试。",
            "citations": [], "evidence": evidence, "refused": True,
            "reason": "INVALID_CITATIONS", "invalid": invalid[:8],
            "call_id": result.call_id, "cost_yuan": result.cost_yuan,
        })
    cited = {c["evidence_id"] for c in citations}
    if not any(f"[{eid}]" in answer for eid in cited):
        answer = answer.rstrip() + " " + " ".join(f"[{eid}]" for eid in sorted(cited))
    return ok({
        "answer": answer,
        "citations": citations,
        "evidence": evidence,
        "refused": False,
        "call_id": result.call_id,
        "model": result.model,
        "cost_yuan": result.cost_yuan,
    })
