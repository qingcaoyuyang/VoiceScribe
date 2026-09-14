"""⑥ Embed：CAM++ 提取 192 维声纹，写入 utterances.embedding_blob（T-033）。

性能口径（《01》§11.4 实测）：240 段 8.3s，RTF=0.0058（门禁 ≤0.01）；模型加载 0.21s。
实现要点：
  * 整段音频只解码一次进内存（16k/mono/**int16**，1h ≈ 115MB），再按 ms 切片提取，
    避免 240 次重复读盘与 240 个 ffmpeg 进程
  * int16 而非 float32：整段常驻内存减半；只把当前这几秒的片段转 float32 送模型（S0）
  * 提取是 CPU 密集 → 分块丢 run_in_executor，绝不阻塞事件循环（《03》§6.1）
  * 幂等：已有 embedding_blob 的句直接跳过（断点续跑 TC-064 的关键省时点）
  * 短片段（enrollable=0）不提取 —— 不建库、不参与中心计算（M4/TC-053）
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import numpy as np

from src.constants import SAMPLE_RATE, Stage
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_utterances
from src.storage.repo_speakers import emb_to_blob
from src.util import ffmpeg

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)

CHUNK = 24  # 每块丢一次 executor：块太小调度开销大，太大则进度回报太稀


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail：提取数 / 复用数 / 耗时 / RTF。"""

    from src.pipeline.errors import AudioUnsupported

    files = ctx.files
    audio = ctx.audio_path or files.play_audio()
    if audio is None or not audio.exists():
        raise AudioUnsupported("缺少可播放音频，无法提取声纹")

    rows = repo_utterances.enrollable_rows(ctx.project_id)
    if not rows:
        # 不抛 NoEnrollableSegment：逐字稿仍有价值，⑦ 会把全部组判为 NEW（TC-047 口径）
        log.warning("本工程没有 ≥%.1fs 的片段，跳过声纹提取", ctx.settings.min_seg_sec)
        return {"extracted": 0, "reused": 0, "enrollable": 0, "rtf": 0.0}

    todo = [r for r in rows if not r.embedding]
    reused = len(rows) - len(todo)
    if not todo:
        _emit(ctx, 1.0, {"reused": reused, "extracted": 0})
        return {"extracted": 0, "reused": reused, "enrollable": len(rows), "rtf": 0.0}

    # app_state 是 TaskContext 的 dataclass 字段，恒存在 —— 只能判值不能判属性，
    # 否则 `hasattr` 恒为真，CLI 直跑（app_state=None）会 AttributeError 而不是走兜底。
    ex = ctx.app_state.extractor if ctx.app_state is not None else _extractor(ctx)
    loop = asyncio.get_running_loop()
    t0 = time.perf_counter()

    pcm = await loop.run_in_executor(None, ffmpeg.decode_pcm16, audio)
    total = len(todo)
    done_n = 0
    failed: list[str] = []

    for i in range(0, total, CHUNK):
        part = todo[i : i + CHUNK]
        specs = [(r.id, int(r.start_ms), int(r.end_ms)) for r in part]
        vecs = await loop.run_in_executor(None, _embed_chunk, ex, pcm, specs)
        for (uid, _s, _e), vec in zip(specs, vecs, strict=False):
            if vec is None:
                failed.append(uid)
                continue
            repo_utterances.update_utt(uid, embedding=emb_to_blob(vec))
        done_n += len(part)
        _emit(ctx, done_n / total, {
            "extracting": True, "n": done_n, "total": total,
            "elapsed_sec": round(time.perf_counter() - t0, 1),
        })

    elapsed = time.perf_counter() - t0
    audio_sec = max(1e-6, len(pcm) / float(SAMPLE_RATE))
    speech_sec = sum(max(0, (r.end_ms - r.start_ms)) for r in todo) / 1000.0
    rtf = elapsed / speech_sec if speech_sec > 0 else 0.0
    if failed:
        log.warning("声纹提取失败 %d 段（过短或读盘异常），已跳过不阻断", len(failed))
    log.info(
        "声纹提取完成 %d 段（复用 %d）耗时 %.1fs RTF=%.4f 音频 %.1f 分钟",
        total - len(failed), reused, elapsed, rtf, audio_sec / 60.0,
    )
    _emit(ctx, 1.0, {"extracted": total - len(failed), "reused": reused, "rtf": round(rtf, 4)})
    return {
        "extracted": total - len(failed),
        "reused": reused,
        "failed": len(failed),
        "enrollable": len(rows),
        "elapsed_sec": round(elapsed, 2),
        "rtf": round(rtf, 4),
    }


def _embed_chunk(ex: Any, pcm: np.ndarray, specs: list[tuple[str, int, int]]) -> list[Any]:
    """executor 内同步跑：一段失败不影响其余（返回 None 占位）。"""

    out: list[Any] = []
    for _uid, s, e in specs:
        try:
            out.append(ex.embed_slice(pcm, s, e))
        except Exception:  # 单段失败不该拖垮整批（H8 由上层归类）
            out.append(None)
    return out


def _extractor(ctx: TaskContext) -> Any:
    """没有 AppState 时（CLI 直跑）就地建一个提取器。"""

    from src.voice.extractor import EmbeddingExtractor

    return EmbeddingExtractor(ctx.settings.model_path)


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.EMBED, ratio, detail))
