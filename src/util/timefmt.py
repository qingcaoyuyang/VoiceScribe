"""ms ↔ mm:ss / hh:mm:ss 互转（前端与日志共用口径）。"""

from __future__ import annotations


def ms_to_clock(ms: int | None) -> str:
    """1685000 → '28:05'；3725000 → '1:02:05'。None → '--:--'。"""

    if ms is None:
        return "--:--"
    total = max(0, int(ms)) // 1000
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def sec_to_clock(sec: float | None) -> str:
    if sec is None:
        return "--:--"
    return ms_to_clock(int(sec * 1000))


def clock_to_ms(clock: str) -> int | None:
    """'28:05' / '1:02:05' → ms。解析失败返回 None（不抛错，用户输入宽容处理）。"""

    parts = [p for p in str(clock).strip().split(":") if p != ""]
    if not parts:
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        total = nums[0] * 60 + nums[1]
    elif len(nums) == 3:
        total = nums[0] * 3600 + nums[1] * 60 + nums[2]
    elif len(nums) == 1:
        total = nums[0]
    else:
        return None
    return total * 1000


def ms_to_sec(ms: int) -> float:
    return ms / 1000.0


def sec_to_ms(sec: float) -> int:
    return round(sec * 1000)


def fmt_duration_cn(ms: int | None) -> str:
    """中文可读时长：1685000 → '28分5秒'。"""

    if ms is None:
        return "未知"
    total = max(0, int(ms)) // 1000
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}小时{m}分{s}秒"
    if m:
        return f"{m}分{s}秒"
    return f"{s}秒"
