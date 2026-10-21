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
import re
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


# S9：纪要正文改成**直接产出 Markdown**（用户要的是一份能打开、能读、能带走的稿子，
# 而不是中间结构）。三条防幻觉规则照旧写进提示词：引用写成 [序号]、owner 只能取花名册、
# 只写真出现过的事。本地校验从「JSON 字段」降级为「越界引用角标直接删掉」，
# 因此 runner 会把这一步的告警原样回显给用户（静默丢弃比幻觉更糟）。
MD_SYSTEM_PROMPT = """你是一名严谨的中文会议纪要助理。你会读到一段会议/培训录音的逐字稿，
每行格式为 [序号] 说话人（时间） 内容。请据此写出一份 **Markdown 格式**的会议纪要。

硬性要求：
1. 只写逐字稿里真正出现过的事。**不要推理、不要补充常识、不要美化**。
2. 每条结论（要点 / 决议 / 行动项）末尾都要用 [序号] 标出依据的逐字稿序号，
   序号必须真实存在（可以连写多个，如 [12][15]）。找不到依据的结论就不要写。
3. 行动项的负责人只能从花名册里选；无法确定就写「（未识别负责人）」，不要编造人名。
4. 逐字稿可能由语音识别产生，存在错别字与同音字，按上下文理解，不要照抄错别字。
5. **直接输出 Markdown 正文**：不要用代码块围栏包起来，不要任何解释性前言或结语。

输出结构（二级标题固定用这四节；某节没有内容就整节省略）：
## 摘要
（一到三句话，综观全场）

## 议题
### 议题标题
- 要点正文 [12][15]

## 决议
- 决议正文 [88]

## 行动项
- 事项 — 负责人，截止 时间 [91][92]"""

MD_REDUCE_PROMPT = """下面是同一场会议的**分段提取结果**（已按顺序给出，是 JSON）。
请合并去重，写成最终的 Markdown 纪要。摘要要综观全场；引用沿用分段结果里的序号，
不要新增序号。只写分段结果里出现过的事。直接输出 Markdown 正文，不要代码块围栏。"""


# T-202：简洁纪要（一页纸）。用户要的是「详细纪要 + 简洁纪要」两版同时产出，
# 简洁版只保留四节：会议基本信息 / 会议结论 / 核心内容 / 待办事项（最明确的几项）。
# 防幻觉三条与详细版同口径（引用必须真实、负责人只能取花名册、只写出现过的事），
# 因此 sanitize_md_cites 的本地校验对两版一视同仁。
MD_BRIEF_SYSTEM_PROMPT = """你是一名严谨的中文会议纪要助理。你会读到一段会议/培训录音的逐字稿，
每行格式为 [序号] 说话人（时间） 内容。请据此写出一份 **精简版** 的 Markdown 会议纪要，
供没参会的人 1 分钟内读完。

硬性要求：
1. 只写逐字稿里真正出现过的事。**不要推理、不要补充常识、不要美化**。
2. 每条结论（结论 / 核心内容 / 待办）末尾都要用 [序号] 标出依据的逐字稿序号，
   序号必须真实存在（可连写多个，如 [12][15]）。找不到依据的条目就不要写。
3. 待办事项**只列最明确的几项（最多 5 项）** —— 逐字稿里能明确看出「谁要做什么」的才写；
   负责人只能从花名册里选，无法确定就写「（未识别负责人）」，不要编造人名。
4. 会议基本信息只写能确认的：主题（拿不准就用工程名）、参会人（花名册里的人）、
   时长（用最后一句的时间点）；确认不了就写「—」，不要猜。
5. 逐字稿可能由语音识别产生，存在错别字与同音字，按上下文理解，不要照抄错别字。
6. **直接输出 Markdown 正文**：不要用代码块围栏包起来，不要任何解释性前言或结语。
7. 篇幅控制在一页以内（正文 300~600 字）。宁缺勿滥：细节、过程、来回讨论都不要写进来。

输出结构（四节固定用这些二级标题；某节确实没有内容就写「（无）」）：
# （会议主题）
## 一、会议基本信息
- 主题：… 
- 参会人：…
- 时长：…
## 二、会议结论
- 结论正文 [88]
## 三、核心内容
- 要点正文 [12][15]
## 四、待办事项
- 事项 — 负责人，截止 时间 [91][92]"""

