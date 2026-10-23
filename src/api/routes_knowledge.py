"""B 迭代知识层：章节、跨工程检索结果、带引用问答与轻量实体。"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from src.api.schemas import (
    ChapterPatchBody,
    EntityRebuildBody,
    KnowledgeAskBody,
    KnowledgeConfigBody,
    ok,
    vs,
)
from src.cloud import viking_client
from src.llm import client as llm_client
from src.llm import registry
from src.logging_setup import get_logger
from src.pipeline.errors import (
    InvalidRequest,
    KnowledgeAuthFailed,
    KnowledgeNotConfigured,
    KnowledgeUnavailable,
    ProjectNotFound,
)
from src.storage import (
    db,
    repo_audit,
    repo_chapters,
    repo_knowledge,
    repo_knowledge_config,
    repo_projects,
)
from src.util.crypto import CryptoError, get_box
from src.util.secret import mask

log = get_logger(__name__)
router = APIRouter(tags=["knowledge"])

_COLLECTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ENDPOINT_SUFFIXES = (".volces.com", ".volcengineapi.com", ".byteplus.com")
_VIKING_HELP_URLS = {
    "api-key": (
        "https://console.volcengine.com/vikingdb/knowledge/"
        "region:vdb-knowledge+cn-beijing/apiKey"
    ),
    "aksk": "https://console.volcengine.com/iam/keymanage",
    "search-docs": (
        "https://docs.volcengine.com/docs/"
        "vector_database_vikingdb/search_knowledgeNew?lang=zh"
    ),
}


@router.get("/api/help/viking/{topic}")
async def viking_help(topic: str) -> RedirectResponse:
    """前端保持同源、离线可扫描；帮助链接由后端静态白名单跳转。"""

    url = _VIKING_HELP_URLS.get(topic)
    if url is None:
        raise InvalidRequest("未知的 Viking 帮助主题")
    return RedirectResponse(url, status_code=307)


def _decrypt(settings: Any, blob: bytes | None, label: str) -> str:
    if not blob:
        return ""
    try:
        return get_box(settings.data_dir).decrypt(blob)
    except CryptoError as exc:
        raise KnowledgeNotConfigured(
            f"{label}无法解密，请在「设置 → 知识库」重新填写"
        ) from exc


def _encrypt(settings: Any, value: str | None) -> bytes | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return get_box(settings.data_dir).encrypt(text)
    except (CryptoError, OSError) as exc:
        raise KnowledgeUnavailable(
            "知识库凭据无法加密保存，请检查本机主密钥与数据目录权限"
        ) from exc


def _normalize_region(value: str | None, fallback: str = "") -> str:
    region = (value or fallback or viking_client.DEFAULT_REGION).strip()
    if not _REGION_RE.fullmatch(region):
        raise InvalidRequest("地域 ID 只能包含小写字母、数字和短横线，例如 cn-beijing")
    return region


def _normalize_endpoint(value: str | None, *, region: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return viking_client.endpoint_for_region(region)
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.scheme != "https" or parsed.path not in {"", "/"}:
            raise InvalidRequest("Viking Endpoint 只接受 HTTPS 域名，不要带路径")
        host = parsed.netloc
    else:
        host = raw.rstrip("/")
    if not host or "/" in host or "@" in host:
        raise InvalidRequest("Viking Endpoint 格式不正确")
    hostname = host.split(":", 1)[0].lower()
    if not any(hostname.endswith(suffix) for suffix in _ENDPOINT_SUFFIXES):
        raise InvalidRequest("Viking Endpoint 必须是 volces.com、volcengineapi.com 或 byteplus.com 域名")
    return host.lower()


def _config_view(row: repo_knowledge_config.KnowledgeConfigRow | None, settings: Any) -> dict[str, Any]:
    view = repo_knowledge_config.raw_view(row)
    api_key = ""
    api_key_error = ""
    if row is not None:
        try:
            api_key = _decrypt(settings, row.api_key_enc, "Viking API Key ")
        except KnowledgeNotConfigured:
            api_key_error = "API Key 密文无法解密，请重新填写并保存"
    has_api_key = bool(row and row.api_key_enc)
    has_ak = bool(row and row.ak_enc)
    has_sk = bool(row and row.sk_enc)
    management_hint = ""
    if row is not None and row.ak_enc:
        try:
            management_hint = mask(_decrypt(settings, row.ak_enc, "Viking AK "))
        except KnowledgeNotConfigured:
            management_hint = "无法解密"
    configured = bool(api_key and view["collection_name"].strip())
    view.update({
        "configured": configured,
        "has_api_key": has_api_key,
        "api_key_masked": mask(api_key) if api_key else "",
        "has_management_credentials": has_ak and has_sk,
        "management_key_masked": management_hint,
        "configuration_error": api_key_error,
        "capabilities": {
            "semantic_search": configured,
            "load_collections": has_ak and has_sk,
            "api_key_scope": "collection_only",
            "management_credentials_scope": "account_collections",
        },
    })
    return view


def _connection_error(exc: viking_client.VikingError) -> Exception:
    detail = {
        "connection_status": exc.code,
        "request_id": exc.request_id,
        "retryable": exc.retryable,
        "provider_code": exc.provider_code,
        "http_status": exc.http_status,
    }
    if exc.code in {"auth_failed", "permission_denied"}:
        return KnowledgeAuthFailed(exc.message, detail=detail)
    if exc.code in {"not_configured", "management_credentials_missing"}:
        return KnowledgeNotConfigured(exc.message, detail=detail)
    return KnowledgeUnavailable(exc.message, detail=detail)


@router.get("/api/knowledge/config")
async def get_knowledge_config(request: Request) -> dict[str, Any]:
    st = vs(request)
    return ok(_config_view(repo_knowledge_config.get_config(), st.settings))


@router.put("/api/knowledge/config")
async def put_knowledge_config(request: Request, body: KnowledgeConfigBody) -> dict[str, Any]:
    """保存连接；密码框留空代表保留原密文，绝不回显明文。"""

    st = vs(request)
    settings = st.settings
    existing = repo_knowledge_config.get_config()
    collection_name = body.collection_name.strip()
    if collection_name and not _COLLECTION_RE.fullmatch(collection_name):
        raise InvalidRequest("知识库名称只能包含字母、数字、下划线和短横线，且必须以字母或数字开头")
    api_key_enc = existing.api_key_enc if existing else None
    if body.api_key is not None and body.api_key.strip():
        api_key_enc = _encrypt(settings, body.api_key)
    elif api_key_enc:
        # 密文损坏时不能把旧 blob 原样保存并继续显示“已配置”。
        _decrypt(settings, api_key_enc, "Viking API Key ")

    ak_enc = existing.ak_enc if existing else None
    sk_enc = existing.sk_enc if existing else None
    if body.clear_management_credentials:
        ak_enc = None
        sk_enc = None
    else:
        if body.ak is not None and body.ak.strip():
            ak_enc = _encrypt(settings, body.ak)
        if body.sk is not None and body.sk.strip():
            sk_enc = _encrypt(settings, body.sk)
    if bool(ak_enc) != bool(sk_enc):
        raise InvalidRequest("AK 与 SK 必须同时填写；只填一个无法完成火山签名")
    has_management_credentials = bool(ak_enc and sk_enc)
    clearing_only_management = (
        body.clear_management_credentials
        and not api_key_enc
        and not collection_name
    )
    if not api_key_enc and not has_management_credentials and not clearing_only_management:
        raise InvalidRequest(
            "请填写绑定目标知识库的 Viking API Key；"
            "如需先加载知识库列表，也可以先填写有权限的 AK/SK"
        )
    if api_key_enc and not collection_name:
        raise InvalidRequest("请填写 Viking 知识库 API Key 绑定的真实知识库名称")
    region = _normalize_region(
        body.region,
        existing.region if existing else viking_client.DEFAULT_REGION,
    )
    if body.endpoint.strip():
        endpoint = _normalize_endpoint(body.endpoint, region=region)
    elif existing and existing.region == region and existing.endpoint.strip():
        endpoint = existing.endpoint
    else:
        endpoint = viking_client.endpoint_for_region(region)

    changed_api_key = existing is None or (
        body.api_key is not None and bool(body.api_key.strip())
    )
    changed_management = (
        body.clear_management_credentials
        or (body.ak is not None and bool(body.ak.strip()))
        or (body.sk is not None and bool(body.sk.strip()))
    )
    changed_collection = existing is None or existing.collection_name != collection_name
    changed_region = existing is None or existing.region != region
    changed_endpoint = existing is None or existing.endpoint != endpoint
    semantic_configured = bool(api_key_enc and collection_name)
    if not semantic_configured:
        status = "not_configured"
    elif changed_api_key or changed_collection or changed_region or changed_endpoint:
        status = "untested"
    else:
        status = existing.connection_status if existing else "untested"
    row = repo_knowledge_config.save_config(
        api_key_enc=api_key_enc,
        ak_enc=ak_enc,
        sk_enc=sk_enc,
        region=region,
        endpoint=endpoint,
        collection_name=collection_name,
        project=body.project.strip(),
        semantic_enabled=body.semantic_enabled,
        rerank_enabled=body.rerank_enabled,
        connection_status=status,
    )
    if changed_api_key or changed_collection or changed_region or changed_endpoint:
        repo_knowledge_config.reset_test_state(status)
        row = repo_knowledge_config.get_config() or row
    repo_audit.record(
        "knowledge_config_update",
        target=collection_name,
        detail=(
            f"api_key={'updated' if changed_api_key else 'unchanged'}; "
            f"aksk={'configured' if ak_enc and sk_enc else 'none'}; "
            f"management_changed={changed_management}; "
            f"region={region}; endpoint={endpoint}; "
            f"semantic={body.semantic_enabled}; rerank={body.rerank_enabled}"
        ),
    )
    log.info(
        "知识库连接已保存 collection=%s region=%s endpoint=%s semantic=%s rerank=%s management=%s",
        collection_name,
        region,
        endpoint,
        body.semantic_enabled,
        body.rerank_enabled,
        bool(ak_enc and sk_enc),
    )
    return ok(_config_view(row, settings))


@router.post("/api/knowledge/config/test")
async def test_knowledge_config(request: Request) -> dict[str, Any]:
    """用最小检索真实验证 Bearer Key、知识库名称与权限。"""

    st = vs(request)
    row = repo_knowledge_config.get_config()
    if row is None or not row.api_key_enc:
        raise KnowledgeNotConfigured("请先保存 Viking API Key 与知识库名称")
    api_key = _decrypt(st.settings, row.api_key_enc, "Viking API Key ")
    auto_project = ""
    if not row.project.strip():
        try:
            bound = await viking_client.discover_knowledge_bases(
                api_key=api_key,
                endpoint=row.endpoint,
            )
        except viking_client.VikingError:
            bound = []
        matches = [item for item in bound if item.collection_name == row.collection_name]
        if len(matches) == 1 and matches[0].project:
            auto_project = matches[0].project
            repo_knowledge_config.set_project(auto_project)
            row = repo_knowledge_config.get_config() or row
    started = time.perf_counter()
    try:
        result = await viking_client.search_knowledge(
            api_key=api_key,
            collection_name=row.collection_name,
            endpoint=row.endpoint,
            project=row.project,
            query="VoiceScribe 连接测试",
            limit=1,
            rerank=False,
        )
    except viking_client.VikingError as exc:
        repo_knowledge_config.set_test_status(exc.code, error_code=exc.code)
        raise _connection_error(exc) from None
    repo_knowledge_config.set_test_status("connected")
    latency_ms = round((time.perf_counter() - started) * 1000)
    return ok({
        "connection_status": "connected",
        "latency_ms": latency_ms,
        "hit_count": len(result.hits),
        "request_id": result.request_id,
        "token_usage": result.token_usage,
        "project": row.project,
        "auto_discovered_project": auto_project,
    })


def _knowledge_base_items(bases: list[viking_client.KnowledgeBase]) -> list[dict[str, Any]]:
    return [
        {
            "collection_name": item.collection_name,
            "description": item.description,
            "resource_id": item.resource_id,
            "project": item.project,
            "version": item.version,
            "data_type": item.data_type,
        }
        for item in bases
    ]


@router.post("/api/knowledge/config/discover")
async def discover_knowledge_bases(request: Request) -> dict[str, Any]:
    """用已保存的库级 API Key 自动发现绑定库及其项目。"""

    st = vs(request)
    row = repo_knowledge_config.get_config()
    if row is None or not row.api_key_enc:
        raise KnowledgeNotConfigured("请先保存 Viking 知识库 API Key")
    api_key = _decrypt(st.settings, row.api_key_enc, "Viking API Key ")
    try:
        bases = await viking_client.discover_knowledge_bases(
            api_key=api_key,
            endpoint=row.endpoint,
        )
    except viking_client.VikingError as exc:
        raise _connection_error(exc) from None
    items = _knowledge_base_items(bases)
    return ok({"items": items, "total": len(items)})


@router.post("/api/knowledge/config/list-bases")
async def list_knowledge_bases(request: Request) -> dict[str, Any]:
    """只有配置了 AK/SK 才列库；库级 API Key 不具备账号级枚举能力。"""

    st = vs(request)
    row = repo_knowledge_config.get_config()
    if row is None or not row.ak_enc or not row.sk_enc:
        raise KnowledgeNotConfigured(
            "Viking 的库级 API Key 只能访问指定知识库，不能枚举账号下的全部知识库。"
            "请填写知识库名称，或展开「自动加载」配置有列表权限的 AK/SK。"
        )
    ak = _decrypt(st.settings, row.ak_enc, "Viking AK ")
    sk = _decrypt(st.settings, row.sk_enc, "Viking SK ")
    try:
        bases = await viking_client.list_knowledge_bases(
            ak=ak,
            sk=sk,
            endpoint=row.endpoint,
            project=row.project,
            region=row.region,
        )
    except viking_client.VikingError as exc:
        raise _connection_error(exc) from None
    items = _knowledge_base_items(bases)
    return ok({"items": items, "total": len(items)})


@router.delete("/api/knowledge/config")
async def delete_knowledge_config(request: Request) -> dict[str, Any]:
    row = repo_knowledge_config.get_config()
    deleted = repo_knowledge_config.delete_config()
    if deleted:
        repo_audit.record(
            "knowledge_config_delete",
            target=row.collection_name if row else "Viking 连接",
        )
    return ok({"deleted": deleted})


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


async def _semantic_evidence(
    settings: Any, question: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Viking 语义召回失败不阻断本地证据检索，但必须把降级原因如实返回。"""

    row = repo_knowledge_config.get_config()
    if row is None or not row.api_key_enc:
        return [], {"status": "not_configured", "count": 0, "error_code": ""}
    if not row.semantic_enabled:
        return [], {"status": "disabled", "count": 0, "error_code": ""}
    api_key = _decrypt(settings, row.api_key_enc, "Viking API Key ")
    try:
        result = await viking_client.search_knowledge(
            api_key=api_key,
            collection_name=row.collection_name,
            endpoint=row.endpoint,
            project=row.project,
            query=question,
            limit=8,
            rerank=bool(row.rerank_enabled),
        )
    except viking_client.VikingError as exc:
        log.warning("Viking 语义召回失败 code=%s request_id=%s", exc.code, exc.request_id)
        return [], {"status": "degraded", "count": 0, "error_code": exc.code}
    evidence: list[dict[str, Any]] = []
    for idx, hit in enumerate(result.hits, 1):
        title = hit.chunk_title or hit.doc_name or hit.doc_id
        evidence.append({
            "evidence_id": f"V{idx}",
            "source_kind": "viking",
            "utterance_id": "",
            "project_id": "",
            "project_name": title or "Viking 知识库",
            "seq": -1,
            "text": hit.content,
            "start_ms": hit.audio_start_ms or 0,
            "end_ms": hit.audio_end_ms or 0,
            "speaker": "Viking 语义召回",
            "score": round(hit.rerank_score if hit.rerank_score is not None else hit.score, 4),
            "doc_name": hit.doc_name,
            "chunk_title": hit.chunk_title,
        })
    return evidence, {
        "status": "used",
        "count": len(evidence),
        "error_code": "",
        "request_id": result.request_id,
        "token_usage": result.token_usage,
    }


