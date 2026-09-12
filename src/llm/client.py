"""大模型调用客户端（T-122）。

硬约定：
  * **H12**：每一次网络调用都必须落一条 llm_calls —— 所以「发请求」只有本模块
    这一个出口（_send），任何新功能想调模型都只能走 chat()，绕不过记录。
  * **H13**：对外只暴露 chat()；不提供不带记录的裸调用。
  * 记录里只存 messages 与参数，**绝不存 Authorization 头**；落库前过 scrub() 兜底。
  * 只支持两种协议：openai_compatible（方舟/DeepSeek/Ollama 的 /v1 兼容口）与
    ollama（原生 /api/chat）。其余一律不支持 —— 兼容成本高于收益。

错误分类（TC-134/TC-135）：超时 → LlmTimeout(504)；非 2xx 或响应不合契约 → LlmError(502)，
消息里带回 Provider 的原始返回片段，用户一眼能看出是 key 错、模型名错还是额度没了。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from src.config import Settings
from src.llm import registry
from src.llm.cost import compute_cost_yuan, usage_of
from src.logging_setup import get_logger
from src.pipeline.errors import LlmError, LlmTimeout
from src.storage import repo_llm
from src.util.secret import scrub

log = get_logger(__name__)

ERROR_PREVIEW_CHARS = 600
CONNECT_TIMEOUT_SEC = 15.0

# 测试注入口（httpx.MockTransport）。生产恒为 None → 用真实网络。
# ponytail: 一个模块级变量换掉一个 DI 框架；并发测试需要隔离时再改成参数注入。
_TRANSPORT: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """仅供测试：把 HTTP 层换成 mock，其余代码路径（含落库）完全不变。"""

    global _TRANSPORT
    _TRANSPORT = transport


@dataclass
class ChatResult:
    text: str
    call_id: str
    model: str
    latency_ms: int
    usage: dict[str, int] = field(default_factory=dict)
    cost_yuan: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text, "call_id": self.call_id, "model": self.model,
            "latency_ms": self.latency_ms, "usage": self.usage, "cost_yuan": self.cost_yuan,
        }


def _url_and_body(
    p: repo_llm.ProviderRow,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
) -> tuple[str, dict[str, Any]]:
    base = p.base_url.rstrip("/")
    if p.protocol == "ollama":
        return base + "/api/chat", {
            "model": p.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
    return base + "/chat/completions", {
        "model": p.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }


def _extract(protocol: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """两家协议的响应 → (文本, usage)。结构不对直接抛 LlmError（不猜）。"""

    usage: Any
    if protocol == "ollama":
        msg = data.get("message")
        text = (msg or {}).get("content") if isinstance(msg, dict) else None
        usage = {"prompt_eval_count": data.get("prompt_eval_count"),
                 "eval_count": data.get("eval_count")}
    else:
        choices = data.get("choices")
        text = None
        if isinstance(choices, list) and choices:
            first = choices[0] if isinstance(choices[0], dict) else {}
            msg = first.get("message")
            text = (msg or {}).get("content") if isinstance(msg, dict) else None
            if text is None:
                text = first.get("text")   # 少数兼容口回 text 而不是 message.content
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if not isinstance(text, str) or not text.strip():
        raise LlmError(
            "Provider 响应里没有可用的文本内容",
            detail={"raw": scrub(json.dumps(data, ensure_ascii=False))[:ERROR_PREVIEW_CHARS]},
        )
    return text, usage


def _record(
    p: repo_llm.ProviderRow,
    *,
    purpose: str,
    project_id: str | None,
    request_json: str,
    settings: Settings,
    response_text: str | None = None,
    usage: dict[str, Any] | None = None,
    latency_ms: int | None = None,
    status: str,
    error: str | None = None,
) -> str:
    """H12 的唯一落库点：先算钱、再落记录、最后按保留策略裁剪。

    裁剪只对「工程内调用」做 —— 连通性测试（project_id 为空）不进任何工程的配额，
    否则点几次「测试连接」就会把某工程的交互记录挤掉。
    """

    u = usage_of(usage)
    cost = compute_cost_yuan(
        prompt_tokens=u["prompt_tokens"], completion_tokens=u["completion_tokens"],
        price_in=p.price_in, price_out=p.price_out,
    )
    cid = repo_llm.record_call(
        provider_id=p.id, provider_name=p.name, model=p.model, purpose=purpose,
        project_id=project_id, request_json=request_json, response_text=response_text,
        prompt_tokens=u["prompt_tokens"] or None, completion_tokens=u["completion_tokens"] or None,
        total_tokens=u["total_tokens"] or None, latency_ms=latency_ms, cost_yuan=cost,
        status=status, error=scrub(error) if error else None,
    )
    if project_id and settings.llm_calls_keep > 0:
        try:
            repo_llm.trim_calls(project_id, settings.llm_calls_keep)
        except Exception:   # 裁剪失败不能影响调用本身
            log.warning("交互记录裁剪失败 project=%s", project_id, exc_info=True)
    return cid


async def chat(
    messages: list[dict[str, str]],
    *,
    settings: Settings,
    provider: repo_llm.ProviderRow | None = None,
    project_id: str | None = None,
    purpose: str = "chat",
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout_sec: int | None = None,
) -> ChatResult:
    """发一次对话请求并**必定**留下记录。消息里不得含凭据（Authorization 由这里加）。"""

    p = provider or registry.resolve(settings)
    temp = p.temperature if temperature is None else float(temperature)
    mt = int(p.max_tokens if max_tokens is None else max_tokens)
    timeout = float(p.timeout_sec if timeout_sec is None else timeout_sec)

    key = registry.api_key(p, settings)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    headers.update(registry.extra_headers(p))

    url, body = _url_and_body(p, messages, temp, mt)
    # ⚠️ 落库的请求体只有 messages 与参数，headers（含 auth）绝不入库
    params = {k: v for k, v in body.items() if k not in ("messages", "model")}
    request_json = scrub(
        json.dumps({"model": p.model, "messages": messages, "params": params}, ensure_ascii=False)
    )

    timeout_cfg = httpx.Timeout(timeout, connect=CONNECT_TIMEOUT_SEC)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(transport=_TRANSPORT, timeout=timeout_cfg) as hc:
            resp = await hc.post(url, json=body, headers=headers)
    except httpx.TimeoutException:
        elapsed = int((time.monotonic() - t0) * 1000)
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, latency_ms=elapsed, status="timeout",
                      error=f"超过 {timeout:.0f} 秒未返回")
        raise LlmTimeout(
            f"Provider「{p.name}」超过 {timeout:.0f} 秒没返回（可在 Provider 配置里调大超时）",
            detail={"call_id": cid},
        ) from None
    except httpx.HTTPError as exc:
        elapsed = int((time.monotonic() - t0) * 1000)
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, latency_ms=elapsed, status="error",
                      error=f"网络错误：{type(exc).__name__}")
        raise LlmError(
            f"连不上 Provider「{p.name}」：{type(exc).__name__}（检查 base_url 与网络）",
            detail={"call_id": cid},
        ) from None

    elapsed = int((time.monotonic() - t0) * 1000)
    text_body = resp.text or ""
    if resp.status_code != 200:
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, latency_ms=elapsed, status="error",
                      error=f"HTTP {resp.status_code}: {text_body[:ERROR_PREVIEW_CHARS]}")
        raise LlmError(
            f"Provider「{p.name}」返回 HTTP {resp.status_code}：{scrub(text_body)[:300]}",
            detail={"call_id": cid, "status_code": resp.status_code},
        )

    try:
        data = json.loads(text_body)
    except json.JSONDecodeError:
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, latency_ms=elapsed, status="error",
                      error=f"响应不是 JSON：{text_body[:ERROR_PREVIEW_CHARS]}")
        raise LlmError(
            f"Provider「{p.name}」返回的不是 JSON（多半是网关错误页）：{scrub(text_body)[:200]}",
            detail={"call_id": cid},
        ) from None

    try:
        text, usage = _extract(p.protocol, data)
    except LlmError as exc:
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, response_text=scrub(text_body)[:8000],
                      latency_ms=elapsed, status="error", error=exc.message)
        raise LlmError(f"{exc.message}（Provider「{p.name}」）", detail={"call_id": cid}) from None

    cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                  settings=settings, response_text=scrub(text), usage=usage,
                  latency_ms=elapsed, status="ok")
    u = usage_of(usage)
    cost = compute_cost_yuan(prompt_tokens=u["prompt_tokens"],
                             completion_tokens=u["completion_tokens"],
                             price_in=p.price_in, price_out=p.price_out)
    log.info("LLM 调用 purpose=%s provider=%s model=%s ms=%d tokens=%d 费用=¥%.6f",
             purpose, p.name, p.model, elapsed, u["total_tokens"], cost)
    return ChatResult(text=text, call_id=cid, model=p.model, latency_ms=elapsed,
                      usage=u, cost_yuan=cost)
