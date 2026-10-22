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

# 记住「这个 Provider 不认思考参数」，避免每次调用都白撞一次 400。
# ponytail: 一个进程内的小缓存换掉一次持久化 —— 重启后再撞一次 400 的成本可以忽略。
_NO_REASONING: set[str] = set()


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """仅供测试：把 HTTP 层换成 mock，其余代码路径（含落库）完全不变。"""

    global _TRANSPORT
    _TRANSPORT = transport
    if transport is None:
        _NO_REASONING.clear()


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
    *,
    reasoning: bool = True,
) -> tuple[str, dict[str, Any]]:
    base = p.base_url.rstrip("/")
    if p.protocol == "ollama":
        return base + "/api/chat", {
            "model": p.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
    body: dict[str, Any] = {
        "model": p.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning:
        body.update(reasoning_params(p))
    return base + "/chat/completions", body


def reasoning_params(p: repo_llm.ProviderRow) -> dict[str, Any]:
    """思考深度 → 请求体参数（S9：默认 high，与 DeepSeek / 方舟两家的写法都兼容）。

    DeepSeek 与方舟都用同一组形状：`reasoning_effort` 定档 + `thinking.type` 开关。
    取值 `none`/`off` 表示明确关闭思考（不发 reasoning_effort，只发 thinking.disabled）。
    认不出档位就一个参数都不发 —— 让 Provider 用自己的默认行为。
    """

    lvl = str(p.reasoning_effort or "").strip().lower()
    if lvl in ("low", "high", "max"):
        return {"reasoning_effort": lvl, "thinking": {"type": "enabled"}}
    if lvl in ("none", "off", "disabled"):
        return {"thinking": {"type": "disabled"}}
    return {}


def _is_reasoning_param(k: str) -> bool:
    return k in ("reasoning_effort", "thinking")


# ---------------- 模型清单（S9）----------------

# 探测接口比 chat 短得多：只是读一个列表，卡住 20 秒就该放弃了。
MODEL_LIST_TIMEOUT_SEC = 20.0


async def list_models(p: repo_llm.ProviderRow, settings: Settings) -> list[dict[str, Any]]:
    """查 Provider 的可用模型清单（S9：界面上「模型名」不用手抄，点一下就拉出来）。

      * openai_compatible → `GET {base_url}/models`（DeepSeek / 方舟 / vLLM…）；
      * ollama            → `GET {base_url}/api/tags`。

    ⚠️ 为什么**不**落 llm_calls（H12 的边界）：H12 管的是「大模型调用」—— 有 prompt、
    有回复、要计费的那次交互。这里只是一次元数据探测：没有 prompt、不产生 token、
    不计费，落库只会污染「AI 交互记录」并挤掉真正的调用记录配额。本函数与 chat()
    同处一个模块，HTTP 出口仍然只在本文件（H13 不变）。
    """

    key = registry.api_key(p, settings)
    headers: dict[str, str] = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    headers.update(registry.extra_headers(p))

    base = p.base_url.rstrip("/")
    urls = [base + "/api/tags"] if p.protocol == "ollama" else [base + "/models"]
    # 用户可能把 base_url 写成 …/v1（DeepSeek 两种都收），但有的服务只在根上挂 /models。
    if urls[0].endswith("/v1/models"):
        urls.append(base[: -len("/v1")] + "/models")

    timeout_cfg = httpx.Timeout(MODEL_LIST_TIMEOUT_SEC, connect=CONNECT_TIMEOUT_SEC)
    last_status: int | None = None
    body = ""
    try:
        async with httpx.AsyncClient(transport=_TRANSPORT, timeout=timeout_cfg) as hc:
            for url in urls:
                resp = await hc.get(url, headers=headers)
                last_status, body = resp.status_code, resp.text or ""
                if resp.status_code == 200:
                    break
    except httpx.TimeoutException:
        raise LlmTimeout(
            f"查模型列表超时（Provider「{p.name}」超过 {MODEL_LIST_TIMEOUT_SEC:.0f} 秒没返回）"
        ) from None
    except httpx.HTTPError as exc:
        raise LlmError(
            f"查模型列表时连不上 Provider「{p.name}」：{type(exc).__name__}（检查 base_url 与网络）"
        ) from None

    if last_status != 200:
        raise LlmError(
            f"Provider「{p.name}」的模型列表接口返回 HTTP {last_status}：{scrub(body)[:300]}"
            "（有的服务不提供 /models，可直接在「模型名」里手填）"
        )
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise LlmError(
            f"Provider「{p.name}」的模型列表不是 JSON：{scrub(body)[:200]}"
        ) from None
    if not isinstance(data, dict):
        raise LlmError(f"Provider「{p.name}」的模型列表结构不认识（顶层不是对象）")
    items = data.get("models") if p.protocol == "ollama" else data.get("data")
    if not isinstance(items, list):
        raise LlmError(f"Provider「{p.name}」的模型列表里没有 models / data 数组")

    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        mid = str(it.get("id") or it.get("model") or it.get("name") or "").strip()
        if not mid:
            continue
        effort = it.get("effort")
        effort_view = effort if isinstance(effort, dict) else None
        out.append({
            "id": mid,
            "name": str(it.get("name") or mid),
            "context_window": it.get("context_window"),
            "max_output_tokens": it.get("max_output_tokens"),
            "effort": effort_view,
        })
    log.info("查到模型列表 provider=%s 条数=%d", p.id, len(out))
    return out


def _extract(protocol: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """两家协议的响应 → (文本, usage)。结构不对直接抛 LlmError（不猜）。"""

    usage: Any
    msg: Any = None
    finish = ""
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
            finish = str(first.get("finish_reason") or "")
            if text is None:
                text = first.get("text")   # 少数兼容口回 text 而不是 message.content
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if not isinstance(text, str) or not text.strip():
        # 思考型模型的经典坑：思考内容吃光了 max_tokens，正式回复是空串。
        # 这种失败必须报得「可操作」，否则用户只会看到「生成失败」四个字。
        reasoning = ""
        if isinstance(msg, dict):
            rc = msg.get("reasoning_content") or msg.get("reasoning") or msg.get("thinking_content")
            if isinstance(rc, str):
                reasoning = rc
        if reasoning:
            hint = "（本次 finish_reason=length，说明被 max_tokens 截断了）" if finish == "length" else ""
            raise LlmError(
                f"模型只回了思考过程、正式回复是空的{hint}：思考内容吃掉了输出配额。"
                "把 Provider 的 max_tokens 调大（建议 32768 起），或把思考深度调低。",
                detail={
                    "raw": scrub(json.dumps(data, ensure_ascii=False))[:ERROR_PREVIEW_CHARS],
                    "reasoning_preview": scrub(reasoning)[:ERROR_PREVIEW_CHARS],
                },
            )
        if finish == "length":
            raise LlmError(
                "模型没吐出任何文本就被 max_tokens 截断了（finish_reason=length）："
                "把 Provider 的 max_tokens 调大再试。",
                detail={"raw": scrub(json.dumps(data, ensure_ascii=False))[:ERROR_PREVIEW_CHARS]},
            )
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

    工程调用与全局调用（画像、连通性测试）分别计数；全局调用不会挤掉任何工程的
    交互记录，但自身也必须有上限，否则画像长期运行会把 llm_calls 无限撑大。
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
    if settings.llm_calls_keep > 0:
        try:
            repo_llm.trim_calls(project_id, settings.llm_calls_keep)
        except Exception:   # 裁剪失败不能影响调用本身
            log.warning("交互记录裁剪失败 project=%s", project_id or "(global)", exc_info=True)
    return cid


def _timeout_reason(exc: httpx.TimeoutException, read_limit: float) -> str:
    """超时要说清是**哪一段**超时，别把所有超时都写成「超过 N 秒未返回」。

    真实踩过：连接阶段 15 秒超时（CONNECT_TIMEOUT_SEC）被落库成「超过 120 秒未返回」，
    排查方向整个跑偏 —— 以为是模型回得慢去调 read 超时，其实连都没连上。
    """

    if isinstance(exc, httpx.ConnectTimeout):
        return f"连不上（{CONNECT_TIMEOUT_SEC:.0f} 秒内没建立连接）—— 检查网络、代理或 base_url"
    if isinstance(exc, httpx.WriteTimeout):
        return f"发不出去（{read_limit:.0f} 秒内没能把请求体写完）"
    if isinstance(exc, httpx.PoolTimeout):
        return f"连接池排队超时（{read_limit:.0f} 秒）"
    return f"超过 {read_limit:.0f} 秒没返回（可在 Provider 配置里调大超时）"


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
    reasoning: bool = True,
) -> ChatResult:
    """发一次对话请求并**必定**留下记录。消息里不得含凭据（Authorization 由这里加）。

    `reasoning=False` 用于翻译等确定性任务：不继承 Provider 的思考档位，
    避免把输出预算和时间耗在推理过程上。Ollama 原生协议本来就没有这组参数。
    """

    p = provider or registry.resolve(settings)
    temp = p.temperature if temperature is None else float(temperature)
    mt = int(p.max_tokens if max_tokens is None else max_tokens)
    timeout = float(p.timeout_sec if timeout_sec is None else timeout_sec)

    key = registry.api_key(p, settings)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    headers.update(registry.extra_headers(p))

    use_reasoning = bool(reasoning) and p.protocol != "ollama" and p.id not in _NO_REASONING
    url, body = _url_and_body(p, messages, temp, mt, reasoning=use_reasoning)

    def audit_json(b: dict[str, Any]) -> str:
        # ⚠️ 落库的请求体只有 messages 与参数，headers（含 auth）绝不入库
        params = {k: v for k, v in b.items() if k not in ("messages", "model")}
        return scrub(
            json.dumps({"model": p.model, "messages": messages, "params": params}, ensure_ascii=False)
        )

    request_json = audit_json(body)

    timeout_cfg = httpx.Timeout(timeout, connect=CONNECT_TIMEOUT_SEC)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(transport=_TRANSPORT, timeout=timeout_cfg) as hc:
            resp = await hc.post(url, json=body, headers=headers)
            if resp.status_code == 400 and use_reasoning and any(_is_reasoning_param(k) for k in body):
                # 该 Provider/模型不认思考参数（部分第三方兼容口、老模型）→ 摘掉再发一次。
                # 第一次照样落一条 error 记录（绝不静默吞掉），之后本进程内不再带这些参数。
                elapsed0 = int((time.monotonic() - t0) * 1000)
                _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                        settings=settings, latency_ms=elapsed0, status="error",
                        error=f"HTTP 400（不认思考参数）：{(resp.text or '')[:ERROR_PREVIEW_CHARS]}")
                _NO_REASONING.add(p.id)
                log.warning("Provider %s 拒绝思考参数，已自动降级为不带思考参数", p.id)
                url, body = _url_and_body(p, messages, temp, mt, reasoning=False)
                request_json = audit_json(body)
                resp = await hc.post(url, json=body, headers=headers)
    except httpx.TimeoutException as exc:
        elapsed = int((time.monotonic() - t0) * 1000)
        why = _timeout_reason(exc, timeout)
        cid = _record(p, purpose=purpose, project_id=project_id, request_json=request_json,
                      settings=settings, latency_ms=elapsed, status="timeout",
                      error=f"超时 [{type(exc).__name__}] {why}")
        raise LlmTimeout(f"Provider「{p.name}」{why}", detail={"call_id": cid}) from None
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
