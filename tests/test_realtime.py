"""S8b 实时转写（《06》T-181）：帧编解码 + 会话收敛 + WS 路由。**绝不连真火山**。

三层验证，对应三处最容易出错、且线上出错最难查的地方：
  1) **字节层**：帧头/序号/gzip 与官方双向流 Demo 逐字节对齐 —— 差一个 bit，服务端
     只会回「请求参数无效」，看不出是哪儿错了；
  2) **会话层**：攒包、末帧取负、错误帧抛出、事件流自行收敛（注入假连接器，零网络）；
  3) **路由层**：浏览器上行裸 PCM、下行 JSON 事件、断开/错误都要有终态，
     并且**有上行就记账**（asr_calls 是「花了多少钱」的唯一凭据）。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import struct
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.api import routes_realtime
from src.cloud import realtime_client as rt
from src.config import Settings
from src.pipeline.errors import RealtimeFailed
from src.storage import db, repo_projects

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"

FAKE_KEY = "1111aaaa-2222-bbbb-3333-cccc4444dddd"


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key=FAKE_KEY,
        tos_ak="AKLTaaaa1111bbbb2222cccc3333dddd4444eeee",
        tos_sk="fake-secret-access-key-value-000000",
        tos_bucket="test-bucket",
    )


# ---------------- 假服务端（T-181：不连真火山） ----------------


def server_frame(payload: dict[str, Any] | None, *, seq: int | None, last: bool = False,
                 code: int | None = None) -> bytes:
    """合成一帧下行数据。code 非空即错误帧（先 >i code 再 >I size）。"""

    if code is None:
        flags = rt.MsgFlags.NEG_WITH_SEQUENCE if last else (
            rt.MsgFlags.POS_SEQUENCE if seq is not None else rt.MsgFlags.NO_SEQUENCE
        )
        head = rt.build_header(rt.MessageType.SERVER_FULL_RESPONSE, flags)
    else:
        head = rt.build_header(rt.MessageType.SERVER_ERROR_RESPONSE, rt.MsgFlags.NO_SEQUENCE)
    body = gzip.compress(json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"))
    out = head
    if code is None:
        if seq is not None:
            out += struct.pack(">i", -abs(seq) if last else seq)
    else:
        out += struct.pack(">i", code)
    out += struct.pack(">I", len(body)) + body
    return out


def result_payload(text: str, *, definite: bool) -> dict[str, Any]:
    return {
        "code": rt.CODE_OK,
        "result": {
            "text": text,
            "utterances": [{
                "text": text, "start_time": 0, "end_time": 1200, "definite": definite,
            }],
        },
        "audio_info": {"duration": 1200},
    }


class FakeServer:
    """假连接：send 记录上行帧并在收到末帧时回终稿；recv 从队列取。"""

    def __init__(self, *, fail_code: int | None = None, echo_partial: bool = True) -> None:
        self.sent: list[bytes] = []
        self.inbox: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False
        self.fail_code = fail_code
        self.echo_partial = echo_partial
        self.response_headers: dict[str, str] = {"X-Tt-Logid": "logid-0001"}

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        message_type = data[1] >> 4
        flags = data[1] & 0x0F
        if message_type != rt.MessageType.CLIENT_AUDIO_ONLY_REQUEST:
            return
        if self.fail_code is not None:
            self.inbox.put_nowait(server_frame({"message": "boom"}, seq=None, code=self.fail_code))
            return
        if flags == rt.MsgFlags.NEG_WITH_SEQUENCE:
            self.inbox.put_nowait(server_frame(result_payload("今天开会", definite=True), seq=4, last=True))
        elif self.echo_partial:
            self.inbox.put_nowait(server_frame(result_payload("今天开", definite=False), seq=2))

    async def recv(self) -> bytes | None:
        return await self.inbox.get()

    async def close(self) -> None:
        self.closed = True


def _pcm(ms: int) -> bytes:
    """16k/16bit/mono 的裸 PCM：1ms = 32 字节 = 16 个 2 字节样本。"""

    return b"\x01\x00" * (rt.BYTES_PER_MS * ms // 2)


# ---------------- ① 字节层 ----------------


def test_header_bytes_match_demo() -> None:
    """三个字节恒定位：version=V1/header_size=4、JSON+GZIP、末字节 0。"""

    head = rt.build_header(rt.MessageType.CLIENT_AUDIO_ONLY_REQUEST, rt.MsgFlags.POS_SEQUENCE)
    assert head == bytes((0x11, 0x21, 0x11, 0x00))
    assert rt.build_header(rt.MessageType.CLIENT_FULL_REQUEST, rt.MsgFlags.POS_SEQUENCE)[1] == 0x11
    assert rt.build_header(
        rt.MessageType.CLIENT_AUDIO_ONLY_REQUEST, rt.MsgFlags.NEG_WITH_SEQUENCE
    )[1] == 0x23


def test_full_client_request_layout() -> None:
    """header + >i seq + >I len + gzip(JSON)，且 JSON 体字段与协议正文一致。"""

    frame = rt.build_full_client_request(1, rt.build_payload(uid="u1"))
    assert frame[:4] == bytes((0x11, 0x11, 0x11, 0x00))
    seq = struct.unpack(">i", frame[4:8])[0]
    size = struct.unpack(">I", frame[8:12])[0]
    assert seq == 1
    assert size == len(frame) - 12
    body = json.loads(gzip.decompress(frame[12:]).decode("utf-8"))
    assert body["user"]["uid"] == "u1"
    assert body["audio"] == {
        "format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1,
    }
    assert body["request"]["model_name"] == "bigmodel"
    assert body["request"]["show_utterances"] is True


def test_audio_frame_last_one_negates_sequence() -> None:
    """末帧：flags=0b0011（末包位 + 带序号）且序号取负 —— 传错服务端会一直等下一包。"""

    normal = rt.build_audio_frame(2, b"\x00" * 64)
    assert normal[:4] == bytes((0x11, 0x21, 0x11, 0x00))
    assert struct.unpack(">i", normal[4:8])[0] == 2

    last = rt.build_audio_frame(3, b"\x00" * 64, is_last=True)
    assert last[:4] == bytes((0x11, 0x23, 0x11, 0x00))
    assert struct.unpack(">i", last[4:8])[0] == -3


def test_parse_frame_roundtrip() -> None:
    ev = rt.parse_frame(server_frame(result_payload("甲乙丙", definite=True), seq=7, last=True))
    assert ev.message_type == rt.MessageType.SERVER_FULL_RESPONSE
    assert ev.payload_sequence == -7
    assert ev.is_last_package is True
    # 成功响应体里 code=20000000 时不算「错误码」，ev.code 保持 0（0 与 CODE_OK 都不视为失败）
    assert ev.code == 0
    assert (ev.data or {})["code"] == rt.CODE_OK
    assert ev.text == "甲乙丙"
    assert ev.definite_text == "甲乙丙"
    assert ev.duration_ms == 1200
    client = ev.to_client()
    assert client["type"] == "final"
    assert client["utterances"][0]["definite"] is True


def test_parse_frame_error_code() -> None:
    """错误帧：先读 >i code 再读 >I size；code 不同也要能报出人话。"""

    ev = rt.parse_frame(server_frame({"message": "bad"}, seq=None, code=45000151))
    assert ev.message_type == rt.MessageType.SERVER_ERROR_RESPONSE
    assert ev.code == 45000151
    assert "16k" in rt.explain_code(45000151)
    assert rt.explain_code(45999999) == "请求侧错误（音频/参数不合协议）"
    assert rt.explain_code(55999999) == "服务端侧错误（可稍后重试）"
    assert rt.explain_code(1) == "未知错误码"


def test_parse_frame_rejects_truncated_and_takes_inner_code() -> None:
    """截断帧要报人话，而不是 IndexError；失败码藏在响应体里也要认。"""

    with pytest.raises(RealtimeFailed):
        rt.parse_frame(b"\x11")
    with pytest.raises(RealtimeFailed):
        rt.parse_frame(bytes((0x11, 0x91, 0x11, 0x00)) + b"\x00" * 2)

    body = {"code": 45000002, "message": "空音频"}
    ev = rt.parse_frame(server_frame(body, seq=1))
    assert ev.code == 45000002  # header code=0，采纳响应体里的


def test_ms_of_bytes_and_auth_headers() -> None:
    assert rt.ms_of_bytes(6400) == 200
    assert rt.ms_of_bytes(0) == 0
    headers = rt.auth_headers("k-1")
    assert headers["X-Api-Key"] == "k-1"
    assert headers["X-Api-Resource-Id"] == rt.RESOURCE_ID
    assert headers["X-Api-Sequence"] == "-1"
    assert headers["X-Api-Connect-Id"] == headers["X-Api-Request-Id"]


# ---------------- ② 会话层 ----------------


def _session(server: FakeServer, settings: Settings) -> rt.RealtimeAsrSession:
    async def connect(url: str, headers: dict[str, str]) -> FakeServer:
        return server

    return rt.RealtimeAsrSession(settings=settings, connect=connect)


def test_session_streams_and_finalizes(test_settings: Settings) -> None:
    """攒够 200ms 才发一帧；末帧把尾巴一起带上；事件流收到终稿后自行结束。"""

    server = FakeServer()

    async def run() -> tuple[list[str], rt.RealtimeAsrSession]:
        session = _session(server, test_settings)
        await session.open()
        # full request 已发（不占音频序号的增量口径只体现在 _sent.frames 上）
        await session.push(_pcm(50))          # 不够一帧，留在缓冲里
        assert session.sent_bytes == 0
        await session.push(_pcm(200))         # 凑到 250ms → 发 1 帧（200ms），留 50ms
        assert session.sent_ms == 200
        await session.finish()                # 尾巴 50ms 作为末帧
        assert session.sent_ms == 250
        texts = [ev.text async for ev in session.events()]
        await session.wait_reader()
        await session.close()
        return texts, session

    texts, session = asyncio.run(run())
    assert texts == ["今天开", "今天开会"]
    assert session.last_code == rt.CODE_OK
    assert session.logid == "logid-0001"
    # 上行 4 帧：full request + 1 audio + 1 last（末帧自带序号，不额外 +1）
    assert len(server.sent) == 3
    assert server.sent[0][:4] == bytes((0x11, 0x11, 0x11, 0x00))
    assert struct.unpack(">i", server.sent[-1][4:8])[0] == -3
    assert server.closed is True


def test_session_raises_on_error_frame(test_settings: Settings) -> None:
    """错误帧 → events() 抛 RealtimeFailed，且带上服务端状态码。"""

    server = FakeServer(fail_code=45000002)

    async def run() -> RealtimeFailed:
        session = _session(server, test_settings)
        await session.open()
        await session.push(_pcm(200))
        with pytest.raises(RealtimeFailed) as ei:
            async for _ev in session.events():
                pass
        await session.close()
        return ei.value

    err = asyncio.run(run())
    assert err.detail.get("status_code") == "45000002"
    assert "空音频" in err.message


def test_session_open_without_key_raises(test_settings: Settings) -> None:
    """没配 Key 时在握手前就拦住，文案要指向 .env，而不是让用户等超时。"""

    bare = replace(test_settings, speech_api_key="")

    async def run() -> None:
        session = rt.RealtimeAsrSession(settings=bare)
        with pytest.raises(RealtimeFailed) as ei:
            await session.open()
        assert "VS_SPEECH_API_KEY" in ei.value.message

    asyncio.run(run())


def test_session_close_is_idempotent_and_ends_stream(test_settings: Settings) -> None:
    """没收到任何下行就关连接：events() 必须立刻结束（否则前端永远等在那里）。"""

    server = FakeServer(echo_partial=False)

    async def run() -> int:
        session = _session(server, test_settings)
        await session.open()
        await session.close()
        await session.close()
        n = 0
        async for _ev in session.events():
            n += 1
        return n

    assert asyncio.run(run()) == 0


def test_connection_errors_are_translated(test_settings: Settings) -> None:
    """握手异常翻译成人话：鉴权/超时/代理三条路径都要能看出来。"""

    session = rt.RealtimeAsrSession(settings=test_settings)
    assert "开通" in session._conn_error(Exception("server rejected WebSocket: 401")).message
    assert "超时" in session._conn_error(TimeoutError("timed out")).message
    assert "代理" in session._conn_error(Exception("proxy connect failed")).message
    assert "RuntimeError" in session._conn_error(RuntimeError("boom")).message


# ---------------- ③ 路由层 ----------------


@pytest.fixture
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """整机 client：假连接器 + 真库（临时目录），验证「上行 PCM → 事件 → 记账」全链路。"""

    server = FakeServer()

    async def connect(url: str, headers: dict[str, str]) -> FakeServer:
        return server

    monkeypatch.setattr(rt, "_default_connect", connect)
    from src.api.app import create_app

    db.close_thread_connection()
    with TestClient(create_app(_settings(tmp_path))) as c:
        yield c
    db.close_thread_connection()


def test_ws_realtime_end_to_end(app_client: TestClient) -> None:
    with app_client.websocket_connect("/ws/realtime") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["sample_rate"] == 16000
        assert ready["price_yuan_per_hour"] == 1.0
        assert "不出说话人名" in ready["note"]

        ws.send_bytes(_pcm(200))
        assert ws.receive_json()["type"] == "partial"

        ws.send_text(json.dumps({"type": "stop"}))
        seen = []
        while True:
            msg = ws.receive_json()
            seen.append(msg["type"])
            if msg["type"] == "closed":
                assert msg["sent_ms"] == 200
                assert msg["cost_yuan"] == round(200 / 3_600_000 * 1.0, 4)
                break
        assert "final" in seen

    rows = db.query("SELECT * FROM asr_calls")
    assert len(rows) == 1
    assert rows[0]["audio_dur_ms"] == 200
    assert rows[0]["asr_task_id"].startswith("realtime:")
    assert rows[0]["project_id"] is None


def test_ws_realtime_rejects_unknown_project(app_client: TestClient) -> None:
    """工程 id 不存在就别连上再说：握手阶段直接拒（1008），省一次往返。"""

    with pytest.raises(WebSocketDisconnect) as ei, app_client.websocket_connect(
        "/ws/realtime?project_id=nope"
    ) as ws:
        ws.receive_json()
    assert ei.value.code == 1008


def test_ws_realtime_records_cost_on_existing_project(
    app_client: TestClient, tmp_path: Path
) -> None:
    """带 ?project_id= 时费用挂到该工程（空工程也是合法目标）。"""

    pid = "p" + "0" * 31
    repo_projects.create_project(
        pid=pid, name="空", source_path=f"{pid}/pending", source_kind="empty",
        source_ext="", size_bytes=0,
    )
    repo_projects.set_status(pid, "empty")

    with app_client.websocket_connect(f"/ws/realtime?project_id={pid}") as ws:
        ws.receive_json()
        ws.send_bytes(_pcm(400))
        ws.receive_json()
        ws.send_text(json.dumps({"type": "stop"}))
        while True:
            if ws.receive_json()["type"] == "closed":
                break

    row = db.query_one("SELECT * FROM asr_calls WHERE project_id=?", (pid,))
    assert row is not None
    assert row["cost_yuan"] > 0


def test_ws_realtime_reports_server_error(app_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """服务端错误帧要送到浏览器（带 error_code），而不是静默断开。"""

    broken = FakeServer(fail_code=45000081)

    async def connect(url: str, headers: dict[str, str]) -> FakeServer:
        return broken

    monkeypatch.setattr(rt, "_default_connect", connect)
    with app_client.websocket_connect("/ws/realtime") as ws:
        ws.receive_json()
        ws.send_bytes(_pcm(200))
        msg = ws.receive_json()
        while msg["type"] not in ("error", "closed"):
            msg = ws.receive_json()
        assert msg["type"] == "error"
        assert msg["error_code"] == "REALTIME_FAILED"
        assert "等包超时" in msg["message"]


def _const_connect(conn: Any) -> Any:
    """把假连接塞进 _default_connect（它必须是 async 函数）。"""

    async def connect(url: str, headers: dict[str, str]) -> Any:
        return conn

    return connect


class _DeadOnAudioServer(FakeServer):
    """握手正常、只有音频上行断掉：模拟录制中途的网络抖动。"""

    async def send(self, data: bytes) -> None:
        if data[1] >> 4 == rt.MessageType.CLIENT_AUDIO_ONLY_REQUEST:
            raise ConnectionResetError("link down")
        self.sent.append(data)

    async def recv(self) -> bytes | None:
        raise ConnectionResetError("link down")


def test_ws_realtime_reports_upstream_failure(
    app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上行自己失败不能被当成「用户按停止」静默吞掉：既要报错，也要给终态 closed。

    回归点：以前 up_task 的异常没人取，失败被当成正常停止；而且收尾里 finish() 会再抛一次
    RealtimeFailed 把 handler 打穿，浏览器既收不到错误原因也收不到 closed（拿不到时长和费用）。
    """

    monkeypatch.setattr(rt, "_default_connect", _const_connect(_DeadOnAudioServer()))
    monkeypatch.setattr(routes_realtime, "DRAIN_SEC", 0.3)

    with app_client.websocket_connect("/ws/realtime") as ws:
        ws.receive_json()
        ws.send_bytes(_pcm(200))
        seen: list[str] = []
        while True:
            msg = ws.receive_json()
            seen.append(msg["type"])
            if msg["type"] == "closed":
                break

    assert seen[0] == "error", seen
    assert seen[-1] == "closed", seen


