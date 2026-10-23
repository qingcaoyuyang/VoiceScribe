"""错误分类与用户可读文案（《03》§3.9，H8：禁止裸抛通用异常）。

每个业务异常都带 ErrorCode + retryable + 面向用户的中文文案。
编排器只认 VoiceScribeError 子类，其余一律归为 INTERNAL。
"""

from __future__ import annotations

from src.constants import (
    MAX_AUDIO_MS,
    MAX_IMPORT_ENTRIES,
    MAX_IMPORT_UNCOMPRESSED_BYTES,
    MAX_UPLOAD_BYTES,
    ErrorCode,
)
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
        if duration_ms is not None and duration_ms > MAX_AUDIO_MS:
            parts.append(f"时长 {duration_ms / 3600_000:.1f} 小时")
        if size_bytes is not None and size_bytes > MAX_UPLOAD_BYTES:
            parts.append(f"体积 {size_bytes / 1048576:.0f}MB")
        # 上限文案从常量拼，避免「改了常量忘了改文案」（H5：阈值只此一处）
        cap = f"{MAX_AUDIO_MS // 3600_000} 小时 / {MAX_UPLOAD_BYTES // 1024**2}MB"
        super().__init__(
            f"音频超过云端上限（{cap}）"
            + (f"：{('、'.join(parts))}" if parts else "")
            + "，请裁剪后重试"
        )


class AudioUnsupported(VoiceScribeError):
    error_code = ErrorCode.AUDIO_UNSUPPORTED
    retryable = False
    status_code = 400


class ImportTooLarge(VoiceScribeError):
    """导入包超过体积上限（T-217）：字节数或解压后总量任一超标都拒绝。

    刻意与 AudioTooLarge 分开：文案要指向「这个 .vsproj 有问题」，而不是让用户
    以为自己的录音太长 —— 打包出来的包本该与音频同量级。
    """

    error_code = ErrorCode.IMPORT_TOO_LARGE
    retryable = False
    status_code = 400

    def __init__(self, *, size_bytes: int = 0, uncompressed_bytes: int = 0, entries: int = 0) -> None:
        cap_mb = MAX_UPLOAD_BYTES // 1024**2
        uncap_mb = MAX_IMPORT_UNCOMPRESSED_BYTES // 1024**2
        if size_bytes > MAX_UPLOAD_BYTES:
            msg = f"导入包体积 {size_bytes / 1048576:.0f}MB 超过上限（{cap_mb}MB），请换一个包"
        elif entries > MAX_IMPORT_ENTRIES:
            msg = f"导入包内文件数 {entries} 异常偏多（上限 {MAX_IMPORT_ENTRIES}），已拒绝解析"
        else:
            msg = (
                f"导入包解压后 {uncompressed_bytes / 1048576:.0f}MB 超过上限（{uncap_mb}MB），"
                "出于安全考虑已拒绝（正常工程包不会这么大）"
            )
        super().__init__(
            msg,
            detail={
                "size_bytes": size_bytes,
                "uncompressed_bytes": uncompressed_bytes,
                "entries": entries,
            },
        )


class AuthFailed(VoiceScribeError):
    error_code = ErrorCode.AUTH_FAILED
    retryable = False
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
    retryable = False
    status_code = 502

    def __init__(self, status_code_str: str, message: str = "") -> None:
        explain = ASR_STATUS_EXPLAIN.get(status_code_str, "未知状态码，请查阅官方文档")
        super().__init__(
            f"云端返回错误（状态码 {status_code_str}）：{explain}" + (f"；{message}" if message else "")
        )
        # 只有网络抖动 / 服务端 5xx 值得退避；参数、格式、时长等 4xx 类状态
        # 重试只会重复失败并拖长用户等待。未知状态码按永久错误处理，避免盲目付费。
        self.retryable = status_code_str in TRANSIENT_ASR_STATUS
        self.detail = {"status_code": status_code_str, "retryable": self.retryable}


