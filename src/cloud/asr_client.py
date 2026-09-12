"""豆包录音文件识别 2.0（bigmodel）客户端（T-013 ~ T-015，§3.3）。

落实《01》§11.3 的实测约定：
  1) HTTP 恒 200，成败只看响应头 X-Api-Status-Code
  2) submit 响应体为空 {}，task_id = 客户端自生成的 X-Api-Request-Id → 必须落库
  3) 请求头只需 4 项（无 appid/token/cluster/uid，那是 1.0 的用法）
  4) 45000006 = 预签名 URL 失效 → 抛 PresignedUrlExpired，编排器自动重签重提交
  5) ssd_version 是字符串 "300"（不是 int）
  6) 不设 language / enable_auto_lang（与热词冲突，《01》§11.5）
  7) 日志中 X-Api-Key 与预签名 URL 一律脱敏（H6）

H9：付费调用只允许出现在本文件与 tos_client.py。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

import httpx

from src.config import Settings
from src.constants import (
    ASR_CODE_ACCEPTED,
    ASR_CODE_PROCESSING,
    ASR_CODE_URL_EXPIRED,
    CLOUD_SPEED_RATIO,
    TRANSCRIBE_PROGRESS_CAP,
)
from src.logging_setup import get_logger
from src.pipeline.errors import (
    AuthFailed,
    CloudError,
    CloudTimeout,
    PresignedUrlExpired,
    cloud_error,
)
from src.util.secret import mask_url

log = get_logger(__name__)

# on_tick(elapsed_sec, poll_count, eta_sec)
PollCb = Callable[[float, int, float], Awaitable[None] | None] | None

# 网络层抖动的重试策略（实测教训：轮询撞上一次 ConnectError，旧实现直接判整任务失败，
# 75 分钟录音白花一次调用费）——「连不上」与「云端说不行」必须区别对待。
NETWORK_STATUS_CODE: Final[str] = "00000000"
NET_RETRIES: Final[int] = 5


@dataclass
class SubmitResult:
    task_id: str      # ⚠️ 即客户端自生成的 X-Api-Request-Id（submit 响应体为空 {}）
    status_code: str  # "20000000" 受理


@dataclass
class QueryResult:
    status_code: str  # 20000000 OK / 20000001 Processing / 45000006 URL 失效
    done: bool
    payload: dict[str, Any] | None = None


def transcribe_progress(elapsed_sec: float, audio_sec: float) -> tuple[float, float]:
    """§3.8：诚实处理「云端不回报进度」。

    est_total = audio_sec / CLOUD_SPEED_RATIO（实测 257s / 1685s ≈ 1/6.55）
    progress  = clamp(elapsed / est_total, 0, 0.95) —— 封顶 0.95，绝不假装 100%
    eta       = max(est_total - elapsed, 0)
    """

    est_total = max(1.0, audio_sec / CLOUD_SPEED_RATIO)
    progress = min(TRANSCRIBE_PROGRESS_CAP, max(0.0, elapsed_sec / est_total))
    eta = max(0.0, est_total - elapsed_sec)
    return round(progress, 4), round(eta, 1)


class AsrClient:
    RESOURCE_ID: Final[str] = "volc.seedasr.auc"  # 2.0（非 turbo）
    BASE: Final[str] = "https://openspeech.bytedance.com/api/v3/auc/bigmodel"

    def __init__(self, s: Settings) -> None:
        self._s = s
        if not s.speech_api_key:
            from src.pipeline.errors import ConfigMissing

            raise ConfigMissing("VS_SPEECH_API_KEY 未配置")
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self, task_id: str) -> dict[str, str]:
        """⚠️ 只需 4 项；不需要 app.appid/token/cluster/user.uid（那是 1.0）。"""

        return {
            "Content-Type": "application/json",
            "X-Api-Key": self._s.speech_api_key,
            "X-Api-Resource-Id": self.RESOURCE_ID,
            "X-Api-Request-Id": task_id,
            "X-Api-Sequence": "-1",
        }

    def build_body(
        self,
        audio_url: str,
        hotwords: list[str],
        s: Settings | None = None,
        *,
        fmt: str = "wav",
        rate: int | None = 16000,
        bits: int | None = 16,
        channel: int | None = 1,
    ) -> dict[str, Any]:
        """§3.3 body 契约。⚠️ 不含 language / enable_auto_lang（TC-018）。

        S0：上传的是用户原文件，format 必须如实声明。codec/rate/bits/channel 只对
        wav 容器里的 raw PCM 有意义（文档给的是默认值），压缩容器一律不下发，
        交给云端自行解码 —— 对 mp3 声索 16k/raw 只会让云端解析失败。
        """

        st = s or self._s
        audio: dict[str, Any] = {"url": audio_url, "format": fmt}
        if fmt == "wav":
            audio["codec"] = "raw"
            if rate:
                audio["rate"] = int(rate)
            if bits:
                audio["bits"] = int(bits)
            if channel:
                audio["channel"] = int(channel)
        request: dict[str, Any] = {
            "model_name": "bigmodel",
            "enable_speaker_info": True,
            "show_utterances": True,
            "ssd_version": str(st.ssd_version),  # ⚠️ 字符串（TC-015）
            "enable_itn": True,
            "enable_punc": True,
        }
        if hotwords:
            # C9：热词以 JSON 字符串放进 request.context（《01》§11.5）
            request["context"] = json.dumps(
                {"hotwords": [{"word": w} for w in hotwords]}, ensure_ascii=False
            )
        return {"audio": audio, "request": request}

    async def _post(self, url: str, task_id: str, body: dict[str, Any]) -> tuple[str, str, Any]:
        """→ (status_code, message, payload)。HTTP 恒 200，只看响应头（约定 1）。"""

        try:
            resp = await self._http.post(url, headers=self._headers(task_id), content=json.dumps(body))
        except httpx.HTTPError as exc:
            raise CloudError("00000000", f"网络异常 {type(exc).__name__}") from exc
        sc = str(resp.headers.get("X-Api-Status-Code") or resp.headers.get("x-api-status-code") or "")
        msg = str(resp.headers.get("X-Api-Message") or resp.headers.get("x-api-message") or "")
        payload: Any = None
        if resp.content:
            try:
                payload = resp.json()
            except (json.JSONDecodeError, ValueError):
                payload = None
        return sc, msg, payload

    async def submit(
        self,
        audio_url: str,
        task_id: str,
        hotwords: list[str],
        *,
        fmt: str = "wav",
        rate: int | None = 16000,
        bits: int | None = 16,
        channel: int | None = 1,
    ) -> SubmitResult:
        """⚠️ 响应体为空 {}，task_id 不在 body → 必须用传入的 task_id 落库（TC-009）。"""

        body = self.build_body(
            audio_url, hotwords, fmt=fmt, rate=rate, bits=bits, channel=channel
        )
        sc, msg, _ = await self._post_retry(f"{self.BASE}/submit", task_id, body)
        # 日志脱敏：URL 含签名（H6）
        log.info("ASR submit task_id=%s status=%s url=%s hotwords=%d",
                 task_id, sc, mask_url(audio_url), len(hotwords))
        if sc == ASR_CODE_ACCEPTED:
            return SubmitResult(task_id=task_id, status_code=sc)
        if sc == "45000005":
            raise AuthFailed()
        if sc == ASR_CODE_URL_EXPIRED:
            raise PresignedUrlExpired(msg)
        raise cloud_error(sc, msg)

    async def _post_retry(
        self, url: str, task_id: str, body: dict[str, Any], *, retries: int = NET_RETRIES
    ) -> tuple[str, str, Any]:
        """包一层网络抖动重试：DNS/连接失败/读超时 → 指数退避（2s→30s 上限）。

        只重试「网络异常」这一类（status_code=00000000）；业务状态码原样抛出，
        由调用方按 45000006/45000005 等语义处理。
        """

        delay = 2.0
        for attempt in range(retries + 1):
            try:
                return await self._post(url, task_id, body)
            except CloudError as exc:
                if exc.detail.get("status_code") != NETWORK_STATUS_CODE or attempt == retries:
                    raise
                log.warning(
                    "ASR 网络抖动 %d/%d，%.0fs 后重试：%s", attempt + 1, retries, delay, exc.message
                )
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)
        raise CloudError(NETWORK_STATUS_CODE, "网络重试次数耗尽")  # 不可达，仅为类型完整

    async def query(self, task_id: str) -> QueryResult:
        """body 为空；同一 task_id（约定 2）。"""

        sc, msg, payload = await self._post_retry(f"{self.BASE}/query", task_id, {})
        if sc == ASR_CODE_ACCEPTED:
            if not isinstance(payload, dict) or not payload.get("result"):
                # 状态码成功但没有 result —— 极罕见，按结构异常处理（可重试）
                raise CloudError(sc, "query 返回缺少 result 字段")
            return QueryResult(status_code=sc, done=True, payload=payload)
        if sc == ASR_CODE_PROCESSING:
            return QueryResult(status_code=sc, done=False)
        if sc == ASR_CODE_URL_EXPIRED:
            raise PresignedUrlExpired(msg)
        if sc == "45000005":
            raise AuthFailed()
        raise cloud_error(sc, msg)

    async def poll(
        self,
        task_id: str,
        *,
        est_total_sec: float,
        on_tick: PollCb = None,
        audio_sec: float | None = None,
    ) -> QueryResult:
        """轮询直到 done。5s 起步、指数退避到 20s 上限；总超时 = est_total × 3（TC-017）。"""

        s = self._s
        deadline = time.monotonic() + max(60.0, est_total_sec * s.cloud_timeout_factor)
        interval = float(s.poll_interval_sec)
        count = 0
        t0 = time.monotonic()
        while True:
            count += 1
            result = await self.query(task_id)
            elapsed = time.monotonic() - t0
            _a_sec = audio_sec if audio_sec is not None else est_total_sec * CLOUD_SPEED_RATIO
            ratio, eta = transcribe_progress(elapsed, _a_sec)
            if on_tick is not None:
                res = on_tick(elapsed, count, eta)
                if asyncio.iscoroutine(res):
                    await res
            if result.done:
                log.info("ASR 完成 task_id=%s polls=%d elapsed=%.0fs", task_id, count, elapsed)
                return result
            if time.monotonic() + interval > deadline:
                raise CloudTimeout(waited_sec=time.monotonic() - t0, asr_task_id=task_id)
            await asyncio.sleep(interval)
            # 指数退避：5 → 10 → 20（上限）
            interval = min(float(s.poll_backoff_max_sec), interval * 2.0)
            _ = ratio
