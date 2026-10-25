"""火山 Viking 知识库检索与连接管理（唯一 HTTP 出口）。

两种鉴权严格分开：
  * 数据面检索：库级 API Key（Bearer），只能访问与 Key 绑定的知识库；
  * 管理面列库：账号 AK/SK（HMAC-SHA256），用于加载当前账号可见知识库。

不要把库级 API Key 当成账号级凭据；它不能枚举知识库。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from src.logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_ENDPOINT = "api-knowledgebase.mlp.cn-beijing.volces.com"
DEFAULT_REGION = "cn-beijing"
# 知识库目前官方主要提供北京地域；保留映射，避免把“区域”写死成不可配置值。
REGION_ENDPOINTS = {
    "cn-beijing": DEFAULT_ENDPOINT,
}
SEARCH_PATH = "/api/knowledge/collection/search_knowledge"
LIST_PATH = "/api/knowledge/collection/list"
DOC_ADD_PATH = "/api/knowledge/doc/add"
DOC_INFO_PATH = "/api/knowledge/doc/info"
DOC_LIST_PATH = "/api/knowledge/doc/list"
DOC_DELETE_PATH = "/api/knowledge/doc/delete"
SIGN_SERVICE = "air"
# 官方签名示例中该值固定为 cn-north-1，即使数据面 endpoint 位于北京。
SIGN_REGION = "cn-north-1"
SIGN_REGION_ALIASES = {"cn-beijing": SIGN_REGION}
REQUEST_TIMEOUT_SEC = 15.0
CONNECT_TIMEOUT_SEC = 5.0

_TRANSPORT: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """测试注入口；生产恒为 None，使用真实网络。"""

    global _TRANSPORT
    _TRANSPORT = transport


class VikingError(RuntimeError):
    """脱敏后的 Viking 错误；message 可安全展示。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_error",
        retryable: bool = False,
        request_id: str = "",
        provider_code: str = "",
        http_status: int = 0,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable
        self.request_id = request_id
        self.provider_code = provider_code
        self.http_status = http_status


@dataclass
class KnowledgeHit:
    content: str
    score: float
    rerank_score: float | None
    point_id: str
    chunk_title: str
    chunk_id: int | None
    doc_id: str
    doc_name: str
    doc_type: str
    audio_start_ms: int | None
    audio_end_ms: int | None


@dataclass
class KnowledgeBase:
    collection_name: str
    description: str
    resource_id: str
    project: str
    version: int | None
    data_type: str


@dataclass
class SearchResult:
    hits: list[KnowledgeHit]
    request_id: str
    token_usage: dict[str, Any]


@dataclass
class KnowledgeDocStatus:
    doc_id: str
    process_status: int
    status_text: str
    request_id: str
    token_usage: dict[str, Any]

    @property
    def succeeded(self) -> bool:
        return self.process_status == 0

    @property
    def failed(self) -> bool:
        return self.process_status == 1

    @property
    def pending(self) -> bool:
        return self.process_status in {2, 3, 6}


def _endpoint_url(endpoint: str, path: str) -> str:
    host = (endpoint or DEFAULT_ENDPOINT).strip().strip("/")
    if host.startswith(("https://", "http://")):
        return host.rstrip("/") + path
    return "https://" + host + path


def endpoint_for_region(region: str) -> str:
    """返回某地域的知识库外网 Endpoint；未知地域使用统一的 mlp 域名模板。"""

    normalized = (region or DEFAULT_REGION).strip()
    return REGION_ENDPOINTS.get(
        normalized,
        f"api-knowledgebase.mlp.{normalized}.volces.com",
    )


def sign_region_for_region(region: str) -> str:
    normalized = (region or DEFAULT_REGION).strip()
    return SIGN_REGION_ALIASES.get(normalized, normalized)


def _safe_message(payload: dict[str, Any], fallback: str) -> str:
    raw = str(payload.get("message") or fallback).strip()
    return raw[:300]


def _error_code(api_code: int, http_status: int) -> str:
    known = {
        1000001: "auth_failed",
        1000002: "permission_denied",
        1000003: "invalid_request",
        1000005: "collection_not_found",
    }
    if api_code in known:
        return known[api_code]
    if http_status in (401, 403):
        return "auth_failed" if http_status == 401 else "permission_denied"
    if http_status == 404:
        return "collection_not_found"
    if http_status >= 500:
        return "provider_error"
    return "provider_error"


