"""集中常量：枚举、阶段进度区间、错误码（《03》§2.2 / §6.3）。

硬约定 H5：阈值不在此处硬编码，一律从 Settings 读取（用户可在设置页在线调参）。
本文件只放不随用户配置变化的常量。
"""

from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Final

EMBED_DIM: Final[int] = 192                     # CAM++ 输出维度（《00》§V8.1 实测）
SAMPLE_RATE: Final[int] = 16000
CHANNELS: Final[int] = 1
MAX_AUDIO_MS: Final[int] = 5 * 3600_000         # 云端上限 5 小时
MAX_UPLOAD_BYTES: Final[int] = 512 * 1024**2    # 云端上限 512MB
# .vsproj 导入的额外闸门：一个包 = 音频 + 几个 JSONL，正常远小于音频本身。
# 上传包体积与音频同限（512MB），但**解压后总量**要单独设上限 ——
# zip 是压缩格式，几百 KB 的包可以膨胀出几十 GB（zip bomb），
# 早期实现直接把整个包 read() 进内存再逐项 zf.read()，一个恶意包就能把内存打满。
MAX_IMPORT_UNCOMPRESSED_BYTES: Final[int] = 1200 * 1024**2
MAX_IMPORT_ENTRIES: Final[int] = 128
ASR_PRICE_YUAN_PER_HOUR: Final[float] = 0.8     # 《00》§V7 实测计费
# 自动建档 / 确认认名时，每组最多取多少段「时长×质量」最高的片段入库：
# 样本只用于审计与全量重算（不参与实时比对），取若干段已足够稳定，
# 同时避免声纹库随工程数线性膨胀。API 与流水线共用这一个值。
AUTO_ENROLL_MAX_SAMPLES: Final[int] = 12
# S8b 实时流式识别单价（火山 sauc 计费口径，写进录制页文案）
REALTIME_PRICE_YUAN_PER_HOUR: Final[float] = 1.0
# 录制工程 MP3 只允许这四档；默认值在 Settings，接口还要再校验一次。
MP3_BITRATES_KBPS: Final[frozenset[int]] = frozenset({32, 64, 96, 128})
CLOUD_SPEED_RATIO: Final[float] = 5.0           # 云端耗时 ≈ 音频时长/5
#                                                 实测：28min→257s(1/6.55)、75.7min→924s(1/4.91)。
#                                                 长音频更慢，取 5.0 宁可高估时长（进度条走得慢、不提前封顶）。
WORD_BOUNDARY_TOLERANCE_MS: Final[int] = 50     # TC-026 词级时间戳落界容差
SCHEMA_VERSION: Final[int] = 1

# 可「原件直用」的容器：浏览器 <audio> 放得动，云端录音文件识别 2.0 也吃得下
# （docs/6561/2606791：format 支持 raw/wav/mp3/ogg/pcm/spx/amr/aac/m4a）。
# 命中这里 → 播放与云端上传都直接用 source.*，工程目录不再膨胀出派生音频。
PLAY_EXTS: Final[frozenset[str]] = frozenset({"mp3", "wav", "m4a"})


class Stage(IntEnum):
    """8 个流水线阶段，编号即断点续跑依据（tasks.stage / stage_<n>.json）。"""

    INGEST = 1
    UPLOAD = 2
    TRANSCRIBE = 3
    PARSE = 4
    SEGMENT = 5
    EMBED = 6
    MATCH = 7
    CLEANUP = 8


class TaskKind(StrEnum):
    """作业类型（《05》§4.3）：决定编排器走哪条执行路径。"""

    PIPELINE = "pipeline"   # 完整流水线 ①–⑧
    RECHECK = "recheck"     # 分离复核（纯本地，零费用，不改工程终态）
    NOTES = "notes"         # 纪要生成（调大模型，S3）
    PROFILE = "profile"     # 人物画像（S7-new：本地统计 + 大模型归纳）
    TRANSLATION = "translation"  # 双语逐字稿（A2：只补 missing/stale/failed）
    CHAPTERS = "chapters"   # 整篇语义章节（定稿后由用户触发，可重建）
    KNOWLEDGE_INDEX = "knowledge_index"  # 逐字稿同步到可选云端语义索引


