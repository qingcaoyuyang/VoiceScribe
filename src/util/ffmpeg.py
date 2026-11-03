"""ffmpeg / ffprobe 子进程封装（T-009 ~ T-011，§3.1）。

CPU 密集活全部走 asyncio subprocess，不阻塞事件循环（《03》§6.1）。
职责单一：抽轨/归一化/切片/探测/峰值，不含任何业务逻辑与 DB。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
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

MEDIA_TYPES: Final[dict[str, str]] = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
}

# 豆包录音文件识别 2.0 的 format 白名单（文档 md_2606791 §format）
ASR_FORMATS: Final[frozenset[str]] = frozenset(
    {"wav", "mp3", "ogg", "pcm", "spx", "amr", "aac", "m4a"}
)


def asr_format_for(path: Path) -> str:
    """上传给云端的 format 声明 —— 必须与上传文件的真实容器一致。

    S0 起上传的是用户原文件（mp3/m4a/wav），不能再像旧版那样写死 wav/raw，
    否则云端会拿 wav 解析器去读 mp3，结果必然是乱码或空稿。
    """

    ext = Path(path).suffix.lstrip(".").lower()
    return ext if ext in ASR_FORMATS else "mp3"  # 未知容器由 ① 阶段兜底派生为 mp3


def media_type_for(path: Path) -> str:
    """播放 / 试听流的 Content-Type（按真实容器给，mp3 不能再报 audio/wav）。"""

    return MEDIA_TYPES.get(Path(path).suffix.lstrip(".").lower(), "application/octet-stream")


@dataclass
class AudioInfo:
    """探测结果（§3.1 签名契约）。"""

    duration_ms: int
    sample_rate: int
    channels: int
    size_bytes: int
    codec: str
    kind: Literal["audio", "video"]
    bits: int = 16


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
        bits=int(astream.get("bits_per_sample") or astream.get("bits_per_raw_sample") or 16),
    )


async def transcode_to_mp3(
    src: Path,
    dst: Path,
    *,
    bitrate_kbps: int,
    on_progress: ProgressCb = None,
    total_ms: int | None = None,
) -> AudioInfo:
    """把任意音轨转成 16k/mono MP3；码率由调用方经白名单校验。"""

    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-y", "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k", "-f", "mp3",
        "-progress", "pipe:1",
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
            result = on_progress(ratio)
            if asyncio.iscoroutine(result):
                await result
    err = (await proc.stderr.read()).decode("utf-8", "replace")
    rc = await proc.wait()
    if rc != 0 or not dst.exists() or dst.stat().st_size < 1024:
        dst.unlink(missing_ok=True)
        raise AudioUnsupported(f"音频转码失败（ffmpeg rc={rc}）：{err.strip()[:200] or '无输出'}")
    if on_progress is not None and last_ratio < 1.0:
        result = on_progress(1.0)
        if asyncio.iscoroutine(result):
            await result
    return await probe(dst)


async def to_playback(
    src: Path,
    dst: Path,
    *,
    on_progress: ProgressCb = None,
    total_ms: int | None = None,
) -> AudioInfo:
    """① Ingest 兜底：源容器不可直用时，抽音轨（视频自动分离）+ 转 16k/mono mp3。"""

    return await transcode_to_mp3(
        src,
        dst,
        bitrate_kbps=64,
        on_progress=on_progress,
        total_ms=total_ms,
    )


async def concat_to_wav(srcs: list[Path], dst: Path) -> AudioInfo:
    """把多个音频按给定顺序拼成一个 16k/mono wav（T-212 工程合并用）。

    合并后必须是**一条整体音频**（用户原话「合并后变成一个工程，一条整体的语音」），
    所以统一解码再拼接，而不是各留各的容器：源可能是 mp3/m4a/wav 混合，
    concat demuxer 要求编码一致，因此这里一律先转 16k/mono pcm 再拼，最稳妥。
    产出的时间轴 = 各源时长按顺序首尾相接，逐字稿的偏移量按同一口径累加（见 src/merge.py）。
    """

    if not srcs:
        raise AudioUnsupported("没有可拼接的音频")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    for s in srcs:
        cmd += ["-i", str(s)]
    if len(srcs) == 1:
        cmd += ["-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst)]
    else:
        # filter_complex concat：先把每路归一到 16k/mono，再首尾相接成一轨
        parts = "".join(f"[{i}:a]aresample={SAMPLE_RATE},aformat=channel_layouts=mono[a{i}];"
                        for i in range(len(srcs)))
        joins = "".join(f"[a{i}]" for i in range(len(srcs)))
        cmd += [
            "-filter_complex", f"{parts}{joins}concat=n={len(srcs)}:v=0:a=1[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(dst),
        ]
    # ffmpeg 本地一次性短命令（T-212 合并拼接）：不驻留、不占端口 —— single_port 白名单口径
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _out, err = await proc.communicate()
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size < 1024:
        if dst.exists():
            dst.unlink(missing_ok=True)
        msg = err.decode("utf-8", "replace").strip()[:200] or "无输出"
        raise AudioUnsupported(f"音频合并失败（ffmpeg rc={proc.returncode}）：{msg}")
    return await probe(dst)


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


def decode_pcm16(path: Path, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """任意容器 → 16k/mono int16 PCM（声纹提取 / 质量分用，不落盘）。

    快路径：文件本身就是 16k/mono/s16 的 wav 时直接 wave 读，省一次 ffmpeg 进程。
    其余（mp3/m4a/…) 走 ffmpeg 管道解码。int16 而非 float32：
    1h 音频常驻 115MB（float32 要 230MB），转换按需在切片时做。
    """

    try:
        with wave.open(str(path), "rb") as w:
            if (
                w.getframerate() == sample_rate
                and w.getnchannels() == 1
                and w.getsampwidth() == 2
                and w.getcomptype() == "NONE"
            ):
                return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    except (OSError, wave.Error):
        pass

    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
         "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0 or len(proc.stdout) < 3200:
        raise AudioUnsupported(f"音频解码失败：{Path(path).name}")
    raw = proc.stdout[: len(proc.stdout) - (len(proc.stdout) % 2)]
    return np.frombuffer(raw, dtype=np.int16)


def decode_window_pcm16(
    path: Path, start_ms: int, end_ms: int, *, sample_rate: int = SAMPLE_RATE
) -> np.ndarray:
    """只解码指定时间窗（声纹单句建档用）。

    与 decode_pcm16 的区别不是「少读几个字节」—— ffmpeg 会按 seek 跳过前面的内容，
    不会把整段录音先解成 PCM 再切片。长音频反复建档时，这是峰值内存与延迟的关键。
    """

    start = max(0, int(start_ms))
    end = max(start + 1, int(end_ms))
    duration_ms = end - start
    proc = subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-ss", f"{start / 1000.0:.3f}", "-t", f"{duration_ms / 1000.0:.3f}",
            "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate),
            "-f", "s16le", "-",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or len(proc.stdout) < 3200:
        raise AudioUnsupported(f"音频窗口解码失败：{Path(path).name}")
    raw = proc.stdout[: len(proc.stdout) - (len(proc.stdout) % 2)]
    return np.frombuffer(raw, dtype=np.int16)


def compute_peaks_sync(
    src: Path, samples: int = 4000, duration_ms: int | None = None
) -> list[float]:
    """波形峰值：任意容器 → ffmpeg 解码 s16le 流，按时间分桶取 max|·|。

    流式读取、常量内存（不再整段读进内存）。桶数恒定 = samples（TC-037）。
    """

    if not duration_ms:
        p = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(src)],
            capture_output=True, text=True, check=False,
        )
        try:
            duration_ms = int(float((p.stdout or "0").strip()) * 1000)
        except ValueError:
            duration_ms = 0

    total = max(1, int(max(0, duration_ms) / 1000.0 * SAMPLE_RATE))
    bucket = max(1, (total + samples - 1) // samples)
    out = np.zeros(samples, dtype=np.float32)

    proc = subprocess.Popen(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src),
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    idx = 0
    try:
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            chunk = chunk[: len(chunk) - (len(chunk) % 2)]
            if not chunk:
                continue
            arr = np.abs(
                np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
            )
            n = arr.size
            first = min(idx // bucket, samples - 1)
            last = min((idx + n - 1) // bucket, samples - 1)
            for b in range(first, last + 1):
                lo = max(0, b * bucket - idx)
                hi = min(n, (b + 1) * bucket - idx)
                if hi > lo:
                    v = float(arr[lo:hi].max())
                    if v > out[b]:
                        out[b] = v
            idx += n
    finally:
        proc.stdout.close()
        proc.wait()
    return [round(float(v), 4) for v in out]


async def compute_peaks(
    src: Path, samples: int = 4000, duration_ms: int | None = None
) -> list[float]:
    """compute_peaks_sync 的异步壳（解码是 CPU+IO 密集，丢 executor）。"""

    return await asyncio.get_running_loop().run_in_executor(
        None, compute_peaks_sync, src, samples, duration_ms
    )


def validate_limits(info: AudioInfo) -> None:
    """>5h 或 >512MB → 抛 AudioTooLarge（TC-016：本地拦截，不发网络请求）。"""

    if info.duration_ms > MAX_AUDIO_MS or info.size_bytes > MAX_UPLOAD_BYTES:
        raise AudioTooLarge(duration_ms=info.duration_ms, size_bytes=info.size_bytes)


def is_supported_ext(ext: str) -> bool:
    e = ext.lstrip(".").lower()
    return e in AUDIO_EXTS or e in VIDEO_EXTS
