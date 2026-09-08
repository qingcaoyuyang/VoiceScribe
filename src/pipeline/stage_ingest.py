"""① Ingest：探测 + 归一化 + 限制校验 + 落库工程元信息（T-017）。

H10：不直接写 DB —— 产物放 ctx.audio_info，由编排器/路由层统一回写。
但工程元信息（duration/sample_rate）属于阶段产物的一部分，
这里通过返回 detail 交给编排器落库，符合《03》§3.6 的约定。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported
from src.util import ffmpeg

if TYPE_CHECKING:  # 运行时不导入 orchestrator：避免 orchestrator ↔ stage 的循环依赖
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """从 source.* 产出 audio_16k.wav；已有则直接复用（断点续跑幂等）。"""

    files = ctx.files
    proj_source = _find_source(files.dir)
    if proj_source is None:
        raise AudioUnsupported("工程目录中未找到源文件（source.*）")

    # 幂等：audio_16k.wav 已存在且可探测 → 跳过转码（TC-064 断点续跑省时）
    info: ffmpeg.AudioInfo | None = None
    if files.audio_16k.exists():
        try:
            info = await ffmpeg.probe(files.audio_16k)
            log.info("复用已归一化音频 %s (%.1fs)", files.audio_16k.name,
                     info.duration_ms / 1000.0)
        except AudioUnsupported:
            info = None
    if info is None:
        src_info = await ffmpeg.probe(proj_source)
        ffmpeg.validate_limits(src_info)

        def _cb(ratio: float) -> None:
            _emit_sync(ctx, ratio, {"normalizing": True})

        info = await ffmpeg.normalize(
            proj_source, files.audio_16k, on_progress=_cb, total_ms=src_info.duration_ms
        )
        log.info(
            "归一化完成 %.1fs → 16k/mono/s16 (%.1fMB)",
            src_info.duration_ms / 1000.0, info.size_bytes / 1048576.0,
        )

    ffmpeg.validate_limits(info)
    ctx.audio_path = files.audio_16k
    ctx.audio_info = {
        "duration_ms": info.duration_ms,
        "sample_rate": info.sample_rate,
        "channels": info.channels,
        "size_bytes": info.size_bytes,
        "codec": info.codec,
        "kind": info.kind,
        "source_path": str(proj_source),
    }
    return dict(ctx.audio_info)


def _find_source(proj_dir: Path) -> Path | None:
    cands = sorted(proj_dir.glob("source.*"))
    return cands[0] if cands else None


def _emit_sync(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    """同步进度回调：normalize 的 on_progress 在事件循环线程调用（非阻塞解析）。"""

    import contextlib

    from src.constants import Stage

    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮转码
        ctx.bus.publish(_make(ctx, Stage.INGEST, ratio, detail))


def _make(ctx: TaskContext, stage: int, ratio: float, detail: dict[str, Any]):  # type: ignore[no-untyped-def]
    from src.pipeline.events import make_event

    return make_event(ctx.project_id, ctx.task_id, stage, ratio, detail)
