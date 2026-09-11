"""⑤ Segment：给每条句子打质量分并定 enrollable（T-024）。

S0 起**不落盘任何切片**。片段试听一律走 /segment 即时切片（ffmpeg 管道），
标注靠 start_ms/end_ms 时间轴定位 —— 磁盘占用 ≈ 源文件本身。

做法：整段解码成 16k/mono/int16 一次进内存（1h ≈ 115MB），在内存里按 ms 切，
逐段算 RMS/SNR 质量分。质量分只用于降权（quality ∈ (0,1]），不做硬过滤 ——
硬过滤会丢样本（《01》§6.1）。
幂等：已有 quality 的句直接复用（断点续跑省时，TC-064）。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import numpy as np

from src.constants import SAMPLE_RATE, Stage
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_utterances
from src.util import ffmpeg
from src.voice.quality import score_quality

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)

SCORE_CHUNK = 64  # 每块丢一次 executor：块太小调度开销大，太大则进度回报太稀
MIN_SCORE_SAMPLES = 800  # <50ms 无从评分


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail：评分数 / 复用数 / 短片段数（无切片产物）。"""

    from src.pipeline.errors import AudioUnsupported, ParseFailed

    files = ctx.files
    audio = ctx.audio_path or files.play_audio()
    if audio is None or not audio.exists():
        raise AudioUnsupported("缺少可播放音频，无法评估片段质量")

    rows = repo_utterances.all_by_project(ctx.project_id)
    if not rows:
        raise ParseFailed("逐字稿为空，无法评估片段质量（请先完成阶段④解析）")

    min_ms = int(float(ctx.settings.min_seg_sec) * 1000)
    todo = [r for r in rows if r.quality is None]
    reused = len(rows) - len(todo)
    total = len(todo)

    if not total:
        _emit(ctx, 1.0, {"reused": reused, "total": len(rows)})
    else:
        loop = asyncio.get_running_loop()
        pcm = await loop.run_in_executor(None, ffmpeg.decode_pcm16, audio)
        done_n = 0
        for i in range(0, total, SCORE_CHUNK):
            part = todo[i : i + SCORE_CHUNK]
            specs = [(r.id, int(r.start_ms), int(r.end_ms)) for r in part]
            scores = await loop.run_in_executor(None, _score_chunk, pcm, specs)
            for (uid, _s, _e), q in zip(specs, scores, strict=False):
                repo_utterances.update_utt(uid, quality=round(float(q), 4))
            done_n += len(part)
            _emit(ctx, done_n / total, {"scoring": True, "n": done_n, "total": total})
        del pcm

    # enrollable 与质量分解耦：时长够就参与建库（短片段入库只会污染声纹库）
    short_n = 0
    for row in rows:
        want = (int(row.end_ms) - int(row.start_ms)) >= min_ms
        if bool(row.enrollable) != want or row.seg_path is not None:
            repo_utterances.update_utt(row.id, enrollable=want, seg_path=None)
        if not want:
            short_n += 1

    log.info(
        "片段评分完成 评分=%d 复用=%d 短片段=%d（0 个切片落盘）",
        total, reused, short_n,
    )
    return {
        "scored": total,
        "reused": reused,
        "short_segments": short_n,
        "total_utterances": len(rows),
        "segments": 0,
    }


def _score_chunk(pcm: np.ndarray, specs: list[tuple[str, int, int]]) -> list[float]:
    """executor 内同步跑：内存切片 → RMS/SNR 评分（一段失败不影响其余）。"""

    out: list[float] = []
    for _uid, s, e in specs:
        try:
            s0 = max(0, int(s / 1000.0 * SAMPLE_RATE))
            s1 = min(len(pcm), int(e / 1000.0 * SAMPLE_RATE))
            if s1 - s0 < MIN_SCORE_SAMPLES:
                raise ValueError(f"片段过短 {s}-{e}ms")
            seg = pcm[s0:s1].astype(np.float32) / 32768.0
            q, _snr = score_quality(seg)
            out.append(float(q))
        except Exception:  # 单段异常不该拖垮整批
            out.append(1e-3)
    return out


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.SEGMENT, ratio, detail))