class _ErrorOnLastFrameServer(FakeServer):
    """收到末帧才回错误帧：错误在「用户已经按了停止」之后才到。"""

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        if data[1] >> 4 != rt.MessageType.CLIENT_AUDIO_ONLY_REQUEST:
            return
        if data[1] & 0x0F == rt.MsgFlags.NEG_WITH_SEQUENCE:
            self.inbox.put_nowait(server_frame({"message": "boom"}, seq=None, code=45000081))
        else:
            self.inbox.put_nowait(server_frame(result_payload("今天开", definite=False), seq=2))


def test_ws_realtime_survives_error_frame_during_drain(
    app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按停止之后云端才回错误帧：收尾不能被打穿，浏览器仍要拿到 closed。"""

    monkeypatch.setattr(rt, "_default_connect", _const_connect(_ErrorOnLastFrameServer()))
    monkeypatch.setattr(routes_realtime, "DRAIN_SEC", 0.5)

    with app_client.websocket_connect("/ws/realtime") as ws:
        ws.receive_json()
        ws.send_bytes(_pcm(200))
        assert ws.receive_json()["type"] == "partial"
        ws.send_text(json.dumps({"type": "stop"}))
        seen: list[str] = []
        while True:
            msg = ws.receive_json()
            seen.append(msg["type"])
            if msg["type"] == "closed":
                break

    assert "error" in seen, seen
    assert seen[-1] == "closed", seen
