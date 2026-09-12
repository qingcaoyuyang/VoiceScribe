"""错误分类与用户可读文案（《03》§3.9，H8：禁止裸抛通用异常）。

每个业务异常都带 ErrorCode + retryable + 面向用户的中文文案。
编排器只认 VoiceScribeError 子类，其余一律归为 INTERNAL。
"""

from __future__ import annotations

from src.constants import ErrorCode
from src.util.secret import scrub


class VoiceScribeError(Exception):
    """全部业务异常的基类。"""

    error_code: ErrorCode = ErrorCode.INTERNAL
    retryable: bool = False
    status_code: int = 500  # 映射到 HTTP

    def __init__(self, message: str, *, detail: dict[str, object] | None = None) -> None:
        # H6：异常消息也过脱敏，避免 URL/凭据随栈冒出去
        super().__init__(scrub(message))
        self.message = scrub(message)
        self.detail = detail or {}

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": False,
            "error_code": str(self.error_code),
            "message": self.message,
            "retryable": self.retryable,
            "detail": self.detail,
        }


class ConfigMissing(VoiceScribeError):
    error_code = ErrorCode.CONFIG_MISSING
    status_code = 500


class AudioTooLarge(VoiceScribeError):
    error_code = ErrorCode.AUDIO_TOO_LARGE
    retryable = False
    status_code = 400

    def __init__(self, duration_ms: int | None = None, size_bytes: int | None = None) -> None:
        parts: list[str] = []
        if duration_ms is not None and duration_ms > 5 * 3600_000:
            parts.append(f"时长 {duration_ms / 3600_000:.1f} 小时")
        if size_bytes is not None and size_bytes > 512 * 1024**2:
            parts.append(f"体积 {size_bytes / 1048576:.0f}MB")
        super().__init__(
            "音频超过云端上限（5 小时 / 512MB）"
            + (f"：{('、'.join(parts))}" if parts else "")
            + "，请裁剪后重试"
        )


class AudioUnsupported(VoiceScribeError):
    error_code = ErrorCode.AUDIO_UNSUPPORTED
    retryable = False
    status_code = 400


class AuthFailed(VoiceScribeError):
    error_code = ErrorCode.AUTH_FAILED
    retryable = True
    status_code = 401

    def __init__(self, message: str = "语音服务 API Key 无效，请检查 .env") -> None:
        super().__init__(message)


class PresignedUrlExpired(VoiceScribeError):
    """45000006：由编排器自动重签重提交一次，不让用户看到失败。"""

    error_code = ErrorCode.PRESIGN_EXPIRED
    retryable = True
    status_code = 502


class TosUploadFailed(VoiceScribeError):
    error_code = ErrorCode.TOS_UPLOAD_FAILED
    retryable = True
    status_code = 502


class CloudTimeout(VoiceScribeError):
    error_code = ErrorCode.CLOUD_TIMEOUT
    retryable = True
    status_code = 504

    def __init__(self, waited_sec: float, asr_task_id: str | None = None) -> None:
        mins = waited_sec / 60.0
        super().__init__(
            f"云端处理超时（已等待 {mins:.1f} 分钟）。任务号已保存，"
            "可稍后继续查询，不会重复计费",
            detail={"asr_task_id": asr_task_id or "", "waited_sec": round(waited_sec, 1)},
        )


class CloudError(VoiceScribeError):
    error_code = ErrorCode.CLOUD_ERROR
    retryable = True
    status_code = 502

    def __init__(self, status_code_str: str, message: str = "") -> None:
        explain = ASR_STATUS_EXPLAIN.get(status_code_str, "未知状态码，请查阅官方文档")
        super().__init__(
            f"云端返回错误（状态码 {status_code_str}）：{explain}" + (f"；{message}" if message else "")
        )
        self.detail = {"status_code": status_code_str}


class ParseFailed(VoiceScribeError):
    error_code = ErrorCode.PARSE_FAILED
    retryable = False
    status_code = 502


class ModelMissing(VoiceScribeError):
    error_code = ErrorCode.MODEL_MISSING
    retryable = False
    status_code = 500

    def __init__(self, path: object = "") -> None:
        super().__init__(f"声纹模型文件缺失：{path}（请检查 data/models/）")


