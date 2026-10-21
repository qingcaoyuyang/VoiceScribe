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

from src.cloud.asr_client import AsrClient, QueryResult, transcribe_progress
from src.constants import CLOUD_SPEED_RATIO, Stage
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported, ParseFailed, PresignedUrlExpired, VoiceScribeError
from src.pipeline.events import make_event
from src.storage import repo_projects
from src.util import ffmpeg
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

    asr = AsrClient(ctx.settings)
    dur_ms = ctx.duration_ms
    cost = est_cost_yuan(dur_ms)
    hotwords: list[str] = []
    truncated = False
    polls = {"n": 0}
    url: str | None = None
    submitted = False
    try:
        # 省钱路径 B（TC-010 的下半句）：上次已受理、但轮询半路断网/被杀 →
        # 用同一 request id 续查。AUC 按 submit 计费、query 免费，续查不新增一分钱。
        resumed = await _query_existing(ctx, asr)
        if resumed is not None and resumed.done:
            log.info("云端已有结果，直接归档（本次零新增付费）task_id=%s", ctx.asr_task_id)
            return _archive_payload(
                ctx, resumed, tid=ctx.asr_task_id or "", cost=0.0,
                poll_count=0, cloud_ms=0, reused=True,
            )
        if resumed is not None:
            tid = ctx.asr_task_id or new_asr_request_id()
            cost = 0.0  # 本次没有 submit，就没有新增计费
            log.info("续轮询已受理的云端任务（不重复提交）task_id=%s", tid)
        else:
            url = await _ensure_audio_url(ctx)
            decl = await _audio_declaration(ctx)
            hotwords, truncated = _build_hotwords(ctx)
            tid = new_asr_request_id()
            ctx.asr_task_id = tid
            # ⚠️ TC-010：submit 之前就把 task_id 落库 —— 这是「不重复付费」的唯一凭证
            repo_projects.update_task(ctx.task_id, asr_task_id=tid, tos_key=ctx.tos_key)
            sub = await asr.submit(url, tid, hotwords, **decl)
            submitted = True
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

        def _tick(elapsed: float, count: int, eta: float) -> None:
            polls["n"] = count
            ratio, _ = transcribe_progress(elapsed, dur_ms / 1000.0)
            _emit(ctx, ratio, {
                "polling": True,
                "asr_task_id": tid,
                "elapsed_sec": round(elapsed, 1),
                "eta_sec": eta,
                "poll_count": count,
                "cost_yuan": cost,
            })
            repo_projects.update_task(ctx.task_id, poll_count=count)

        result = await asr.poll(tid, est_total_sec=est_total, on_tick=_tick, audio_sec=dur_ms / 1000.0)
        cloud_ms = int((time.monotonic() - t0) * 1000)
        log.info(
            "云端转写完成 task_id=%s polls=%d 耗时=%.0fs url=%s",
            tid, polls["n"], cloud_ms / 1000.0,
            mask_url(url) if url else "（续查，未新建中转）",
        )
        return _archive_payload(
            ctx, result, tid=tid, cost=cost, poll_count=polls["n"], cloud_ms=cloud_ms,
            reused=not submitted, hotwords=hotwords, truncated=truncated,
        )
    finally:
        await asr.aclose()


async def _query_existing(ctx: TaskContext, asr: AsrClient) -> QueryResult | None:
    """③ 续查：上次受理过就先问一次云端，能省一次提交就省一次（query 不计费）。

    * 已完成   → 返回 done=True，调用方直接归档（零新增付费）
    * 处理中   → 返回 done=False，调用方沿用同一 id 继续轮询（同样零新增付费）
    * 其他失败 → 返回 None，退回「重新提交」这条老路（并清掉失效凭证）
    """

    tid = ctx.asr_task_id
    if not tid:
        return None
    try:
        q = await asr.query(tid)
    except PresignedUrlExpired:
        # 云端那份中转 URL 已过期，续查没有意义；清掉旧 id，让重跑走全新提交
        log.info("续查不可用：预签名 URL 已过期 → 改走重新提交 task_id=%s", tid)
        ctx.asr_task_id = None
        return None
    except VoiceScribeError as exc:
        if not exc.retryable:
            # 鉴权、配额、参数等永久错误：保留原 task_id，直接上抛。
            # 以前这里一律清空并重新提交，会把「Key 错了」伪装成「再试一次」，
            # 既多等 21 秒，也可能重复提交。
            raise
        log.warning("续查失败（%s）→ 改走重新提交 task_id=%s", exc.message, tid)
        ctx.asr_task_id = None
        return None
    log.info("续查命中已受理任务 task_id=%s done=%s", tid, q.done)
    return q