MD_BRIEF_REDUCE_PROMPT = """下面是同一场会议的**分段提取结果**（已按顺序给出，是 JSON）。
请合并去重，写成最终的**精简版** Markdown 纪要：只保留「会议基本信息 / 会议结论 / 核心内容 /
待办事项」四节，待办事项最多 5 项，正文一页以内（300~600 字）。引用沿用分段结果里的序号，
不要新增序号。只写分段结果里出现过的事。直接输出 Markdown 正文，不要代码块围栏。"""


def md_system_prompt(template: str = "", *, brief: bool = False) -> str:
    """Markdown 路径的系统提示词：用户自定义模板优先，留空则用内置默认。

    brief=True 走「简洁纪要 Prompt」（Settings.notes_brief_prompt_template）。
    """

    t = (template or "").strip()
    if t:
        return t
    return MD_BRIEF_SYSTEM_PROMPT if brief else MD_SYSTEM_PROMPT


def md_reduce_prompt(*, brief: bool = False) -> str:
    """map-reduce 的 reduce 段附加提示词（详细版 / 简洁版各一份）。"""

    return MD_BRIEF_REDUCE_PROMPT if brief else MD_REDUCE_PROMPT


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


def corpus_user_body(
    rows: list[Any], names: dict[int, str], *, project_name: str = ""
) -> str:
    """一次成稿共用的 user 内容：会议名（可选）+ 花名册 + 逐字稿。

    两版纪要（详细 / 简洁）只有系统提示词不同，**用户内容完全一致** ——
    这样「同一份逐字稿 + 两套提示词」的语义在代码里是显式的。
    工程名交给模型是为了简洁版的「会议基本信息 · 主题」：模型没法从逐字稿里编出会议名。
    """

    head = f"会议名称（工程名，可作为纪要标题）：{project_name}\n\n" if project_name else ""
    return (
        f"{head}花名册（行动项负责人只能从这里选，逐字稿里的「说话人N」表示尚未认名）：\n"
        f"{roster_lines(names)}\n\n逐字稿：\n{transcript_text(rows, names)}"
    )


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


