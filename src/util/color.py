"""声纹配色引擎（T-221）：库大了之后「颜色不够用、撞色认不出人」的解法。

**为什么要算，而不是再往后加几个色**：旧口径是 10 色循环取模（`palette_color(raw-1)`）。
库涨到二十几人时，第 11 个人和第 1 个人拿到同一个颜色，工程页上两行的色块一模一样，
用户点色块区分说话人就失效了 —— 这不是「色板不够好看」，是**信息丢失**。

现在改成按「离库里已有的颜色最远」来挑：
  1. 新建声纹时不传 color → `suggest_color(库里已用的色)`，从候选色里挑**到既有色的
     最小色差最大**的那个（CIE76 ΔE，感知均匀度足够，且只用标准库）；
  2. 老库想一次性重排 → `distinct_colors(n)`，用黄金角在色相环上均匀铺开；
  3. 全程无随机数：同样的库里已有色 → 同样的结果（可测、可复现，用户不会「刷新一下颜色变了」）。

色相铺开用 137.508°（黄金角）：任意前缀两两相邻都不会挤在一起，比「每 30° 一步」在
二三十个色时明显更能分开。
"""

from __future__ import annotations

import colorsys
import re
from collections.abc import Iterable
from typing import Final

# 统一的饱和度 / 明度：太低会发灰（浅色主题下糊成一片），太高会刺眼（深色主题下扎眼）。
_SAT: Final[float] = 0.62
_LIGHT: Final[float] = 0.52

# 候选色相的步长：6° × 60 个候选。步长越小越能找到「最远的那一个」，
# 但也没必要小于 6°（ΔE 的差别用户看不出来）。
_HUE_STEP: Final[int] = 6

# 黄金角：新色与上一个色的理想间隔，避免相邻色相撞在一起。
GOLDEN_ANGLE: Final[float] = 137.508

# 两个色「看起来是同一个」的经验阈值（CIE76 ΔE）。只在提示/校验里用。
_DEFAULT_TOO_CLOSE: Final[float] = 12.0

_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^#?([0-9a-fA-F]{6})$")


def parse_hex(color: str | None) -> tuple[int, int, int] | None:
    """'#3b82f6' / '3B82F6' / ' 3b82f6 ' → (59,130,246)；不认识的一律 None（不抛）。"""

    if not color:
        return None
    m = _HEX_RE.match(str(color).strip())
    if not m:
        return None
    h = m.group(1)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def norm_hex(color: str | None) -> str | None:
    """归一成 '#RRGGBB'（大写）。非法 → None。

    入库存归一形式，前端拿到就能直接塞进 style 里，不必各自再补 '#'。
    """

    rgb = parse_hex(color)
    if rgb is None:
        return None
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def _channel_to_byte(value: float) -> int:
    """0~1 → 0~255，**四舍五入（.5 向上）**。

    刻意不用内置 round()：它是「银行家舍入」（.5 取偶），会和 JS 的 Math.round
    在个别颜色上差 1 —— 前端 paletteColor() 与后端 palette_color() 必须逐字节一致
    （tests/test_frontend_flow.py 有 node ↔ python 的比对），差 1 就是两个颜色。
    """

    v = max(0.0, min(1.0, value)) * 255.0
    return int(v + 0.5)


def hls_to_hex(hue: float, sat: float, light: float) -> str:
    """HLS（色相 0-360）→ '#RRGGBB'。colorsys 要的是 0-1 的色相。

    ⚠️ 这个函数与 web/js/annotate.js 的 hlsToHex 是**同一份算法的两个实现**，
    改一边必须改另一边（JS 那边逐行照抄了 colorsys.hls_to_rgb 的公式，
    以保证除法顺序一致、浮点结果逐位相同）。
    """

    r, g, b = colorsys.hls_to_rgb((hue % 360.0) / 360.0, light, sat)
    return f"#{_channel_to_byte(r):02X}{_channel_to_byte(g):02X}{_channel_to_byte(b):02X}"


def _linear(channel: float) -> float:
    """sRGB 传递函数的逆（gamma 展开），转 Lab 必经。"""

    c = channel / 255.0
    if c <= 0.04045:
        return c / 12.92
    return float(((c + 0.055) / 1.055) ** 2.4)


def _f(t: float) -> float:
    """Lab 的立方根分支（阈值 6/29 是 CIE 定义，不是随手取的）。"""

    d = 6.0 / 29.0
    if t > d**3:
        return float(t ** (1.0 / 3.0))
    return t / (3.0 * d * d) + 4.0 / 29.0


