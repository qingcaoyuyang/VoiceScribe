"""② Upload：时间轴基准音频 → TOS 中转 + 预签名 GET URL（T-017）。

S0：上传的就是工程里唯一的那个音频（源文件或派生 audio_play.*），不再有 audio_16k.wav。

H9：付费/外网调用只发生在 cloud/*；本阶段只是发起者。
H6：预签名 URL 含签名，任何落盘/日志/事件里只出现 mask_url() 后的形式。
幂等：同一 key 覆盖上传；--no-cloud 直接跳过（零网络请求）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.cloud.tos_client import TosClient
from src.constants import Stage
from src.logging_setup import get_logger
from src.pipeline.errors import AudioUnsupported
from src.pipeline.events import make_event
from src.storage import repo_projects
from src.util import ffmpeg
from src.util.secret import mask_url

if TYPE_CHECKING:  # 运行时不导入 orchestrator：避免 orchestrator ↔ stage 的循环依赖
    from src.pipeline.orchestrator import TaskContext

log = get_logger(__name__)


async def run(ctx: TaskContext) -> dict[str, Any]:
    """→ detail（编排器负责落 stage_2.json 与进度收尾）。"""

    if ctx.no_cloud:
        log.info("no-cloud 模式：跳过云端上传 project=%s", ctx.project_id)
        return {"skipped": True, "reason": "no_cloud"}

    audio = ctx.audio_path or ctx.files.play_audio()
    if audio is None or not audio.exists():
        raise AudioUnsupported("缺少可上传的音频，请先完成「解析音频」阶段")

    tos = TosClient(ctx.settings)
    key = ctx.tos_key or TosClient.make_key(ctx.project_id, ffmpeg.asr_format_for(audio))
    ctx.tos_key = key

    def _cb(ratio: float) -> None:
        _emit(ctx, ratio, {"uploading": True, "tos_key": key})

    size = await tos.upload(audio, key, on_progress=_cb)
    url = await tos.presign_async(key)
    ctx.audio_url = url
    # asr_task_id 与 tos_key 是「不重复付费」的凭证，提交前就必须落库（TC-010）
    repo_projects.update_task(ctx.task_id, tos_key=key)
    log.info("云端中转就绪 key=%s size=%.1fMB url=%s", key, size / 1048576.0, mask_url(url))
    return {"tos_key": key, "size_bytes": size, "url": mask_url(url)}


def _emit(ctx: TaskContext, ratio: float, detail: dict[str, Any]) -> None:
    import contextlib

    with contextlib.suppress(Exception):  # 进度事件失败不能拖垮上传
        ctx.bus.publish(make_event(ctx.project_id, ctx.task_id, Stage.UPLOAD, ratio, detail))
