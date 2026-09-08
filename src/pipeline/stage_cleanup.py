"""⑧ Cleanup：删除 TOS 云端中转副本（R8 隐私承诺，T-017/T-066）。

⚠️ 本阶段失败**不是致命错误**：逐字稿与声纹结果都已落地，
   云端副本删不掉只影响隐私承诺，可在设置页手动重试（/api/settings/tos-cleanup）。
   因此 TosCleanupFailed 在这里被捕获、记录、置 tos_cleaned=0，**不向上抛**。
   （《03》§3.9 该行「可否重试=是」，且备注「不影响结果」。）

幂等：tos_key 不存在（no-cloud / replay / 已删过）→ 直接 skipped。
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from src.constants import Stage
from src.logging_setup import get_logger
from src.pipeline.errors import TosCleanupFailed
from src.pipeline.events import make_event
from src.storage import repo_projects

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail：cleaned / skipped / reason。"""

    key = ctx.tos_key or _key_from_task(ctx.task_id)
    if ctx.no_cloud or not key:
        # 没有云端副本可删（--no-cloud / replay / embed-only / 上一轮已清理）
        repo_projects.update_project(ctx.project_id, tos_cleaned=True)
        log.info("无需清理云端副本 project=%s（no_cloud=%s key=%s）",
                 ctx.project_id, ctx.no_cloud, key or "-")
        return {"skipped": True, "cleaned": False, "reason": "no_cloud" if ctx.no_cloud else "no_key"}

    _emit(ctx, 0.2, {"deleting": True})
    from src.cloud.tos_client import TosClient  # 局部导入：H9 外网调用只在 cloud/*

    tos = TosClient(ctx.settings)
    try:
        await tos.delete(key)
        gone = not await tos.exists(key)  # 验收口径：删除后 head_object 必须 404
    except TosCleanupFailed as exc:
        log.warning("云端副本清理失败 project=%s：%s", ctx.project_id, exc.message)
        repo_projects.update_project(ctx.project_id, tos_cleaned=False)
        _emit(ctx, 1.0, {"cleaned": False, "message": exc.message})
        return {"cleaned": False, "tos_key": key, "message": exc.message}

    repo_projects.update_project(ctx.project_id, tos_cleaned=bool(gone))
    if not gone:
        log.warning("云端副本删除后仍可访问 project=%s key=%s", ctx.project_id, key)
    else:
        log.info("云端副本已删除并确认 project=%s key=%s", ctx.project_id, key)
    _emit(ctx, 1.0, {"cleaned": bool(gone)})
    return {"cleaned": bool(gone), "tos_key": key}


def _key_from_task(task_id: str) -> str | None:
    """断点续跑/重试时 ctx.tos_key 为空 → 从 tasks.tos_key 读（TC-010 的落库用途之一）。"""

    with contextlib.suppress(Exception):
        row = repo_projects.get_task(task_id)
        if row is not None and getattr(row, "tos_key", None):
            return str(row.tos_key)
    return None


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.CLEANUP, ratio, detail))
