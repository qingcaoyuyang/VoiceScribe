"""应用级共享状态（进程内单例，随 FastAPI lifespan 创建/销毁）。

放这里的东西：Settings（可被 settings 表在线覆盖）、事件总线、编排器、声纹提取器。
N6/H7：全部在同进程内，不新增端口、不新增常驻服务。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from src.config import ConfigError, Settings, apply_db_overrides
from src.logging_setup import get_logger
from src.pipeline.events import EventBus
from src.storage import db, repo_projects, repo_speakers
from src.util.crypto import get_box

log = get_logger(__name__)


# ---------------- 进程内当前 AppState（给「没有请求上下文」的后台钩子用）----------------
# 为什么要有它：标注接口把工程刷成「已定稿」时（routes_*._refresh_status）要顺带排一次
# 画像刷新，而那个函数拿不到 Request。lifespan 启动时写入、停止时清空；测试里没起 app
# 时它是 None，钩子安静跳过 —— 「拿不到状态」不该让任何主流程失败。
_CURRENT: AppState | None = None


def set_current(st: AppState | None) -> None:
    global _CURRENT
    _CURRENT = st


def current() -> AppState | None:
    return _CURRENT


class AppState:
    """编排器与提取器的持有者。orchestrator 延迟导入以避免循环依赖。"""

    def __init__(self, settings: Settings, log_file: Path | None = None) -> None:
        self._settings = settings
        self.log_file = log_file
        self.bus = EventBus()
        self._extractor: Any = None
        self._orchestrator: Any = None
        self._tasks: list[asyncio.Task[None]] = []
        self.crypto_ok = False
        self.crypto_error = ""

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
        try:
            self._settings = apply_db_overrides(self._settings, rows)
        except ConfigError as exc:
            # 库里存着互相冲突的在线参数（老版本允许保存的组合）时不能让进程起不来：
            # 保留上一次生效的 Settings，把冲突的那组参数当作没写，用户可在设置页改回来。
            log.warning("settings 表覆盖参数非法，本次覆盖已忽略：%s", exc)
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
        # S6 T-161：注入声纹加密盒（与 API Key 同一把主密钥）。没有密钥文件也会自动生成，
        # 因此这一步不阻塞启动；真要解密老库却拿不到钥匙时，读向量处会明确报错而不是静默出错。
        try:
            repo_speakers.set_secret_box(
                get_box(self._settings.data_dir), required=True
            )
            self.crypto_ok = True
            self.crypto_error = ""
        except Exception as exc:
            repo_speakers.set_secret_box(None, required=True)
            self.crypto_ok = False
            self.crypto_error = str(exc)
            log.warning(
                "主密钥初始化失败：禁止新增/更新加密资产，仅允许只读浏览", exc_info=True
            )
        else:
            # T-161：老库的明文向量在这里一次性补加密（失败不阻塞启动 —— 读时按魔数识别，
            # 明文行照样能用，只是脚本验不到「0 命中」）。
            try:
                n = repo_speakers.encrypt_legacy()
                if n:
                    log.info("存量声纹向量补加密：%d 行", n)
            except Exception:
                log.warning("存量声纹向量补加密失败（本次按明文继续）", exc_info=True)
        orch = self.orchestrator
        # S5 T-151：上次进程遗留 running 任务 → 标 interrupted 并自动续跑
        await self._resume_interrupted(orch)
        n = max(1, self._settings.max_concurrent_tasks)
        for i in range(n):
            self._tasks.append(asyncio.create_task(orch.run(), name=f"vs-worker-{i}"))
        log.info("编排器启动 workers=%d", n)

    async def _resume_interrupted(self, orch: Any) -> None:
        """启动恢复：把中断的任务重新排队（断点续跑，不重复付费）。"""

        try:
            recon = repo_projects.reconcile_interrupted()
        except Exception:
            log.warning("启动对账失败", exc_info=True)
            return
        rows = recon.get("rows") or []
        if not rows:
            return
        log.warning(
            "启动对账：%d 个任务上次被中断，已自动重新入队续跑（工程 %d 个）",
            recon["tasks"], recon["projects"],
        )
        for r in rows:
            try:
                await orch.enqueue(
                    str(r["project_id"]),
                    from_stage=max(1, int(r["stage"] or 1)),
                    kind=str(r["kind"] or "pipeline"),
                    ref_id=r["ref_id"],
                    asr_task_id=r["asr_task_id"],
                    tos_key=r["tos_key"],
                )
            except Exception:
                log.warning("续跑入队失败 project=%s", r.get("project_id"), exc_info=True)

    async def stop(self) -> None:
        orch = self._orchestrator
        if orch is not None:
            await orch.shutdown()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ---------- 后台协程（fire-and-forget）----------
    def spawn(self, coro: Any) -> None:
        """把一个后台协程挂到当前事件循环上，不阻塞调用方。

        画像刷新这类「顺带做的事」绝不能让主接口等它、更不能把它带崩：所以这里持有任务
        引用（避免被 GC 提前回收），并在结束时吞掉异常、只记日志。
        """

        async def _guard() -> None:
            try:
                await coro
            except Exception:
                log.warning("后台任务失败（不影响主流程）", exc_info=True)

        try:
            task = asyncio.get_running_loop().create_task(_guard())
        except RuntimeError:          # 没有事件循环（同步上下文）：放弃，主流程照常
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return
        self._tasks.append(task)

        def _drop(t: asyncio.Task[None]) -> None:
            if t in self._tasks:
                self._tasks.remove(t)

        task.add_done_callback(_drop)
