"""热词构建：去重、长度过滤、token 预算、优先级顺序（《01》§11.5）。"""

from __future__ import annotations

from src.voice.hotwords import build_hotwords, estimate_tokens


def test_dedup_case_insensitive_keep_first() -> None:
    hw, truncated = build_hotwords(
        ["OpenAI", "openai", "语音"], ["openai"], ["OpenAI"], max_tokens=500
    )
    assert hw.count("OpenAI") == 1  # 先出现的留下
    assert "语音" in hw
    assert not truncated


def test_single_char_dropped_and_length_bounds() -> None:
    """2~10 可见字符；单字被丢；11 字被丢。"""

    hw, _ = build_hotwords(["好", "北京", "这是一个很长很长的词语超过十个字"], [], [], max_tokens=500)
    assert "好" not in hw          # 单字
    assert "北京" in hw            # 2 字，保留
    assert "这是一个很长很长的词语超过十个字" not in hw  # >10 字


def test_estimate_tokens_cjk_vs_en() -> None:
    assert estimate_tokens("北京") == 2.0            # CJK 1 token/字
    assert estimate_tokens("hello") == 1.3           # EN 词 × 1.3
    assert estimate_tokens("你好 world") == 2 + 1.3   # 混合


def test_over_budget_truncates() -> None:
    """超预算的词被跳过，truncated=True，且不因一个长词卡死后续短词。"""

    many = [f"热词条目{i:02d}" for i in range(50)]  # CJK 4 字 = 4 token/条（数字不计 EN 词）
    hw, truncated = build_hotwords(many, [], [], max_tokens=10)
    assert truncated
    assert len(hw) == 2  # 预算 10 token：装下 2 条（4+4），第 3 条起全部跳过
    assert sum(estimate_tokens(w) for w in hw) <= 10


def test_priority_project_then_speaker_then_builtin() -> None:
    """预算紧张时，项目术语优先于人名，人名优先于内置词。"""

    proj = ["项目术语"]
    names = ["张三丰"]
    builtin = ["内置热词"]
    hw, _ = build_hotwords(proj, names, builtin, max_tokens=4)
    # 预算 4 token 只够「项目术语」（4 token），人名与内置词被挤掉 → 验证优先级
    assert hw[0] == "项目术语"


def test_whitespace_and_quotes_cleaned() -> None:
    hw, _ = build_hotwords(['  "  多  空格  词 "  '], [], [], max_tokens=500)
    assert hw == ["多 空格 词"]  # 内部空白压缩为单空格，引号去除
