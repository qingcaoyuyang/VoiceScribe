"""纪要提示词、结构化校验与渲染（T-128）。

纯函数模块：不发网络请求，因此可以在没有 Provider 的情况下跑单测。

三条防幻觉规则（《05》§4.3，写进系统提示词 + 在本地校验层强制执行）：
  1. 每条结论必须带 cite，且 cite 必须落在给定的 seq 范围内 → 无引用/越界的条目直接丢弃；
  2. owner 只能取自花名册姓名 → 不在花名册则置空并标「未识别负责人」；
  3. 输出必须能被 json.loads 解析且字段齐全 → 由 runner 带错重试 1 次。
引用用逐字稿的 seq（省 token），落库/前端再映射回 utterance_id 与时间点。
"""

from __future__ import annotations

import json
from typing import Any

from src.pipeline.errors import LlmBadJson

# 内置系统提示词：可在设置页整体替换（Settings.notes_prompt_template）。
# 中文会议场景，明确「宁可少写不可编」的取向。
SYSTEM_PROMPT_DEFAULT = """你是一名严谨的中文会议纪要助理。你会读到一段会议/培训录音的逐字稿，
每行格式为 [序号] 说话人（时间） 内容。请据此整理结构化纪要。

硬性要求：
1. 只写逐字稿里真正出现过的事。**不要推理、不要补充常识、不要美化**。
2. 每条结论都必须给出 cites 数组，元素是上面逐字稿的**序号（整数）**，且必须真实存在。
   找不到对应序号的结论就不要写。
3. actions 的 owner 只能从花名册里选；无法确定就留空字符串，不要编造人名。
4. 逐字稿可能由语音识别产生，存在错别字与同音字，按上下文理解，不要因此在纪要里
   引用原句的错误写法。
5. 只输出 JSON，不要 Markdown 代码块、不要任何解释文字。

输出 JSON 结构（字段必须齐全）：
{"summary": "一句话总结",
 "topics": [{"title": "议题", "points": [{"text": "要点", "cites": [12, 15]}]}],
 "decisions": [{"text": "达成的决议", "cites": [88]}],
 "actions": [{"item": "待办事项", "owner": "张三", "due": "下周五", "cites": [91, 92]}]}
没有内容的数组就留空数组 []。"""

MAP_PROMPT = """这是一段更长会议逐字稿的其中一部分。只提取这一部分里的要点、决议与行动项，
每条都带 cites（逐字稿序号）。不要写总结。输出 JSON：
{"topics": [{"title": "...", "points": [{"text": "...", "cites": [1]}]}],
 "decisions": [{"text": "...", "cites": [1]}],
 "actions": [{"item": "...", "owner": "", "due": "", "cites": [1]}]}
同样只输出 JSON。"""

REDUCE_PROMPT = """下面是同一场会议的**分段提取结果**（已按顺序给出）。请合并去重，
写成最终纪要。summary 要综观全场；cites 沿用分段结果里的序号，不要新增。
输出 JSON：
{"summary": "...", "topics": [{"title": "...", "points": [{"text": "...", "cites": [1]}]}],
 "decisions": [{"text": "...", "cites": [1]}],
 "actions": [{"item": "...", "owner": "...", "due": "...", "cites": [1]}]}"""


def system_prompt(template: str = "") -> str:
    """用户自定义模板优先；空白模板回落内置默认（设置页留空即默认）。"""

    t = (template or "").strip()
    return t or SYSTEM_PROMPT_DEFAULT


def roster_lines(names: dict[int, str]) -> str:
    """花名册：speaker_raw → 姓名（未认名的显示「说话人N」）。"""

    if not names:
        return "（本场没有已认名的人）"
    return "\n".join(f"- {name}" for _, name in sorted(names.items()))


def transcript_text(rows: list[Any], names: dict[int, str]) -> str:
    """逐字稿正文：每行 [seq] 姓名（mm:ss） 文本。seq 就是 cite 的取值域。"""

    from src.util.timefmt import ms_to_clock

    out: list[str] = []
    for r in rows:
        who = names.get(int(r.speaker_raw)) or f"说话人{r.speaker_raw}"
        out.append(f"[{r.seq}] {who}（{ms_to_clock(r.start_ms)}） {r.text}")
    return "\n".join(out)


def split_chunks(rows: list[Any], max_chars: int) -> list[list[Any]]:
    """按「行」切分而不是按字符切：一行一句，永远不会把一句话劈成两半。"""

    chunks: list[list[Any]] = []
    cur: list[Any] = []
    size = 0
    for r in rows:
        n = len(r.text) + 24
        if cur and size + n > max_chars:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def build_messages(
    rows: list[Any],
    names: dict[int, str],
    *,
    template: str = "",
    extra_instruction: str = "",
) -> list[dict[str, str]]:
    """一次（或一段）调用的 messages。extra_instruction 用于「上次 JSON 坏了」的重试。"""

    user = (
        f"花名册（owner 只能从这里选，逐字稿里的「说话人N」表示尚未认名）：\n"
        f"{roster_lines(names)}\n\n逐字稿：\n{transcript_text(rows, names)}"
    )
    if extra_instruction:
        user += f"\n\n补充要求：{extra_instruction}"
    return [
        {"role": "system", "content": system_prompt(template)},
        {"role": "user", "content": user},
    ]