def build_shared_map_messages(rows: list[Any], names: dict[int, str], part: int, total: int
                              ) -> list[dict[str, str]]:
    """详细版与简洁版共用的中性 map：只提取事实，不预设最终版式。

    自定义纪要模板通常描述「最终成稿长什么样」。把它塞进 map 会让简洁版也按详细版
    的组织方式抽要点，和「两版只在 reduce 分叉」的承诺不一致。这里固定使用中性
    MAP_PROMPT，版本差异全部留给 reduce。
    """

    user = (
        f"这是第 {part}/{total} 部分。花名册：\n{roster_lines(names)}\n\n"
        f"逐字稿：\n{transcript_text(rows, names)}"
    )
    return [
        {"role": "system", "content": MAP_PROMPT},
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


def build_md_messages(
    rows: list[Any],
    names: dict[int, str],
    *,
    template: str = "",
    extra_instruction: str = "",
    brief: bool = False,
    project_name: str = "",
) -> list[dict[str, str]]:
    """一次成稿的 messages（Markdown 版）。extra_instruction 用于「上次输出不像话」的重试。

    brief=True 时换成简洁纪要的系统提示词（四节、一页以内）。
    """

    user = corpus_user_body(rows, names, project_name=project_name)
    if extra_instruction:
        user += f"\n\n补充要求：{extra_instruction}"
    return [
        {"role": "system", "content": md_system_prompt(template, brief=brief)},
        {"role": "user", "content": user},
    ]


def build_md_reduce_messages(parts: list[dict[str, Any]], names: dict[int, str],
                             template: str = "", *, brief: bool = False,
                             project_name: str = "") -> list[dict[str, str]]:
    """map-reduce 的 reduce 段：分段 JSON 结果 → 最终 Markdown 纪要。"""

    body = "\n\n".join(
        f"第 {i} 部分：{json.dumps(p, ensure_ascii=False)}" for i, p in enumerate(parts, 1)
    )
    head = f"会议名称（工程名）：{project_name}\n\n" if project_name else ""
    return [
        {"role": "system",
         "content": md_system_prompt(template, brief=brief) + "\n\n" + md_reduce_prompt(brief=brief)},
        {"role": "user",
         "content": f"{head}花名册：\n{roster_lines(names)}\n\n分段结果：\n{body}"},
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


def strip_fences(text: str) -> str:
    """去掉模型习惯性套上的代码块围栏 —— 提示词里说了不要，但本地兜底才靠谱。"""

    s = (text or "").strip()
    if not s.startswith("```"):
        return s
    first_nl = s.find("\n")
    if first_nl == -1:
        return s.strip("`").strip()
    s = s[first_nl + 1 :]
    fence = s.rfind("```")
    if fence != -1:
        s = s[:fence]
    return s.strip()


def looks_like_markdown(text: str) -> bool:
    """粗判「这像不像一份纪要 Markdown」。

    只要有一个标题行（# / ## / ###）且不是两三行敷衍话，就当它是一份稿子。
    但拒答稿常有完整标题结构，不能只看标题 —— 开头明确说无法生成、内容全是道歉，
    必须判失败，交给带错重试，而不是把「抱歉」收成纪要。
    """

    t = (text or "").strip()
    if len(t) < 40:
        return False
    head = "\n".join(t.splitlines()[:8])
    refusal_markers = (
        "无法生成", "不能生成", "无法完成", "不能完成", "无法提供",
        "抱歉，我", "对不起，我", "作为AI", "作为 AI", "无法协助",
        "cannot generate", "can't generate", "unable to generate",
        "i'm sorry", "i am sorry", "as an ai",
    )
    if any(marker.lower() in head.lower() for marker in refusal_markers):
        # 只有「标题 + 一句拒答」时才判失败；正文确实展开了会议内容的不误杀。
        body_lines = [ln.strip() for ln in t.splitlines()[1:] if ln.strip()]
        substantive = [ln for ln in body_lines if not ln.startswith("#") and len(ln) >= 20]
        if len(substantive) < 2:
            return False
    for line in t.splitlines():
        s = line.lstrip()
        if s.startswith("# ") or s.startswith("## ") or s.startswith("### "):
            return True
    return False


# 只认「[数字]」且后面不是 "("：Markdown 的链接写法 [文字](url) 不会被误伤。
_CITE_RE = re.compile(r"\[(\d{1,6})\](?!\()")


def sanitize_md_cites(md: str, valid_seqs: set[int]) -> tuple[str, list[str]]:
    """Markdown 版的防幻觉规则 1：越界的引用角标直接删掉，并如实告警。

    结构化路径能靠 validate() 整条丢弃无引用的要点；Markdown 是一段自由文本，
    本地做不到「按条目校验」，只能守住「引用不能指向不存在的句子」这一条，
    剩下的交给用户核对 —— 所以 runner 必须把这里的告警显示出来。
    """

    dropped = 0
    total = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal dropped, total
        total += 1
        if int(m.group(1)) in valid_seqs:
            return m.group(0)
        dropped += 1
        return ""

    out = _CITE_RE.sub(repl, md or "")
    warns: list[str] = []
    if dropped:
        warns.append(f"删除了 {dropped} 处指向不存在句子的引用角标（防幻觉规则1）")
    if total == 0:
        warns.append("本版纪要没有任何引用角标，请人工核对结论是否有原文依据")
    else:
        # 有引用不等于每条结论都有引用。Markdown 是自由文本，本地无法证明语义，
        # 至少把「哪些正文行完全没带引用」点出来，避免用户把可定位误当成已核实。
        lines = [
            ln.strip() for ln in (md or "").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        uncited = [
            ln for ln in lines
            if ln.startswith(("- ", "* ", "1. ", "2. ", "3. ", "4. ", "5. "))
            and not _CITE_RE.search(ln)
        ]
        if uncited:
            warns.append(
                f"有 {len(uncited)} 条列表结论没有引用角标，请人工核对；"
                "引用可定位不等于语义已核实"
            )
    return out, warns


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
