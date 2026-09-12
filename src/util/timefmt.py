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