def build_map_messages(rows: list[Any], names: dict[int, str], part: int, total: int,
                       template: str = "") -> list[dict[str, str]]:
    user = (
        f"这是第 {part}/{total} 部分。花名册：\n{roster_lines(names)}\n\n"
        f"逐字稿：\n{transcript_text(rows, names)}"
    )
    return [
        {"role": "system", "content": system_prompt(template) + "\n\n" + MAP_PROMPT},
        {"role": "user", "content": user},
    ]


def build_reduce_messages(parts: list[dict[str, Any]], names: dict[int, str],
                          template: str = "") -> list[dict[str, str]]:
    body = "\n\n".join(
        f"第 {i} 部分：{json.dumps(p, ensure_ascii=False)}" for i, p in enumerate(parts, 1)
    )
    return [
        {"role": "system", "content": system_prompt(template) + "\n\n" + REDUCE_PROMPT},
        {"role": "user", "content": f"花名册：\n{roster_lines(names)}\n\n分段结果：\n{body}"},
    ]


def parse_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON。允许它套一层 ```json 代码块（本地兜底，不依赖提示词）。"""

    s = (text or "").strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        s = s.rsplit("```", 1)[0]
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end <= start:
        raise LlmBadJson(f"模型输出里找不到 JSON 对象：{s[:200]}")
    try:
        data = json.loads(s[start : end + 1])
    except json.JSONDecodeError as exc:
        raise LlmBadJson(f"模型输出的 JSON 无法解析（{exc.msg}，位置 {exc.pos}）") from None
    if not isinstance(data, dict):
        raise LlmBadJson("模型输出的 JSON 顶层不是对象")
    return data


def _cites(raw: Any, valid: set[int]) -> list[int]:
    """只保留落在 seq 范围内的引用（去重保序）。"""

    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for x in raw:
        if isinstance(x, bool):
            continue
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if n in valid and n not in out:
            out.append(n)
    return out


def validate(data: dict[str, Any], valid_seqs: set[int], names: set[str]) -> tuple[dict[str, Any], list[str]]:
    """规则 1+2 的强制执行：无引用/越界的条目丢弃，owner 不在花名册则置空。

    返回 (清洗后的纪要, 告警列表)。告警会原样回给界面，让用户知道「AI 少写了几条」
    以及为什么 —— 静默丢弃比幻觉更糟。
    """

    warns: list[str] = []

    def clean_points(items: Any, kind: str, key: str = "text") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        dropped = 0
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                continue
            text = str(it.get(key) or "").strip()
            cites = _cites(it.get("cites"), valid_seqs)
            if not text:
                continue
            if not cites:
                dropped += 1
                continue
            row: dict[str, Any] = {key: text, "cites": cites}
            if kind == "行动项":
                owner = str(it.get("owner") or "").strip()
                if owner and owner not in names:
                    warns.append(f"行动项「{text[:20]}」的负责人「{owner}」不在花名册，已置空")
                    owner = ""
                row["owner"] = owner
                row["due"] = str(it.get("due") or "").strip()
                if not owner:
                    row["owner_unresolved"] = True
            out.append(row)
        if dropped:
            warns.append(f"丢弃了 {dropped} 条没有有效引用的{kind}（防幻觉规则1）")
        return out

    topics: list[dict[str, Any]] = []
    raw_topics = data.get("topics")
    for t in raw_topics if isinstance(raw_topics, list) else []:
        if not isinstance(t, dict):
            continue
        title = str(t.get("title") or "").strip()
        points = clean_points(t.get("points"), "要点")
        if title and points:
            topics.append({"title": title, "points": points})

    return {
        "summary": str(data.get("summary") or "").strip(),
        "topics": topics,
        "decisions": clean_points(data.get("decisions"), "决议"),
        "actions": clean_points(data.get("actions"), "行动项", "item"),
    }, warns


def to_markdown(content: dict[str, Any], project_name: str) -> str:
    """渲染成 Markdown（导出 docx 与「复制全文」共用一份渲染）。"""

    lines = [f"# {project_name} · 会议纪要", ""]
    if content.get("summary"):
        lines += ["## 摘要", content["summary"], ""]
    topics = content.get("topics") or []
    if topics:
        lines.append("## 议题")
        for t in topics:
            lines.append(f"### {t.get('title', '')}")
            for p in t.get("points", []):
                lines.append(f"- {p['text']}（引用 {_cite_str(p.get('cites'))}）")
            lines.append("")
    decisions = content.get("decisions") or []
    if decisions:
        lines.append("## 决议")
        lines += [f"- {d['text']}（引用 {_cite_str(d.get('cites'))}）" for d in decisions]
        lines.append("")
    actions = content.get("actions") or []
    if actions:
        lines.append("## 行动项")
        for a in actions:
            owner = a.get("owner") or "（未识别负责人）"
            due = f"，截止 {a['due']}" if a.get("due") else ""
            lines.append(f"- {a['item']} — {owner}{due}（引用 {_cite_str(a.get('cites'))}）")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _cite_str(cites: Any) -> str:
    return "、".join(str(c) for c in cites) if isinstance(cites, list) and cites else "无"