class CloudQuotaExceeded(VoiceScribeError):
    """配额 / 限流（T-152）：退避重试只会继续撞墙，唯一正确的动作是立刻停。

    retryable=False 是这条错误的全部意义 —— 编排器看到它一次都不重试。
    """

    error_code = ErrorCode.CLOUD_QUOTA_EXCEEDED
    retryable = False
    status_code = 429

    def __init__(self, status_code_str: str = "", message: str = "") -> None:
        super().__init__(
            "云端配额不足或触发限流（未做任何重试，不产生额外费用）。"
            "请到火山引擎控制台确认语音服务的额度/并发，或稍后再试"
            + (f"；原始返回：{message}" if message else "")
            + (f"（状态码 {status_code_str}）" if status_code_str else "")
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
        # T-215：提示要能直接照做 —— 「是同一个人就选他，否则换个名字；档案重了用「合并人员」」。
        # 前端还做了一层同名预检（annotate.js / speakers.js），这条是服务端的最终闸门。
        super().__init__(
            f"声纹库里已经有「{name}」（同名活跃档案只能有一份）。"
            f"如果就是同一个人，请直接把这段归到他/她名下；"
            f"确实要给另一个人建档，请换个能区分的名字；两个人的档案重了，用「合并人员」。"
        )


# ---------------- S3 大模型（《05》§4.3）----------------


class ProviderNotFound(VoiceScribeError):
    error_code = ErrorCode.PROVIDER_NOT_FOUND
    retryable = False
    status_code = 404


class ProviderInUse(VoiceScribeError):
    """Provider 仍被纪要/画像引用，删除前必须明确确认影响范围。"""

    error_code = ErrorCode.INVALID_REQUEST
    retryable = False
    status_code = 409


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


class ProfileFailed(VoiceScribeError):
    """人物画像生成失败（本地统计或大模型归纳任一步出问题）。

    与纪要同口径：失败只标任务 + 画像行 failed，**不改工程状态、不写 last_stage**。
    """

    error_code = ErrorCode.PROFILE_FAILED
    retryable = True
    status_code = 502


class TranslationFailed(VoiceScribeError):
    """双语逐字稿部分/全部失败：成功句保留，失败句可单独重试。"""

    error_code = ErrorCode.TRANSLATION_FAILED
    retryable = True
    status_code = 502


class ChaptersFailed(VoiceScribeError):
    """整篇章节整理失败；不影响逐字稿与既有章节。"""

    error_code = ErrorCode.CHAPTERS_FAILED
    retryable = True
    status_code = 502


class KnowledgeNotConfigured(VoiceScribeError):
    error_code = ErrorCode.KNOWLEDGE_NOT_CONFIGURED
    retryable = False
    status_code = 400


class KnowledgeAuthFailed(VoiceScribeError):
    error_code = ErrorCode.KNOWLEDGE_AUTH_FAILED
    retryable = False
    status_code = 401


class KnowledgeUnavailable(VoiceScribeError):
    error_code = ErrorCode.KNOWLEDGE_UNAVAILABLE
    retryable = True
    status_code = 502


class ConsentRequired(VoiceScribeError):
    """S6：建档/录样本前必须勾选知情同意。"""

    error_code = ErrorCode.CONSENT_REQUIRED
    retryable = False
    status_code = 400


class RealtimeFailed(VoiceScribeError):
    """S8b 流式识别失败：握手被拒、服务端错误帧、上行断流。

    最常见的两种成因直接写进文案（没开通流式资源 / Resource-Id 不匹配、网络不通），
    用户照文案去控制台开通即可，不必翻日志。错误码是流式那一套（45xxxxxx / 550xxxxx），
    与录音文件识别的 ASR_STATUS_EXPLAIN **不是同一张表**。
    """

    error_code = ErrorCode.REALTIME_FAILED
    retryable = True
    status_code = 502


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

# 可重试的云端状态：网络异常（00000000）与服务端内部错误。
# 45000006（预签名过期）由专门异常处理，不在这里重复。
TRANSIENT_ASR_STATUS: frozenset[str] = frozenset({"00000000", "55000001"})


# 配额/限流信号：火山对超配额不一定用固定状态码，故同时看状态码与文案（T-152）
_QUOTA_HINTS: tuple[str, ...] = ("quota", "rate limit", "too many requests", "限流", "配额")


def is_quota_error(status_code_str: str, message: str = "") -> bool:
    """状态码 429 开头，或文案里出现配额/限流字样 → 判定为配额错误。"""

    if status_code_str.startswith("429"):
        return True
    blob = f"{status_code_str} {message}".lower()
    return any(h in blob for h in _QUOTA_HINTS)


def cloud_error(status_code_str: str, message: str = "") -> VoiceScribeError:
    """云端状态码 → 最贴切的一类异常。配额类的绝不能当网络抖动退避重试。"""

    if is_quota_error(status_code_str, message):
        return CloudQuotaExceeded(status_code_str, message)
    return CloudError(status_code_str, message)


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
