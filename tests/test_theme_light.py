"""浅色主题可读性回归（v0.10.0）。

锁三件事，都是「深色下看不出问题、切到浅色才炸」的实质缺陷：
  1. 淡蓝底 + 白字：待确认高亮、选中句、卡拉OK跟读、阶段进度、页签激活 ——
     深色下淡蓝底配白字正常，浅色下同样写死白字就是白字压白底；
  2. 色板选中环写死 #fff：浅色卡片上白环等于没有选中提示（还有一处引用了从未定义的 --fg）；
  3. 这些颜色必须走语义变量，且 :root 与 [data-theme="light"] 两套都要有。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"

# 强调色系语义变量：深色一套、浅色一套。缺一个就会出现「某处切浅色看不清」。
WASH_VARS = [
    "--wash-accent",
    "--wash-accent-soft",
    "--wash-accent-faint",
    "--wash-accent-line",
    "--stage-active-bg",
    "--stage-active-line",
    "--stage-active-fg",
    "--karaoke-bg",
    "--karaoke-fg",
    "--swatch-ring",
]

# 曾经写死淡蓝底的选择器：现在必须整块只用变量，块内不得再出现裸 rgba(59, 130, 246
WASH_SELECTORS = [
    ".drop.hot",
    ".stage-step.active",
    ".utt.active",
    ".utt-text .w.lit",
    ".utt.selected",
    ".profile-tab-button.active",
    ".settings-nav-btn.active",
]


def _css() -> str:
    return (WEB / "css" / "style.css").read_text(encoding="utf-8")


def _blocks(css: str, selector: str) -> list[str]:
    """取出某个选择器（含逗号并列写法）的全部声明块正文。"""

    out: list[str] = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        printed = m.group(1)
        sels = [s.strip() for s in printed.split(",")]
        if selector in sels:
            out.append(m.group(2))
    return out


def test_wash_vars_defined_in_both_themes() -> None:
    """两套主题都要有这批语义变量，否则浅色下会回落到深色值。"""

    css = _css()
    light_at = css.index('[data-theme="light"]')
    dark_part = css[:light_at]
    light_part = css[light_at:]
    for var in WASH_VARS:
        assert f"{var}:" in dark_part, f"深色缺少语义变量 {var}"
        assert f"{var}:" in light_part, f"浅色缺少语义变量 {var}"


def test_no_hardcoded_accent_wash_in_theme_sensitive_selectors() -> None:
    """这些选择器一旦写死深色淡蓝底，浅色下就会与白字打架。"""

    css = _css()
    for sel in WASH_SELECTORS:
        blocks = _blocks(css, sel)
        assert blocks, f"{sel} 规则不见了？"
        for body in blocks:
            assert "rgba(59, 130, 246" not in body, (
                f"{sel} 仍写死深色淡蓝底，浅色下会看不清：{body.strip()}"
            )


def test_light_theme_overrides_are_darker_than_dark_theme() -> None:
    """浅色下这几个「实心强调块」必须是深色实底 + 白字，而不是半透明提亮。"""

    css = _css()
    light_at = css.index('[data-theme="light"]')
    light = css[light_at:]
    for var, expect in [("--stage-active-bg", "#2563eb"), ("--karaoke-bg", "#2563eb"),
                        ("--stage-active-fg", "#ffffff"), ("--karaoke-fg", "#ffffff"),
                        ("--swatch-ring", "#1b2029")]:
        m = re.search(re.escape(var) + r":s*([^;]+);", light)
        assert m, f"浅色缺少 {var}"
        assert m.group(1).strip() == expect, f"浅色 {var} 应为 {expect}，实际 {m.group(1).strip()}"


def test_no_undefined_or_hardcoded_swatch_ring() -> None:
    """选中环：不能写死 #fff（浅色下看不见），也不能引用从未定义的 --fg。"""

    offenders: list[str] = []
    for js in sorted((WEB / "js").glob("*.js")):
        text = js.read_text(encoding="utf-8")
        if "2px solid #fff" in text:
            offenders.append(f"{js.name}: 写死白环")
        if "2px solid var(--fg)" in text:
            offenders.append(f"{js.name}: 引用了未定义的 --fg")
    assert not offenders, "；".join(offenders)
    assert "--swatch-ring" in _css(), "缺少色板选中环变量"


def test_warn_text_color_uses_var() -> None:
    """相似度过低提示的琥珀色文字，浅色下要能压成深琥珀，不能写死。"""

    js = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    assert "var(--warn-fg" in js, "相似度过低提示文字应走 --warn-fg 变量"
    css = _css()
    light_at = css.index('[data-theme="light"]')
    m = re.search(r"--warn-fg:s*([^;]+);", css[light_at:])
    assert m and m.group(1).strip() != "#f5c14e", "浅色下 --warn-fg 应换成深色值"

