"""音频 Range 流、波形峰值、即时切片试听（T-031~T-037，《03》§3.10）。

S0：工程目录里不再有 audio_16k.wav。播放/上传共用同一个「时间轴基准」文件
（源文件，或容器不可直用时派生的 audio_play.mp3），见 ProjectFiles.play_audio。
切片试听不落盘：ffmpeg 管道 → StreamingResponse（TC-036 首次 <300ms）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse

from src.api.schemas import ok, vs
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported, InvalidRequest, ProjectNotFound
from src.storage import files as files_mod
from src.storage import repo_projects
from src.util import ffmpeg

log = get_logger(__name__)

router = APIRouter(tags=["audio"])

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
PEAK_SAMPLES = 4000  # TC-037：2h 音频也 ≤4000 点
CHUNK = 256 * 1024


def _files(request: Request, pid: str) -> tuple[files_mod.ProjectFiles, Path]:
    st = vs(request)
    if repo_projects.get_project(pid) is None:
        raise ProjectNotFound(f"工程不存在：{pid}")
    pf = files_mod.ProjectFiles(st.settings.projects_dir, pid)
    path = pf.play_audio()
    if path is None or not path.exists():
        raise AudioUnsupported("该工程还没有可播放的音频（处理未完成）")
    return pf, path


@router.get("/api/projects/{pid}/audio")
async def get_audio(request: Request, pid: str) -> Response:
    """HTTP Range 流（TC-033：拖动进度条不断流）。

    支持 Range: bytes=start-end → 206 + Content-Range；无 Range → 200 全量。
    Accept-Ranges 恒声明，浏览器 audio 元素靠它做 seek。
    """

    _pf, path = _files(request, pid)
    size = path.stat().st_size
    media = ffmpeg.media_type_for(path)

    rng = request.headers.get("range")
    if not rng:
        return StreamingResponse(
            _iter_file(path, 0, size),
            media_type=media,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(size),
                "Cache-Control": "private, max-age=3600",
            },
        )

    m = _RANGE_RE.search(rng)
    if not m:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    raw_start, raw_end = m.group(1), m.group(2)
    if raw_start == "" and raw_end == "":
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    if raw_start == "":
        # suffix range: bytes=-N → 最后 N 字节
        length = min(int(raw_end), size)
        start = size - length
        end = size - 1
    else:
        start = int(raw_start)
        end = int(raw_end) if raw_end else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    length = end - start + 1
    return StreamingResponse(
        _iter_file(path, start, length),
        status_code=206,
        media_type=media,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(length),
            "Cache-Control": "private, max-age=3600",
        },
    )


async def _iter_file(path: Any, start: int, length: int) -> Any:
    """按 Range 分块产出字节（用同步文件 IO 放 executor，避免堵住事件循环）。"""

    import asyncio

    loop = asyncio.get_running_loop()
    remaining = length
    offset = start
    while remaining > 0:
        n = min(CHUNK, remaining)
        data = await loop.run_in_executor(None, _read_at, path, offset, n)
        if not data:
            break
        yield data
        offset += len(data)
        remaining -= len(data)


def _read_at(path: Any, offset: int, n: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(n)


@router.get("/api/projects/{pid}/peaks")
async def get_peaks(request: Request, pid: str, samples: int = PEAK_SAMPLES) -> dict[str, Any]:
    """波形峰值缓存（TC-037：≤4000 点；二次请求走 peaks.json 缓存文件）。"""

    pf, path = _files(request, pid)
    n = max(64, min(samples, PEAK_SAMPLES))
    cache = pf.peaks
    cached = pf.read_json(cache)
    if isinstance(cached, dict) and cached.get("samples") == n and cached.get("peaks"):
        return ok(cached)
    proj = repo_projects.get_project(pid)
    peaks = await ffmpeg.compute_peaks(
        path, samples=n, duration_ms=(proj.duration_ms if proj else None)
    )
    payload = {
        "samples": n,
        "duration_ms": (proj.duration_ms if proj else None),
        "peaks": peaks,
    }
    pf.write_json(cache, payload)
    return ok(payload)


@router.get("/api/projects/{pid}/segment")
async def get_segment(request: Request, pid: str, start: int, end: int) -> StreamingResponse:
    """即时切片试听（TC-036：不落盘，ffmpeg 管道 → 16k mono wav 流）。

    start/end 单位毫秒。候选试听、代表片段试听都走这里。
    """

    _pf, path = _files(request, pid)
    if start < 0:
        raise InvalidRequest("切片区间非法：start 不能为负数")
    if end <= start:
        raise InvalidRequest("切片区间非法：end 必须大于 start")
    if end - start > 120_000:
        raise InvalidRequest("单次切片不超过 120 秒")
    return StreamingResponse(
        ffmpeg.slice_to_stream(path, start, end),
        media_type="audio/wav",
        headers={"Cache-Control": "private, max-age=600", "Accept-Ranges": "none"},
    )
