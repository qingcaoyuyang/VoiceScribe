"""任务编排器（《03》§3.6）。

asyncio 内嵌队列，不引入 Celery/Redis（N6/H7）。默认串行 1 个工程（C7）。
职责：状态机推进、阶段包装（计时/异常分类/进度映射/落盘）、断点续跑、取消。

⚠️ H10：本文件不直接写 SQL，DB 访问一律走 repo_*；阶段函数签名统一
   async def stage_X(ctx) -> StageResult，内部也不碰 DB（由编排器统一回写）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from src.config import Settings, apply_scene
from src.constants import (
    ASR_PRICE_YUAN_PER_HOUR,
    STAGE_CHAPTERS,
    STAGE_KNOWLEDGE_INDEX,
    STAGE_NOTES,
    STAGE_PROFILE,
    STAGE_RECHECK,
    STAGE_TRANSLATION,
    ProjectStatus,
    Stage,
    TaskKind,
    TaskStatus,
)
from src.logging_setup import get_logger
from src.pipeline import (
    stage_cleanup,
    stage_embed,
    stage_ingest,
    stage_match,
    stage_parse,
    stage_segment,
    stage_transcribe,
    stage_upload,
)
from src.pipeline.errors import PresignedUrlExpired, VoiceScribeError, classify
from src.pipeline.events import EventBus, make_event
from src.storage import files as files_mod
from src.storage import repo_projects, repo_utterances
from src.util.ids import new_id, now_sec, utc_ts_ms
from src.util.timefmt import fmt_duration_cn

log = get_logger(__name__)

STAGE_FUNCS: dict[int, Any] = {
    Stage.INGEST: stage_ingest.run,
    Stage.UPLOAD: stage_upload.run,
    Stage.TRANSCRIBE: stage_transcribe.run,
    Stage.PARSE: stage_parse.run,
    Stage.SEGMENT: stage_segment.run,
    Stage.EMBED: stage_embed.run,
    Stage.MATCH: stage_match.run,
    Stage.CLEANUP: stage_cleanup.run,
}


# T-152：阶段层退避（≠ asr_client 的传输层网络抖动重试）。只在「重跑当前阶段不额外花钱」时用。
STAGE_RETRY_DELAYS: tuple[float, ...] = (1.0, 4.0, 16.0)


@dataclass
class StageResult:
    """阶段产物（H10：阶段只返回数据，不写 DB）。"""

    ok: bool = True
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class TaskContext:
    """一次任务的全部上下文，阶段之间靠它传递产物。"""

    project_id: str
    task_id: str
    settings: Settings
    files: files_mod.ProjectFiles
    bus: EventBus
    audio_path: Any = None            # 时间轴基准音频（源文件，或派生 audio_play.*）
    audio_info: dict[str, Any] = field(default_factory=dict)
    tos_key: str | None = None
    audio_url: str | None = None
    asr_task_id: str | None = None
    payload: dict[str, Any] | None = None
    transcript: Any = None
    utterance_rows: list[Any] = field(default_factory=list)
    reused_archive: bool = False
    no_cloud: bool = False            # --no-cloud：跳过 ②③，要求 asr_raw.json 已存在
    scene: str = ""                    # 工程场景（T-116：样本入库时记录来源场景）
    cancelled: bool = False
    emitted_cost: float = 0.0
    app_state: Any = None             # AppState：复用已加载的声纹提取器单例（避免重复加载模型）
    on_progress: Callable[[int, float, dict[str, Any]], None] | None = None
    reported_ratio: float = 0.0       # 作业进度只前进；自动重试不能让百分比回退

    @property
    def duration_ms(self) -> int:
        return int(self.audio_info.get("duration_ms") or 0)

    def report(self, stage: int, ratio: float, detail: dict[str, Any] | None = None) -> None:
        """报告可落库的作业进度。

        编排器执行时走 `_emit()`，事件与 `tasks.progress` 同时更新；单测/CLI 裸跑
        没有编排器回调时仍发 SSE，保持原有可观察性。
        """

        payload = detail or {}
        # 纪要/画像的自动重试会从 prepare/map 重新走一遍。前端虽然会取最大值，
        # 但 tasks.progress 若回退，用户中途刷新页面就会看到百分比倒退。
        ratio = max(self.reported_ratio, min(1.0, max(0.0, float(ratio))))
        self.reported_ratio = ratio
        try:
            if self.on_progress is not None:
                self.on_progress(stage, ratio, payload)
                return
            self.bus.publish(make_event(self.project_id, self.task_id, stage, ratio, payload))
        except Exception as exc:
            # 进度是辅助信号，不能反过来拖垮一次已经付费的生成作业。
            log.warning("进度事件发送失败 task=%s：%s", self.task_id, exc)


def hydrate_resume_ctx(ctx: TaskContext, row: Any, proj: Any) -> None:
    """断点续跑（from_stage>1）时 ctx 是全新的，把两样东西补回来 —— 都不能省：

    * 音频元信息（duration_ms）：不补则 est_cost_yuan(0)=0 —— 真花了钱却记 ¥0，
      且 transcribe_progress 的 ETA 退化成「1 秒跑完」，进度条瞬间封顶 0.95。
    * 计费凭证（asr_task_id / tos_key）：不补则 ③ 的续查（query 免费）读不到
      request id，直接放弃并重新 submit —— 同一段音频付两次钱。
    """

    ctx.asr_task_id = row.asr_task_id
    ctx.tos_key = row.tos_key
    prev_detail = (ctx.files.read_stage(Stage.INGEST) or {}).get("detail")
    if isinstance(prev_detail, dict):
        ctx.audio_info = dict(prev_detail)
    audio = ctx.files.play_audio()
    if audio is not None and audio.exists():
        ctx.audio_path = audio
    if ctx.duration_ms <= 0 and getattr(proj, "duration_ms", None):
        ctx.audio_info["duration_ms"] = int(proj.duration_ms)
    log.info(
        "断点续跑补水 duration=%.1fs audio=%s asr_task_id=%s tos_key=%s",
        ctx.duration_ms / 1000.0,
        getattr(ctx.audio_path, "name", None),
        ctx.asr_task_id or "（无）",
        ctx.tos_key or "（无）",
    )


class TaskOrchestrator:
    def __init__(self, settings: Settings, bus: EventBus, app_state: Any) -> None:
        # ⚠️ 这里**刻意不存 settings 快照**。以前是 `self.settings = settings`，编排器又是
        #    AppState 上的惰性单例（只构造一次），于是 settings 表的在线调参对 HTTP 路由
        #    即时生效、对任务执行却停在服务启动那一刻 —— 用户改完纪要提示词再生成，用的
        #    还是旧模板（= 内置默认），看起来就是「设置白改了」。`settings` 现在是 property，
        #    每次取都问 AppState 要最新的那份；app_state 为 None（CLI / 单测的裸装置）时
        #    回落构造时那份，语义与从前一致。
        self._settings_fallback = settings
        self.bus = bus
        self.app = app_state
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._cancelled: set[str] = set()
        self._queued_tasks: set[str] = set()
        self._no_cloud: set[str] = set()
        self._shutdown = asyncio.Event()
        self._running_tasks: dict[str, str] = {}   # project_id -> task_id

    @property
    def settings(self) -> Settings:
        """实时 Settings：AppState 每次 reload_settings 后这里立刻跟着变。

        `ctx.settings`（每次任务新建）与这里的区别要分清：任务链路上读的是 ctx.settings，
        它在 _execute 里由这个 property 取值后还会被 apply_scene 再覆盖一层场景阈值。
        """

        app = self.app
        if app is not None:
            cur = getattr(app, "settings", None)
            if cur is not None:
                return cur  # type: ignore[no-any-return]
        return self._settings_fallback

    # ---------------- 对外 API ----------------

    async def enqueue(
        self,
        project_id: str,
        *,
        from_stage: int = 1,
        no_cloud: bool = False,
        asr_task_id: str | None = None,
        tos_key: str | None = None,
        kind: str = TaskKind.PIPELINE,
        ref_id: str | None = None,
    ) -> str:
        """入队 → 返回 task_id。from_stage>1 即断点续跑（读 stage_*.json）。

        ⚠️ 竞态守卫：asr_task_id / tos_key 必须在 `queue.put()` **之前**写库。
        worker 一收到队列消息就会立刻读这一行任务；若像早期实现那样在 enqueue
        返回之后才补写凭证，续跑会读到 asr_task_id=None → 续查（免费）失效 →
        重新 submit 再付一次钱。put 才是对 worker 的可见点，交接必须早于它。
        """

        tid = new_id()
        repo_projects.create_task(
            tid=tid,
            project_id=project_id,
            stage=from_stage,
            stage_label=None,
            kind=kind,
            ref_id=ref_id,
        )
        # ⚠️ 只有流水线任务才动 last_stage（断点续跑锚点）。复核/纪要作业若也写它，
        #    一次「重新加载声纹」就会把工程的续跑点抹成 0，下次重试要重跑全流程。
        if str(kind) == TaskKind.PIPELINE:
            repo_projects.update_project(project_id, last_stage=max(0, from_stage - 1))
        if asr_task_id or tos_key:
            repo_projects.update_task(tid, asr_task_id=asr_task_id, tos_key=tos_key)
        if no_cloud:
            self._no_cloud.add(tid)
        self._queued_tasks.add(tid)
        await self._queue.put(tid)
        log.info("任务入队 project=%s task=%s from_stage=%d no_cloud=%s",
                 project_id, tid, from_stage, no_cloud)
        return tid

    async def retry(self, task_id: str) -> str:
        """从失败阶段继续。

        ⚠️ 关键省钱规则（P-2 / 架构 §4.3）：若 stage_3.json 与 asr_raw.json 都存在
        → 跳过 ①②③，直接从 ④ 开始，绝不重复付费。
        """

        old = repo_projects.get_task(task_id)
        if old is None:
            from src.pipeline.errors import TaskNotFound

            raise TaskNotFound(f"任务不存在：{task_id}")
        files = files_mod.ProjectFiles(self.settings.projects_dir, old.project_id)
        start = max(1, int(old.stage or 1))
        # 非流水线作业（复核/纪要）没有「云端归档」概念，原样重排一次即可
        if str(old.kind or TaskKind.PIPELINE) != TaskKind.PIPELINE:
            if str(old.kind) == TaskKind.KNOWLEDGE_INDEX.value:
                from src.knowledge import runner as knowledge_index_runner
                from src.storage import repo_knowledge_config

                cfg = repo_knowledge_config.get_config()
                if cfg is None or not cfg.collection_name:
                    from src.pipeline.errors import KnowledgeNotConfigured

                    raise KnowledgeNotConfigured(
                        "知识库配置已删除，请先在设置中重新配置后再同步"
                    )
                prepared = knowledge_index_runner.prepare_sync(
                    old.project_id,
                    collection_name=cfg.collection_name,
                    force=True,
                )
                return await self.enqueue(
                    old.project_id,
                    from_stage=start,
                    kind=old.kind,
                    ref_id=str(prepared["doc_id"]),
                )
            return await self.enqueue(
                old.project_id, from_stage=start, kind=old.kind, ref_id=old.ref_id
            )
        if files.read_stage(Stage.TRANSCRIBE) and files.asr_raw.exists():
            start = Stage.PARSE
            log.info("检测到已归档云端结果，重试从阶段④开始（零付费）task=%s", task_id)
        self._cancelled.discard(task_id)
        # 「不重复付费」凭证随任务交接：若上次已在云端受理、只是轮询失败，
        # 续跑用同一 request id 续查（query 免费），而不是重新 submit 再付一次钱。
        # 必须随入队一次性写入（见 enqueue 的竞态守卫说明）。
        handoff = start <= Stage.TRANSCRIBE
        new_tid = await self.enqueue(
            old.project_id,
            from_stage=start,
            asr_task_id=(old.asr_task_id if handoff else None),
            tos_key=(old.tos_key if handoff else None),
        )
        return new_tid

    async def cancel(self, task_id: str) -> bool:
        row = repo_projects.get_task(task_id)
        if row is None:
            return False
        if str(row.kind or "") == TaskKind.TRANSLATION.value:
            log.info("翻译作业开始后不可取消 task=%s", task_id)
            return False
        # 已终态（succeeded / failed / cancelled / interrupted）没有可取消的东西：
        # 返回 False 让前端说实话，别弹「已请求取消」却什么也没发生。
        # 队列中与执行中的任务在库里都是 running（见 repo_projects.create_task），同一分支覆盖。
        if row.status != TaskStatus.RUNNING.value:
            log.info("任务已终态，忽略取消请求 task=%s status=%s", task_id, row.status)
            return False
        self._cancelled.add(task_id)
        repo_projects.finish_task(task_id, TaskStatus.CANCELLED)
        return True

    def snapshot(self, project_id: str) -> dict[str, Any]:
        """前端重连首屏：当前任务 + 最后一条进度事件（TC-063）。"""

        task = repo_projects.latest_task(project_id)
        last = self.bus.last(project_id)
        proj = repo_projects.get_project(project_id)
        jobs = {
            kind: self.task_view(job)
            for kind in (
                TaskKind.PIPELINE.value,
                TaskKind.TRANSLATION.value,
                TaskKind.NOTES.value,
                TaskKind.PROFILE.value,
                TaskKind.RECHECK.value,
                TaskKind.CHAPTERS.value,
                TaskKind.KNOWLEDGE_INDEX.value,
            )
            if (job := repo_projects.latest_task_of_kind(project_id, kind)) is not None
        }
        return {
            "project_id": project_id,
            "project_status": proj.status if proj else None,
            "task": self.task_view(task) if task else None,
            "jobs": jobs,
            "last_event": last.to_dict() if last else None,
            "queue_size": self._queue.qsize(),
        }

    def task_view(self, task: repo_projects.TaskRow) -> dict[str, Any]:
        """任务接口与前端进度卡共用的单一字段口径。"""

        queued = task.id in self._queued_tasks and task.status == TaskStatus.RUNNING.value
        return {
            "id": task.id,
            "project_id": task.project_id,
            "stage": task.stage,
            "stage_label": task.stage_label,
            "progress": task.progress,
            "status": task.status,
            "execution_state": (
                "queued"
                if queued
                else "running"
                if task.status == TaskStatus.RUNNING.value
                else "finished"
            ),
            "kind": task.kind,
            "ref_id": task.ref_id,
            "error_code": task.error_code,
            "error": task.error,
            "poll_count": task.poll_count,
            "started_at": task.started_at,
            "finished_at": task.finished_at,
            "duration_ms": task.duration_ms,
        }

    def snapshot_all(self) -> dict[str, Any]:
        return {
            "queue_size": self._queue.qsize(),
            "running": dict(self._running_tasks),
        }

    async def shutdown(self) -> None:
        self._shutdown.set()
        # 唤醒可能阻塞在 get() 上的 worker
        for _ in range(4):
            await self._queue.put("")

    # ---------------- 消费循环 ----------------

    async def run(self) -> None:
        while not self._shutdown.is_set():
            try:
                tid = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                return
            if not tid or self._shutdown.is_set():
                continue
            try:
                await self._execute(tid)
            except Exception as exc:
                log.exception("任务执行异常 task=%s", tid)
                self._fail_safe(tid, exc)
            finally:
                self._clear_running(tid)
                self._queue.task_done()

    async def run_one(self, task_id: str) -> None:
        """CLI 直跑入口：不进 worker 循环，同步执行单个任务（cli run/replay/resume 用）。"""

        # 从队列里把它捞出来（enqueue 已放入），避免 serve 模式下重复执行
        drained: list[str] = []
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item != task_id:
                drained.append(item)
            self._queue.task_done()
        for item in drained:
            await self._queue.put(item)
        try:
            await self._execute(task_id)
        except Exception as exc:
            log.exception("任务执行异常 task=%s", task_id)
            self._fail_safe(task_id, exc)
        finally:
            self._clear_running(task_id)

    def _clear_running(self, task_id: str) -> None:
        """清掉进程内的项目→任务映射；同一项目若已启动新任务则不得误删。"""

        row = repo_projects.get_task(task_id)
        if row is not None and self._running_tasks.get(row.project_id) == task_id:
            self._running_tasks.pop(row.project_id, None)

    def _fail_safe(self, task_id: str, exc: Exception) -> None:
        err = classify(exc)
        row = repo_projects.get_task(task_id)
        if row:
            repo_projects.finish_task(
                task_id, TaskStatus.FAILED, error_code=str(err.error_code), error=err.message
            )
            repo_projects.set_status(row.project_id, "failed", error=err.message, last_stage=row.stage)

    async def _execute(self, task_id: str) -> None:
        self._queued_tasks.discard(task_id)
        row = repo_projects.get_task(task_id)
        if row is None or row.status != TaskStatus.RUNNING.value:
            return  # 已被 cancel 或不存在
        project_id = row.project_id
        proj = repo_projects.get_project(project_id)
        if proj is None:
            repo_projects.finish_task(task_id, TaskStatus.FAILED, error="工程不存在")
            return

        files = files_mod.ProjectFiles(self.settings.projects_dir, project_id)
        files.ensure()
        ctx = TaskContext(
            project_id=project_id,
            task_id=task_id,
            settings=self.settings,
            files=files,
            bus=self.bus,
            no_cloud=task_id in self._no_cloud,
            app_state=self.app,
        )
        ctx.on_progress = lambda stage, ratio, detail: self._emit(ctx, stage, ratio, detail)
        self._running_tasks[project_id] = task_id
        # T-115 场景预设：工程标了场景就用场景阈值覆盖三档认名松紧（未标 → 原样，TC-124）
        ctx.settings = apply_scene(ctx.settings, proj.scene)
        ctx.scene = str(proj.scene or "")

        # 作业分流：复核/纪要只跑一步，不推进阶段、不改工程终态（《05》§4.3）
        kind = str(row.kind or TaskKind.PIPELINE)
        if kind != TaskKind.PIPELINE:
            await self._run_job(ctx, task_id, kind)
            return
        repo_projects.set_status(project_id, ProjectStatus.PROCESSING, clear_error=True)

        start_stage = max(1, int(row.stage or 1))
        # 断点续跑：ctx 是全新的，音频元信息与计费凭证都要从库里补回来（见函数注释）。
        if start_stage > Stage.INGEST:
            hydrate_resume_ctx(ctx, row, proj)
        # 已有云端归档 → 自动免付费（TC-064 的零付费保证）
        if files.read_stage(Stage.TRANSCRIBE) and files.asr_raw.exists() and start_stage <= Stage.TRANSCRIBE:
            start_stage = Stage.PARSE
            ctx.reused_archive = True
            log.info("复用归档 asr_raw.json，从阶段④开始（零付费）project=%s", project_id)

        presign_retry_used = False
        stage = start_stage
        while stage <= Stage.CLEANUP:
            if task_id in self._cancelled:
                ctx.cancelled = True
                repo_projects.finish_task(task_id, TaskStatus.CANCELLED)
                # 回到「已创建」= 没在跑、可原样重排续跑（前端把 cancelled 也显示成可续跑）。
                # clear_error：取消的工程不该继续挂着上次失败的原因。
                repo_projects.set_status(project_id, ProjectStatus.CREATED, clear_error=True)
                log.info("任务已取消 task=%s", task_id)
                return

            t0 = now_sec()
            t0_ms = utc_ts_ms()   # 阶段耗时用毫秒（now_sec 是秒级，快的阶段会恒为 0）
            self._emit(ctx, stage, 0.0, {"started": True})
            repo_projects.update_task(
                task_id, stage=stage, stage_label=_label(stage), progress=_lo(stage)
            )
            try:
                result = await self._run_stage_with_retry(ctx, stage)
            except PresignedUrlExpired as exc:
                # 自动重签重提交一次，不让用户看到失败（《01》§11.3）
                if presign_retry_used:
                    self._handle_failure(ctx, stage, exc, t0)
                    return
                presign_retry_used = True
                log.warning("预签名 URL 失效，自动重签重提交一次 task=%s", task_id)
                self._emit(ctx, stage, 0.1, {"resubmit": True, "reason": "presign_expired"})
                continue  # 重跑当前阶段（TRANSCRIBE）
            except VoiceScribeError as exc:
                self._handle_failure(ctx, stage, exc, t0)
                return
            except Exception as exc:
                # 未预期异常必须留栈：否则日志只有一句 "内部错误：XXXError"，无法定位
                log.exception("阶段未预期异常 task=%s stage=%d", task_id, stage)
                err = classify(exc)
                self._handle_failure(ctx, stage, err, t0)
                return

            # T-142：耗时随阶段凭证一起落盘 —— 面板读历史工程也能看到每段花了多久
            files.write_stage(
                stage, ok=True, detail={**result.detail, "elapsed_ms": utc_ts_ms() - t0_ms}
            )
            repo_projects.update_project(project_id, last_stage=stage)
            self._emit(ctx, stage, 1.0, {"finished": True, "elapsed_sec": now_sec() - t0,
                                        **result.detail})
            stage += 1

        await self._finalize(ctx)

    async def _run_stage(self, ctx: TaskContext, stage: int) -> StageResult:
        """统一包装：计时、进度映射、落盘由 _execute 负责，这里只调用阶段函数。"""

        fn = STAGE_FUNCS[stage]
        raw = await fn(ctx)
        if raw is None:
            return StageResult()
        if isinstance(raw, StageResult):
            return raw
        if isinstance(raw, dict):
            return StageResult(detail=raw)
        return StageResult()

    async def _run_stage_with_retry(self, ctx: TaskContext, stage: int) -> StageResult:
        """T-152：阶段层退避重试（1s/4s/16s，共 3 次）。

        重试安全的依据是 ctx 全程复用 —— TRANSCRIBE 的 asr_task_id 还在（续查免费）、
        UPLOAD 的 tos_key 还在（同 key 覆写不重复计费）、其余阶段纯本地。
        退避前只有一条判断：retryable。配额/鉴权类为 False，一次都不重试。
        PresignedUrlExpired 直接上抛 —— 它由 _execute 专职重签，睡觉解决不了过期。
        """

        for attempt in range(len(STAGE_RETRY_DELAYS) + 1):
            try:
                return await self._run_stage(ctx, stage)
            except (PresignedUrlExpired, KeyboardInterrupt):
                raise
            except VoiceScribeError as exc:
                if not exc.retryable or attempt >= len(STAGE_RETRY_DELAYS):
                    raise
                last = exc
            except Exception:
                # 未预期异常没有「可重试」的语义，留栈后交给上层分类
                log.exception("阶段未预期异常 task=%s stage=%d", ctx.task_id, stage)
                raise

            delay = STAGE_RETRY_DELAYS[attempt]
            log.warning(
                "阶段重试 %d/%d stage=%d %.0fs 后（%s）：%s",
                attempt + 1, len(STAGE_RETRY_DELAYS), stage, delay, last.error_code, last.message,
            )
            self._emit(ctx, stage, _lo(stage), {
                "retrying": attempt + 1,
                "retry_total": len(STAGE_RETRY_DELAYS),
                "in_sec": delay,
                "error_code": str(last.error_code),
                "message": last.message,
            })
            await asyncio.sleep(delay)

        raise RuntimeError("阶段重试循环应在上方的 return/raise 结束")  # pragma: no cover

    async def _run_job(self, ctx: TaskContext, task_id: str, kind: str) -> None:
        """非流水线作业：单步执行完就结束。

        与流水线的三条刻意差异：
          * 不改工程状态（复核只追加「疑似错分」标记，不把已定稿的工程打回 processing）；
          * 不写 last_stage（断点续跑锚点不能动）；
          * 失败只标任务失败 —— 工程数据仍然完好，不让用户以为工程坏了。
        """

        # 三个 kind 显式分支。老写法是「if RECHECK else NOTES」，任何没实现的 kind
        # （例如已定义枚举但尚未落地的 TaskKind.PROFILE）都会静默落进 NOTES 分支，
        # 交出一份会议纪要充当人物画像 —— 静默的错误结果比明确失败更坏。
        if kind == TaskKind.RECHECK.value:
            stage = STAGE_RECHECK
            from src.voice import recheck

            job_run = recheck.run
        elif kind == TaskKind.NOTES.value:
            stage = STAGE_NOTES
            from src.notes import runner

            job_run = runner.run
        elif kind == TaskKind.PROFILE.value:
            stage = STAGE_PROFILE
            from src.profile import runner as profile_runner

            job_run = profile_runner.run
        elif kind == TaskKind.TRANSLATION.value:
            stage = STAGE_TRANSLATION
            from src.translation import runner as translation_runner

            job_run = translation_runner.run
        elif kind == TaskKind.CHAPTERS.value:
            stage = STAGE_CHAPTERS
            from src.chapters import runner as chapters_runner

            job_run = chapters_runner.run
        elif kind == TaskKind.KNOWLEDGE_INDEX.value:
            stage = STAGE_KNOWLEDGE_INDEX
            from src.knowledge import runner as knowledge_index_runner

            job_run = knowledge_index_runner.run
        else:
            self._job_failed(
                ctx,
                STAGE_KNOWLEDGE_INDEX if kind == TaskKind.KNOWLEDGE_INDEX.value
                else STAGE_CHAPTERS if kind == TaskKind.CHAPTERS.value
                else STAGE_PROFILE if kind == TaskKind.PROFILE.value
                else STAGE_NOTES,
                VoiceScribeError(f"暂不支持的作业类型：{kind}（本期未实现）"),
            )
            return
        try:
            result = await job_run(ctx)
        except VoiceScribeError as exc:
            self._job_failed(ctx, stage, exc)
            return
        except Exception as exc:
            log.exception("作业未预期异常 task=%s kind=%s", task_id, kind)
            self._job_failed(ctx, stage, classify(exc))
            return

        ctx.files.write_stage(stage, ok=True, detail=result)
        repo_projects.finish_task(task_id, TaskStatus.SUCCEEDED)
        self._emit(ctx, stage, 1.0, {"done": True, **result})
        log.info("作业完成 project=%s kind=%s", ctx.project_id, kind)

    def _job_failed(self, ctx: TaskContext, stage: int, err: VoiceScribeError) -> None:
        repo_projects.finish_task(
            ctx.task_id, TaskStatus.FAILED, error_code=str(err.error_code), error=err.message
        )
        task = repo_projects.get_task(ctx.task_id)
        ratio = float(task.progress) if task is not None else 0.0
        self._emit(
            ctx,
            stage,
            ratio,
            {
                "failed": True,
                "error_code": str(err.error_code),
                "message": err.message,
                "retryable": err.retryable,
                **err.detail,
            },
        )

    def _handle_failure(self, ctx: TaskContext, stage: int, err: VoiceScribeError, t0: int) -> None:
        log.error(
            "阶段失败 project=%s stage=%d code=%s msg=%s",
            ctx.project_id, stage, err.error_code, err.message,
        )
        repo_projects.update_task(ctx.task_id, stage=stage, stage_label=_label(stage))
        repo_projects.finish_task(
            ctx.task_id, TaskStatus.FAILED, error_code=str(err.error_code), error=err.message
        )
        repo_projects.set_status(
            ctx.project_id, "failed", error=err.message, last_stage=max(0, stage - 1)
        )
        self._emit(
            ctx,
            stage,
            0.0,
            {
                "failed": True,
                "error_code": str(err.error_code),
                "message": err.message,
                "retryable": err.retryable,
                "elapsed_sec": now_sec() - t0,
            },
        )

    async def _finalize(self, ctx: TaskContext) -> None:
        """工程终态流转（T-051）：全 auto → completed_named；有待确认 → need_review。"""

        counts = repo_utterances.match_state_counts(ctx.project_id)
        need_review = counts.get("candidate", 0) + counts.get("new", 0)
        # 没有任何认名结果（例如全部短片段）也算需复核
        if need_review > 0 or sum(counts.values()) == 0:
            status = "completed_need_review"
        elif counts.get("auto", 0) + counts.get("manual", 0) > 0:
            status = "completed_named"
        else:
            status = "completed_need_review"
        repo_projects.update_project(ctx.project_id, cost_yuan=ctx.emitted_cost)
        repo_projects.set_status(ctx.project_id, status)
        repo_projects.finish_task(ctx.task_id, TaskStatus.SUCCEEDED)
        stats = repo_utterances.project_stats(ctx.project_id)
        self._emit(
            ctx,
            Stage.CLEANUP,
            1.0,
            {
                "done": True,
                "status": status,
                "stats": stats,
                "match_states": counts,
                "cost_yuan": ctx.emitted_cost,
            },
        )
        task_row = repo_projects.get_task(ctx.task_id)
        started_at = task_row.started_at if task_row else now_sec()
        log.info(
            "任务完成 project=%s status=%s 句数=%s 说话人=%s 耗时=%s",
            ctx.project_id, status, stats.get("utterance_count"),
            stats.get("speaker_count"),
            fmt_duration_cn((now_sec() - started_at) * 1000),
        )
        await self._auto_notes(ctx)

    async def _auto_notes(self, ctx: TaskContext) -> None:
        """S8a R8-5：流水线终态后自动整理纪要（用户可关，见 auto_notes）。

        三条不拖垮终态的硬约束：
          * 任何异常都吞掉并只记 warning —— 工程已经是终态了，纪要失败不该把它打回；
          * 没配 Provider 或逐字稿为空 → 静默跳过（不是错误，用户可能根本不用纪要）；
          * 只在「真的跑出了句子」时才排队，空转的失败工程不产生作业。
        """

        if not ctx.settings.auto_notes:
            return
        try:
            from src.storage import repo_llm

            if repo_utterances.count_by_project(ctx.project_id) == 0:
                return
            provider = repo_llm.get_default_provider()
            if provider is None:
                log.info("跳过自动纪要：还没有配置大模型 Provider project=%s", ctx.project_id)
                return
            note = repo_llm.create_note(
                project_id=ctx.project_id,
                provider_id=provider.id,
                provider_name=provider.name,
                model=provider.model,
            )
            await self.enqueue(
                ctx.project_id, kind=TaskKind.NOTES.value, ref_id=note.id
            )
            log.info("自动纪要已入队 project=%s note=%s", ctx.project_id, note.id)
        except Exception as exc:   # 宽捕获是有意的，见 docstring：绝不拖垮工程终态
            log.warning("自动纪要入队失败（工程已完成，不影响）project=%s：%s", ctx.project_id, exc)

    # ---------------- 进度事件 ----------------

    def _emit(self, ctx: TaskContext, stage: int, ratio: float, detail: dict[str, Any]) -> None:
        ev = make_event(ctx.project_id, ctx.task_id, stage, ratio, detail)
        self.bus.publish(ev)
        repo_projects.update_task(ctx.task_id, progress=ev.progress, stage_label=ev.stage_label)

    def emit(self, ctx: TaskContext, stage: int, ratio: float, detail: dict[str, Any]) -> None:
        """供阶段函数内部推进度（如上传字节数、提取片段计数）。"""

        self._emit(ctx, stage, ratio, detail)


def _label(stage: int) -> str:
    from src.constants import STAGE_LABELS

    return STAGE_LABELS.get(int(stage), f"阶段{stage}")


def _lo(stage: int) -> float:
    from src.constants import STAGE_PROGRESS

    return STAGE_PROGRESS.get(int(stage), (0.0, 1.0))[0]


def est_cost_yuan(duration_ms: int, kind: str = TaskKind.PIPELINE) -> float:
    """0.8 元/小时 × 音频时长（《00》§V7 实测计费口径）。

    复核 / 纪要作业不碰云端转写 → 永远 ¥0（防止将来有人在免费作业上也记一笔）。
    """

    if str(kind) != TaskKind.PIPELINE:
        return 0.0
    if duration_ms <= 0:
        return 0.0
    return round(duration_ms / 3600_000.0 * ASR_PRICE_YUAN_PER_HOUR, 4)