def hex_to_lab(color: str | None) -> tuple[float, float, float]:
    """'#RRGGBB' → CIELAB(D65)。非法输入按中灰处理（配色是装饰性能力，不因此报错中断建档）。"""

    rgb = parse_hex(color)
    if rgb is None:
        return (50.0, 0.0, 0.0)
    r, g, b = (_linear(float(v)) for v in rgb)
    # sRGB → XYZ（D65 白点），系数取自 IEC 61966-2-1。
    x = r * 0.4124 + g * 0.3576 + b * 0.1805
    y = r * 0.2126 + g * 0.7152 + b * 0.0722
    z = r * 0.0193 + g * 0.1192 + b * 0.9505
    # XYZ → Lab（白点 Xn=0.95047, Yn=1, Zn=1.08883）
    fx, fy, fz = _f(x / 0.95047), _f(y / 1.0), _f(z / 1.08883)
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def delta_e(color_a: str | None, color_b: str | None) -> float:
    """CIE76 色差：Lab 空间的欧氏距离。0 = 同色，越大越容易被眼睛分开。"""

    la, lb = hex_to_lab(color_a), hex_to_lab(color_b)
    return float(sum((x - y) ** 2 for x, y in zip(la, lb, strict=True)) ** 0.5)


def _candidates() -> list[str]:
    return [hls_to_hex(float(hue), _SAT, _LIGHT) for hue in range(0, 360, _HUE_STEP)]


def palette_color(index: int) -> str:
    """按序号稳定取色（黄金角铺开）。**签名与旧的 constants.palette_color 一致**，
    但语义从「10 色循环」升级为「第 N 个颜色尽量远离前 N-1 个」——超出 10 人不再撞色。
    """

    return palette_color_at(index)


def palette_color_at(index: int) -> str:
    """0 号是纯红起点；此后每个色相 +137.508°。负数（raw-1 可能为 0 或负）也能算。"""

    return hls_to_hex((float(index) * GOLDEN_ANGLE) % 360.0, _SAT, _LIGHT)


def suggest_color(existing: str | Iterable[str] | None) -> str:
    """从候选色里挑「离既有色最远」的一个：最大化的不是平均距离，而是**最小距离**
    —— 决定「用户是否会看错」的是最近的那一对，不是最远的那一对。

    平手时取下标靠前的候选：无随机数，同一份库永远给同一个答案。

    认不出的历史色（脏数据）**直接不参与计算**，而不是按中灰顶一个位置：
    否则库里一条乱码色就是一个假的「已占用」竞争者，会把新人的颜色往旁边挤。
    （hex_to_lab 自己的中灰兜底仍然保留，那是给 delta_e 这类调用方用的，不是这里。）
    """

    return _farthest_from(_usable_labs(existing))


def _usable_labs(existing: str | Iterable[str] | None) -> list[tuple[float, float, float]]:
    """已用颜色 → Lab 列表；空值、非 #RRGGBB 的脏数据一律淘汰（见 suggest_color 的说明）。"""

    if existing is None or isinstance(existing, str):
        pairs: list[str] = [existing] if existing and parse_hex(existing) else []
    else:
        pairs = [c for c in existing if c and parse_hex(c)]
    return [hex_to_lab(c) for c in pairs]


def _farthest_from(lab_existing: list[tuple[float, float, float]]) -> str:
    """在候选色里挑「到 lab_existing 的**最小**距离最大」的那一个（平手取下标靠前）。

    这就是全部选色的核心：决定「用户会不会把两个人看错」的是最近的那一对颜色，
    所以优化目标是 max-min，不是 max-mean。
    """

    if not lab_existing:
        return palette_color_at(0)
    best = palette_color_at(0)
    best_score = -1.0
    for cand, lc in zip(_candidates(), _candidate_labs(), strict=True):
        score = min(
            float(sum((x - y) ** 2 for x, y in zip(lc, le, strict=True)) ** 0.5)
            for le in lab_existing
        )
        if score > best_score:
            best_score = score
            best = cand
    return best


_CAND_LABS: list[tuple[float, float, float]] | None = None


def _candidate_labs() -> list[tuple[float, float, float]]:
    """候选色的 Lab（缓存的：整库重排要跑 n 轮贪心，别每轮重算 60 次 gamma 展开）。"""

    global _CAND_LABS
    if _CAND_LABS is None:
        _CAND_LABS = [hex_to_lab(c) for c in _candidates()]
    return _CAND_LABS


def distinct_colors(n: int) -> list[str]:
    """整库重排 / 无既有色时铺开一批颜色。

    **用与 suggest_color 同一套贪心**，而不是「第 i 个 = 黄金角第 i 步」：
    黄金角只保证前缀里没有两个色相挨得太近，实测 25 人时最坏的一对色差只有 6.6，
    40 人时掉到 3.8（已经低于「看着是同一个色」的界线）；贪心逐个挑「离已分配的最远」，
    同样 25 人最坏一对是 12.2、40 人 8.4 —— 差的是用户会不会看错人。

    这样还有一个附带的好处：**新人的自动配色与整库重排是同一条路径**，
    一个纯走自动配色长起来的库，点「重新分配配色」时不会有人的颜色被改动。
    """

    out: list[str] = []
    labs: list[tuple[float, float, float]] = []
    for _ in range(max(0, int(n))):
        pick = _farthest_from(labs)
        out.append(pick)
        labs.append(hex_to_lab(pick))
    return out


def too_close(color_a: str | None, color_b: str | None, threshold: float = _DEFAULT_TOO_CLOSE) -> bool:
    """两色是否近到「用户会当成同一个」。"""

    return delta_e(color_a, color_b) < threshold
