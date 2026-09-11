"""TOS 中转客户端（T-012，§3.2）。

H9：全项目只有本文件与 asr_client.py 允许发起付费/外网调用。
R8：处理完成即删除云端副本（⑧ Cleanup）。
预签名 URL 含签名 —— 日志中一律经 util.secret 脱敏（H6）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from src.config import Settings
from src.logging_setup import get_logger
from src.pipeline.errors import ConfigMissing, TosUploadFailed
from src.util.ids import object_key
from src.util.secret import mask_url

log = get_logger(__name__)

ProgressCb = Callable[[float], Awaitable[None] | None] | None


class TosClient:
    def __init__(self, s: Settings) -> None:
        if not (s.tos_ak and s.tos_sk and s.tos_bucket):
            raise ConfigMissing("TOS 凭据未配置（VS_TOS_AK / VS_TOS_SK / VS_TOS_BUCKET）")
        self._s = s
        self._client: Any = None

    def _c(self) -> Any:
        """惰性建连（executor 线程内首次调用时创建）。"""

        if self._client is None:
            import tos  # H9：SDK 只在本文件出现

            self._client = tos.TosClientV2(
                ak=self._s.tos_ak,
                sk=self._s.tos_sk,
                endpoint=self._s.tos_endpoint,
                region=self._s.tos_region,
            )
        return self._client

    async def upload(self, local: Path, key: str, *, on_progress: ProgressCb = None) -> int:
        """put_object_from_file（executor 内跑，SDK 是同步的）。幂等：同 key 覆盖。

        实测基准：51.4MB / 14.1s。on_progress 只有 0→1 两个点（SDK 不带回调时
        用文件体积估算无意义，宁可诚实给两点，不伪造百分比）。
        """

        size = local.stat().st_size

        def _do() -> None:
            self._c().put_object_from_file(self._s.tos_bucket, key, str(local))

        if on_progress is not None:
            res = on_progress(0.0)
            if asyncio.iscoroutine(res):
                await res
        try:
            await asyncio.get_running_loop().run_in_executor(None, _do)
        except Exception as exc:
            raise TosUploadFailed(f"上传云端中转失败，请检查网络（{type(exc).__name__}）") from exc
        if on_progress is not None:
            res = on_progress(1.0)
            if asyncio.iscoroutine(res):
                await res
        log.info("TOS 上传完成 key=%s size=%.1fMB url=%s", key, size / 1048576.0,
                 mask_url(f"https://{self._s.tos_bucket}.{self._s.tos_endpoint}/{key}"))
        return size

    def presign(self, key: str, ttl_sec: int | None = None) -> str:
        """生成限时 GET URL（默认 VS_PRESIGN_TTL=3600s）。

        ⚠️ 返回值含签名，调用方打日志前必须 mask_url()（H6）。
        """

        import tos

        ttl = int(ttl_sec or self._s.presign_ttl_sec)
        pre = self._c().pre_signed_url(
            tos.HttpMethodType.Http_Method_Get, self._s.tos_bucket, key, expires=ttl
        )
        return str(pre.signed_url)

    async def presign_async(self, key: str, ttl_sec: int | None = None) -> str:
        return await asyncio.get_running_loop().run_in_executor(None, self.presign, key, ttl_sec)

    async def delete(self, key: str) -> bool:
        """⑧ Cleanup：删除云端副本（R8 隐私承诺）。"""

        def _do() -> None:
            self._c().delete_object(self._s.tos_bucket, key)

        try:
            await asyncio.get_running_loop().run_in_executor(None, _do)
        except Exception as exc:
            from src.pipeline.errors import TosCleanupFailed

            raise TosCleanupFailed(f"云端副本清理失败，可在设置页重试（{type(exc).__name__}）") from exc
        log.info("TOS 副本已删除 key=%s", key)
        return True

    async def exists(self, key: str) -> bool:
        """验收用：证明 Cleanup 生效。"""

        def _do() -> bool:
            try:
                self._c().head_object(self._s.tos_bucket, key)
                return True
            except Exception:
                return False

        return bool(await asyncio.get_running_loop().run_in_executor(None, _do))

    @staticmethod
    def make_key(project_id: str, ext: str = "wav") -> str:
        """中转对象键：transit/<pid>/<utc_ms>.<ext>。

        S0：扩展名即「内容声明」—— 上传的是用户原文件（mp3/m4a/wav），
        重跑时靠它判断 TOS 里那份是不是本次要用的音频。
        """

        return object_key(project_id, (ext or "wav").lstrip(".").lower())

    @staticmethod
    def ext_of(key: str) -> str:
        """从 key 反推容器（无扩展名按 wav 处理，兼容旧键）。"""

        name = key.rsplit("/", 1)[-1]
        return name.rsplit(".", 1)[-1].lower() if "." in name else "wav"
