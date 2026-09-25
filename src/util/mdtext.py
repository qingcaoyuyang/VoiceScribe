"""Markdown 极简解析（S9）：纪要 md 资产 → docx 段落块。

刻意不引第三方 Markdown 库（H2：依赖干净、离线可跑）。纪要正文的结构是**我们在提示词里
规定的**（`## 摘要` / `### 议题标题` / `- 要点 [12]` / `> 来源说明`），只需要认这几条；
认不出来的行当普通段落处理 —— 宁可朴素，也不要猜错结构。
"""

from __future__ import annotations


def md_to_blocks(md: str) -> list[tuple[str, str]]:
    """Markdown → docxwriter 的 (kind, text) 块序列。kind ∈ title/h1/h2/meta/p。"""

    blocks: list[tuple[str, str]] = []
    fence = False
    for raw in (md or "").splitlines():
        line = raw.rstrip()
        s = line.lstrip()
        if s.startswith("```"):        # 代码块围栏本身不落进纪要，块内文本原样保留
            fence = not fence
            continue
        if not s:
            continue
        if not fence:
            if s.startswith("# "):
                blocks.append(("h1", s[2:].strip()))
                continue
            if s.startswith("## "):
                blocks.append(("h1", s[3:].strip()))
                continue
            if s.startswith("### "):
                blocks.append(("h2", s[4:].strip()))
                continue
            if s.startswith("> "):
                blocks.append(("meta", s[2:].strip()))
                continue
            if s.startswith("- ") or s.startswith("* "):
                blocks.append(("p", "· " + s[2:].strip()))
                continue
        blocks.append(("p", s.strip()))
    return blocks
