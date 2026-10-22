"""火山机器翻译大模型（matx_translate）。

复用语音服务 API Key，不需要新增凭据。这里只负责把已经解析好的逐字稿句子
翻译成目标语言；成功/失败仍由 runner 写 utterance_translations。

官方约束：
  * 每批最多 16 条，单条最多 1024 tokens；
  * ``translation_list`` 与 ``text_list`` 严格一一对应；
  * ``45000130`` 表示载荷超限，可拆批；单句仍失败时交给调用方回退 LLM；
  * ``55000001`` 表示服务内部错误，做有限指数退避。

每次 HTTP 请求（含重试）都写一条 llm_calls，绝不记录 X-Api-Key。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from src.config import Settings
from src.llm.cost import compute_cost_yuan, usage_of
from src.logging_setup import get_logger
from src.storage import repo_llm
from src.util.secret import scrub

log = get_logger(__name__)

API_URL = (
    "https://openspeech.bytedance.com/api/v3/machine_translation/matx_translate"
)
RESOURCE_ID = "volc.speech.mt"
PROVIDER_ID = "volc_mt"
PROVIDER_NAME = "火山机器翻译大模型"
MODEL_NAME = RESOURCE_ID

BATCH_MAX_ITEMS = 16
PRICE_IN_YUAN_PER_MTOK = 1.8
PRICE_OUT_YUAN_PER_MTOK = 5.4
CONNECT_TIMEOUT_SEC = 15.0
REQUEST_TIMEOUT_SEC = 120.0
RETRY_DELAYS: tuple[float, ...] = (0.6, 1.8)
ERROR_PREVIEW_CHARS = 600

# 与 llm.client 相同的测试注入口；生产恒为 None。
_TRANSPORT: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """仅供测试：替换 HTTP 层，其余鉴权、审计与映射逻辑保持真实。"""

    global _TRANSPORT
    _TRANSPORT = transport


@dataclass
class MtItem:
    """一条句子的专用引擎结果；text 为空表示失败。"""

    text: str = ""
    error: str = ""
    detected_source_language: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text.strip())


@dataclass
class MtBatchResult:
    """按原输入下标返回的翻译结果与聚合用量。"""

    items: dict[int, MtItem] = field(default_factory=dict)
    request_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    call_ids: list[str] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for item in self.items.values() if item.ok)

    def merge(self, other: MtBatchResult) -> None:
        self.items.update(other.items)
        self.request_count += other.request_count
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.latency_ms += other.latency_ms
        self.call_ids.extend(other.call_ids)


class _ResponseFailure(Exception):
    def __init__(
        self, code: str, message: str, *, retryable: bool, split: bool
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.split = split


def estimate_cost(texts: list[str]) -> dict[str, Any]:
    """按专用引擎公开价估算费用；实际金额以 llm_calls 的真实 usage 为准。"""

    chars = sum(len(text) for text in texts)
    call_count = (len(texts) + BATCH_MAX_ITEMS - 1) // BATCH_MAX_ITEMS
    # 与 LLM 估价口径一致：中文约 1.6 字/token，译文同量级再加 25%。
    prompt_tokens = int(chars / 1.6)
    output_tokens = int(chars * 1.25 / 1.6)
    lo = compute_cost_yuan(
        prompt_tokens=prompt_tokens,
        completion_tokens=output_tokens,
        price_in=PRICE_IN_YUAN_PER_MTOK,
        price_out=PRICE_OUT_YUAN_PER_MTOK,
    )
    hi = compute_cost_yuan(
        prompt_tokens=int(prompt_tokens * 1.15) + 100,
        completion_tokens=int(output_tokens * 1.35) + 200,
        price_in=PRICE_IN_YUAN_PER_MTOK,
        price_out=PRICE_OUT_YUAN_PER_MTOK,
    )
    return {
        "items": len(texts),
        "chars": chars,
        "call_count": call_count,
        "min_yuan": lo,
        "max_yuan": max(lo, hi),
        "priced": True,
        "price_in": PRICE_IN_YUAN_PER_MTOK,
        "price_out": PRICE_OUT_YUAN_PER_MTOK,
        "basis": (
            f"按 {len(texts)} 句 / {chars} 字、每批最多 {BATCH_MAX_ITEMS} 句与"
            f"火山机器翻译公开价（输入 ¥{PRICE_IN_YUAN_PER_MTOK}/百万 token、"
            f"输出 ¥{PRICE_OUT_YUAN_PER_MTOK}/百万 token）估算；"
            "成功句不会重复调用，实际以 AI 交互记录为准"
        ),
    }


async def translate(
    texts: list[str],
    *,
    target_lang: str,
    settings: Settings,
    project_id: str | None = None,
) -> MtBatchResult:
    """翻译一组句子。响应结构异常/网络错误都会落成逐句 error，不静默截断。"""

    indexed = [(i, str(text)) for i, text in enumerate(texts)]
    out = MtBatchResult()
    for start in range(0, len(indexed), BATCH_MAX_ITEMS):
        chunk = indexed[start:start + BATCH_MAX_ITEMS]
        part = await _translate_indexed(
            chunk, target_lang=target_lang, settings=settings, project_id=project_id
        )
        out.merge(part)
    return out


async def _translate_indexed(
    indexed: list[tuple[int, str]],
    *,
    target_lang: str,
    settings: Settings,
    project_id: str | None,
) -> MtBatchResult:
    """保持原下标地翻译一段；45000130 时递归拆半，确保句子不丢失。"""

    out = MtBatchResult()
    if not indexed:
        return out
    if not settings.speech_api_key:
        for index, _text in indexed:
            out.items[index] = MtItem(error="语音 API Key 未配置，无法使用火山机器翻译")
        return out

    attempt = 0
    while True:
        try:
            response = await _request_once(
                [text for _index, text in indexed],
                target_lang=target_lang,
                settings=settings,
                project_id=project_id,
            )
        except _ResponseFailure as exc:
            if exc.split and len(indexed) > 1:
                mid = len(indexed) // 2
                left = await _translate_indexed(
                    indexed[:mid],
                    target_lang=target_lang,
                    settings=settings,
                    project_id=project_id,
                )
                right = await _translate_indexed(
                    indexed[mid:],
                    target_lang=target_lang,
                    settings=settings,
                    project_id=project_id,
                )
                out.merge(left)
                out.merge(right)
                return out
            if exc.retryable and attempt < len(RETRY_DELAYS):
                await asyncio.sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            error = "单条文本超过 1024 tokens，已交给大模型回退" if exc.split else exc.message
            for index, _text in indexed:
                out.items[index] = MtItem(error=error)
            return out

        call = response["batch"]
        mapped = MtBatchResult(
            items={
                original_index: call.items.get(local_index, MtItem(error="未返回译文"))
                for local_index, (original_index, _text) in enumerate(indexed)
            },
            request_count=call.request_count,
            prompt_tokens=call.prompt_tokens,
            completion_tokens=call.completion_tokens,
            total_tokens=call.total_tokens,
            latency_ms=call.latency_ms,
            call_ids=list(call.call_ids),
        )
        out.merge(mapped)
        return out


async def _request_once(
    texts: list[str],
    *,
    target_lang: str,
    settings: Settings,
    project_id: str | None,
) -> dict[str, Any]:
    """发一次请求并审计。业务失败用 _ResponseFailure 表达，便于上层决定拆批/回退。"""

    request_id = str(uuid.uuid4())
    body = {
        "target_language": str(target_lang),
        "text_list": texts,
    }
    request_json = scrub(json.dumps(
        {"request_id": request_id, **body}, ensure_ascii=False
    ))
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": settings.speech_api_key,
        "X-Api-Resource-Id": RESOURCE_ID,
        "X-Api-Request-Id": request_id,
    }
    timeout = httpx.Timeout(REQUEST_TIMEOUT_SEC, connect=CONNECT_TIMEOUT_SEC)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(transport=_TRANSPORT, timeout=timeout) as client:
            response = await client.post(API_URL, json=body, headers=headers)
    except httpx.TimeoutException as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        message = f"火山机器翻译请求超时：{type(exc).__name__}"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            latency_ms=elapsed,
            status="timeout",
            error=message,
        )
        raise _ResponseFailure("timeout", message, retryable=True, split=False) from None
    except httpx.HTTPError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        message = f"连不上火山机器翻译：{type(exc).__name__}"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            latency_ms=elapsed,
            status="error",
            error=message,
        )
        raise _ResponseFailure("network", message, retryable=True, split=False) from None

    elapsed = int((time.monotonic() - started) * 1000)
    raw = response.text or ""
    if response.status_code != 200:
        message = f"火山机器翻译返回 HTTP {response.status_code}：{scrub(raw)[:300]}"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            response_text=scrub(raw)[:8000],
            latency_ms=elapsed,
            status="error",
            error=message,
        )
        raise _ResponseFailure(
            f"http_{response.status_code}",
            message,
            retryable=response.status_code >= 500 or response.status_code == 429,
            split=False,
        )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        message = f"火山机器翻译返回的不是 JSON：{scrub(raw)[:200]}"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            response_text=scrub(raw)[:8000],
            latency_ms=elapsed,
            status="error",
            error=message,
        )
        raise _ResponseFailure("bad_json", message, retryable=False, split=False) from None

    code = str(data.get("code") or "") if isinstance(data, dict) else ""
    message = str(data.get("message") or "") if isinstance(data, dict) else ""
    if code != "20000000":
        error = f"火山机器翻译失败（{code or '未知'}）：{message or '未返回错误说明'}"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            response_text=scrub(raw)[:8000],
            latency_ms=elapsed,
            status="error",
            error=error,
        )
        raise _ResponseFailure(
            code,
            error,
            retryable=code == "55000001",
            split=code == "45000130",
        )

    payload = data.get("data") if isinstance(data, dict) else None
    translations = payload.get("translation_list") if isinstance(payload, dict) else None
    if not isinstance(translations, list):
        message = "火山机器翻译响应缺少 data.translation_list"
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            response_text=scrub(raw)[:8000],
            latency_ms=elapsed,
            status="error",
            error=message,
        )
        raise _ResponseFailure("bad_shape", message, retryable=False, split=False) from None

    # 任何长度差异都不能把前 N 条“对上”后继续使用：那样会把上一句译文错配给下一句。
    # 整批判失败，让上层统一回退；单句空译文仍在下面按原下标标错，不影响其他成功句。
    if len(translations) != len(texts):
        message = (
            f"火山机器翻译返回 {len(translations)} 条译文，"
            f"但输入是 {len(texts)} 条；为避免句子错位，整批已拒绝"
        )
        _audit(
            settings,
            project_id=project_id,
            request_json=request_json,
            response_text=scrub(raw)[:8000],
            latency_ms=elapsed,
            status="error",
            error=message,
        )
        raise _ResponseFailure("bad_length", message, retryable=False, split=False)

    items: dict[int, MtItem] = {}
    prompt_tokens = completion_tokens = total_tokens = 0
    for index, raw_item in enumerate(translations):
        item = raw_item if isinstance(raw_item, dict) else {}
        usage = usage_of(item.get("usage") if isinstance(item.get("usage"), dict) else {})
        prompt_tokens += usage["prompt_tokens"]
        completion_tokens += usage["completion_tokens"]
        total_tokens += usage["total_tokens"]
        translated = item.get("translation")
        if not isinstance(translated, str) or not translated.strip():
            items[index] = MtItem(error=f"第 {index + 1} 句没有返回可用译文")
            continue
        detected = item.get("detected_source_language")
        items[index] = MtItem(
            text=translated.strip(),
            detected_source_language=str(detected or ""),
        )

    all_ok = all(item.ok for item in items.values()) and len(items) == len(texts)
    audit_error = "" if all_ok else "部分句子没有返回可用译文"

    call_id = _audit(
        settings,
        project_id=project_id,
        request_json=request_json,
        response_text=scrub(raw)[:8000],
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        latency_ms=elapsed,
        status="ok" if all_ok else "error",
        error=audit_error,
    )
    batch = MtBatchResult(
        items={index: items.get(index, MtItem(error="未返回译文")) for index in range(len(texts))},
        request_count=1,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        latency_ms=elapsed,
        call_ids=[call_id],
    )
    log.info(
        "火山机器翻译 batch=%d ok=%d tokens=%d ms=%d",
        len(texts),
        batch.succeeded,
        total_tokens,
        elapsed,
    )
    return {"batch": batch}


def _audit(
    settings: Settings,
    *,
    project_id: str | None,
    request_json: str,
    status: str,
    error: str = "",
    response_text: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    latency_ms: int = 0,
) -> str:
    """H12：每次 HTTP 尝试都落 llm_calls；只写 token 与文本，不写任何 Header。"""

    cost = compute_cost_yuan(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        price_in=PRICE_IN_YUAN_PER_MTOK,
        price_out=PRICE_OUT_YUAN_PER_MTOK,
    )
    call_id = repo_llm.record_call(
        provider_id=PROVIDER_ID,
        provider_name=PROVIDER_NAME,
        model=MODEL_NAME,
        purpose="translation",
        project_id=project_id,
        request_json=request_json,
        response_text=response_text,
        prompt_tokens=prompt_tokens or None,
        completion_tokens=completion_tokens or None,
        total_tokens=total_tokens or None,
        latency_ms=latency_ms,
        cost_yuan=cost,
        status=status,
        error=scrub(error) if error else None,
    )
    if settings.llm_calls_keep > 0:
        try:
            repo_llm.trim_calls(project_id, settings.llm_calls_keep)
        except Exception:
            log.warning("机器翻译交互记录裁剪失败 project=%s", project_id or "(global)")
    return call_id
