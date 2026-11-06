"""任务进度快照、SSE 进度流、重试、取消（T-061~T-064，《03》§3.10）。

SSE 用 Last-Event-ID 续传（TC-063）：断线重连先拉 /progress 快照，再从断点补发。
重试走 orchestrator.retry（P-2：已归档则跳过 ①②③，绝不重复付费）。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from src.api.schemas import PendingCancelBody, ok, vs
from src.constants import TaskKind, TaskStatus
from src.logging_setup import get_logger
from src.pending_generation import cancel_pending_generation, pending_generation
from src.pipeline.errors import InvalidRequest, ProjectNotFound, TaskNotFound
from src.storage import repo_projects

log = get_logger(__name__)

router = APIRouter(tags=["tasks"])

# SSE 心跳间隔：避免代理/浏览器在长时间云端轮询时判定连接已死
HEARTBEAT_SEC = 15.0


@router.get("/api/projects/{pid}/progress")
async def get_progress(request: Request, pid: str) -> dict[str, Any]:
    """进度快照（前端重连首屏，TC-063）：当前任务 + 最后一条事件 + 队列长度。"""

    st = vs(request)
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    return ok(st.orchestrator.snapshot(pid))


@router.get("/api/tasks/active")
async def active_tasks(request: Request) -> dict[str, Any]:
    """全局任务坞：所有页面共用的一份运行中/刚结束任务快照。"""

    st = vs(request)
    kind_labels = {
        TaskKind.PIPELINE.value: "转写流水线",
        TaskKind.TRANSLATION.value: "双语翻译",
        TaskKind.NOTES.value: "会议纪要",
        TaskKind.PROFILE.value: "人物画像",
        TaskKind.RECHECK.value: "分离复核",
        TaskKind.CHAPTERS.value: "整理章节",
        TaskKind.KNOWLEDGE_INDEX.value: "同步云端索引",
    }
    items: list[dict[str, Any]] = []
    for board in repo_projects.active_tasks():
        view = st.orchestrator.task_view(board.task)
        target = board.project_name
        if board.task.kind == TaskKind.PROFILE.value and board.ref_name:
            target = board.ref_name
        elif board.task.kind == TaskKind.NOTES.value and board.note_version:
            target = f"纪要 v{board.note_version}"
        view.update({
            "project_name": board.project_name,
            "target_label": target,
            "kind_label": kind_labels.get(board.task.kind, board.task.kind),
            "duration_ms": board.task.duration_ms,
        })
        items.append(view)
    running = sum(1 for item in items if item["status"] == TaskStatus.RUNNING.value)
    return ok({
        "items": items,
        "running": running,
        "queue_size": st.orchestrator.snapshot_all()["queue_size"],
    })


@router.get("/api/tasks/pending")
async def get_pending_tasks(request: Request) -> dict[str, Any]:
    """待生成摘要：纯只读，用户确认前不创建任何付费作业。"""

    return ok(pending_generation(vs(request).settings))


@router.post("/api/tasks/pending/cancel")
async def cancel_pending_tasks(
    request: Request, body: PendingCancelBody
) -> dict[str, Any]:
    """取消当前待生成候选；只写取消指纹，不删业务数据、不触发计费。"""

    if not body.all and not body.keys:
        raise InvalidRequest("请至少选择一个待生成任务，或选择全部取消")
    return ok(cancel_pending_generation(
        vs(request).settings,
        keys=body.keys,
        cancel_all=body.all,
    ))


@router.get("/api/tasks/{tid}")
async def get_task(request: Request, tid: str) -> dict[str, Any]:
    """按任务 id 取状态；并发跑纪要/翻译时不能再靠「本工程最新任务」猜。"""

    row = repo_projects.get_task(tid)
    if row is None:
        raise TaskNotFound(f"任务不存在：{tid}")
    return ok(vs(request).orchestrator.task_view(row))


@router.get("/api/projects/{pid}/events")
async def stream_events(request: Request, pid: str) -> StreamingResponse:
    """SSE 进度流（TC-061/062/063）。Last-Event-ID 头 → 断点续传补发。"""

    st = vs(request)
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    last_id = request.headers.get("last-event-id")
    after = -1
    if last_id is not None:
        try:
            after = int(last_id)
        except ValueError:
            after = -1

    async def gen() -> Any:
        # 首帧发一个 retry 提示，告诉浏览器 EventSource 该带 Last-Event-ID 重连
        yield "retry: 3000\n\n"
        try:
            async for ev in st.bus.subscribe(pid, after_seq=after):
                if await request.is_disconnected():
                    break
                yield ev.to_sse()
                if ev.detail.get("done") or ev.detail.get("failed"):
                    # 终态后再发一个收尾注释帧，前端据此关闭连接
                    yield ": stream-end\n\n"
                    break
        except asyncio.CancelledError:  # 客户端断开
            raise
        except Exception as exc:
            log.warning("SSE 异常 project=%s：%s", pid, exc)
            yield "event: error\ndata: {\"message\": \"进度流中断\"}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/tasks/{tid}/retry")
async def retry_task(request: Request, tid: str) -> dict[str, Any]:
    """从失败阶段续跑（T-064：已归档则零付费）。"""

    st = vs(request)
    new_tid = await st.orchestrator.retry(tid)
    task = repo_projects.get_task(new_tid)
    return ok({
        "old_task_id": tid,
        "task_id": new_tid,
        "project_id": task.project_id if task else None,
        "stage": task.stage if task else None,
    })


@router.post("/api/tasks/{tid}/cancel")
async def cancel_task(request: Request, tid: str) -> dict[str, Any]:
    st = vs(request)
    row = repo_projects.get_task(tid)
    if row is None:
        raise TaskNotFound(f"任务不存在：{tid}")
    cancelled = await st.orchestrator.cancel(tid)
    cancellable = row.kind != TaskKind.TRANSLATION.value and row.status == "running"
    return ok({
        "task_id": tid,
        "cancelled": bool(cancelled),
        "cancellable": cancellable,
        "reason": (
            "翻译开始后不可取消，只能关闭双语展示"
            if row.kind == TaskKind.TRANSLATION.value
            else ""
        ),
    })
