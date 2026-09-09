"""③ Transcribe：提交豆包录音文件识别 2.0 并轮询到终态（T-014/T-015）。

省钱铁律（P-2 / 架构 §4.3）：
  * asr_raw.json 已存在 → 直接复用归档，**零云端调用**（--no-cloud / replay / resume）
  * submit 前先把 asr_task_id 落库（TC-010）：进程被 kill 也能续查，不会重复计费
  * 每次调用都写 asr_calls 审计行（含 cost_yuan 与 reused_archive 标记）

H9：真正的网络请求只发生在 cloud/asr_client.py，本文件只是发起者与记录者。
H6：预签名 URL 只以 mask_url() 形式进日志。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from src.cloud.asr_client import AsrClient, transcribe_progress
from src.constants import CLOUD_SPEED_RATIO, Stage
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported, ParseFailed
from src.pipeline.events import make_event
from src.storage import repo_projects
from src.util.ids import new_asr_request_id, new_id
from src.util.secret import mask_url
from src.voice.hotwords import build_hotwords

if TYPE_CHECKING:  # 运行时不导入 orchestrator：避免循环依赖
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail（编排器负责落 stage_3.json 与进度收尾）。"""

    # ---------- 零付费路径：归档复用 ----------
    if ctx.no_cloud or ctx.reused_archive or ctx.files.asr_raw.exists():
        payload = ctx.files.read_json(ctx.files.asr_raw)
        if not isinstance(payload, dict):
            raise AudioUnsupported(
                f"缺少云端结果归档 {ctx.files.asr_raw.name}，无法在离线模式下继续"
            )
        ctx.payload = payload
        tid = str(payload.get("request_id") or payload.get("asr_task_id") or "archive")
        repo_projects.record_asr_call(
            cid=new_id(),
            project_id=ctx.project_id,
            asr_task_id=tid,
            audio_dur_ms=ctx.duration_ms,
            cost_yuan=0.0,
            status_code="20000000",
            reused_archive=True,
        )
        ctx.reused_archive = True
        log.info("复用归档 asr_raw.json（零付费）project=%s task_id=%s", ctx.project_id, tid)
        return {
            "reused_archive": True,
            "asr_task_id": tid,
            "status_code": "20000000",
            "cost_yuan": 0.0,
            "poll_count": 0,
        }

    # ---------- 付费路径：真实云端调用 ----------
    from src.pipeline.orchestrator import est_cost_yuan

    url = await _ensure_audio_url(ctx)
    hotwords, truncated = _build_hotwords(ctx)
    dur_ms = ctx.duration_ms
    cost = est_cost_yuan(dur_ms)

    asr = AsrClient(ctx.settings)
    tid = new_asr_request_id()
    ctx.asr_task_id = tid
    try:
        # ⚠️ TC-010：submit 之前就把 task_id 落库 —— 这是「不重复付费」的唯一凭证
        repo_projects.update_task(ctx.task_id, asr_task_id=tid, tos_key=ctx.tos_key)
        sub = await asr.submit(url, tid, hotwords)
        repo_projects.record_asr_call(
            cid=new_id(),
            project_id=ctx.project_id,
            asr_task_id=sub.task_id,
            audio_dur_ms=dur_ms,
            cost_yuan=cost,
            status_code=sub.status_code,
            reused_archive=False,
        )
        ctx.emitted_cost += cost
        log.info(
            "ASR 已受理 task_id=%s 预计费用 %.4f 元（%.1f 分钟音频）",
            sub.task_id, cost, dur_ms / 60000.0,
        )

        est_total = max(1.0, (dur_ms / 1000.0) / CLOUD_SPEED_RATIO)  # 实测 ≈6
        t0 = time.monotonic()
        polls = {"n": 0}

        def _tick(elapsed: float, count: int, eta: float) -> None:
            polls["n"] = count
            ratio, _ = transcribe_progress(elapsed, dur_ms / 1000.0)
            _emit(ctx, ratio, {
                "polling": True,
                "asr_task_id": sub.task_id,
                "elapsed_sec": round(elapsed, 1),
                "eta_sec": eta,
                "poll_count": count,
                "cost_yuan": cost,
            })
            repo_projects.update_task(ctx.task_id, poll_count=count)

        result = await asr.poll(tid, est_total_sec=est_total, on_tick=_tick, audio_sec=dur_ms / 1000.0)
        cloud_ms = int((time.monotonic() - t0) * 1000)
        payload = result.payload or {}
        if not isinstance(payload, dict) or not payload.get("result"):
            raise ParseFailed("云端返回缺少 result 字段，已保留原始响应")
        # 归档：request_id 一并写入，便于 replay 时追溯
        archived = dict(payload)
        archived.setdefault("request_id", tid)
        ctx.files.write_json(ctx.files.asr_raw, archived)
        ctx.payload = archived
        repo_projects.update_task(ctx.task_id, poll_count=polls["n"])
        log.info(
            "云端转写完成 task_id=%s polls=%d 耗时=%.0fs url=%s",
            tid, polls["n"], cloud_ms / 1000.0, mask_url(url),
        )
        return {
            "asr_task_id": tid,
            "status_code": result.status_code,
            "poll_count": polls["n"],
            "cloud_ms": cloud_ms,
            "tos_key": ctx.tos_key,
            "cost_yuan": cost,
            "hotwords_sent": hotwords,
            "hotwords_truncated": truncated,
            "reused_archive": False,
        }
    finally:
        await asr.aclose()


async def _ensure_audio_url(ctx: TaskContext) -> str:
    """断点续跑（from_stage=3）时 ctx 是空的：从库里恢复 tos_key 并重签 URL。"""

    if ctx.audio_url:
        return ctx.audio_url
    key = ctx.tos_key
    if not key:
        task = repo_projects.get_task(ctx.task_id)
        key = task.tos_key if task else None
    from src.cloud.tos_client import TosClient

    tos = TosClient(ctx.settings)
    if key and await tos.exists(key):
        ctx.tos_key = key
        ctx.audio_url = await tos.presign_async(key)
        log.info("复用已上传的中转对象并重签 URL key=%s", key)
        return ctx.audio_url
    # 中转对象不存在（已清理或从未上传）→ 就地补跑上传阶段
    from src.pipeline import stage_upload

    if not ctx.files.audio_16k.exists():
        raise AudioUnsupported("缺少 audio_16k.wav，无法上传云端中转")
    ctx.audio_path = ctx.files.audio_16k
    await stage_upload.run(ctx)
    if not ctx.audio_url:
        raise AudioUnsupported("上传后仍未取得可用的预签名 URL")
    return ctx.audio_url


def _build_hotwords(ctx: TaskContext) -> tuple[list[str], bool]:
    """C9：项目术语 > 声纹库人名 > 内置词。人名来自全局库 → 跨工程自动反哺。"""

    from src.storage import repo_speakers

    proj = repo_projects.get_project(ctx.project_id)
    terms = list(proj.hotwords) if proj else []
    names = [sp.name for sp in repo_speakers.list_speakers() if sp.name]
    words, truncated = build_hotwords(terms, names)
    if words:
        log.info("热词下发 %d 条（项目 %d + 人名 %d）", len(words), len(terms), len(names))
    return words, truncated


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮轮询
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.TRANSCRIBE, ratio, detail))
