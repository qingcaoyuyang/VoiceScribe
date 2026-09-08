"""应用级共享状态（进程内单例，随 FastAPI lifespan 创建/销毁）。

放这里的东西：Settings（可被 settings 表在线覆盖）、事件总线、编排器、声纹提取器。
N6/H7：全部在同进程内，不新增端口、不新增常驻服务。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from src.config import Settings, apply_db_overrides
from src.logging_setup import get_logger
from src.pipeline.events import EventBus
from src.storage import db

log = get_logger(__name__)


class AppState:
    """编排器与提取器的持有者。orchestrator 延迟导入以避免循环依赖。"""

    def __init__(self, settings: Settings, log_file: Path | None = None) -> None:
        self._settings = settings
        self.log_file = log_file
        self.bus = EventBus()
        self._extractor: Any = None
        self._orchestrator: Any = None
        self._tasks: list[asyncio.Task[None]] = []

    # ---------- Settings（settings 表 > .env > 默认）----------
    @property
    def settings(self) -> Settings:
        return self._settings

    def reload_settings(self) -> Settings:
        """从 settings 表拉取在线调参，覆盖 .env（阈值改动重启不丢）。"""

        try:
            rows = {
                str(r["key"]): str(r["value"]) for r in db.query("SELECT key,value FROM settings")
            }
        except Exception:
            rows = {}
        self._settings = apply_db_overrides(self._settings, rows)
        return self._settings

    # ---------- 声纹提取器（惰性单例，模型加载实测 0.21s）----------
    @property
    def extractor(self) -> Any:
        if self._extractor is None:
            from src.voice.extractor import EmbeddingExtractor

            self._extractor = EmbeddingExtractor(self._settings.model_path)
        return self._extractor

    # ---------- 编排器 ----------
    @property
    def orchestrator(self) -> Any:
        if self._orchestrator is None:
            from src.pipeline.orchestrator import TaskOrchestrator

            self._orchestrator = TaskOrchestrator(self._settings, self.bus, self)
        return self._orchestrator

    async def start(self) -> None:
        """启动编排器消费循环（max_concurrent_tasks 个 worker，默认 1 = 串行）。"""

        self.reload_settings()
        orch = self.orchestrator
        n = max(1, self._settings.max_concurrent_tasks)
        for i in range(n):
            self._tasks.append(asyncio.create_task(orch.run(), name=f"vs-worker-{i}"))
        log.info("编排器启动 workers=%d", n)

    async def stop(self) -> None:
        orch = self._orchestrator
        if orch is not None:
            await orch.shutdown()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