@router.post("/api/knowledge/ask")
async def ask_knowledge(request: Request, body: KnowledgeAskBody) -> dict[str, Any]:
    """检索增强问答；没有可核验引用时拒绝回答，而不是让模型自由发挥。"""

    st = vs(request)
    question = body.question.strip()
    pids = [pid for pid in body.project_ids if pid]
    for pid in pids:
        if repo_projects.get_project(pid) is None:
            raise ProjectNotFound(f"工程不存在：{pid}")
    local_evidence = repo_knowledge.evidence_for_question(question, project_ids=pids or None)
    semantic_evidence, semantic_meta = await _semantic_evidence(st.settings, question)
    evidence = [*local_evidence, *semantic_evidence]
    retrieval = {
        "local_count": len(local_evidence),
        "semantic_count": len(semantic_evidence),
        "semantic": semantic_meta,
    }
    if not evidence:
        return ok({
            "answer": "没有在逐字稿中找到足够依据回答这个问题。请换一个更具体的说法。",
            "citations": [], "evidence": [], "refused": True,
            "reason": "NO_EVIDENCE", "retrieval": retrieval,
            "call_id": None, "cost_yuan": 0,
        })
    if not body.confirm:
        raise InvalidRequest("引用问答会调用一次大模型并产生费用，请确认后再提问")
    provider = registry.resolve(st.settings, body.provider_id)
    lines = []
    for item in evidence:
        if item.get("source_kind") == "viking":
            source = (
                f"Viking 文档《{item['doc_name'] or item['project_name']}》"
                f"{' · ' + item['chunk_title'] if item.get('chunk_title') else ''}"
            )
        else:
            source = (
                f"工程《{item['project_name']}》第 {item['seq'] + 1} 句 · "
                f"{item['speaker']} · {item['start_ms']}ms"
            )
        lines.append(f"[{item['evidence_id']}] {source}\n{item['text'][:800]}")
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
                "source_kind": proof.get("source_kind", "transcript"),
                "project_id": proof["project_id"],
                "project_name": proof["project_name"],
                "utterance_id": proof["utterance_id"],
                "seq": proof["seq"],
                "start_ms": proof["start_ms"],
                "end_ms": proof["end_ms"],
                "speaker": proof["speaker"],
                "doc_name": proof.get("doc_name", ""),
                "chunk_title": proof.get("chunk_title", ""),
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
            "retrieval": retrieval, "call_id": result.call_id,
            "cost_yuan": result.cost_yuan,
        })
    cited = {c["evidence_id"] for c in citations}
    if not any(f"[{eid}]" in answer for eid in cited):
        answer = answer.rstrip() + " " + " ".join(f"[{eid}]" for eid in sorted(cited))
    return ok({
        "answer": answer,
        "citations": citations,
        "evidence": evidence,
        "refused": False,
        "retrieval": retrieval,
        "call_id": result.call_id,
        "model": result.model,
        "cost_yuan": result.cost_yuan,
    })
