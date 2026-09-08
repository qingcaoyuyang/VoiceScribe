"""热词拼装（C9 / T-050，《01》§11.5 实现约定）。

优先级：① 本项目术语表 ② 声纹库人名（全局自动反哺）③ 内置通用词
规则：去重（保序）、过滤单字词（易误命中）、词长 2~10、总量 ≤500 tokens 截断并告警。
token 估算：中文按字数、英文按 词数×1.3（保守）。实测 ≤500 tokens 不加价。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from src.logging_setup import get_logger

log = get_logger(__name__)

# MVP 不预置内置词：凭空塞词会把 ASR 往错误方向偏置（宁可空，让用户/人名驱动）。
# 参数位保留，后续可按行业词表扩展（优先级最低）。
BUILTIN_HOTWORDS: Final[tuple[str, ...]] = ()

MAX_TOKENS: Final[int] = 500
MIN_LEN: Final[int] = 2
MAX_LEN: Final[int] = 10

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_EN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'\-]*")


def estimate_tokens(term: str) -> float:
    """中文按字数 1 token/字；英文按 词数 × 1.3（保守估计）。"""

    zh = len(_CJK.findall(term))
    en = len(_EN_WORD.findall(term))
    return zh + en * 1.3


def _clean(term: str) -> str:
    """去首尾空白与引号；内部空白压缩为单个空格（英文短语允许空格）。"""

    t = str(term or "").strip().strip("\"'“”‘’").strip()
    return re.sub(r"\s+", " ", t)


def _valid(term: str) -> bool:
    """单字词过滤 + 长度 2~10（按可见字符数，中文 1 字 = 1 字符）。"""

    if not term:
        return False
    n = len(term.replace(" ", ""))
    return MIN_LEN <= n <= MAX_LEN


def build_hotwords(
    project_terms: Iterable[str],
    speaker_names: Iterable[str],
    builtin: Iterable[str] | None = None,
    max_tokens: int = MAX_TOKENS,
) -> tuple[list[str], bool]:
    """→ (hotwords, truncated)。

    去重保序：同一词只传一次，先出现的（优先级高的）留下。
    超 max_tokens → 截断到预算内并 truncated=True（调用方需告警，§11.5 可观测）。
    """

    ordered: list[str] = []
    seen: set[str] = set()
    for group in (project_terms, speaker_names, builtin if builtin is not None else BUILTIN_HOTWORDS):
        for raw in group or ():
            term = _clean(raw)
            if not _valid(term):
                continue
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            ordered.append(term)

    out: list[str] = []
    budget = float(max_tokens)
    truncated = False
    for term in ordered:
        cost = estimate_tokens(term)
        if cost > budget:
            truncated = True
            continue  # 跳过超预算的词，继续尝试更短的（不因一个长词卡死）
        budget -= cost
        out.append(term)
    if truncated or len(out) < len(ordered):
        truncated = True
        log.warning(
            "热词超预算已截断：候选 %d 条 → 下发 %d 条（max_tokens=%d）",
            len(ordered), len(out), max_tokens,
        )
    return out, truncated
