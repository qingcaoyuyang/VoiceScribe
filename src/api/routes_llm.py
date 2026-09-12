"""大模型 Provider 配置、连通性测试、交互记录（T-123/T-125，《05》§4.3）。

两条对外硬约定：
  * GET/PUT 一律回 `registry.public_view` 的**打码** api_key（TC-132）；
  * 连通性测试也走 `src.llm.client.chat` —— 因此**测试同样落 llm_calls**（TC-138），
    且 project_id 为空，不会挤掉任何工程的记录配额。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Request

from src.api.schemas import ProviderBody, ProviderTestBody, ok, vs
from src.llm import prompts, registry
from src.llm.client import chat
from src.logging_setup import get_logger
from src.pipeline.errors import InvalidRequest, LlmError, ProviderNotFound
from src.storage import repo_llm

log = get_logger(__name__)

router = APIRouter(tags=["llm"])

REQUIRED_ON_CREATE = ("name", "protocol", "base_url", "model")
STR_FIELDS = ("name", "protocol", "base_url", "model", "extra_headers")
NUM_FIELDS = ("temperature", "timeout_sec", "max_tokens", "price_in", "price_out")
BOOL_FIELDS = ("enabled", "is_default")

PING_MESSAGES = [{"role": "user", "content": "请只回复两个字：OK"}]
JSON_MESSAGES = [
    {"role": "user", "content": '请只输出一个 JSON 对象，不要任何解释：{"ok": true, "echo": "VoiceScribe"}'}
]


def _check_url(url: str) -> str:
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        raise InvalidRequest("base_url 必须以 http:// 或 https:// 开头")
    return u.rstrip("/")


def _view(p: repo_llm.ProviderRow, settings: Any) -> dict[str, Any]:
    return registry.public_view(p, settings)


@router.get("/api/llm/providers")
async def list_providers(request: Request) -> dict[str, Any]:
    s = vs(request).settings
    rows = repo_llm.list_providers()
    return ok({"items": [_view(p, s) for p in rows], "total": len(rows)})


@router.post("/api/llm/providers")
async def create_provider(request: Request, body: ProviderBody) -> dict[str, Any]:
    s = vs(request).settings
    missing = [k for k in REQUIRED_ON_CREATE if not (getattr(body, k) or "").strip()]
    if missing:
        raise InvalidRequest("缺少必填项：" + "、".join(missing))
    assert body.name and body.protocol and body.base_url and body.model  # 上面已校验
    p = repo_llm.create_provider(
        name=body.name.strip(),
        protocol=body.protocol,
        base_url=_check_url(body.base_url),
        model=body.model.strip(),
        api_key_enc=registry.encrypt_key(s, body.api_key or ""),
        temperature=float(body.temperature if body.temperature is not None else 0.3),
        timeout_sec=int(body.timeout_sec if body.timeout_sec is not None else 120),
        max_tokens=int(body.max_tokens if body.max_tokens is not None else 4096),
        extra_headers=(body.extra_headers or "{}").strip() or "{}",
        price_in=float(body.price_in or 0.0),
        price_out=float(body.price_out or 0.0),
        enabled=1 if (body.enabled is None or body.enabled) else 0,
        is_default=1 if body.is_default else 0,
    )
    log.info("新增 Provider id=%s name=%s protocol=%s", p.id, p.name, p.protocol)
    return ok(_view(p, s))


@router.get("/api/llm/providers/{pid}")
async def get_provider(request: Request, pid: str) -> dict[str, Any]:
    s = vs(request).settings
    p = repo_llm.get_provider(pid)
    if p is None:
        raise ProviderNotFound(f"Provider 不存在：{pid}")
    return ok(_view(p, s))


@router.put("/api/llm/providers/{pid}")
async def update_provider(request: Request, pid: str, body: ProviderBody) -> dict[str, Any]:
    """局部更新：只写请求体里**真的出现过**的字段（api_key 不传 = 不动）。"""

    s = vs(request).settings
    if repo_llm.get_provider(pid) is None:
        raise ProviderNotFound(f"Provider 不存在：{pid}")
    given = body.model_fields_set
    fields: dict[str, Any] = {}
    for k in STR_FIELDS:
        v = getattr(body, k)
        if k in given and v is not None:
            text = str(v).strip()
            if k in REQUIRED_ON_CREATE and not text:
                raise InvalidRequest(f"{k} 不能为空")
            fields[k] = _check_url(text) if k == "base_url" else (text or "{}")
    for k in NUM_FIELDS:
        v = getattr(body, k)
        if k in given and v is not None:
            fields[k] = float(v) if k in ("temperature", "price_in", "price_out") else int(v)
    for k in BOOL_FIELDS:
        v = getattr(body, k)
        if k in given and v is not None:
            fields[k] = 1 if v else 0
    if "api_key" in given:
        fields["api_key_enc"] = registry.encrypt_key(s, body.api_key or "")
    repo_llm.update_provider(pid, **fields)
    updated = repo_llm.get_provider(pid)
    assert updated is not None
    log.info("更新 Provider id=%s 字段=%s", pid, sorted(fields))
    return ok(_view(updated, s))


@router.delete("/api/llm/providers/{pid}")
async def delete_provider(request: Request, pid: str) -> dict[str, Any]:
    if not repo_llm.delete_provider(pid):
        raise ProviderNotFound(f"Provider 不存在：{pid}")
    log.info("删除 Provider id=%s", pid)
    return ok({"deleted": pid})


@router.post("/api/llm/providers/{pid}/test")
async def test_provider(request: Request, pid: str, body: ProviderTestBody) -> dict[str, Any]:
    """连通性测试（TC-136~TC-138）。json 模式才是真检验 —— 纪要靠严格 JSON。"""

    s = vs(request).settings
    p = repo_llm.get_provider(pid)
    if p is None:
        raise ProviderNotFound(f"Provider 不存在：{pid}")
    messages = JSON_MESSAGES if body.mode == "json" else PING_MESSAGES
    res = await chat(messages, settings=s, provider=p, purpose="connectivity_test")
    out: dict[str, Any] = {
        "mode": body.mode,
        "latency_ms": res.latency_ms,
        "model_echo": res.model,
        "usage": res.usage,
        "sample": res.text[:500],
        "call_id": res.call_id,
    }
    if body.mode == "json":
        try:
            data = prompts.parse_json(res.text)
        except Exception as exc:
            repo_llm.mark_call_failed(res.call_id or "", f"吐不出合法 JSON：{exc}")
            raise LlmError(
                f"Provider 能连通，但吐不出合法 JSON（纪要强依赖这个能力）：{exc}。"
                "换一个模型或调低 temperature 再试。",
                detail={"call_id": res.call_id, "sample": res.text[:200]},
            ) from None
        out["parsed"] = data
        if data.get("ok") is not True:
            out["warning"] = "JSON 可解析，但内容不符合约定（缺 ok:true），结构稳定性存疑"
    return ok(out)


# ---------------- 交互记录（T-125）----------------


@router.get("/api/llm/calls")
async def list_calls(
    request: Request,
    project_id: str | None = None,
    provider_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    rows = repo_llm.list_calls(
        project_id=project_id, provider_id=provider_id, status=status,
        limit=max(1, min(limit, 500)), offset=max(0, offset),
    )
    total = repo_llm.count_calls(project_id=project_id, provider_id=provider_id, status=status)
    return ok({
        "items": [asdict(c) for c in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@router.get("/api/llm/calls/{cid}")
async def get_call(request: Request, cid: str) -> dict[str, Any]:
    """完整回读（TC-140）：prompt 与 response 原样给出，用户能核对 AI 到底看到了什么。"""

    row = repo_llm.get_call(cid)
    if row is None:
        raise InvalidRequest(f"调用记录不存在：{cid}")
    data = asdict(row)
    try:
        data["request"] = json.loads(row.request_json or "{}")
    except json.JSONDecodeError:
        data["request"] = None
    return ok(data)


@router.delete("/api/llm/calls")
async def delete_calls(request: Request, project_id: str | None = None) -> dict[str, Any]:
    n = repo_llm.delete_calls(project_id=project_id)
    log.info("清除交互记录 project=%s 条数=%d", project_id or "（全部）", n)
    return ok({"deleted": n})
