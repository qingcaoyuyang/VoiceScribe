"""ffmpeg / ffprobe 子进程封装（T-009 ~ T-011，§3.1）。

CPU 密集活全部走 asyncio subprocess，不阻塞事件循环（《03》§6.1）。
职责单一：抽轨/归一化/切片/探测/峰值，不含任何业务逻辑与 DB。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import numpy as np

from src.constants import MAX_AUDIO_MS, MAX_UPLOAD_BYTES, SAMPLE_RATE
from src.logging_setup import get_logger
from src.pipeline.errors import AudioTooLarge, AudioUnsupported

log = get_logger(__name__)

ProgressCb = Callable[[float], Awaitable[None] | None] | None

FFMPEG: Final[str] = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE: Final[str] = shutil.which("ffprobe") or "ffprobe"

# 白名单：上传接口在落盘前做扩展名检查（TC-039 损坏文件由 probe 兜底）
AUDIO_EXTS: Final[frozenset[str]] = frozenset(
    {"mp3", "wav", "m4a", "aac", "flac", "ogg", "opus", "wma", "aiff", "amr", "mka"}
)
VIDEO_EXTS: Final[frozenset[str]] = frozenset(
    {"mp4", "mov", "mkv", "avi", "webm", "flv", "wmv", "m4v", "ts"}
)


@dataclass
class AudioInfo:
    """探测结果（§3.1 签名契约）。"""

    duration_ms: int
    sample_rate: int
    channels: int
    size_bytes: int
    codec: str
    kind: Literal["audio", "video"]


async def probe(path: Path) -> AudioInfo:
    """ffprobe -show_format -show_streams → 结构化。kind 由是否含 video stream 判定。"""

    cmd = [
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, _err = await proc.communicate()
    if proc.returncode != 0:
        raise AudioUnsupported(
            f"无法解析该音视频格式，请转成 mp3/wav/m4a 后重试（{Path(path).name}）"
        )
    try:
        data = json.loads(out.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise AudioUnsupported(f"探测输出不可解析：{Path(path).name}") from exc

    streams = data.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "audio"
            # 封面图（attached_pic=1）不是音轨，跳过；正常音轨该值为 0
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if astream is None:
        raise AudioUnsupported(f"文件中未找到音轨：{Path(path).name}")

    fmt = data.get("format") or {}
    dur = float(fmt.get("duration") or astream.get("duration") or 0.0)
    try:
        size = int(fmt.get("size") or Path(path).stat().st_size)
    except OSError:
        size = 0
    return AudioInfo(
        duration_ms=round(dur * 1000),
        sample_rate=int(astream.get("sample_rate") or 0),
        channels=int(astream.get("channels") or 1),
        size_bytes=size,
        codec=str(astream.get("codec_name") or ""),
        kind="video" if vstream is not None else "audio",
    )


async def normalize(
    src: Path,
    dst: Path,
    *,
    on_progress: ProgressCb = None,
    total_ms: int | None = None,
) -> AudioInfo:
    """① Ingest 核心：抽音轨（视频自动分离）+ 转 16kHz/mono/pcm_s16le wav。

    -progress pipe:1 的 out_time_ms 驱动进度回调（TC-010：单调递增到 1.0）。
    实测基准：28min 音频约 10s。
    """

    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-y", "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        "-f", "wav", "-progress", "pipe:1",
        str(dst),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdout is not None and proc.stderr is not None

    info_known = total_ms or 0
    last_ratio = 0.0
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("out_time_ms=") and info_known > 0 and on_progress is not None:
            try:
                us = int(text.split("=", 1)[1])
            except ValueError:
                continue
            ratio = min(1.0, max(last_ratio, us / 1000.0 / info_known))
            last_ratio = ratio
            res = on_progress(ratio)
            if asyncio.iscoroutine(res):
                await res
    err = (await proc.stderr.read()).decode("utf-8", "replace")
    rc = await proc.wait()
    if rc != 0 or not dst.exists() or dst.stat().st_size < 1024:
        if dst.exists():
            dst.unlink(missing_ok=True)
        raise AudioUnsupported(f"音频转码失败（ffmpeg rc={rc}）：{err.strip()[:200] or '无输出'}")
    if on_progress is not None and last_ratio < 1.0:
        res = on_progress(1.0)
        if asyncio.iscoroutine(res):
            await res
    return await probe(dst)


async def slice_wav(src: Path, dst: Path, start_ms: int, end_ms: int) -> None:
    """⑤ Segment：切单段为 16kHz mono wav（-ss/-to 精确到 ms）。"""

    dst.parent.mkdir(parents=True, exist_ok=True)
    dur_ms = max(1, int(end_ms) - int(start_ms))
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-ss", f"{start_ms / 1000.0:.3f}", "-t", f"{dur_ms / 1000.0:.3f}",
        "-i", str(src),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        str(dst),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0 or not dst.exists():
        raise AudioUnsupported(
            f"切片失败 {start_ms}-{end_ms}ms：{err.decode('utf-8', 'replace').strip()[:200]}"
        )


async def slice_bytes(src: Path, start_ms: int, end_ms: int) -> bytes:
    """P3 试听用：即时切片不落盘（避免 segments/ 文件爆炸），返回 wav 字节。"""

    dur_ms = max(1, int(end_ms) - int(start_ms))
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{start_ms / 1000.0:.3f}", "-t", f"{dur_ms / 1000.0:.3f}",
        "-i", str(src),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        "-f", "wav", "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdout is not None
    data = await proc.stdout.read()
    await proc.wait()
    if proc.returncode != 0 or len(data) < 64:
        raise AudioUnsupported(f"即时切片失败 {start_ms}-{end_ms}ms")
    return data


async def slice_to_stream(src: Path, start_ms: int, end_ms: int, chunk: int = 64 * 1024):  # type: ignore[no-untyped-def]
    """流式返回切片 wav 字节（AsyncIterator，§3.1）。"""

    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{start_ms / 1000.0:.3f}", "-t", f"{max(1, end_ms - start_ms) / 1000.0:.3f}",
        "-i", str(src),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        "-f", "wav", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    try:
        while True:
            data = await proc.stdout.read(chunk)
            if not data:
                break
            yield data
    finally:
        await proc.wait()


async def compute_peaks(src: Path, samples: int = 4000) -> list[float]:
    """P3 波形预生成：读 wav → 分桶取绝对值峰值（TC-037：≤4000 点）。

    audio_16k.wav 恒为 16k/mono/s16，直接 wave 模块读取，比 ffmpeg 管道快。
    """

    def _peaks() -> list[float]:
        with wave.open(str(src), "rb") as w:
            n = w.getnframes()
            raw = w.readframes(n)
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if pcm.size == 0:
            return []
        k = max(1, min(samples, pcm.size))
        # 尾部补零到整桶，reshape 后每桶取 max|·|
        pad = (-pcm.size) % k
        if pad:
            pcm = np.concatenate([pcm, np.zeros(pad, dtype=np.float32)])
        buckets = pcm.reshape(k, -1)
        peak = np.abs(buckets).max(axis=1)
        return [round(float(v), 4) for v in peak]

    return await asyncio.get_running_loop().run_in_executor(None, _peaks)


def validate_limits(info: AudioInfo) -> None:
    """>5h 或 >512MB → 抛 AudioTooLarge（TC-016：本地拦截，不发网络请求）。"""

    if info.duration_ms > MAX_AUDIO_MS or info.size_bytes > MAX_UPLOAD_BYTES:
        raise AudioTooLarge(duration_ms=info.duration_ms, size_bytes=info.size_bytes)


def is_supported_ext(ext: str) -> bool:
    e = ext.lstrip(".").lower()
    return e in AUDIO_EXTS or e in VIDEO_EXTS


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
