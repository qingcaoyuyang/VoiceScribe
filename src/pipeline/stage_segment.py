"""⑤ Segment：把 ≥min_seg_sec 的句子切成独立 wav，并打质量分（T-024）。

为什么要落盘切片而不是全部在内存里切：
  * 标注弹窗需要「试听对比」，前端直接按 seg_path 取文件，零等待
  * <min_seg_sec 的短片段不切片（省磁盘、也省 ffmpeg 进程数）
质量分只用于降权（quality ∈ (0,1]），不做硬过滤 —— 硬过滤会丢样本（《01》§6.1）。
幂等：切片文件已存在且时长吻合则跳过（断点续跑省时，TC-064）。
"""

from __future__ import annotations

import asyncio
import wave
from typing import TYPE_CHECKING, Any

from src.constants import Stage
from src.logging_setup import get_logger
from src.pipeline.events import make_event
from src.storage import repo_utterances
from src.util import ffmpeg
from src.voice.quality import score_quality

if TYPE_CHECKING:
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail：切片数 / 跳过数 / 质量分布。"""

    files = ctx.files
    audio = ctx.audio_path or files.audio_16k
    if not audio.exists():
        from src.pipeline.errors import AudioUnsupported

        raise AudioUnsupported(f"缺少归一化音频 {audio.name}，无法切片")

    rows = repo_utterances.all_by_project(ctx.project_id)
    if not rows:
        from src.pipeline.errors import ParseFailed

        raise ParseFailed("逐字稿为空，无法切片（请先完成阶段④解析）")

    min_ms = int(float(ctx.settings.min_seg_sec) * 1000)
    todo = [r for r in rows if bool(r.enrollable) or (r.end_ms - r.start_ms) >= min_ms]
    skipped = 0
    sliced = 0
    total = len(todo)
    sem = asyncio.Semaphore(4)  # ffmpeg 进程并发上限：切片是 IO+CPU 混合，4 路够用
    done_n = 0
    lock = asyncio.Lock()

    async def _one(row: Any) -> None:
        nonlocal skipped, sliced, done_n
        path = files.segment_path(row.id)
        rel = files.segment_rel(row.id)
        dur = max(1, int(row.end_ms) - int(row.start_ms))
        # 幂等：文件在且时长吻合（±120ms，ffmpeg 切片本身有帧对齐误差）
        if path.exists() and row.seg_path == rel:
            actual = _wav_duration_ms(path)
            if actual is not None and abs(actual - dur) <= 120 and row.quality is not None:
                async with lock:
                    skipped += 1
                    done_n += 1
                _emit(ctx, done_n / max(1, total), {"skipped": True})
                return
        async with sem:
            await ffmpeg.slice_wav(audio, path, int(row.start_ms), int(row.end_ms))
        actual = _wav_duration_ms(path) or dur
        q, snr = await asyncio.get_running_loop().run_in_executor(
            None, _quality_of, path
        )
        repo_utterances.update_utt(
            row.id,
            seg_path=rel,
            seg_dur_ms=int(actual),
            quality=round(float(q), 4),
            enrollable=dur >= min_ms,
        )
        async with lock:
            sliced += 1
            done_n += 1
        if done_n % 10 == 0 or done_n == total:
            _emit(ctx, done_n / max(1, total), {"sliced": sliced, "skipped": skipped, "n": done_n})
        _ = snr

    await asyncio.gather(*(_one(r) for r in todo))

    # 短片段：不切片、不建库，标记 enrollable=0（⑦ 会给它 SHORT_FOLLOW，M4/TC-053）
    short_n = 0
    for row in rows:
        dur = int(row.end_ms) - int(row.start_ms)
        want = dur >= min_ms
        if bool(row.enrollable) != want:
            repo_utterances.update_utt(row.id, enrollable=want, seg_path=None if not want else row.seg_path)
        if not want:
            short_n += 1

    log.info(
        "切片完成 切片=%d 复用=%d 短片段=%d（不建库）",
        sliced, skipped, short_n,
    )
    return {
        "segments": sliced,
        "reused": skipped,
        "short_segments": short_n,
        "total_utterances": len(rows),
    }


def _wav_duration_ms(path: Any) -> int | None:
    try:
        with wave.open(str(path), "rb") as w:
            return int(w.getnframes() / float(w.getframerate()) * 1000)
    except (OSError, wave.Error):
        return None


def _quality_of(path: Any) -> tuple[float, float]:
    """executor 内跑：读 wav → RMS/SNR 评分（quality.py 是纯函数）。"""

    from src.voice.extractor import read_wav_pcm

    try:
        pcm = read_wav_pcm(path)
    except (OSError, wave.Error, ValueError):
        return 1e-3, 0.0
    return score_quality(pcm)


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.SEGMENT, ratio, detail))