async def _post_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    timeout = httpx.Timeout(REQUEST_TIMEOUT_SEC, connect=CONNECT_TIMEOUT_SEC)
    try:
        async with httpx.AsyncClient(transport=_TRANSPORT, timeout=timeout) as client:
            if body is not None:
                response = await client.post(url, headers=headers, content=body)
            else:
                response = await client.post(url, headers=headers, json=payload or {})
    except httpx.TimeoutException as exc:
        raise VikingError(
            "连接 Viking 知识库超时，请检查网络或稍后重试",
            code="network_timeout",
            retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        raise VikingError(
            f"无法连接 Viking 知识库（{type(exc).__name__}）",
            code="network_error",
            retryable=True,
        ) from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise VikingError(
            f"Viking 返回了非 JSON 响应（HTTP {response.status_code}）",
            code="provider_error",
            retryable=response.status_code >= 500,
        ) from exc
    if not isinstance(data, dict):
        raise VikingError("Viking 返回结构异常", code="provider_error")
    return response.status_code, data


def _raise_for_payload(
    status_code: int,
    payload: dict[str, Any],
    *,
    auth_mode: str = "api_key",
) -> None:
    try:
        api_code = int(payload.get("code", -1))
    except (TypeError, ValueError):
        api_code = -1
    if status_code < 400 and api_code == 0:
        return
    code = _error_code(api_code, status_code)
    request_id = str(payload.get("request_id") or "")
    message = _safe_message(payload, f"Viking 请求失败（HTTP {status_code}）")
    if auth_mode == "management":
        user_message = {
            "auth_failed": (
                "Viking AK/SK 签名鉴权失败：请确认 AK/SK 属于当前火山账号，"
                "且具备知识库列表与访问权限"
            ),
            "permission_denied": "当前 AK/SK 没有知识库列表或访问权限",
            "invalid_request": f"Viking 拒绝了列库请求参数：{message}",
            "collection_not_found": "找不到目标知识库，请核对知识库名称和所属项目",
            "provider_error": f"Viking 服务暂时不可用：{message}",
        }.get(code, message)
    else:
        user_message = {
            "auth_failed": (
                "Viking 知识库 API Key 未通过鉴权：请确认 Key 来自目标知识库，"
                "并填写该库所属项目（project）；方舟推理 Key、TOS AK/SK 不能用于这里"
            ),
            "permission_denied": "当前 Viking 知识库 API Key 无权访问该知识库或项目",
            "invalid_request": f"Viking 拒绝了请求参数：{message}",
            "collection_not_found": "找不到目标知识库，请核对知识库名称和所属项目",
            "provider_error": f"Viking 服务暂时不可用：{message}",
        }.get(code, message)
    raise VikingError(
        user_message,
        code=code,
        retryable=status_code >= 500 or status_code == 429,
        request_id=request_id,
        provider_code=str(api_code),
        http_status=status_code,
    )


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def search_knowledge(
    *,
    api_key: str,
    collection_name: str,
    query: str,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
    limit: int = 8,
    rerank: bool = True,
    doc_ids: list[str] | None = None,
) -> SearchResult:
    """Bearer API Key 检索单个知识库；返回内容与原文定位信息。"""

    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    if not collection_name.strip():
        raise VikingError("尚未填写知识库名称", code="collection_not_found")
    size = max(1, min(int(limit), 20))
    payload: dict[str, Any] = {
        "name": collection_name.strip(),
        "query": query.strip()[:500],
        "limit": size,
        "pre_processing": {"return_token_usage": True},
        "post_processing": {
            "rerank_switch": bool(rerank),
            "rerank_model": "base-multilingual-rerank",
            "retrieve_count": max(size, 25) if rerank else size,
            "chunk_group": bool(rerank),
        },
    }
    if project.strip():
        payload["project"] = project.strip()
    if doc_ids:
        # doc_id 只有在知识库建库时进入 index_config.fields 才可用于服务端过滤。
        # 生产链路默认不依赖这一点；该参数只为已确认支持过滤的库提供加速路径。
        payload["query_param"] = {
            "doc_filter": {
                "op": "must",
                "field": "doc_id",
                "conds": [doc_id for doc_id in doc_ids[:50] if doc_id],
            }
        }
    status_code, body = await _post_json(
        _endpoint_url(endpoint, SEARCH_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload=payload,
    )
    _raise_for_payload(status_code, body, auth_mode="api_key")
    data = body.get("data")
    if not isinstance(data, dict):
        raise VikingError("Viking 检索结果缺少 data", code="provider_error")
    raw_hits = data.get("result_list")
    hits: list[KnowledgeHit] = []
    if isinstance(raw_hits, list):
        for raw in raw_hits:
            if not isinstance(raw, dict):
                continue
            content = str(raw.get("content") or "").strip()
            if not content:
                continue
            doc = raw.get("doc_info")
            doc_info = doc if isinstance(doc, dict) else {}
            hits.append(
                KnowledgeHit(
                    content=content[:4000],
                    score=_as_float(raw.get("score")),
                    rerank_score=(
                        _as_float(raw.get("rerank_score"))
                        if raw.get("rerank_score") is not None
                        else None
                    ),
                    point_id=str(raw.get("point_id") or raw.get("id") or ""),
                    chunk_title=str(raw.get("chunk_title") or ""),
                    chunk_id=_as_int(raw.get("chunk_id")),
                    doc_id=str(doc_info.get("doc_id") or ""),
                    doc_name=str(doc_info.get("doc_name") or doc_info.get("title") or ""),
                    doc_type=str(doc_info.get("doc_type") or raw.get("chunk_type") or ""),
                    audio_start_ms=_as_int(raw.get("audio_start_time")),
                    audio_end_ms=_as_int(raw.get("audio_end_time")),
                )
            )
    token_usage = data.get("token_usage")
    return SearchResult(
        hits=hits,
        request_id=str(body.get("request_id") or ""),
        token_usage=token_usage if isinstance(token_usage, dict) else {},
    )


def _doc_status_from_payload(
    payload: dict[str, Any], *, doc_id: str
) -> KnowledgeDocStatus:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise VikingError("Viking 文档状态缺少 data", code="provider_error")
    status = data.get("status")
    status_info = status if isinstance(status, dict) else {}
    process_status = _as_int(status_info.get("process_status"))
    if process_status is None:
        process_status = _as_int(data.get("process_status"))
    if process_status is None:
        raise VikingError("Viking 文档状态缺少 process_status", code="provider_error")
    text = str(
        status_info.get("status")
        or status_info.get("status_text")
        or status_info.get("process_status_desc")
        or ""
    ).strip()
    token_usage = data.get("token_usage")
    return KnowledgeDocStatus(
        doc_id=str(data.get("doc_id") or doc_id),
        process_status=process_status,
        status_text=text,
        request_id=str(payload.get("request_id") or ""),
        token_usage=token_usage if isinstance(token_usage, dict) else {},
    )


async def add_document(
    *,
    api_key: str,
    collection_name: str,
    doc_id: str,
    doc_name: str,
    url: str,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
) -> str:
    """登记一篇 Markdown 文档；同一个 doc_id 重传会覆盖。"""

    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    payload: dict[str, Any] = {
        "collection_name": collection_name.strip(),
        "add_type": "url",
        "doc_id": doc_id,
        "doc_name": doc_name[:200],
        "doc_type": "markdown",
        "url": url,
        "meta": [],
    }
    if project.strip():
        payload["project"] = project.strip()
    status_code, body = await _post_json(
        _endpoint_url(endpoint, DOC_ADD_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload=payload,
    )
    _raise_for_payload(status_code, body, auth_mode="api_key")
    return str(body.get("request_id") or "")


async def get_document_info(
    *,
    api_key: str,
    collection_name: str,
    doc_id: str,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
) -> KnowledgeDocStatus:
    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    payload: dict[str, Any] = {
        "collection_name": collection_name.strip(),
        "doc_id": doc_id,
        "return_token_usage": True,
    }
    if project.strip():
        payload["project"] = project.strip()
    status_code, body = await _post_json(
        _endpoint_url(endpoint, DOC_INFO_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload=payload,
    )
    _raise_for_payload(status_code, body, auth_mode="api_key")
    return _doc_status_from_payload(body, doc_id=doc_id)


async def delete_document(
    *,
    api_key: str,
    collection_name: str,
    doc_id: str,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
) -> str:
    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    payload: dict[str, Any] = {
        "collection_name": collection_name.strip(),
        "doc_id": doc_id,
    }
    if project.strip():
        payload["project"] = project.strip()
    status_code, body = await _post_json(
        _endpoint_url(endpoint, DOC_DELETE_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload=payload,
    )
    _raise_for_payload(status_code, body, auth_mode="api_key")
    return str(body.get("request_id") or "")


async def list_documents(
    *,
    api_key: str,
    collection_name: str,
    doc_ids: list[str] | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[KnowledgeDocStatus], int, str]:
    """列文档及处理状态；主要用于核对云端是否真的存在活动索引。"""

    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    payload: dict[str, Any] = {
        "collection_name": collection_name.strip(),
        "offset": max(0, int(offset)),
        "limit": max(1, min(1000, int(limit))),
    }
    if doc_ids:
        payload["filter"] = {"doc_id_list": [value for value in doc_ids[:100] if value]}
    if project.strip():
        payload["project"] = project.strip()
    status_code, body = await _post_json(
        _endpoint_url(endpoint, DOC_LIST_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload=payload,
    )
    _raise_for_payload(status_code, body, auth_mode="api_key")
    data = body.get("data")
    if not isinstance(data, dict):
        raise VikingError("Viking 文档列表缺少 data", code="provider_error")
    total = _as_int(data.get("total_num")) or _as_int(data.get("count")) or 0
    items: list[KnowledgeDocStatus] = []
    rows = data.get("doc_list")
    if isinstance(rows, list):
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            doc_id = str(raw.get("doc_id") or "")
            if not doc_id:
                continue
            # 列表接口把 status 直接放在文档对象下。
            items.append(
                _doc_status_from_payload(
                    {"data": raw, "request_id": body.get("request_id")}, doc_id=doc_id
                )
            )
    return items, int(total), str(body.get("request_id") or "")


def _parse_knowledge_bases(payload: dict[str, Any]) -> list[KnowledgeBase]:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise VikingError("Viking 列库结果缺少 data", code="provider_error")
    rows = data.get("collection_list")
    out: list[KnowledgeBase] = []
    if isinstance(rows, list):
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("collection_name") or "").strip()
            if not name:
                continue
            out.append(
                KnowledgeBase(
                    collection_name=name,
                    description=str(raw.get("description") or ""),
                    resource_id=str(raw.get("resource_id") or ""),
                    project=str(raw.get("project") or ""),
                    version=_as_int(raw.get("version")),
                    data_type=str(raw.get("data_type") or ""),
                )
            )
    return out


async def discover_knowledge_bases(
    *,
    api_key: str,
    endpoint: str = DEFAULT_ENDPOINT,
) -> list[KnowledgeBase]:
    """用库级 API Key 查询它可见的知识库；通常只会返回 Key 绑定的库。

    这不是账号级管理面列库。火山对库级 Key 返回的是其授权范围内的集合，
    正好可以用于自动补齐用户容易漏填的 project。
    """

    if not api_key:
        raise VikingError("尚未配置 Viking API Key", code="not_configured")
    status_code, payload = await _post_json(
        _endpoint_url(endpoint, LIST_PATH),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        payload={"brief": True},
    )
    _raise_for_payload(status_code, payload, auth_mode="api_key")
    return _parse_knowledge_bases(payload)


def _sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def signed_headers(
    *,
    ak: str,
    sk: str,
    endpoint: str,
    path: str,
    body: bytes,
    sign_region: str = SIGN_REGION,
    at: datetime | None = None,
) -> dict[str, str]:
    """火山知识库官方 HMAC-SHA256 签名，返回请求头。"""

    now = at or datetime.now(UTC)
    x_date = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    short_date = x_date[:8]
    host = endpoint.strip().strip("/")
    content_type = "application/json"
    content_sha = _sha256_hex(body)
    signed_header_names = "content-type;host;x-content-sha256;x-date"
    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-content-sha256:{content_sha}\n"
        f"x-date:{x_date}"
    )
    canonical_request = (
        f"POST\n{path}\n\n{canonical_headers}\n\n{signed_header_names}\n{content_sha}"
    )
    scope = f"{short_date}/{sign_region}/{SIGN_SERVICE}/request"
    string_to_sign = (
        f"HMAC-SHA256\n{x_date}\n{scope}\n{_sha256_hex(canonical_request.encode('utf-8'))}"
    )
    k_date = _hmac(sk.encode("utf-8"), short_date)
    k_region = _hmac(k_date, SIGN_REGION)
    k_service = _hmac(k_region, SIGN_SERVICE)
    k_signing = _hmac(k_service, "request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": content_type,
        "X-Content-Sha256": content_sha,
        "X-Date": x_date,
        "Authorization": (
            f"HMAC-SHA256 Credential={ak}/{scope}, "
            f"SignedHeaders={signed_header_names}, Signature={signature}"
        ),
    }


async def list_knowledge_bases(
    *,
    ak: str,
    sk: str,
    endpoint: str = DEFAULT_ENDPOINT,
    project: str = "",
    region: str = DEFAULT_REGION,
) -> list[KnowledgeBase]:
    """AK/SK 管理面列库；库级 API Key 不经过此路径。"""

    if not ak or not sk:
        raise VikingError(
            "加载知识库列表需要具备 Viking 权限的 AK/SK",
            code="management_credentials_missing",
        )
    body_obj: dict[str, Any] = {"brief": True}
    if project.strip():
        body_obj["project"] = project.strip()
    body = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    host = endpoint.strip().strip("/")
    status_code, payload = await _post_json(
        _endpoint_url(host, LIST_PATH),
        headers=signed_headers(
            ak=ak,
            sk=sk,
            endpoint=host,
            path=LIST_PATH,
            body=body,
            sign_region=sign_region_for_region(region),
        ),
        body=body,
    )
    _raise_for_payload(status_code, payload, auth_mode="management")
    return _parse_knowledge_bases(payload)