class ModelVersionMismatch(VoiceScribeError):
    """DR3：库由旧模型建立，提示重算而不是静默出错。"""

    error_code = ErrorCode.MODEL_VERSION_MISMATCH
    retryable = True
    status_code = 409

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(
            f"声纹库由旧版模型建立（库内 {actual}，当前 {expected}），"
            "请在声纹库页点『重算中心』"
        )


class NoEnrollableSegment(VoiceScribeError):
    error_code = ErrorCode.NO_ENROLLABLE_SEGMENT
    retryable = False
    status_code = 422


class TosCleanupFailed(VoiceScribeError):
    """清理失败不影响结果，故 status 200 层不抛，仅记录并可在设置页重试。"""

    error_code = ErrorCode.TOS_CLEANUP_FAILED
    retryable = True
    status_code = 502


class ProjectNotFound(VoiceScribeError):
    error_code = ErrorCode.PROJECT_NOT_FOUND
    retryable = False
    status_code = 404


class TaskNotFound(VoiceScribeError):
    error_code = ErrorCode.TASK_NOT_FOUND
    retryable = False
    status_code = 404


class SpeakerNotFound(VoiceScribeError):
    error_code = ErrorCode.SPEAKER_NOT_FOUND
    retryable = False
    status_code = 404


class InvalidRequest(VoiceScribeError):
    """入参非法（改名、改标注等用户可纠正的输入问题）→ 400 + 中文提示。"""

    error_code = ErrorCode.INVALID_REQUEST
    retryable = False
    status_code = 400


class DuplicateSpeakerName(VoiceScribeError):
    """TC-056：同名活跃档案唯一。"""

    error_code = ErrorCode.DUPLICATE_SPEAKER_NAME
    retryable = False
    status_code = 409

    def __init__(self, name: str) -> None:
        super().__init__(f"已有「{name}」，是否改用合并？（同名活跃档案唯一）")


# ---------------- S3 大模型（《05》§4.3）----------------


class ProviderNotFound(VoiceScribeError):
    error_code = ErrorCode.PROVIDER_NOT_FOUND
    retryable = False
    status_code = 404


class LlmError(VoiceScribeError):
    """Provider 返回非 2xx 或响应不合契约 → 把 Provider 原始返回带回给用户。"""

    error_code = ErrorCode.LLM_ERROR
    retryable = True
    status_code = 502


class LlmTimeout(VoiceScribeError):
    error_code = ErrorCode.LLM_TIMEOUT
    retryable = True
    status_code = 504


class LlmBadJson(VoiceScribeError):
    """模型没有吐出可解析的 JSON（已自动带错重试过 1 次）。"""

    error_code = ErrorCode.LLM_BAD_JSON
    retryable = True
    status_code = 502


class NotesFailed(VoiceScribeError):
    error_code = ErrorCode.NOTES_FAILED
    retryable = True
    status_code = 502


class ConsentRequired(VoiceScribeError):
    """S6：建档/录样本前必须勾选知情同意。"""

    error_code = ErrorCode.CONSENT_REQUIRED
    retryable = False
    status_code = 400


# 官方状态码释义（《00》附录实测 + 官方文档快照）
ASR_STATUS_EXPLAIN: dict[str, str] = {
    "20000000": "成功",
    "20000001": "处理中",
    "45000001": "参数错误",
    "45000002": "音频下载失败或无法访问",
    "45000003": "音频格式不支持",
    "45000004": "音频时长超限",
    "45000005": "鉴权失败（API Key / Resource Id 不匹配）",
    "45000006": "音频 URL 已失效（预签名过期）",
    "45000007": "服务端处理失败",
    "55000001": "服务内部错误",
}


def classify(exc: Exception) -> VoiceScribeError:
    """把任意异常归到已定义分类（H8）。已是业务异常则原样返回。"""

    if isinstance(exc, VoiceScribeError):
        return exc
    name = type(exc).__name__.lower()
    msg = str(exc)
    if "timeout" in name or "timeout" in msg.lower():
        return CloudTimeout(0.0)
    if "connection" in name or "network" in name:
        return TosUploadFailed(f"网络连接异常：{type(exc).__name__}")
    return VoiceScribeError(f"内部错误：{type(exc).__name__}", detail={"raw": scrub(msg)[:300]})