# 非流水线作业的阶段号。**不能扩 Stage 枚举**：STAGE_PROGRESS / STAGE_LABELS 与
# STAGE_FUNCS 的 1..CLEANUP 循环都依赖它，加进去会把进度条与续跑逻辑带偏。
# 这两个号只用于进度事件的区间与中文标签（STAGE_PROGRESS.get 会回退到全区间）。
STAGE_NOTES: Final[int] = 101
STAGE_RECHECK: Final[int] = 102
STAGE_PROFILE: Final[int] = 103
STAGE_TRANSLATION: Final[int] = 104
STAGE_CHAPTERS: Final[int] = 105
STAGE_KNOWLEDGE_INDEX: Final[int] = 106


# 架构 §4.1 的进度区间（实测驱动，前端进度条直接用）
STAGE_PROGRESS: Final[dict[int, tuple[float, float]]] = {
    Stage.INGEST: (0.00, 0.08),
    Stage.UPLOAD: (0.08, 0.18),
    Stage.TRANSCRIBE: (0.18, 0.62),
    Stage.PARSE: (0.62, 0.66),
    Stage.SEGMENT: (0.66, 0.74),
    Stage.EMBED: (0.74, 0.92),
    Stage.MATCH: (0.92, 0.98),
    Stage.CLEANUP: (0.98, 1.00),
}

STAGE_LABELS: Final[dict[int, str]] = {
    Stage.INGEST: "解析音频",
    Stage.UPLOAD: "上传云端中转",
    Stage.TRANSCRIBE: "云端转写",
    Stage.PARSE: "解析逐字稿",
    Stage.SEGMENT: "按说话人切片",
    Stage.EMBED: "提取声纹",
    Stage.MATCH: "声纹认名",
    Stage.CLEANUP: "清理云端副本",
    STAGE_NOTES: "生成纪要",
    STAGE_RECHECK: "分离复核",
    STAGE_PROFILE: "生成画像",
    STAGE_TRANSLATION: "翻译逐字稿",
    STAGE_CHAPTERS: "整理章节",
    STAGE_KNOWLEDGE_INDEX: "同步云端索引",
}

# 阶段③进度封顶：云端可能超出预估，进度条走到 100% 却没结果
# 比停在 95% 更让人以为卡死（《03》§3.8 的诚实说明）
TRANSCRIBE_PROGRESS_CAP: Final[float] = 0.95


class MatchState(StrEnum):
    """逐句认名状态（三档 + 手动改派 + 短片段跟随 + 无需识别）。"""

    AUTO = "auto"                    # >= T_high，自动认名
    CANDIDATE = "candidate"          # T_low ~ T_high，待用户确认
    NEW = "new"                      # < T_low，新说话人
    MANUAL = "manual"                # 用户手动指定
    SHORT_FOLLOW = "short_follow"    # <1.5s，跟随同 speaker 结论（M4）
    # T-202：旁听者只说了一两句，用户不需要知道他是谁、也不建档 ——
    # 标记后这句不再是「待确认」，工程能正常走到定稿（pending 口径只算 candidate+new）。
    NO_NEED = "no_need"              # 用户判定「无需识别」（不建档、不算待确认）


class ProjectStatus(StrEnum):
    CREATED = "created"
    EMPTY = "empty"            # S8a：建了但还没有音频的工程（不入队、不显示进度条）
    PROCESSING = "processing"
    COMPLETED_NAMED = "completed_named"
    COMPLETED_NEED_REVIEW = "completed_need_review"
    FINALIZED = "finalized"
    FAILED = "failed"


STABLE_PROJECT_STATUSES: Final[frozenset[str]] = frozenset({
    ProjectStatus.COMPLETED_NAMED.value,
    ProjectStatus.FINALIZED.value,
})


class TaskStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # T-151：进程中断（不是失败）—— 启动时会自动重新入队续跑
    INTERRUPTED = "interrupted"


