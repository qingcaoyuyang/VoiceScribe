"""豆包流式语音识别（sauc / 双向流式）客户端 —— S8b「麦克风实时转写」的云端半边（《06》T-177）。

协议逐字节对齐官方双向流 Demo（research/volcengine-docs/md_2516290.txt），
字段口径对齐协议正文（research/volcengine-docs/md_1354869.txt）。

本文件只有两件事：
  1) **帧编解码**：build_* / parse_frame 全是纯函数，可与 Demo 输出逐字节比对；
  2) **会话编排**：连接 → 把裸 PCM 攒成 200ms 帧 → 上行 → 解析下行 → 收敛成事件流。
     连接器通过 connect 参数注入，单测用假连接器跑完整流程，**绝不连真火山**。

与 asr_client.py（HTTP 录音文件识别）的三处关键差异：
  1) 走 WebSocket；成败看服务端**错误帧**（message_type=0b1111，flags=0b0000），
     错误码是流式那一套（45xxxxxx / 550xxxxx），**不能**复用 errors.ASR_STATUS_EXPLAIN；
  2) 结果是增量的：utterances[].definite=false 的句子后面还会被改写，只有 true 才定型；
  3) 只出字、不出说话人名 —— 实时侧 ssd 只有 200 维（≤5 人），录制中不做认名（《06》§2.4）。

H9：付费调用只允许出现在 src/cloud/（本文件、asr_client.py、tos_client.py）。
H6：API Key 只在握手请求头里，绝不打印、绝不下发浏览器（《06》§2.5）。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import struct
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Final

from src.config import Settings
from src.constants import CHANNELS, SAMPLE_RATE
from src.logging_setup import get_logger
from src.pipeline.errors import RealtimeFailed

log = get_logger(__name__)

# ---------------- 协议常量（枚举值与官方 Demo 一一对应） ----------------


class ProtocolVersion(IntEnum):
    V1 = 0b0001


class MessageType(IntEnum):
    CLIENT_FULL_REQUEST = 0b0001
    CLIENT_AUDIO_ONLY_REQUEST = 0b0010
    SERVER_FULL_RESPONSE = 0b1001
    SERVER_ERROR_RESPONSE = 0b1111


class MsgFlags(IntEnum):
    NO_SEQUENCE = 0b0000
    POS_SEQUENCE = 0b0001
    NEG_SEQUENCE = 0b0010
    NEG_WITH_SEQUENCE = 0b0011


class Serialization(IntEnum):
    NONE = 0b0000
    JSON = 0b0001


class Compression(IntEnum):
    NONE = 0b0000
    GZIP = 0b0001


HEADER_SIZE: Final[int] = 4          # header 以 4 字节为单位计数：4/4 = 1
BITS: Final[int] = 16

# 双向流式（优化版）用 bigmodel_async：只有结果变了才推包，首字/尾字时延更优（md_1354869 简介）。
DEFAULT_URL: Final[str] = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
# 豆包流式语音识别 2.0「小时版」。1.0 是 volc.bigasr.sauc.duration ——
# 与已有 VS_SPEECH_API_KEY（录音文件识别 volc.seedasr.auc）**不是同一个资源**，需在控制台开通。
RESOURCE_ID: Final[str] = "volc.seedasr.sauc.duration"

# 我们上行的是裸 PCM（Demo 是把整段 wav 文件切片发的，所以它写 "wav"）。
# 协议正文：format 支持 pcm/wav/ogg/mp3，且 pcm 与 wav 内部音频流必须是 pcm_s16le。
AUDIO_FORMAT: Final[str] = "pcm"
FRAME_MS: Final[int] = 200           # 双向流式单包 200ms 性能最优（md_1354869 简介第 3 条）
BYTES_PER_MS: Final[int] = SAMPLE_RATE * BITS // 8 // 1000   # 32 B/ms
FRAME_BYTES: Final[int] = BYTES_PER_MS * FRAME_MS            # 6400 B/包
MAX_WS_MSG_BYTES: Final[int] = 4 * 1024**2
OPEN_TIMEOUT_SEC: Final[float] = 10.0
FINAL_WAIT_SEC: Final[float] = 8.0   # 发了末帧后等服务端最终结果的等待上限

# 流式错误码（流式独有的一套，别与 asr_calls 的 45000005/45000006 混用）
CODE_OK: Final[int] = 20000000
REALTIME_STATUS_EXPLAIN: Final[dict[int, str]] = {
    CODE_OK: "成功",
    45000001: "请求参数无效（缺少必需字段或字段值非法）",
    45000002: "空音频（没收到有效音频数据）",
    45000081: "等包超时（上行断流，服务端等下一包等超时了）",
    45000151: "音频格式不正确（必须是 16k / 16bit / 单声道 PCM）",
    55000031: "服务端繁忙（过载，稍后重试）",
}

AUTH_HINT: Final[str] = (
    "可能是这把 API Key 还没开通流式语音识别：请到火山控制台开通「豆包流式语音识别 2.0（小时版）」"
    f"（Resource-Id {RESOURCE_ID}）。注意录音文件识别的 Key 与流式识别不是同一个资源。"
)


def explain_code(code: int) -> str:
    """流式错误码 → 人话。未知码给出大区间判断，而不是干巴巴的「未知」。"""

    if code in REALTIME_STATUS_EXPLAIN:
        return REALTIME_STATUS_EXPLAIN[code]
    if 45000000 <= code < 46000000:
        return "请求侧错误（音频/参数不合协议）"
    if 55000000 <= code < 56000000:
        return "服务端侧错误（可稍后重试）"
    return "未知错误码"


def ms_of_bytes(n_bytes: int) -> int:
    """裸 PCM 字节数 → 毫秒（16k/16bit/mono 恒为 32 B/ms）。计费口径用这个算。"""

    return int(n_bytes) // BYTES_PER_MS


def _gzip(data: bytes) -> bytes:
    return gzip.compress(data)


def build_header(
    message_type: MessageType,
    flags: MsgFlags,
    *,
    serialization: Serialization = Serialization.JSON,
    compression: Compression = Compression.GZIP,
) -> bytes:
    """4 字节帧头：0x11 | (type<<4|flags) | (ser<<4|comp) | 0x00。

    第一个字节恒 0x11（version=V1、header_size=4）；第三个字节恒 0x11（JSON + GZIP）。
    协议正文的「audio only」示例写的是 no serialization，但官方 Demo 全程保持 JSON，
    这里跟 Demo —— 它才是跑通过的代码。
    """

    return bytes(
        (
            (ProtocolVersion.V1 << 4) | (HEADER_SIZE // 4),
            (int(message_type) << 4) | int(flags),
            (int(serialization) << 4) | int(compression),
            0x00,
        )
    )


def build_payload(*, uid: str = "voicescribe") -> dict[str, Any]:
    """full client request 的 JSON 体（字段与 Demo 一致，多一个 uid 供服务端过滤日志）。"""

    return {
        "user": {"uid": uid},
        "audio": {
            "format": AUDIO_FORMAT,
            "codec": "raw",
            "rate": SAMPLE_RATE,
            "bits": BITS,
            "channel": CHANNELS,
        },
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            # 不开二遍识别：录制中要的是低延迟直出；准确率交给录完后的文件转写（8 阶段流水线）。
            "enable_nonstream": False,
        },
    }


def build_full_client_request(seq: int, payload: dict[str, Any]) -> bytes:
    """header + >i seq + >I 压缩后长度 + gzip(JSON)。"""

    body = _gzip(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return build_header(MessageType.CLIENT_FULL_REQUEST, MsgFlags.POS_SEQUENCE) + struct.pack(
        ">i", seq
    ) + struct.pack(">I", len(body)) + body


def build_audio_frame(seq: int, pcm: bytes, *, is_last: bool = False) -> bytes:
    """header + >i seq + >I 压缩后长度 + gzip(PCM)。

    末帧（is_last）三处特殊：flags 改成 NEG_WITH_SEQUENCE（0b0011），
    seq 取负（不递增），这样服务端才知道「这是最后一包」并给出终态结果。
    """

    if is_last:
        header = build_header(MessageType.CLIENT_AUDIO_ONLY_REQUEST, MsgFlags.NEG_WITH_SEQUENCE)
        seq = -abs(seq)
    else:
        header = build_header(MessageType.CLIENT_AUDIO_ONLY_REQUEST, MsgFlags.POS_SEQUENCE)
    body = _gzip(pcm)
    return header + struct.pack(">i", seq) + struct.pack(">I", len(body)) + body


@dataclass
class RealtimeEvent:
    """一帧下行数据的解析结果。纯数据，便于单测逐字段断言。"""

    message_type: int
    flags: int = 0
    serialization: int = 0
    compression: int = 0
    payload_sequence: int | None = None
    event: int | None = None
    is_last_package: bool = False
    code: int = 0
    payload_size: int = 0
    data: dict[str, Any] | None = None
    raw_size: int = 0

    @property
    def text(self) -> str:
        """整段音频的识别文本（服务端每次给的是全量，不是增量）。"""

        result = (self.data or {}).get("result")
        if not isinstance(result, dict):
            return ""
        return str(result.get("text") or "")

    @property
    def utterances(self) -> list[dict[str, Any]]:
        result = (self.data or {}).get("result")
        if not isinstance(result, dict):
            return []
        items = result.get("utterances")
        return [u for u in items if isinstance(u, dict)] if isinstance(items, list) else []

    @property
    def definite_text(self) -> str:
        """已定型分句（definite=true）拼起来 —— 前端拿它当「不会变的正文」。"""

        return "".join(str(u.get("text") or "") for u in self.utterances if u.get("definite"))

    @property
    def duration_ms(self) -> int:
        info = (self.data or {}).get("audio_info")
        if isinstance(info, dict):
            try:
                return int(info.get("duration") or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    def to_client(self) -> dict[str, Any]:
        """转发给浏览器的最小结构（少传冗余字段，一帧几 KB 也别浪费带宽）。"""

        return {
            "type": "final" if self.is_last_package else "partial",
            "text": self.text,
            "definite_text": self.definite_text,
            "duration_ms": self.duration_ms,
            "utterances": [
                {
                    "text": str(u.get("text") or ""),
                    "start_time": int(u.get("start_time") or 0),
                    "end_time": int(u.get("end_time") or 0),
                    "definite": bool(u.get("definite")),
                }
                for u in self.utterances
            ],
        }


def parse_frame(msg: bytes) -> RealtimeEvent:
    """下行帧 → RealtimeEvent（严格照 Demo 的 parse_response，额外做长度防御）。

    Demo 直接 msg[0]/msg[1]/payload[:4]，遇到截断帧就 IndexError；这里显式判长，
    坏帧报「响应帧不完整」而不是抛一个没人看得懂的报错。
    """

    if len(msg) < HEADER_SIZE:
        raise RealtimeFailed(f"响应帧不完整（{len(msg)} 字节）", detail={"raw_size": len(msg)})

    header_size = msg[0] & 0x0F
    message_type = msg[1] >> 4
    flags = msg[1] & 0x0F
    serialization = msg[2] >> 4
    compression = msg[2] & 0x0F

    head_bytes = header_size * 4
    if header_size <= 0 or head_bytes > len(msg):
        raise RealtimeFailed(f"响应帧头长度非法（header_size={header_size}）")
    payload = msg[head_bytes:]

    ev = RealtimeEvent(
        message_type=message_type,
        flags=flags,
        serialization=serialization,
        compression=compression,
        raw_size=len(msg),
    )

    def take(n: int) -> bytes:
        nonlocal payload
        if len(payload) < n:
            raise RealtimeFailed("响应帧不完整（字段被截断）")
        chunk, payload = payload[:n], payload[n:]
        return chunk

    if flags & 0x01:
        ev.payload_sequence = struct.unpack(">i", take(4))[0]
    if flags & 0x02:
        ev.is_last_package = True
    if flags & 0x04:
        ev.event = struct.unpack(">i", take(4))[0]

    if message_type == MessageType.SERVER_FULL_RESPONSE:
        ev.payload_size = struct.unpack(">I", take(4))[0]
    elif message_type == MessageType.SERVER_ERROR_RESPONSE:
        ev.code = struct.unpack(">i", take(4))[0]
        ev.payload_size = struct.unpack(">I", take(4))[0]

    if not payload:
        return ev

    if compression == Compression.GZIP:
        try:
            payload = gzip.decompress(payload)
        except OSError:
            # 解压失败不算致命：保留头部信息（错误帧的 code 在上面已经拿到了）
            log.warning("流式响应解压失败 size=%d", ev.raw_size)
            return ev
    try:
        if serialization == Serialization.JSON:
            parsed = json.loads(payload.decode("utf-8"))
            if isinstance(parsed, dict):
                ev.data = parsed
                # 2.0 的失败也可能藏在完整响应体里（不只错误帧）：code 非 0 就是失败。
                inner = parsed.get("code")
                if ev.code == 0 and isinstance(inner, int) and inner != CODE_OK:
                    ev.code = inner
    except (UnicodeDecodeError, json.JSONDecodeError):
        log.warning("流式响应解析失败 size=%d", ev.raw_size)
    return ev


# 连接工厂：url + headers → 可 await 的连接对象（有 send/recv/close）。
# 默认实现是真火山；单测注入假连接器（《06》T-181：绝不连真火山）。
ConnFactory = Callable[[str, dict[str, str]], Any]


def _default_connect(url: str, headers: dict[str, str]) -> Any:
    """websockets 17.x 的接口：additional_headers（不是 extra_headers）、send（不是 send_bytes）。

    proxy=None 是刻意的：默认值会读系统代理环境变量，本机挂着代理时握手会莫名其妙失败
    （实测踩过）。这里直连，出问题时错误信息才落在「网络/鉴权」这条线上，好排查。
    """

    import websockets

    return websockets.connect(
        url,
        additional_headers=headers,
        open_timeout=OPEN_TIMEOUT_SEC,
        close_timeout=3,
        ping_interval=20,
        max_size=MAX_WS_MSG_BYTES,
        proxy=None,
    )


def auth_headers(api_key: str, *, connect_id: str | None = None) -> dict[str, str]:
    """握手请求头 5 项（Demo 原样）。X-Api-Sequence 是固定值 -1，不是序号。"""

    cid = connect_id or str(uuid.uuid4())
    return {
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": RESOURCE_ID,
        "X-Api-Request-Id": cid,
        "X-Api-Connect-Id": cid,
        "X-Api-Sequence": "-1",
    }


@dataclass
class _Sent:
    bytes: int = 0
    frames: int = 0
    finish_sent: bool = False


@dataclass
class RealtimeAsrSession:
    """一次实时识别的完整生命周期：open → push* → finish → close。

    事件流（events()）在收到末帧响应或错误帧后**自行结束** —— 调用方不用自己判断终态，
    也不会因为忘记 break 而挂着等一个永远不来的包。
    """

    settings: Settings
    url: str = DEFAULT_URL
    connect: ConnFactory | None = None
    frame_bytes: int = FRAME_BYTES
    _conn: Any = None
    _buf: bytearray = field(default_factory=bytearray)
    _seq: int = 1                    # Demo：seq 从 1 开始，full request 用掉 1，音频从 2 起
    _sent: _Sent = field(default_factory=_Sent)
    _queue: asyncio.Queue[RealtimeEvent | None] = field(default_factory=asyncio.Queue)
    _reader: asyncio.Task[None] | None = None
    _error: RealtimeFailed | None = None
    last_code: int = 0               # 服务端最后一次给的状态码（记进 asr_calls.status_code）
    logid: str = ""                  # X-Tt-Logid，排障用
    last_event: RealtimeEvent | None = None   # 最后一帧（终稿），供收尾时取用

    # ---------- 对外只读状态 ----------
    @property
    def sent_bytes(self) -> int:
        return self._sent.bytes

    @property
    def sent_ms(self) -> int:
        """已经上行给云端的音频时长（计费口径，不含未发出去的缓冲）。"""

        return ms_of_bytes(self._sent.bytes)

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    # ---------- 生命周期 ----------
    async def open(self) -> None:
        """握手 + 发 full client request。失败一律抛 RealtimeFailed（带人话）。"""

        if not self.settings.speech_api_key:
            raise RealtimeFailed("服务端未配置 VS_SPEECH_API_KEY，无法使用实时转写")
        factory = self.connect or _default_connect
        headers = auth_headers(self.settings.speech_api_key)
        try:
            self._conn = await factory(self.url, headers)
        except Exception as exc:
            raise self._conn_error(exc) from exc
        self.logid = _logid_of(self._conn)
        try:
            await self._conn.send(build_full_client_request(self._seq, build_payload()))
        except Exception as exc:
            await self.close()
            raise RealtimeFailed(f"实时转写上行失败：{type(exc).__name__}", detail={}) from exc
        self._seq += 1
        self._reader = asyncio.create_task(self._read_loop(), name="vs-realtime-reader")
        log.info("流式识别已连接 url=%s request_id=%s", self.url, headers["X-Api-Request-Id"])

    def _conn_error(self, exc: Exception) -> RealtimeFailed:
        """握手异常 → 人话。401/403（或 websockets 的 InvalidStatus）几乎都是没开通资源。"""

        name = type(exc).__name__
        text = str(exc)
        if name == "InvalidStatus" or "401" in text or "403" in text:
            return RealtimeFailed(f"语音服务拒绝握手：{AUTH_HINT}")
        if "Timeout" in name or "timeout" in text.lower():
            return RealtimeFailed("连接语音服务超时（检查网络或代理设置）")
        if "proxy" in text.lower():
            return RealtimeFailed("连接语音服务被代理拦截（本机代理不走白名单），请关掉代理后重试")
        return RealtimeFailed(f"连接语音服务失败：{name}")

    async def push(self, pcm: bytes) -> None:
        """塞入裸 PCM（16k/16bit/mono）。攒够一帧（200ms）就发一帧。"""

        if not self.is_open or self._sent.finish_sent:
            return
        self._buf.extend(pcm)
        while len(self._buf) >= self.frame_bytes:
            frame = bytes(self._buf[: self.frame_bytes])
            del self._buf[: self.frame_bytes]
            await self._send_audio(frame, is_last=False)

    async def finish(self) -> None:
        """发末帧（把不足一帧的尾巴一并带上）。重复调用无副作用。"""

        if not self.is_open or self._sent.finish_sent:
            return
        tail = bytes(self._buf)
        self._buf.clear()
        await self._send_audio(tail, is_last=True)

    async def _send_audio(self, pcm: bytes, *, is_last: bool) -> None:
        frame = build_audio_frame(self._seq, pcm, is_last=is_last)
        try:
            await self._conn.send(frame)
        except Exception as exc:
            raise RealtimeFailed(f"实时转写上行中断：{type(exc).__name__}") from exc
        self._sent.bytes += len(pcm)
        self._sent.frames += 1
        if is_last:
            self._sent.finish_sent = True
        else:
            self._seq += 1

    async def events(self) -> AsyncIterator[RealtimeEvent]:
        """下行事件流。收到末帧响应/错误帧后结束（错误帧会抛 RealtimeFailed）。"""

        while True:
            ev = await self._queue.get()
            if ev is None:
                if self._error is not None:
                    raise self._error
                return
            if ev.message_type == MessageType.SERVER_ERROR_RESPONSE or ev.code not in (0, CODE_OK):
                err = self._error or RealtimeFailed(
                    f"实时识别失败（状态码 {ev.code}）：{explain_code(ev.code)}",
                    detail={"status_code": str(ev.code)},
                )
                self._error = err
                raise err
            yield ev
            if ev.is_last_package:
                return

    async def _read_loop(self) -> None:
        """收包 → 解析 → 入队。任何断开都翻译成事件流上的终态。"""

        try:
            while True:
                try:
                    msg = await self._conn.recv()
                except Exception as exc:
                    # 正常收敛（末帧已收到、我们自己关的连接）不算错误
                    if not self._sent.finish_sent or self._error is not None:
                        self._error = self._error or RealtimeFailed(
                            f"实时转写下行中断：{type(exc).__name__}"
                        )
                    return
                if isinstance(msg, str):
                    continue  # 协议只走二进制帧；文本帧直接忽略（不猜）
                try:
                    ev = parse_frame(msg)
                except RealtimeFailed as exc:
                    self._error = exc
                    return
                if ev.message_type == MessageType.SERVER_ERROR_RESPONSE:
                    self.last_code = ev.code
                elif ev.code in (0, CODE_OK):
                    self.last_code = CODE_OK
                if ev.is_last_package or ev.message_type == MessageType.SERVER_ERROR_RESPONSE:
                    self.last_event = ev
                    await self._queue.put(ev)
                    await self._queue.put(None)
                    return
                self.last_event = ev
                await self._queue.put(ev)
        except asyncio.CancelledError:
            raise

    async def wait_reader(self, timeout: float = FINAL_WAIT_SEC) -> bool:
        """等收包任务自然收敛（末帧响应已到 / 出错 / 超时）。返回是否收敛。

        调用方（ws 路由）已经把 events() 的产出转发给浏览器，这里只是等它跑完 ——
        收尾超时不算失败：已经上屏的文字就是用户看到的结果。
        """

        if self._reader is None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(self._reader), timeout=timeout)
        except TimeoutError:
            log.warning("流式识别收尾超时 %.0fs，按已收到的结果收尾", timeout)
            return False
        except RealtimeFailed:
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("流式识别收尾异常", exc_info=True)
            return True
        return True

    async def close(self) -> None:
        """关连接 + 停收包任务。幂等，可以放在 finally 里放心调。"""

        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                log.debug("关闭流式连接时出错（忽略）", exc_info=True)
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        self._reader = None
        if self._queue.empty():
            await self._queue.put(None)


def _logid_of(conn: Any) -> str:
    """取握手响应头 X-Tt-Logid（排障要它）。拿不到就算了，不影响功能。

    两个来源都要看：真 websockets 连接放在 response.headers（Headers 是 Mapping，
    不是 dict），而单测的假连接用 response_headers。只认后者的话线上永远取不到 logid,
    而真出问题时找火山排查恰恰要这个 id。
    """

    candidates = [getattr(conn, "response_headers", None)]
    response = getattr(conn, "response", None)
    if response is not None:
        candidates.append(getattr(response, "headers", None))
    for headers in candidates:
        if not isinstance(headers, Mapping):
            continue
        for key, val in headers.items():
            if str(key).lower() == "x-tt-logid":
                return str(val)
    return ""