def _archive_payload(
    ctx: TaskContext,
    result: QueryResult,
    *,
    tid: str,
    cost: float,
    poll_count: int,
    cloud_ms: int,
    reused: bool,
    hotwords: list[str] | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    """归档云端结果 + 记账 + 组装阶段 detail（提交成功与续查共用）。"""

    payload = result.payload or {}
    if not isinstance(payload, dict) or not payload.get("result"):
        raise ParseFailed("云端返回缺少 result 字段，已保留原始响应")
    archived = dict(payload)
    archived.setdefault("request_id", tid)  # 便于 replay / 申诉时追溯
    ctx.files.write_json(ctx.files.asr_raw, archived)
    ctx.payload = archived
    if reused:
        # 续查拿到的结果：本次零新增付费，但必须留一行审计（reused_archive=1 不计入 paid_calls）
        repo_projects.record_asr_call(
            cid=new_id(),
            project_id=ctx.project_id,
            asr_task_id=tid,
            audio_dur_ms=ctx.duration_ms,
            cost_yuan=0.0,
            status_code=result.status_code,
            reused_archive=True,
        )
    repo_projects.update_task(ctx.task_id, poll_count=poll_count)
    return {
        "asr_task_id": tid,
        "status_code": result.status_code,
        "poll_count": poll_count,
        "cloud_ms": cloud_ms,
        "tos_key": ctx.tos_key,
        "cost_yuan": cost,
        "hotwords_sent": hotwords or [],
        "hotwords_truncated": truncated,
        "reused_archive": reused,
    }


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
    play = ctx.files.play_audio()
    want_ext = ffmpeg.asr_format_for(play) if play is not None else None
    if key and want_ext and TosClient.ext_of(key) != want_ext:
        # S0 口径切换：TOS 里那份是旧版派生的 wav，与现在的源文件不是同一个东西
        import contextlib

        with contextlib.suppress(Exception):
            await tos.delete(key)
        log.info("旧口径中转对象已清理 key=%s", key)
        key = None
        ctx.tos_key = None
    if key and await tos.exists(key):
        ctx.tos_key = key
        ctx.audio_url = await tos.presign_async(key)
        log.info("复用已上传的中转对象并重签 URL key=%s", key)
        return ctx.audio_url
    # 中转对象不存在（已清理或从未上传）→ 就地补跑上传阶段
    from src.pipeline import stage_upload

    audio = ctx.files.play_audio()
    if audio is None or not audio.exists():
        raise AudioUnsupported("缺少可上传的音频，无法上传云端中转")
    ctx.audio_path = audio
    await stage_upload.run(ctx)
    if not ctx.audio_url:
        raise AudioUnsupported("上传后仍未取得可用的预签名 URL")
    return ctx.audio_url


async def _audio_declaration(ctx: TaskContext) -> dict[str, Any]:
    """如实声明上传音频的容器（S0），交给 AsrClient.build_body。

    旧版上传的恒是被归一化成 16k/mono/s16 的 wav，所以 format=wav + codec=raw +
    16000/16/1 写死是对的；现在上传的是用户原文件，声明必须跟着真实容器走，
    否则云端会拿 wav 解析器去读 mp3。
    """

    path = ctx.audio_path or ctx.files.play_audio()
    if path is None:
        return {"fmt": "wav", "rate": 16000, "bits": 16, "channel": 1}
    fmt = ffmpeg.asr_format_for(path)
    if fmt == "wav":
        try:
            info = await ffmpeg.probe(path)
            return {
                "fmt": fmt, "rate": info.sample_rate,
                "bits": info.bits, "channel": info.channels,
            }
        except Exception:  # 探测失败不该阻断：退回保守的 16k/mono/16bit
            log.warning("wav 参数探测失败，按 16k/mono/16bit 声明：%s", path.name)
            return {"fmt": "wav", "rate": 16000, "bits": 16, "channel": 1}
    return {"fmt": fmt, "rate": None, "bits": None, "channel": None}


def _build_hotwords(ctx: TaskContext) -> tuple[list[str], bool]:
    """C9：全局术语表 > 声纹库人名 > 内置词。两者都来自全局库 → 跨工程自动反哺。

    v0.16.0：术语表从「每工程一份」改为「全系统一套」（repo_glossary）。
    这里刻意**不再读 projects.hotwords_json** —— 那一列现在只是历史遗留（.vsproj 导出还在读），
    若两边都读，「界面改的词不生效」这类问题会重新长出来。
    """

    from src.storage import repo_glossary, repo_speakers

    terms = repo_glossary.list_terms()
    names = [sp.name for sp in repo_speakers.list_speakers() if sp.name]
    words, truncated = build_hotwords(terms, names)
    if words:
        log.info("热词下发 %d 条（术语表 %d + 人名 %d）", len(words), len(terms), len(names))
    return words, truncated


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮轮询
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.TRANSCRIBE, ratio, detail))