class ErrorCode(StrEnum):
    """错误分类码（《03》§3.9）：每个失败必须落到这里，H8 禁止裸抛通用异常。"""

    AUDIO_TOO_LARGE = "AUDIO_TOO_LARGE"
    AUDIO_UNSUPPORTED = "AUDIO_UNSUPPORTED"
    AUTH_FAILED = "AUTH_FAILED"
    PRESIGN_EXPIRED = "PRESIGN_EXPIRED"
    TOS_UPLOAD_FAILED = "TOS_UPLOAD_FAILED"
    CLOUD_TIMEOUT = "CLOUD_TIMEOUT"
    CLOUD_ERROR = "CLOUD_ERROR"
    CLOUD_QUOTA_EXCEEDED = "CLOUD_QUOTA_EXCEEDED"
    PARSE_FAILED = "PARSE_FAILED"
    MODEL_MISSING = "MODEL_MISSING"
    MODEL_VERSION_MISMATCH = "MODEL_VERSION_MISMATCH"
    NO_ENROLLABLE_SEGMENT = "NO_ENROLLABLE_SEGMENT"
    TOS_CLEANUP_FAILED = "TOS_CLEANUP_FAILED"
    CONFIG_MISSING = "CONFIG_MISSING"
    PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    SPEAKER_NOT_FOUND = "SPEAKER_NOT_FOUND"
    DUPLICATE_SPEAKER_NAME = "DUPLICATE_SPEAKER_NAME"
    INVALID_REQUEST = "INVALID_REQUEST"
    LLM_ERROR = "LLM_ERROR"
    LLM_TIMEOUT = "LLM_TIMEOUT"
    LLM_BAD_JSON = "LLM_BAD_JSON"
    NOTES_FAILED = "NOTES_FAILED"
    PROVIDER_NOT_FOUND = "PROVIDER_NOT_FOUND"
    CONSENT_REQUIRED = "CONSENT_REQUIRED"
    BAD_HOST = "BAD_HOST"                  # Host 头不在允许列表（DNS rebinding 防护）
    FORBIDDEN_ORIGIN = "FORBIDDEN_ORIGIN"  # 跨站写操作被拒（本机 CSRF 防护）
    IMPORT_TOO_LARGE = "IMPORT_TOO_LARGE"  # .vsproj 超过体积/解压总量上限
    CRYPTO_UNAVAILABLE = "CRYPTO_UNAVAILABLE"
    PROFILE_FAILED = "PROFILE_FAILED"
    TRANSLATION_FAILED = "TRANSLATION_FAILED"
    CHAPTERS_FAILED = "CHAPTERS_FAILED"
    KNOWLEDGE_NOT_CONFIGURED = "KNOWLEDGE_NOT_CONFIGURED"
    KNOWLEDGE_AUTH_FAILED = "KNOWLEDGE_AUTH_FAILED"
    KNOWLEDGE_UNAVAILABLE = "KNOWLEDGE_UNAVAILABLE"
    REALTIME_FAILED = "REALTIME_FAILED"
    INTERNAL = "INTERNAL"


# ASR 响应头状态码（《01》§11.3：HTTP 恒 200，成败只看 X-Api-Status-Code）
ASR_CODE_ACCEPTED: Final[str] = "20000000"     # 受理 / 成功
ASR_CODE_PROCESSING: Final[str] = "20000001"   # 处理中
ASR_CODE_URL_EXPIRED: Final[str] = "45000006"  # 预签名 URL 失效 → 自动重签重提交


# 说话人配色板（T-221）：同一人跨工程颜色一致（存 speakers.color）。
# S10 起取色改由 src/util/color.py 负责 —— 库大了之后 10 色循环会撞色，
# 谁和谁同色用户一眼就分不出来。这里保留一个固定的「参考色板」只为两件事：
#   1. 前端同序假设的兜底（未认名的 raw 组仍按序取色，前后端必须同序）；
#   2. 老库/老导出包里的历史颜色值仍然认识。
SPEAKER_PALETTE: Final[tuple[str, ...]] = (
    "#3B82F6",
    "#10B981",
    "#F59E0B",
    "#EF4444",
    "#8B5CF6",
    "#06B6D4",
    "#EC4899",
    "#84CC16",
    "#F97316",
    "#6366F1",
)


class SampleSource(StrEnum):
    """声纹样本来源（审计与重算用途）。"""

    AUTO_ENROLL = "auto_enroll"
    USER_CONFIRMED = "user_confirmed"
    USER_CREATED = "user_created"


def palette_color(index: int) -> str:
    """按序号稳定取色。S10 起改由 util/color 用黄金角铺开（不再 10 色循环撞色）。

    保留这个转发入口是为了不打散既有调用方（routes_speakers 的未认名兜底、
    老导出包回填等），实现只有 util/color.palette_color 一处。
    """

    from src.util.color import palette_color as _impl

    return _impl(index)
