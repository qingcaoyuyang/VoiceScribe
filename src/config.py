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

from src.constants import ErrorCode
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
    auto_confirm_pct: float = 0.60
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
        log_level=_env("VS_LOG_LEVEL", "INFO"),
        ssd_version=_env("VS_SSD_VERSION", "300"),
        presign_ttl_sec=_as_int(_env("VS_PRESIGN_TTL", "3600"), 3600),
        poll_interval_sec=_as_float(_env("VS_POLL_INTERVAL", "5"), 5.0),
        poll_backoff_max_sec=_as_float(_env("VS_POLL_BACKOFF_MAX", "20"), 20.0),
        cloud_timeout_factor=_as_float(_env("VS_CLOUD_TIMEOUT_FACTOR", "3"), 3.0),
        threshold_high=_as_float(_env("VS_THRESHOLD_HIGH", "0.80"), 0.80),
        threshold_low=_as_float(_env("VS_THRESHOLD_LOW", "0.62"), 0.62),
        auto_confirm_pct=_as_float(_env("VS_AUTO_CONFIRM_PCT", "0.60"), 0.60),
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
