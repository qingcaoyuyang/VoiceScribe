"""① Ingest：探测 + 判定「原件直用 / 派生紧凑音频」+ 限制校验 + 落库工程元信息（T-017）。

S0 音频层瘦身的关键判定（必须与 ProjectFiles.play_audio 完全一致，否则时间轴错位）：
  * 源容器 ∈ PLAY_EXTS（mp3/wav/m4a）→ **原件直用**，不产出任何派生音频。
    播放走 source 的 HTTP Range 流，云端上传的也是同一个 source → 时间轴天然对齐。
  * 否则（flac/ogg/opus/wma/amr/…/视频）→ 派生一份 16k/mono/64kbps mp3（约 8KB/s）。
    旧版一律转 16k/mono/s16 PCM WAV（32KB/s），是工程目录膨胀 2~5 倍的根因。

H10：不直接写 DB —— 产物放 ctx.audio_info，由编排器/路由层统一回写。
但工程元信息（duration/sample_rate）属于阶段产物的一部分，
这里通过返回 detail 交给编排器落库，符合《03》§3.6 的约定。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.constants import PLAY_EXTS
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported
from src.util import ffmpeg

if TYPE_CHECKING:  # 运行时不导入 orchestrator：避免 orchestrator ↔ stage 的循环依赖
    from src.pipeline.events import ProgressEvent
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """决定播放/上传共用的音频路径（原件或派生），并落工程元信息。"""

    files = ctx.files
    proj_source = _find_source(files.dir)
    if proj_source is None:
        raise AudioUnsupported("工程目录中未找到源文件（source.*）")

    ext = proj_source.suffix.lstrip(".").lower()
    if ext in PLAY_EXTS:
        info = await ffmpeg.probe(proj_source)
        ffmpeg.validate_limits(info)
        ctx.audio_path = proj_source
        log.info(
            "原件直用（%s）：不派生音频，工程目录只存源文件 %.1fMB",
            ext, info.size_bytes / 1048576.0,
        )
    else:
        info = await _derive(ctx, proj_source, files)
        ffmpeg.validate_limits(info)
        log.info(
            "派生紧凑音频完成 %.1fs → 16k/mono/mp3 64k (%.1fMB)",
            info.duration_ms / 1000.0, info.size_bytes / 1048576.0,
        )

    ctx.audio_info = {
        "duration_ms": info.duration_ms,
        "sample_rate": info.sample_rate,
        "channels": info.channels,
        "size_bytes": info.size_bytes,
        "codec": info.codec,
        "kind": info.kind,
        "source_path": str(proj_source),
        "audio_path": str(ctx.audio_path),
        "direct": ctx.audio_path == proj_source,
    }
    return dict(ctx.audio_info)


async def _derive(ctx: TaskContext, proj_source: Path, files: Any) -> ffmpeg.AudioInfo:
    """非直用容器 → audio_play.mp3（幂等：已存在且可探测则复用，TC-064）。"""

    src_info = await ffmpeg.probe(proj_source)
    ffmpeg.validate_limits(src_info)
    dst = files.play_derived("mp3")
    if dst.exists():
        try:
            old = await ffmpeg.probe(dst)
            log.info("复用已派生音频 %s (%.1fs)", dst.name, old.duration_ms / 1000.0)
            ctx.audio_path = dst
            return old
        except AudioUnsupported:
            pass

    def _cb(ratio: float) -> None:
        _emit_sync(ctx, ratio, {"normalizing": True})

    info = await ffmpeg.to_playback(
        proj_source, dst, on_progress=_cb, total_ms=src_info.duration_ms
    )
    ctx.audio_path = dst
    return info


def _find_source(proj_dir: Path) -> Path | None:
    cands = sorted(proj_dir.glob("source.*"))
    return cands[0] if cands else None


def _emit_sync(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    """同步进度回调：normalize 的 on_progress 在事件循环线程调用（非阻塞解析）。"""

    import contextlib

    from src.constants import Stage

    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮转码
        ctx.bus.publish(_make(ctx, Stage.INGEST, ratio, detail))


def _make(ctx: TaskContext, stage: int, ratio: float, detail: dict[str, Any]) -> ProgressEvent:
    from src.pipeline.events import make_event

    return make_event(ctx.project_id, ctx.task_id, stage, ratio, detail)
