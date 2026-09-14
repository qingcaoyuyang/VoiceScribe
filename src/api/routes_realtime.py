"""实时转写 WebSocket（S8b / 《06》T-178）。

浏览器 ──裸 PCM（16k/16bit/mono，200ms 一包）──> 本路由 ──> 火山流式识别
       <──逐帧增量文字（partial / definite）──────────

三条刻意的设计：
  1) H7：不新增端口。这是同一个 8787 上的一条 ``/ws/realtime``，与 SSE 进度流同一进程；
  2) 上行不做 JSON 信封：音频就是二进制帧，控制指令（``{"type":"stop"}``）用文本帧，
     一条连接的打开/关闭本身就表达了「开始/结束」，少一层解析就少一处出错点；
  3) 实时只出字、不出说话人名（《06》§2.4：流式侧 ssd 只有 200 维，认名留给工程流水线）。

计费：按**已上行**的音频时长算（``sent_ms``），1.0 元/小时，落 asr_calls（与文件转写同一张
付费审计表），这样「设置 → 成本」里两种识别加起来才是真实花销。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.cloud import realtime_client as rt
from src.constants import REALTIME_PRICE_YUAN_PER_HOUR, SAMPLE_RATE
from src.logging_setup import get_logger
from src.pipeline.errors import RealtimeFailed
from src.storage import repo_projects
from src.util.ids import new_id

log = get_logger(__name__)

router = APIRouter(tags=["realtime"])

# 上行收尾后等终稿的时长（与 realtime_client.FINAL_WAIT_SEC 同口径，这里也用它兜底）
DRAIN_SEC = rt.FINAL_WAIT_SEC + 2.0


def _cost_yuan(dur_ms: int) -> float:
    """已上行音频的应付金额。四舍五入到厘，避免浮点尾巴写进审计表。"""

    return round(dur_ms / 3_600_000 * REALTIME_PRICE_YUAN_PER_HOUR, 4)


async def _send(ws: WebSocket, payload: dict[str, Any]) -> bool:
    """发一帧 JSON；浏览器已断开就返回 False（不抛，调用方据此收尾）。"""

    try:
        await ws.send_text(json.dumps(payload, ensure_ascii=False))
        return True
    except (WebSocketDisconnect, RuntimeError):
        return False


async def _send_error(ws: WebSocket, exc: RealtimeFailed) -> None:
    await _send(ws, {
        "type": "error",
        "error_code": str(exc.error_code),
        "message": exc.message,
        "retryable": exc.retryable,
        "detail": exc.detail,
    })


def _task_error(task: asyncio.Task[Any] | None) -> BaseException | None:
    """取任务的异常；没跑完或已被取消都算「没有异常」。

    收尾时 wait_for 超时会取消下行任务，此时 task.exception() 会抛 CancelledError,
    那是收尾的正常路径，不是会话失败，所以这里统一挡掉。
    """

    if task is None or not task.done() or task.cancelled():
        return None
    return task.exception()


async def _pump_upstream(ws: WebSocket, session: rt.RealtimeAsrSession) -> str:
    """浏览器 → 会话。返回结束原因：``stop``（用户按停止）或 ``bye``（连接断了）。"""

    while True:
        try:
            msg = await ws.receive()
        except (WebSocketDisconnect, RuntimeError):
            return "bye"
        kind = msg.get("type")
        if kind == "websocket.disconnect":
            return "bye"
        chunk = msg.get("bytes")
        if chunk:
            await session.push(chunk)
            continue
        text = msg.get("text")
        if not text:
            continue
        try:
            cmd = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(cmd, dict) and cmd.get("type") == "stop":
            return "stop"


async def _pump_downstream(ws: WebSocket, session: rt.RealtimeAsrSession) -> None:
    """会话 → 浏览器。``events()`` 自己在末帧/错误帧后结束，这里不判终态。"""

    async for ev in session.events():
        if not await _send(ws, ev.to_client()):
            return


@router.websocket("/ws/realtime")
async def realtime_asr(ws: WebSocket) -> None:
    """麦克风实时转写（可选 ``?project_id=``，只用于把花销挂到工程上）。"""

    st = ws.app.state.vs
    pid = ws.query_params.get("project_id") or None
    if pid is not None and repo_projects.get_project(pid) is None:
        # 还没 accept：这里关掉会以 HTTP 403 结束握手，比连上再报错省一次往返
        await ws.close(code=1008, reason=f"工程不存在：{pid}")
        return
    await ws.accept()

    session = rt.RealtimeAsrSession(settings=st.settings)
    cid = new_id()
    rate = REALTIME_PRICE_YUAN_PER_HOUR
    up_task: asyncio.Task[str] | None = None
    down_task: asyncio.Task[None] | None = None
    try:
        try:
            await session.open()
        except RealtimeFailed as exc:
            log.warning("实时转写握手失败：%s", exc.message)
            await _send_error(ws, exc)
            return

        await _send(ws, {
            "type": "ready",
            "sample_rate": SAMPLE_RATE,
            "frame_ms": rt.FRAME_MS,
            "price_yuan_per_hour": rate,
            "note": "实时只出字，不出说话人名；存为工程后再统一认名",
        })
        log.info("实时转写开始 connect_id=%s project=%s", cid, pid)

        up_task = asyncio.create_task(_pump_upstream(ws, session), name="vs-realtime-up")
        down_task = asyncio.create_task(_pump_downstream(ws, session), name="vs-realtime-down")
        done, _pending = await asyncio.wait(
            {up_task, down_task}, return_when=asyncio.FIRST_COMPLETED
        )

        # 上行为什么结束分两种：正常（用户按停止 / 浏览器断开，返回 stop|bye），或者上行
        # 自己失败（网络抖动、等包超时）—— 后者 up_task 是带异常结束的。以前这里不看异常，
        # 失败会被当成「用户按停止」静默吞掉，浏览器只看到连接断掉、拿不到失败原因。
        up_error = _task_error(up_task)

        if down_task not in done:
            # 上行先结束：发末帧，把没定型的尾巴换成终稿再收尾。上行已失败时末帧多半也发不
            # 出去，这里失败不回滚，下面照常把原因报给浏览器。
            with contextlib.suppress(RealtimeFailed, WebSocketDisconnect, RuntimeError):
                await session.finish()
                await session.wait_reader()
            with contextlib.suppress(
                WebSocketDisconnect, RuntimeError, TimeoutError, RealtimeFailed
            ):
                await asyncio.wait_for(down_task, timeout=DRAIN_SEC)

        # 只报一条错：上行的失败通常才是这次中断的根因，下行的报错往往只是它的回声。
        reported = up_error or _task_error(down_task)
        if isinstance(reported, RealtimeFailed):
            await _send_error(ws, reported)
        elif isinstance(reported, Exception):
            log.warning("实时转写会话异常", exc_info=reported)
            await _send(ws, {
                "type": "error",
                "error_code": "REALTIME_FAILED",
                "message": "实时转写中断，请重试",
                "retryable": True,
            })

        await _send(ws, {
            "type": "closed",
            "sent_ms": session.sent_ms,
            "cost_yuan": _cost_yuan(session.sent_ms),
            "last_code": session.last_code,
        })
    finally:
        for task in (up_task, down_task):
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # 客户端断开后的收尾异常不该盖掉真正的失败原因
                log.debug("实时转写收尾时任务异常（忽略）", exc_info=True)
        await session.close()
        if session.sent_bytes > 0:
            # 有上行就记账（失败也要记：钱是真花了）。project_id 可空 —— 列表页起的录制
            # 还没建工程，费用只进总账。
            repo_projects.record_asr_call(
                cid=new_id(),
                project_id=pid,
                asr_task_id=f"realtime:{cid}",
                audio_dur_ms=session.sent_ms,
                cost_yuan=_cost_yuan(session.sent_ms),
                status_code=str(session.last_code or ""),
            )
            log.info(
                "实时转写结束 connect_id=%s 上行 %.1fs 费用 %.4f 元 code=%s",
                cid, session.sent_ms / 1000, _cost_yuan(session.sent_ms), session.last_code,
            )
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await ws.close()
