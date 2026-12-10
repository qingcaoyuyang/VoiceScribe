""".env → 类型化 Settings（《03》§2.3）。

优先级：settings 表 > .env > 代码默认值。
缺关键项 → 抛 ConfigError，消息里给出精确键名与获取路径，**不打印任何已有值**（TC-006）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Final

from dotenv import load_dotenv

from src.constants import MP3_BITRATES_KBPS, ErrorCode
from src.util.secret import mask

# 必需凭据键：键名 → 获取路径（错误提示用，不含值）
REQUIRED_KEYS: Final[dict[str, str]] = {
    "VS_SPEECH_API_KEY": "https://console.volcengine.com/speech/new/setting/apikeys",
    "VS_TOS_AK": "https://console.volcengine.com/iam/keymanage/",
    "VS_TOS_SK": "https://console.volcengine.com/iam/keymanage/",
    "VS_TOS_BUCKET": "https://console.volcengine.com/tos/",
}

# 兼容旧键名（《03》TC-006 用 VS_VOLC_SPEECH_API_KEY 描述过）
# 方向：别名 → 规范键。读取时按 _CANONICAL_ALIASES 反查（见 _env）。
ALIASES: Final[dict[str, str]] = {"VS_VOLC_SPEECH_API_KEY": "VS_SPEECH_API_KEY"}
_CANONICAL_ALIASES: Final[dict[str, tuple[str, ...]]] = {}
for _alias, _canon in ALIASES.items():
    _CANONICAL_ALIASES[_canon] = (*_CANONICAL_ALIASES.get(_canon, ()), _alias)

# 可在设置页在线调整、因而需要与 settings 表联动的键（H5：阈值只从 Settings 读）
TUNABLE_KEYS: Final[tuple[str, ...]] = (
    "threshold_high",
    "threshold_low",
    "auto_confirm_pct",
    "merge_hint_cos",
    "min_seg_sec",
    "emb_update_w",
    "topk",
    "softmax_t",
    "ssd_version",
    "max_concurrent_tasks",
    "karaoke_enabled",
    "keep_minimal_slices",
    "disk_warn_gb",
    "recheck_margin",
    "split_cos",
    "split_min_sec",
    "auto_name_min_ms",
    "min_pct_show",
    "outlier_cos",
    "outlier_margin",
    "mixed_gap",
    "scene_shift_cos",
    "polluted_ratio",
    "loose_median_cos",
    "notes_chunk_chars",
    "llm_calls_keep",
    "monthly_budget_yuan",
    "notes_prompt_template",
    "notes_brief_prompt_template",
    "auto_notes",
    "profile_auto_update",
    "profile_auto_create",
    "translation_engine",
    "translation_default_lang",
    "translation_display_mode",
    "mp3_bitrate_kbps",
)


class ConfigError(Exception):
    """配置缺失或非法。message 中只含键名与获取路径，绝不含已有值。"""

    def __init__(self, message: str, *, error_code: ErrorCode = ErrorCode.CONFIG_MISSING) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class Settings:
    # 凭据（绝不打印、绝不入库、绝不进日志）
    speech_api_key: str = ""
    tos_ak: str = ""
    tos_sk: str = ""
    tos_bucket: str = ""
    tos_region: str = "cn-beijing"
    tos_endpoint: str = "tos-cn-beijing.volces.com"

    # 服务
    port: int = 8787
    data_dir: Path = Path("./data")
    host: str = "127.0.0.1"
    # 额外允许的 Host（逗号分隔）。默认只服务本机；想从局域网/域名访问时在这里声明，
    # 由 api/security.py 的入口守卫读取（挡 DNS rebinding 与跨站写操作）。
    allowed_hosts: str = ""
    log_level: str = "INFO"

    # 云端
    ssd_version: str = "300"
    presign_ttl_sec: int = 3600          # 实测云端处理 257s，1h 余量充足
    poll_interval_sec: float = 5.0
    poll_backoff_max_sec: float = 20.0
    cloud_timeout_factor: float = 3.0    # 总超时 = est_total × 3

    # 声纹（全部来自《01》§11.4 实测校准，H5：不得在业务代码里写裸数字）
    threshold_high: float = 0.80
    threshold_low: float = 0.62
    # 自动认名的「相对概率」下限（2026-09 优化点4）：即使相似度够高，
    # Top-1 相对概率（含库外基线）低于此值也转待确认，交给用户听判。
    # ⚠️ T-201：0.60 → 0.65。用户实测反馈「老是先把莫名其妙的人安排上」——
    #    抬这一档 = 自动认名更难达标，宁可逐字稿里留「说话人N」的空位等用户指认，
    #    也不替用户猜。min_pct_show(0.30) < 0.65 仍成立，「待确认」区间不空。
    auto_confirm_pct: float = 0.65
    merge_hint_cos: float = 0.85
    min_seg_sec: float = 1.5
    emb_update_w: float = 0.2
    topk: int = 3
    softmax_t: float = 0.1
    model_path: Path = Path("data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx")
    model_version: str = "sherpa-onnx-1.13.7/campplus-zh-cn-16k"

    # 并发与体验
    max_concurrent_tasks: int = 1        # C7：默认串行 1 个
    karaoke_enabled: bool = True         # C6：词级卡拉OK 默认开启，可在设置里关
    # T-106 磁盘保留策略：默认关 —— 开着才允许清理老工程里的派生文件（切片/波形缓存），
    # 关着时清理接口直接拒绝，绝不擅自删用户磁盘上的东西。
    keep_minimal_slices: bool = False
    disk_warn_gb: float = 20.0           # 全局占用超过此值 → 设置页/工程页顶部告警

    # S2 声纹精度与库健康（《05》§3）
    recheck_margin: float = 0.10         # 逐句「他组中心 - 本组中心」≥ 此值 → 疑似错分
    split_cos: float = 0.45              # 组内二聚类后，两子中心余弦 < 此值 → 疑似两人
    split_min_sec: float = 60.0          # 拆分建议的第二道闸：两侧各自总时长下限
    # ⚠️ T-201：1500 → 3000。T-113 短句治理的阈值。整组可建库总时长不足 3 秒
    #    （典型：某人只说了「是」「好的」，云端把他切成独立 speaker 编号），中心噪声大
    #    却偶尔撞上库里某人 —— 这类「莫名其妙被安上名字」正是本参数唯一要拦的对象。
    #    1.5 秒的样本太短，不足以证明「就是这个人」，抬到 3 秒更稳妥。
    auto_name_min_ms: int = 3000
    min_pct_show: float = 0.30           # 相对概率低于此值不展示人名，只显示「说话人N」(T-114)

    # 声纹库清洗检测（hygiene）。三档各管一件事，互相独立：
    #   outlier_cos     样本与本人中心余弦低于此值 → 标「离群」（只建议）
    #   outlier_margin  「更像别人」领先本人中心多少才算离群
    #   mixed_gap       2-means 小簇更像另一位已建档人员、领先这么多 → 判「档案混入了两个人」
    # ⚠️ 实测校准：跨工程样本天然会分成两簇（同一工程内两两余弦中位 0.819、跨工程只有
    #    0.538），所以**子中心余弦低不等于混档**。真正能分开的是「小簇是否更像库里另
    #    一个人」—— 实测 46 个档案里，它干净地分出 4 个真混档与 4 个「只是换了场次」。
    #    因此这里不设「子中心余弦」门槛，scene_shift_cos 只用来把「两簇确实差得远」
    #    但小簇不匹配任何人的情况说明成「换了场次」，给人一个解释。
    outlier_cos: float = 0.50
    outlier_margin: float = 0.05
    mixed_gap: float = 0.05
    scene_shift_cos: float = 0.50
    # 档案整体离散度的两个门槛（实测校准：46 个档案的离群比例分位
    # 25%/50%/75%/90% = 0% / 4.2% / 15.0% / 22.5%）。
    #   polluted_ratio   离群占比 ≥ 此值 → 判「档案已写脏」。取 0.30：正常档案的
    #                    90% 分位是 22.5%，30% 以上已明显异常。
    #   loose_median_cos 样本与本人中心余弦中位数 < 此值 → 判「档案偏松」。取 0.60：
    #                    实测最烂的档案中位数只有 0.40，健康档案普遍 0.75+。
    # ⚠️ 这两个判据不依赖「能否指认出具体是谁」，是对 cluster 判定的补位 ——
    #    一个档案被写脏到多数样本离群时，两簇里没有哪簇像某个具体的别人，
    #    只看 cluster 会把它误判成「只是换了场次」。
    polluted_ratio: float = 0.30
    loose_median_cos: float = 0.60

    # S3 纪要与大模型（《05》§4）
    notes_chunk_chars: int = 12000       # 逐字稿超过此字符数 → 分段 map-reduce 再合并
    llm_calls_keep: int = 200            # 每工程保留的交互记录条数（超出按时间清理）
    monthly_budget_yuan: float = 0.0     # 月度预算（元），0 = 不限
    # T-202：一次生成产出两版纪要（详细 + 简洁），各自一份提示词，互不影响。
    # 空 = 用内置默认提示词；非空则整体替换。两个字段都在 TUNABLE_KEYS 白名单里（设置页可改）。
    notes_prompt_template: str = ""           # 详细纪要 Prompt
    notes_brief_prompt_template: str = ""     # 简洁纪要 Prompt（一页纸：基本信息/结论/核心内容/待办）
    # S8a R8-5：流水线跑到终态后自动排一个纪要作业（没配 Provider 就静默跳过）
    auto_notes: bool = True

    # S7-new2：工程定稿后把涉及的人加入“待生成画像”。
    # 这里只控制清单可见性，不自动调用模型；真正计费必须由用户逐项确认。
    profile_auto_update: bool = True
    profile_auto_create: bool = True

    # A2：双语逐字稿。目标语言默认英语；展示默认为原文 + 译文上下对照。
    # auto = 有语音 API Key 时优先火山机器翻译，失败句回退默认 Provider。
    translation_engine: str = "auto"
    translation_default_lang: str = "en"
    translation_display_mode: str = "bilingual"
    mp3_bitrate_kbps: int = 64

    # S4 T-144：极速通道本期不接入（D3）。字段先留好，值只允许 standard，
    # 填 fast 会在 _validate 里被明确拒绝并说明原因 —— 不留一个「配了也没用」的哑开关。
    asr_channel: str = "standard"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "voicescribe.db"

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / "projects"

    @property
    def log_dir(self) -> Path:
        # 跟随 data_dir，而不是 CWD：测试用 tmp data_dir 时日志也落 tmp，
        # 绝不会污染生产 logs/voicescribe.log；本地 ./data → ./logs（与 start.sh 一致），
        # 容器 /app/data → /app/logs（compose 已挂载）。
        return self.data_dir.parent / "logs"

    def secret_values(self) -> list[str]:
        """本机真实凭据值，交给 Redactor 做子串脱敏（永不打印）。"""

        return [self.speech_api_key, self.tos_ak, self.tos_sk]

    def safe_summary(self) -> dict[str, Any]:
        """可安全展示/入日志的配置摘要：凭据只给「已配置 + 打码前缀 + 长度」。"""

        return {
            "speech_api_key": mask(self.speech_api_key) if self.speech_api_key else "(未配置)",
            "tos_ak": mask(self.tos_ak) if self.tos_ak else "(未配置)",
            "tos_sk": "已配置" if self.tos_sk else "(未配置)",
            "tos_bucket": self.tos_bucket or "(未配置)",
            "tos_region": self.tos_region,
            "port": self.port,
            "data_dir": str(self.data_dir),
            "allowed_hosts": self.allowed_hosts or "(仅本机)",
            "ssd_version": self.ssd_version,
            "threshold_high": self.threshold_high,
            "threshold_low": self.threshold_low,
            "auto_confirm_pct": self.auto_confirm_pct,
            "merge_hint_cos": self.merge_hint_cos,
            "min_seg_sec": self.min_seg_sec,
            "emb_update_w": self.emb_update_w,
            "topk": self.topk,
            "softmax_t": self.softmax_t,
            "model_version": self.model_version,
            "model_exists": self.model_path.exists(),
            "keep_minimal_slices": self.keep_minimal_slices,
            "disk_warn_gb": self.disk_warn_gb,
            "recheck_margin": self.recheck_margin,
            "split_cos": self.split_cos,
            "split_min_sec": self.split_min_sec,
            "auto_name_min_ms": self.auto_name_min_ms,
            "min_pct_show": self.min_pct_show,
            "outlier_cos": self.outlier_cos,
            "outlier_margin": self.outlier_margin,
            "mixed_gap": self.mixed_gap,
            "scene_shift_cos": self.scene_shift_cos,
            "polluted_ratio": self.polluted_ratio,
            "loose_median_cos": self.loose_median_cos,
            "notes_chunk_chars": self.notes_chunk_chars,
            "llm_calls_keep": self.llm_calls_keep,
            "monthly_budget_yuan": self.monthly_budget_yuan,
            "notes_prompt_template": self.notes_prompt_template or "(内置默认)",
            "notes_brief_prompt_template": self.notes_brief_prompt_template or "(内置默认)",
            "asr_channel": self.asr_channel,
            "auto_notes": self.auto_notes,
            "profile_auto_update": self.profile_auto_update,
            "profile_auto_create": self.profile_auto_create,
            "translation_engine": self.translation_engine,
            "translation_default_lang": self.translation_default_lang,
            "translation_display_mode": self.translation_display_mode,
            "mp3_bitrate_kbps": self.mp3_bitrate_kbps,
        }


def _env(name: str, default: str = "") -> str:
    """读环境变量，兼容别名（规范键优先，其次任一别名）；顺手去掉首尾空白。"""

    for key in (name, *_CANONICAL_ALIASES.get(name, ())):
        val = os.environ.get(key)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def _as_float(raw: str, default: float) -> float:
    try:
        return float(raw)
    except ValueError:
        return default


def _as_int(raw: str, default: int) -> int:
    try:
        return int(raw)
    except ValueError:
        return default


def _as_bool(raw: str, default: bool) -> bool:
    if raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(env_path: Path | str = Path(".env"), *, strict: bool = True) -> Settings:
    """加载配置。strict=True 时缺必需凭据即抛 ConfigError（TC-006）。"""

    path = Path(env_path)
    if path.exists():
        load_dotenv(path, override=True)

    s = Settings(
        speech_api_key=_env("VS_SPEECH_API_KEY"),
        tos_ak=_env("VS_TOS_AK"),
        tos_sk=_env("VS_TOS_SK"),
        tos_bucket=_env("VS_TOS_BUCKET"),
        tos_region=_env("VS_TOS_REGION", "cn-beijing"),
        tos_endpoint=_env("VS_TOS_ENDPOINT", "tos-cn-beijing.volces.com"),
        port=_as_int(_env("VS_PORT", "8787"), 8787),
        data_dir=Path(_env("VS_DATA_DIR", "./data")),
        host=_env("VS_HOST", "127.0.0.1"),
        allowed_hosts=_env("VS_ALLOWED_HOSTS", ""),
        log_level=_env("VS_LOG_LEVEL", "INFO"),
        ssd_version=_env("VS_SSD_VERSION", "300"),
        presign_ttl_sec=_as_int(_env("VS_PRESIGN_TTL", "3600"), 3600),
        poll_interval_sec=_as_float(_env("VS_POLL_INTERVAL", "5"), 5.0),
        poll_backoff_max_sec=_as_float(_env("VS_POLL_BACKOFF_MAX", "20"), 20.0),
        cloud_timeout_factor=_as_float(_env("VS_CLOUD_TIMEOUT_FACTOR", "3"), 3.0),
        threshold_high=_as_float(_env("VS_THRESHOLD_HIGH", "0.80"), 0.80),
        threshold_low=_as_float(_env("VS_THRESHOLD_LOW", "0.62"), 0.62),
        auto_confirm_pct=_as_float(_env("VS_AUTO_CONFIRM_PCT", "0.65"), 0.65),
        merge_hint_cos=_as_float(_env("VS_MERGE_HINT_COS", "0.85"), 0.85),
        min_seg_sec=_as_float(_env("VS_MIN_SEG_SEC", "1.5"), 1.5),
        emb_update_w=_as_float(_env("VS_EMB_UPDATE_W", "0.2"), 0.2),
        topk=_as_int(_env("VS_TOPK", "3"), 3),
        softmax_t=_as_float(_env("VS_SOFTMAX_T", "0.1"), 0.1),
        model_path=Path(
            _env(
                "VS_MODEL_PATH",
                "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
            )
        ),
        model_version=_env("VS_MODEL_VERSION", "sherpa-onnx-1.13.7/campplus-zh-cn-16k"),
        max_concurrent_tasks=_as_int(_env("VS_MAX_CONCURRENT_TASKS", "1"), 1),
        karaoke_enabled=_as_bool(_env("VS_KARAOKE", "true"), True),
        keep_minimal_slices=_as_bool(_env("VS_KEEP_MINIMAL_SLICES", "false"), False),
        disk_warn_gb=_as_float(_env("VS_DISK_WARN_GB", "20"), 20.0),
        recheck_margin=_as_float(_env("VS_RECHECK_MARGIN", "0.10"), 0.10),
        split_cos=_as_float(_env("VS_SPLIT_COS", "0.45"), 0.45),
        split_min_sec=_as_float(_env("VS_SPLIT_MIN_SEC", "60"), 60.0),
        auto_name_min_ms=_as_int(_env("VS_AUTO_NAME_MIN_MS", "3000"), 3000),
        min_pct_show=_as_float(_env("VS_MIN_PCT_SHOW", "0.30"), 0.30),
        outlier_cos=_as_float(_env("VS_OUTLIER_COS", "0.50"), 0.50),
        outlier_margin=_as_float(_env("VS_OUTLIER_MARGIN", "0.05"), 0.05),
        mixed_gap=_as_float(_env("VS_MIXED_GAP", "0.05"), 0.05),
        scene_shift_cos=_as_float(_env("VS_SCENE_SHIFT_COS", "0.50"), 0.50),
        polluted_ratio=_as_float(_env("VS_POLLUTED_RATIO", "0.30"), 0.30),
        loose_median_cos=_as_float(_env("VS_LOOSE_MEDIAN_COS", "0.60"), 0.60),
        notes_chunk_chars=_as_int(_env("VS_NOTES_CHUNK_CHARS", "12000"), 12000),
        llm_calls_keep=_as_int(_env("VS_LLM_CALLS_KEEP", "200"), 200),
        monthly_budget_yuan=_as_float(_env("VS_MONTHLY_BUDGET_YUAN", "0"), 0.0),
        notes_prompt_template=_env("VS_NOTES_PROMPT_TEMPLATE", ""),
        notes_brief_prompt_template=_env("VS_NOTES_BRIEF_PROMPT_TEMPLATE", ""),
        asr_channel=_env("VS_ASR_CHANNEL", "standard"),
        auto_notes=_as_bool(_env("VS_AUTO_NOTES", "true"), True),
        profile_auto_update=_as_bool(_env("VS_PROFILE_AUTO_UPDATE", "true"), True),
        profile_auto_create=_as_bool(_env("VS_PROFILE_AUTO_CREATE", "true"), True),
        translation_engine=_env("VS_TRANSLATION_ENGINE", "auto").lower(),
        translation_default_lang=_env("VS_TRANSLATION_DEFAULT_LANG", "en"),
        translation_display_mode=_env("VS_TRANSLATION_DISPLAY_MODE", "bilingual"),
        mp3_bitrate_kbps=_as_int(_env("VS_MP3_BITRATE_KBPS", "64"), 64),
    )

    if strict:
        missing = [k for k in REQUIRED_KEYS if not _env(k)]
        if missing:
            hints = "\n".join(f"  - {k}（获取：{REQUIRED_KEYS[k]}）" for k in missing)
            # ⚠️ 只报键名，不报任何已有值（TC-006）
            raise ConfigError(
                f".env 缺少必需配置项 {len(missing)} 个：\n{hints}\n"
                f"配置文件：{path.resolve()}（可参考 .env.example）"
            )
    _validate(s)
    return s


def _validate(s: Settings) -> None:
    """阈值合法性：低阈值必须严格小于高阈值，否则三档判定会出现空档/重叠。"""

    if not (0.0 < s.threshold_low < s.threshold_high <= 1.0):
        raise ConfigError(
            "阈值配置非法：需满足 0 < VS_THRESHOLD_LOW < VS_THRESHOLD_HIGH <= 1 "
            f"（当前 low={s.threshold_low} high={s.threshold_high}）"
        )
    if not (0.0 < s.auto_confirm_pct <= 1.0):
        raise ConfigError(
            f"VS_AUTO_CONFIRM_PCT 需在 (0,1] 内（当前 {s.auto_confirm_pct}）"
        )
    if not (0.0 < s.emb_update_w < 1.0):
        raise ConfigError(f"VS_EMB_UPDATE_W 需在 (0,1) 内（当前 {s.emb_update_w}）")
    if s.min_seg_sec <= 0:
        raise ConfigError(f"VS_MIN_SEG_SEC 需 > 0（当前 {s.min_seg_sec}）")
    if s.topk < 1:
        raise ConfigError(f"VS_TOPK 需 >= 1（当前 {s.topk}）")
    if s.softmax_t <= 0:
        raise ConfigError(f"VS_SOFTMAX_T 需 > 0（当前 {s.softmax_t}）")
    if s.port < 1 or s.port > 65535:
        raise ConfigError(f"VS_PORT 非法（当前 {s.port}）")
    if s.disk_warn_gb < 0:
        raise ConfigError(f"VS_DISK_WARN_GB 需 >= 0（当前 {s.disk_warn_gb}；0 = 不告警）")
    if s.recheck_margin <= 0:
        raise ConfigError(f"VS_RECHECK_MARGIN 需 > 0（当前 {s.recheck_margin}）")
    if not (0.0 < s.split_cos < 1.0):
        raise ConfigError(f"VS_SPLIT_COS 需在 (0,1) 内（当前 {s.split_cos}）")
    if s.split_min_sec <= 0:
        raise ConfigError(f"VS_SPLIT_MIN_SEC 需 > 0（当前 {s.split_min_sec}）")
    if s.auto_name_min_ms < 0:
        raise ConfigError(f"VS_AUTO_NAME_MIN_MS 需 >= 0（当前 {s.auto_name_min_ms}）")
    if not (0.0 <= s.min_pct_show < 1.0):
        raise ConfigError(f"VS_MIN_PCT_SHOW 需在 [0,1) 内（当前 {s.min_pct_show}）")
    # 清洗检测的四个阈值：余弦类必须在 (-1,1]，差值类必须非负。
    # 允许 0 是有意的 —— 「outlier_cos=0 / margin=0」表示只标离群、不因「更像别人」标，
    # 用户可以只想要其中一种提示。
    for _key, _val in (
        ("VS_OUTLIER_COS", s.outlier_cos),
        ("VS_OUTLIER_MARGIN", s.outlier_margin),
        ("VS_MIXED_GAP", s.mixed_gap),
        ("VS_SCENE_SHIFT_COS", s.scene_shift_cos),
        ("VS_LOOSE_MEDIAN_COS", s.loose_median_cos),
    ):
        if not (-1.0 < _val <= 1.0):
            raise ConfigError(f"{_key} 需在 (-1,1] 内（当前 {_val}）")
        if _key.endswith(("MARGIN", "GAP")) and _val < 0:
            raise ConfigError(f"{_key} 需 >= 0（当前 {_val}）")
    if not (0.0 < s.polluted_ratio <= 1.0):
        raise ConfigError(f"VS_POLLUTED_RATIO 需在 (0,1] 内（当前 {s.polluted_ratio}）")
    # T-114 口径：展示下限必须严格小于自动认名下限，否则「待确认」区间
    # [min_pct_show, auto_confirm_pct) 为空 —— 相对可能性夹在两值之间的候选要么被隐藏成
    # 「说话人N」、要么被直接自动认名，「逐个听判」队列静默消失。设置页仍写着
    # 「0.30~0.60 会进队列」，用户照提示调参反而把安全网调没了（B18）。
    if s.min_pct_show >= s.auto_confirm_pct:
        raise ConfigError(
            "阈值配置非法：需满足 VS_MIN_PCT_SHOW < VS_AUTO_CONFIRM_PCT"
            f"（当前 min_pct_show={s.min_pct_show} auto_confirm_pct={s.auto_confirm_pct}）"
            "；展示人名的最低可能性 ≥ 自动认名相对可能性时，没有「待确认」区间可走"
        )
    if s.notes_chunk_chars < 1000:
        raise ConfigError(f"VS_NOTES_CHUNK_CHARS 需 >= 1000（当前 {s.notes_chunk_chars}）")
    if s.llm_calls_keep < 0:
        raise ConfigError(f"VS_LLM_CALLS_KEEP 需 >= 0（当前 {s.llm_calls_keep}；0 = 全清）")
    if s.monthly_budget_yuan < 0:
        raise ConfigError(
            f"VS_MONTHLY_BUDGET_YUAN 需 >= 0（当前 {s.monthly_budget_yuan}；0 = 不限）"
        )
    # T-141：并发上限锁 3 —— 声纹推理也在本地 CPU，再多只会互相拖慢（README 有压测口径）
    if not (1 <= s.max_concurrent_tasks <= 3):
        raise ConfigError(
            f"VS_MAX_CONCURRENT_TASKS 需在 1~3 内（当前 {s.max_concurrent_tasks}）；"
            "并发过高会把本机 CPU 打满，声纹提取反而更慢"
        )
    # T-144：极速通道未接入，明确拒绝而不是静默忽略
    if s.asr_channel != "standard":
        raise ConfigError(
            f"当前只支持 standard 通道（录音文件识别 2.0 标准版），收到 VS_ASR_CHANNEL="
            f"{s.asr_channel}；极速通道（fast）本期未接入 —— 见《05》D3，接入前请用 standard"
        )
    from src.translation.prompts import LANGUAGES

    if s.translation_engine not in {"auto", "volc_mt", "llm"}:
        raise ConfigError(
            "VS_TRANSLATION_ENGINE 只能是 auto、volc_mt 或 llm"
            f"（当前 {s.translation_engine}）"
        )
    if s.translation_default_lang not in LANGUAGES:
        raise ConfigError(
            "VS_TRANSLATION_DEFAULT_LANG 不受支持："
            f"{s.translation_default_lang}（可选：{', '.join(LANGUAGES)}）"
        )
    if s.translation_display_mode not in {"bilingual", "second_only"}:
        raise ConfigError(
            "VS_TRANSLATION_DISPLAY_MODE 只能是 bilingual 或 second_only"
            f"（当前 {s.translation_display_mode}）"
        )
    if s.mp3_bitrate_kbps not in MP3_BITRATES_KBPS:
        raise ConfigError(
            "VS_MP3_BITRATE_KBPS 只能是 32、64、96 或 128"
            f"（当前 {s.mp3_bitrate_kbps}）"
        )


def apply_db_overrides(s: Settings, rows: dict[str, str]) -> Settings:
    """settings 表覆盖 .env（优先级最高）。未知键忽略，类型转换失败保留 .env 值。"""

    changes: dict[str, Any] = {}
    known = {f.name: f.type for f in fields(Settings)}
    for key, raw in rows.items():
        if key not in known or key not in TUNABLE_KEYS:
            continue
        cur = getattr(s, key)
        try:
            if isinstance(cur, bool):
                changes[key] = _as_bool(raw, cur)
            elif isinstance(cur, int):
                changes[key] = int(raw)
            elif isinstance(cur, float):
                changes[key] = float(raw)
            else:
                changes[key] = raw
        except (TypeError, ValueError):
            continue
    if not changes:
        return s
    merged = replace(s, **changes)
    _validate(merged)
    return merged


# 场景预设（《05》§3 T-115）：工程建好时标场景，跑流水线时按场景覆盖三档阈值。
# 只覆盖与「认名松紧」有关的三个键，其余（topk/softmax_t/emb_update_w）不分场景。
# 依据：会议是远场多人、句短噪声大，误认代价最高 → 最保守（相对概率要 65% 才自动认）；
# 培训是主讲人声音稳定、可建库片段多，样本充分 → 可稍积极；日常取默认值（= 不标场景）。
# ⚠️ T-201：auto_confirm_pct 三套预设各 +0.05（0.65/0.55/0.60 → 0.70/0.60/0.65）。
# 用户反馈误认偏多；相对概率这一档是「库里像的人多不多」的闸门，抬它只会让更多句子
# 落到「待确认」队列（用户可听判），不会让应该自动认名的句子漏认。
SCENE_PRESETS: Final[dict[str, dict[str, Any]]] = {
    "meeting": {"threshold_high": 0.80, "threshold_low": 0.62, "auto_confirm_pct": 0.70},
    "training": {"threshold_high": 0.78, "threshold_low": 0.60, "auto_confirm_pct": 0.60},
    "daily": {"threshold_high": 0.80, "threshold_low": 0.62, "auto_confirm_pct": 0.65},
}


def apply_scene(s: Settings, scene: str) -> Settings:
    """按工程场景覆盖三档阈值。空场景/未知场景 → 原样返回（向后兼容，TC-124）。"""

    preset = SCENE_PRESETS.get((scene or "").strip())
    if not preset:
        return s
    merged = replace(s, **preset)
    _validate(merged)
    return merged
