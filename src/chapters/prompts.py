"""章节理解的提示词与本地校验。

章节不是「到时间就切一刀」，而是先理解局部议题，再在全篇范围内决定阶段边界。
模型只负责提出语义结构；序号、时间和连续覆盖由本地代码验证，避免把不存在的句子
写进章节，或出现章节之间漏掉一段逐字稿。
"""

from __future__ import annotations

import json
from typing import Any

from src.llm import prompts as llm_prompts
from src.pipeline.errors import LlmBadJson

MAX_CHAPTERS = 30
MAX_TITLE_CHARS = 28
MAX_SUMMARY_CHARS = 180
MAX_POINT_CHARS = 80

SYSTEM_PROMPT = """你是会议结构分析师。你的任务不是复述逐字稿，而是理解完整会议后，
按真实发生的阶段、议题或内容转折整理出一份可导航的章节结构。

判断原则：
1. 章节边界服从语义，不按固定时间切。一个新议题、新目标、新阶段或明确转场才开新章。
2. 标题必须是一句凝练的整体判断，能让没参会的人一眼知道这一章在解决什么；
   不要用「讨论」「交流」「其他」这类空标题。
3. summary 用一句话概括这一章的核心议题、目标和结论，不能只是把标题换个说法。
4. points 写 2~5 条具体明细：已确认的事实、决定、关键数字、风险或下一步。
5. 只写逐字稿中真实出现的内容，不补充常识，不编造人名、金额和结论。
6. start_seq 必须是逐字稿中出现过的句子序号；第一段必须从全篇第一句开始。
7. 章节必须首尾连续覆盖整篇会议。后一章从紧接前一章结束后的真实句子开始。
8. 只输出 JSON，不要 Markdown 代码块，不要解释。"""

MAP_PROMPT = """你看到的是长会议中的一个连续片段。请只识别这个片段内部的议题结构，
为后续全篇归并提供候选边界。不要假装自己看到了片段外的内容。

输出 JSON：
{"overview":"这个片段在谈什么（一句话）",
 "sections":[{"start_seq":12,"title":"凝练标题","summary":"该段主旨",
              "points":["具体事项一","具体事项二"]}]}

要求：
- sections 按时间顺序；若整段只有一个议题，就只输出一项。
- start_seq 必须落在本片段的序号范围内。
- 一个 section 至少 2 条 points；不要为了凑数拆出很短的空章节。"""

REDUCE_PROMPT = """下面是同一场长会议按顺序得到的各片段语义摘要与候选章节。
请从全篇视角重新划分章节：合并重复议题，识别真正的阶段转折，并让每一章都有
清楚的主旨和可核对的明细事项。不能只照抄候选边界。

输出 JSON：
{"chapters":[{"start_seq":0,"title":"凝练标题","summary":"整章主旨",
              "points":["具体事项一","具体事项二"]}]}

要求：
- 第一项 start_seq 必须是全篇第一句；后续章节按时间递增。
- 每章至少 2 条 points，最多 5 条。
- 标题不超过 28 个汉字；summary 用一句完整的话。
- 不要输出 end_seq，服务端会用下一章起点计算连续区间。"""


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split()).strip(" ，。,.!?！？；;：:")
    return text[:limit]


def _points(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = _clip(item, MAX_POINT_CHARS)
        if len(text) >= 3 and text not in out:
            out.append(text)
    return out[:5]


def _section(raw: Any, valid_seqs: set[int]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_start = raw.get("start_seq")
    if isinstance(raw_start, bool) or not isinstance(raw_start, (int, str)):
        return None
    try:
        start = int(raw_start)
    except (TypeError, ValueError):
        return None
    title = _clip(raw.get("title"), MAX_TITLE_CHARS)
    summary = _clip(raw.get("summary"), MAX_SUMMARY_CHARS)
    points = _points(raw.get("points"))
    if start not in valid_seqs or not title or len(points) < 2:
        return None
    return {
        "start_seq": start,
        "title": title,
        "summary": summary or points[0],
        "points": points,
    }


def parse_map(text: str, valid_seqs: set[int]) -> dict[str, Any]:
    data = llm_prompts.parse_json(text)
    raw_sections = data.get("sections")
    if not isinstance(raw_sections, list):
        raise LlmBadJson("章节分段结果里没有 sections 数组")
    seen: set[int] = set()
    sections: list[dict[str, Any]] = []
    for raw in raw_sections:
        item = _section(raw, valid_seqs)
        if item is None or item["start_seq"] in seen:
            continue
        seen.add(item["start_seq"])
        sections.append(item)
    sections.sort(key=lambda item: int(item["start_seq"]))
    if not sections:
        raise LlmBadJson("章节分段结果没有可用的议题边界或明细事项")
    return {
        "overview": _clip(data.get("overview"), MAX_SUMMARY_CHARS),
        "sections": sections,
    }


def parse_chapters(text: str, valid_seqs: set[int]) -> list[dict[str, Any]]:
    data = llm_prompts.parse_json(text)
    raw_items = data.get("chapters")
    if not isinstance(raw_items, list):
        raise LlmBadJson("章节结果里没有 chapters 数组")
    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for raw in raw_items:
        item = _section(raw, valid_seqs)
        if item is None or item["start_seq"] in seen:
            continue
        seen.add(item["start_seq"])
        out.append(item)
    out.sort(key=lambda item: int(item["start_seq"]))
    if not out:
        raise LlmBadJson("章节结果没有通过校验的可用章节")
    if len(out) > MAX_CHAPTERS:
        raise LlmBadJson(f"章节数 {len(out)} 超过上限 {MAX_CHAPTERS}，请合并相近议题")
    return out


def transcript_block(rows: list[Any], names: dict[int, str]) -> str:
    from src.util.timefmt import ms_to_clock

    lines: list[str] = []
    for row in rows:
        who = names.get(int(row.speaker_raw)) or f"说话人{row.speaker_raw}"
        lines.append(f"[{row.seq}] {who}（{ms_to_clock(row.start_ms)}） {row.text}")
    return "\n".join(lines)


def direct_messages(
    rows: list[Any], names: dict[int, str], project_name: str
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"会议：{project_name}\n\n逐字稿：\n{transcript_block(rows, names)}\n\n"
                + REDUCE_PROMPT
            ),
        },
    ]


def map_messages(
    rows: list[Any], names: dict[int, str], part: int, total: int
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + MAP_PROMPT},
        {
            "role": "user",
            "content": (
                f"这是第 {part}/{total} 个连续片段。\n\n逐字稿：\n"
                f"{transcript_block(rows, names)}"
            ),
        },
    ]


def reduce_messages(
    partials: list[dict[str, Any]], names: dict[int, str], project_name: str
) -> list[dict[str, str]]:
    roster = "、".join(sorted(set(names.values()))) or "（没有已认名人员）"
    body = "\n\n".join(
        f"片段 {idx}：{json.dumps(item, ensure_ascii=False)}"
        for idx, item in enumerate(partials, 1)
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + REDUCE_PROMPT},
        {
            "role": "user",
            "content": (
                f"会议：{project_name}\n花名册：{roster}\n\n"
                f"各片段结果：\n{body}"
            ),
        },
    ]
