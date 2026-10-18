"""人物画像提示词与本地校验（S7-new T-184）。

与纪要（src/llm/prompts.py）同一条纪律：**只写真出现过的**、结论必须带引用、引用必须落在给定范围内。
差异在于画像要跨工程聚合，引用用全局 gid（见 stats.build_corpus），本地校验后由 runner 映射回
(project_id, seq)。

三条防幻觉规则在提示词与本地校验层各写一遍：
  1. 结论必须带 cites（gid），无引用 / 越界一律丢弃；
  2. MBTI 只给四轴百分比 + 置信度，**类型字母由本地按百分比推**（不采信模型自报的 type）；
  3. 金句必须是**原文逐字摘录** —— 与逐字稿比对不一致的直接丢弃（改写 / 拼接一律不算）。

⚠️ X2 边界写进系统提示词：只依据文本内容，不依据声音、语速、音色等声学线索下人格结论。
"""

from __future__ import annotations

import datetime
import json
import unicodedata
from typing import Any

from src.pipeline.errors import LlmBadJson
from src.profile import mbti
from src.profile.axes import AXIS_SPECS
from src.util.timefmt import ms_to_clock

AXES: dict[str, tuple[str, str]] = {
    "EI": ("E", "I"),
    "SN": ("S", "N"),
    "TF": ("T", "F"),
    "JP": ("J", "P"),
}
CONFIDENCE = ("low", "medium", "high")
QUOTE_MIN_CHARS = 6          # 太短的「金句」多半是口头语碎片，收进来只会稀释价值
MAX_QUOTE_CITES = 3         # 金句的引用由**本地按原文定位**（同一句最多出现在几处就标几处）
MAX_VALUES = 6
MAX_QUOTES = 10
MAX_QUOTE_LIBRARY = 30      # 金句是**累积**的（每次重算把新抽到的并进来），所以另给一个总量上限
MAX_CONSISTENCY = 5
MAX_PORTRAIT = 200           # 「一句话画像」的硬上限（模型话痨是常态，截断比放任好）


PROFILE_SYSTEM_PROMPT = """你是一名严谨的人物画像分析助理。你会读到**同一个人**在若干场会议/对话里的全部发言
（每行格式为 [全局序号] 时间 内容），以及一份**本地统计**（口头禅、高频词、常对话对象等）。

请据此归纳这个人的性格与沟通风格。硬性要求：
1. **只依据文本发言内容下结论**。语速、音色、音量、口头禅密度等都不算性格证据，
   本地统计只作背景参考，不得作为推断人格的依据。
2. 每条结论都必须给出 cites 数组，元素是上面逐字稿的**全局序号（整数）**，且必须真实存在。
   找不到对应序号的结论就不要写。
3. 性格只给**倾向百分比**，不给「就是某种人」的断言。请先分析荣格八功能，再由本地程序
   根据功能栈推导 MBTI；不要自行填写一个未经八功能支持的 type。每个功能都给 0~100 分、
   confidence、support 和 counter 证据。
4. values（价值观）与 quotes（金句）只写**逐字稿里真正出现过的事**。
   quotes 必须是**原文逐字逐句的摘录**（一字不改、不拼接、不缩写、不改写），否则一律作废。
5. consistency 是「同一个议题上，这个人不同时间点的说法」—— 只按时间呈现事实，
   不要评判谁对谁错，不要下「言行不一」的结论。
6. 语料明显不足以判断（发言零碎、内容全是客套）时，把 insufficient 置为 true 并说明原因，
   宁可少写，不要为了凑答案而编。
7. 只输出 JSON，不要 Markdown 代码块，也不要任何解释文字。

8. axes 是**八个表达维度**的 0~100 整数分。注意口径：分数高只表示「这种表达方式用得多」，
   **不是能力高低**，也不是心理测量。请参照给出的本地基线（同一把尺子），只在你有把握时
   偏离它 ±25 分以内；拿不准就贴着基线给。axes_note 里每个维度用**不超过 20 字**说明依据。
9. portrait 是**一句话画像**：30~60 字，点出这个人最突出的特点，必须能从上面的发言里看出来，
   不要堆形容词，不要「是一个非常优秀的人」这种废话。
10. communication 必须根据八功能与实际发言，给出有效沟通方式、应避免的方式、会议沟通模板；
    每一条都必须有 cites，并可在 functions 中列出支撑它的功能键。
11. 用户有时会附上**说话人的背景已知信息**（性别、生日、爱好等，用户建档时填写）。
    这些只是帮你理解语境的**自述事实**，不是从发言里读出来的证据：
    不得据此下任何人格结论，也不得把它当 cites 之外的支撑理由；
    若背景信息与发言给人的印象冲突，一律**以发言为准**。

输出 JSON 结构（字段必须齐全；没有内容的数组就留空 []）：
{"portrait": "一句话画像",
 "axes": {"data": 62, "structure": 55, "decision": 70, "warmth": 40,
          "risk": 35, "pragmatic": 78, "vision": 45, "inquiry": 30},
 "axes_note": {"data": "开口就是数字", "inquiry": "很少提问"},
 "jung_functions": {"Se": {"score": 20, "confidence": "low", "support": [], "counter": [], "note": ""},
                     "Si": {"score": 40, "confidence": "medium", "support": [], "counter": [], "note": ""},
                     "Ne": {"score": 55, "confidence": "medium", "support": [], "counter": [], "note": ""},
                     "Ni": {"score": 60, "confidence": "medium", "support": [], "counter": [], "note": ""},
                     "Te": {"score": 70, "confidence": "high", "support": [], "counter": [], "note": ""},
                     "Ti": {"score": 35, "confidence": "low", "support": [], "counter": [], "note": ""},
                     "Fe": {"score": 45, "confidence": "medium", "support": [], "counter": [], "note": ""},
                     "Fi": {"score": 30, "confidence": "low", "support": [], "counter": [], "note": ""}},
 "communication": {"summary": "", "effective": [{"text": "", "why": "", "functions": ["Te"], "cites": [1]}],
                   "avoid": [{"text": "", "why": "", "functions": ["Te"], "cites": [1]}],
                   "meeting_template": "", "basis": ""},
 "style": {"summary": "百字以内的沟通风格概述", "sentence": "句式特点",
           "humor": "幽默与玩笑习惯", "directness": "表达直接程度", "tone": "语气基调"},
 "values": [{"text": "反复强调的价值主张", "cites": [12, 33]}],
 "quotes": [{"text": "原文逐字摘录", "why": "为什么值得沉淀", "cites": [33]}],
 "consistency": [{"text": "议题名", "points": [{"text": "某时间点的说法", "cites": [12]}]}],
 "insufficient": false, "insufficient_reason": ""}"""


def axis_legend() -> str:
    """八个维度的口径说明（从 axes.AXIS_SPECS 生成，保证提示词与本地评分同一份定义）。"""

    return "\n".join(
        "- " + str(s["key"]) + " " + str(s["label"]) + "：" + str(s["desc"])
        for s in AXIS_SPECS
    )


PROFILE_MAP_PROMPT = """这是这个人全部发言的其中一部分。只提取这一部分里的素材，不要下总结性结论。
每条都带 cites（全局序号）。输出 JSON：
{"style_clues": [{"text": "...", "cites": [1]}],
 "jung_clues": [{"key": "Te", "support": [{"text": "...", "cites": [1]}],
                 "counter": [{"text": "...", "cites": [1]}]}],
 "communication_clues": [{"text": "...", "kind": "effective", "functions": ["Te"], "cites": [1]}],
 "values": [{"text": "...", "cites": [1]}],
 "quotes": [{"text": "原文摘录", "why": "...", "cites": [1]}],
 "consistency": [{"text": "议题", "points": [{"text": "...", "cites": [1]}]}]}
每个 jung_clues 的 key 只能是 Se/Si/Ne/Ni/Te/Ti/Fe/Fi；只收能从原话支持或反驳的线索。
**不要**输出 portrait / axes / axes_note / mbti / jung_functions / communication —— 那是合并阶段的活，
分段里给最终分只会失真。
同样只输出 JSON。"""


PROFILE_REDUCE_PROMPT = """下面是**同一个人**的分段提取结果（已按顺序给出）。
请合并去重，先根据 jung_clues 写出八个荣格功能的 score / confidence / support / counter，
再写出这个人完整的性格与沟通风格画像：一句话画像、八个维度的分数、沟通建议、
风格、价值观、金句、观点时间线。维度分请参照本地基线，不要因为分段里没提到就一律给 0。
沟通建议只从 communication_clues 合并；引用沿用分段结果里的全局序号，不要新增；金句必须是分段结果里**原文摘录**的那几句，不要改写。
只写分段结果里出现过的事。直接输出与系统提示词同结构的 JSON。"""


PROFILE_RETRY_INSTRUCTION = (
    "上一次的输出无法使用：不是可解析的 JSON，或结构缺字段。"
    "这次请**只输出系统提示词要求的那一个 JSON 对象**，不要解释文字，不要代码块围栏。"
)


def _keep(ch: str) -> bool:
    """只留字母与数字（中文属于 Lo）—— 标点、空格、表情一律不进比对。"""

    return unicodedata.category(ch)[0] in ("L", "N")


def _norm(s: str) -> str:
    """归一化：全角转半角、只留字母数字、转小写。

    金句比对用 —— 容忍标点与空白差异，**不容忍任何改写**。
    """

    text = unicodedata.normalize("NFKC", s or "")
    return "".join(c for c in text if _keep(c)).lower()


def norm_text(s: str) -> str:
    """对外可用的原文归一化：金句去重与反幻觉比对用同一把尺子（否则会出现「库里存的同一句被反复收」）。"""

    return _norm(s)


def render_corpus(corpus: list[dict[str, Any]], proj_names: dict[str, str] | None = None) -> str:
    """语料正文：按工程分组（第 N 场 · 工程名），每行 [全局序号] 时间 文本。

    说话人恒为画像主人本人，所以每行不再重复姓名 —— 省 token，也少给模型一处发挥空间。
    """

    names = proj_names or {}
    out: list[str] = []
    seen: dict[str, int] = {}
    for item in corpus:
        pid = str(item.get("project_id") or "")
        if pid not in seen:
            seen[pid] = len(seen) + 1
            out.append("")
            out.append("【第 " + str(seen[pid]) + " 场 · " + names.get(pid, pid) + "】")
        out.append("[" + str(item.get("gid")) + "] " + str(item.get("clock")) + " "
                   + str(item.get("text")))
    return "\n".join(out).strip()


GENDER_LABELS: dict[str, str] = {"male": "男", "female": "女", "other": "其他"}


def _age_from_birthday(birthday: str, *, today: datetime.date | None = None) -> int | None:
    """由 YYYY-MM-DD 生日推年龄；只填了 MM-DD（没年份）时推不出来，返回 None。

    刻意不猜：年龄会显著影响「这个人的表达为什么是这样」的判断，猜错比不填更糟。"""

    s = str(birthday or "").strip()
    if len(s) < 10:
        return None
    try:
        born = datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None
    now = today or datetime.date.today()
    return max(0, now.year - born.year - ((now.month, now.day) < (born.month, born.day)))


def render_speaker_info(attrs: dict[str, Any] | None) -> str:
    """声纹属性 → 「背景已知信息」段落。

    这些是**用户建档时自己填的自述事实**，不是从发言里读出来的。摆出来的用途只有一个：
    让模型知道「说话人」是谁，避免把性别、年龄这类背景当成从文本推出来的结论写进画像。
    提示词里已明令不得据文本之外的信息下人格结论。"""

    if not attrs:
        return ""
    gender = GENDER_LABELS.get(str(attrs.get("gender") or "").lower(), "")
    birthday = str(attrs.get("birthday") or "").strip()
    hobbies = str(attrs.get("hobbies") or "").strip()
    age = _age_from_birthday(birthday)
    lines: list[str] = []
    if gender:
        lines.append("- 性别：" + gender)
    if birthday:
        lines.append("- 生日：" + birthday + ("（约 " + str(age) + " 岁）" if age else ""))
    if hobbies:
        lines.append("- 爱好：" + hobbies)
    if not lines:
        return ""
    return (
        "\n\n【说话人的背景已知信息（建档时用户填写）】\n"
        + "\n".join(lines)
        + "\n（以上是**用户提供的自述事实**，只用于理解语境；"
        "不得把它们当作从发言中推出的证据，也不要据此下人格结论。）"
    )


def render_local(local: dict[str, Any]) -> str:
    """本地统计 → 背景段落。

    **刻意只给文本类指标**：语速、打断次数、话语占比都是节奏/时间线索，
    提示词里明令不得当作人格证据，摆出来只会诱导模型违规 —— 所以不渲染。
    """

    stats = local.get("stats") or {}

    def _join(items: Any, key: str, limit: int) -> str:
        rows: list[Any] = items if isinstance(items, list) else []
        vals = [str(r.get(key)) for r in rows[:limit] if isinstance(r, dict) and r.get(key)]
        return "、".join(vals) or "（无）"

    _raw_rel = local.get("relations")
    rel_rows: list[Any] = _raw_rel if isinstance(_raw_rel, list) else []
    rel = "、".join(
        str(r.get("name")) + "（邻接 " + str(r.get("turns")) + " 次）"
        for r in rel_rows[:5] if isinstance(r, dict)
    ) or "（无）"
    return "\n".join([
        "- 发言句数：" + str(stats.get("utterances", 0)),
        "- 覆盖工程数：" + str(stats.get("projects", 0)),
        "- 口头禅（句首高频）：" + _join(local.get("fillers"), "text", 10),
        "- 高频词：" + _join(local.get("top_words"), "text", 15),
        "- 常对话对象：" + rel,
    ])


def build_messages(
    corpus: list[dict[str, Any]],
    local: dict[str, Any],
    proj_names: dict[str, str] | None = None,
    *,
    extra: str = "",
    axis_hint: str = "",
    speaker_info: str = "",
) -> list[dict[str, str]]:
    """一次性归纳（语料不长时走这条路）。"""

    user = (
        "【本地统计（仅供背景参考，不得作为人格证据）】\n"
        + render_local(local)
        + speaker_info
        + _axis_block(axis_hint)
        + "\n\n【这个人的全部发言】\n"
        + render_corpus(corpus, proj_names)
    )
    if extra:
        user = user + "\n\n补充要求：" + extra
    return [
        {"role": "system", "content": PROFILE_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _axis_block(hint: str) -> str:
    """维度基线段落：把本地分与口径一起给模型，让它在一把尺子上打分。"""

    if not hint:
        return ""
    return (
        "\n\n【八个表达维度（请在同一把尺子上给 axes 分数）】\n"
        + axis_legend()
        + "\n本地词表基线：\n"
        + hint
        + "\n（分数高 = 这种表达方式用得多，不是能力评价。）"
    )


def build_map_messages(
    chunk: list[dict[str, Any]],
    proj_names: dict[str, str] | None = None,
    *,
    part: int = 1,
    total: int = 1,
) -> list[dict[str, str]]:
    """map-reduce 的 map 段：长语料分段取素材。"""

    user = (
        "（这是这个人全部发言的第 " + str(part) + "/" + str(total) + " 部分）\n\n"
        "【发言片段】\n" + render_corpus(chunk, proj_names)
    )
    return [
        {"role": "system", "content": PROFILE_SYSTEM_PROMPT + "\n\n" + PROFILE_MAP_PROMPT},
        {"role": "user", "content": user},
    ]


def build_reduce_messages(
    partials: list[dict[str, Any]],
    local: dict[str, Any],
    proj_names: dict[str, str] | None = None,
    *,
    axis_hint: str = "",
    speaker_info: str = "",
) -> list[dict[str, str]]:
    """map-reduce 的 reduce 段：分段素材 → 最终画像 JSON。"""

    body = "\n\n".join(
        "第 " + str(i) + " 部分：" + json.dumps(p, ensure_ascii=False)
        for i, p in enumerate(partials, 1)
    )
    user = (
        "【本地统计（仅供背景参考，不得作为人格证据）】\n" + render_local(local)
        + speaker_info
        + _axis_block(axis_hint)
        + "\n\n【分段提取结果】\n" + body
    )
    return [
        {"role": "system", "content": PROFILE_SYSTEM_PROMPT + "\n\n" + PROFILE_REDUCE_PROMPT},
        {"role": "user", "content": user},
    ]


def split_corpus(corpus: list[dict[str, Any]], max_chars: int) -> list[list[dict[str, Any]]]:
    """按行切分语料 —— 一行一句，永远不会把一句话劈成两半。"""

    parts: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    size = 0
    budget = max(1000, int(max_chars))
    for item in corpus:
        n = len(str(item.get("text") or "")) + 16
        if cur and size + n > budget:
            parts.append(cur)
            cur = []
            size = 0
        cur.append(item)
        size += n
    if cur:
        parts.append(cur)
    return parts


def _cites(raw: Any, valid: set[int]) -> list[int]:
    """只保留落在 gid 范围内的引用（去重保序）。"""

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


def _mbti(raw: Any, warns: list[str]) -> dict[str, Any] | None:
    """MBTI 四轴清洗：两数归一化到合计 100，缺轴/非法轴略过。

    **类型字母本地推**（不采信模型自报的 type）—— 模型只负责给百分比，
    由百分比得出的字母才与界面上的柱子自洽。置信度不在白名单则降为 low。
    """

    if not isinstance(raw, dict):
        return None
    axes: dict[str, Any] = {}
    for axis, (a, b) in AXES.items():
        val = raw.get(axis)
        if not isinstance(val, dict):
            continue
        av: Any = val.get(a)
        bv: Any = val.get(b)
        try:
            va = float(av)
            vb = float(bv)
        except (TypeError, ValueError):
            continue
        if va < 0 or vb < 0 or (va + vb) <= 0:
            continue
        pa = round(va / (va + vb) * 100)
        axes[axis] = {a: pa, b: 100 - pa}
    if not axes:
        warns.append("模型没有给出可用的 MBTI 百分比，这一项已略过")
        return None
    letters = ""
    for axis, (a, b) in AXES.items():
        pair = axes.get(axis)
        if not isinstance(pair, dict) or pair[a] == pair[b]:
            letters += "?"
        elif pair[a] > pair[b]:
            letters += a
        else:
            letters += b
    conf = str(raw.get("confidence") or "").strip().lower()
    if conf not in CONFIDENCE:
        if conf:
            warns.append("模型给的置信度不在 low/medium/high 里，已按 low 记")
        conf = "low"
    basis = raw.get("basis")
    axes["type"] = letters
    axes["confidence"] = conf
    axes["basis"] = basis.strip()[:300] if isinstance(basis, str) else ""
    return axes


def _clean_items(
    raw: Any, valid: set[int], warns: list[str], *, label: str, limit: int
) -> list[dict[str, Any]]:
    """通用条目清洗：无有效引用 / 内容为空的条目一律丢弃（防幻觉规则 1）。"""

    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    dropped = 0
    for item in raw:
        if not isinstance(item, dict):
            dropped += 1
            continue
        cites = _cites(item.get("cites"), valid)
        text = str(item.get("text") or "").strip()
        if not cites or not text:
            dropped += 1
            continue
        rec: dict[str, Any] = {"text": text[:400], "cites": cites}
        why = item.get("why")
        if isinstance(why, str) and why.strip():
            rec["why"] = why.strip()[:200]
        out.append(rec)
        if len(out) >= limit:
            break
    if dropped:
        warns.append(label + "里有 " + str(dropped) + " 条缺少可用引用或内容为空，已丢弃")
    return out


def _clean_communication(raw: Any, valid: set[int], warns: list[str]) -> dict[str, Any] | None:
    """清洗沟通建议：所有可执行建议都必须能回溯到逐字稿。"""

    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key, limit in (("summary", 500), ("meeting_template", 500), ("basis", 500)):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:limit]
    for key in ("effective", "avoid"):
        raw_sources = raw.get(key)
        sources: list[Any] = raw_sources if isinstance(raw_sources, list) else []
        functions_by_item: dict[tuple[str, tuple[int, ...]], list[str]] = {}
        for source in sources:
            if not isinstance(source, dict):
                continue
            source_text = str(source.get("text") or "").strip()[:400]
            source_cites = tuple(_cites(source.get("cites"), valid))
            functions = source.get("functions")
            if isinstance(functions, list):
                functions_by_item[(source_text, source_cites)] = [
                    str(function_key) for function_key in functions
                    if str(function_key) in mbti.FUNCTION_KEYS
                ]
        items = _clean_items(sources, valid, warns, label="沟通建议", limit=8)
        for item in items:
            function_keys = functions_by_item.get(
                (str(item.get("text") or ""), tuple(item.get("cites") or [])), []
            )
            if function_keys:
                item["functions"] = function_keys
        out[key] = items
    return out or None


def _axes_scores(raw: Any, warns: list[str]) -> dict[str, int]:
    """八维分数清洗：只收已知维度、夹到 0~100 的整数；缺项不补（本地分会顶上）。"""

    if not isinstance(raw, dict):
        if raw is not None:
            warns.append("模型给的 axes 不是对象，八维分数已退回本地基线")
        return {}
    out: dict[str, int] = {}
    bad = 0
    for spec in AXIS_SPECS:
        key = str(spec["key"])
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            if key in raw:
                bad += 1
            continue
        out[key] = max(0, min(100, round(float(val))))
    if bad:
        warns.append("八维分数里有 " + str(bad) + " 项不是 0~100 的数字，已退回本地基线")
    return out


def _clean_consistency(raw: Any, valid: set[int], warns: list[str]) -> list[dict[str, Any]]:
    """观点时间线：每个议题至少要有一个「带引用的时间点」，否则整个议题丢弃。"""

    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    dropped = 0
    for item in raw:
        if not isinstance(item, dict):
            dropped += 1
            continue
        title = str(item.get("text") or "").strip()
        points: list[dict[str, Any]] = []
        for p in (item.get("points") or []):
            if not isinstance(p, dict):
                continue
            cites = _cites(p.get("cites"), valid)
            pt = str(p.get("text") or "").strip()
            if cites and pt:
                points.append({"text": pt[:400], "cites": cites})
        if title and points:
            out.append({"text": title[:200], "points": points})
        else:
            dropped += 1
        if len(out) >= MAX_CONSISTENCY:
            break
    if dropped:
        warns.append("观点时间线里有 " + str(dropped) + " 个议题缺少可用引用，已丢弃")
    return out


def validate(data: Any, corpus: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """本地强制三条防幻觉规则，返回 (清洗后的画像, 告警列表)。

    1. 结论必须带 cites（gid），越界/无引用一律丢弃；
    2. MBTI 只认百分比，类型字母本地推；
    3. 金句必须**原文逐字摘录** —— 归一化后要能在某一句原文里找到，否则丢弃。
       金句的引用也改由**本地按原文定位**：模型可能把 gid 指错位置，而「这句话在哪几句里」
       是本地一比就能确定的 —— 用户点金句回听时，必须跳到真正说了这句话的地方。
    """

    warns: list[str] = []
    if not isinstance(data, dict):
        raise LlmBadJson("模型输出的画像不是 JSON 对象，无法解析")
    valid_gids = {int(c["gid"]) for c in corpus}
    located = [(int(c["gid"]), _norm(str(c.get("text") or ""))) for c in corpus]
    content: dict[str, Any] = {}

    portrait = data.get("portrait")
    if isinstance(portrait, str) and portrait.strip():
        content["portrait"] = portrait.strip()[:MAX_PORTRAIT]

    # 八维分数先原样带出（只清洗不融合）：本地基线在 runner 里算，两边等权平均后才是最终分。
    # 这样 validate() 仍然是纯函数、可单独测，也不依赖语料之外的任何东西。
    scores = _axes_scores(data.get("axes"), warns)
    notes = data.get("axes_note") if isinstance(data.get("axes_note"), dict) else {}
    if scores or notes:
        content["axes_model"] = {"scores": scores, "notes": notes}

    function_source = data.get("jung_functions")
    if isinstance(function_source, dict):
        content["jung"] = {
            "functions": mbti.clean_function_rows(function_source, valid_gids, warns)
        }
    else:
        legacy_mbti = _mbti(data.get("mbti"), warns)
        if legacy_mbti is not None:
            content["mbti"] = legacy_mbti

    communication = _clean_communication(data.get("communication"), valid_gids, warns)
    if communication is not None:
        content["communication"] = communication

    style = data.get("style")
    if isinstance(style, dict):
        clean_style: dict[str, str] = {}
        for key in ("summary", "sentence", "humor", "directness", "tone"):
            val = style.get(key)
            if isinstance(val, str) and val.strip():
                clean_style[key] = val.strip()[:500]
        if clean_style:
            content["style"] = clean_style

    content["values"] = _clean_items(
        data.get("values"), valid_gids, warns, label="价值主张", limit=MAX_VALUES
    )

    quotes = _clean_items(
        data.get("quotes"), valid_gids, warns, label="金句", limit=MAX_QUOTES
    )
    kept: list[dict[str, Any]] = []
    faked = 0
    for q in quotes:
        nq = _norm(str(q.get("text") or ""))
        hits = [gid for gid, nt in located if nt and nq in nt]
        if len(nq) < QUOTE_MIN_CHARS or not hits:
            faked += 1
            continue
        q["cites"] = hits[:MAX_QUOTE_CITES]
        kept.append(q)
    if faked:
        warns.append(
            str(faked) + " 条「金句」与原文对不上（改写/拼接或过短），已丢弃（防幻觉规则3）"
        )
    content["quotes"] = kept

    content["consistency"] = _clean_consistency(data.get("consistency"), valid_gids, warns)

    if data.get("insufficient") is True:
        content["insufficient"] = True
        reason = str(data.get("insufficient_reason") or "").strip()[:300]
        if reason:
            content["insufficient_reason"] = reason

    return content, warns


def _cite_label(cites: Any) -> str:
    """Markdown 里的引用角标：与前端「点击回听」用的是同一批 gid。"""

    if not isinstance(cites, list) or not cites:
        return ""
    return "（引用 " + "、".join(str(c) for c in cites) + "）"


def _quote_label(q: dict[str, Any]) -> str:
    """金句的出处标注：累积保留的旧金句，gid 属于**当年那一版**语料，再拿 gid 标注会误导。

    所以金句只标「第几版收录」（gen）与首个可回听位置的时钟（refs[0].start_ms）。
    """

    parts: list[str] = []
    gen = q.get("gen")
    if isinstance(gen, int) and gen > 0:
        parts.append("第 " + str(gen) + " 版收录")
    refs = q.get("refs")
    if isinstance(refs, list) and refs and isinstance(refs[0], dict):
        start = refs[0].get("start_ms")
        if isinstance(start, int):
            parts.append(ms_to_clock(start))
    return "（" + " · ".join(parts) + "）" if parts else ""


def _ref(item: dict[str, Any]) -> dict[str, Any]:
    """一条可回溯的出处：工程 + 该工程内的句子序号 + 起止毫秒（前端凭它拼回听链接）。"""

    start = int(item.get("start_ms") or 0)
    return {
        "project_id": str(item.get("project_id") or ""),
        "seq": int(item.get("seq") or 0),
        "start_ms": start,
        "end_ms": int(item.get("end_ms") or 0),
        "clock": str(item.get("clock") or ms_to_clock(start)),
    }


def merge_quotes(
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    gen: int,
    corpus: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """金句库**累积**合并：本轮抽到的在前、库里已有的在后，按原文去重，超上限淘汰最旧的。

    为什么金句要累积：重算画像会换一份语料、换一次模型输出，而金句是**越攒越多**的资产，
    不该被一次重算抹掉（用户要的「沉淀」正是这个意思）。

    出处只认 refs（工程 + seq + 毫秒）—— 它不随版本重新编号失效；库里旧条目若没有 refs
    （历史数据），用文本在语料里回查补一份，查不到就**不保留**：宁可少一条，
    也不给用户一个点不开的出处。旧条目的 cites 是**当年那一版**的 gid，一律不再留存。
    """

    by_gid = {int(c["gid"]): c for c in corpus}
    index = [(_norm(str(c.get("text") or "")), c) for c in corpus]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(text: str, why: str, cites: list[int], refs: list[dict[str, Any]], g: int) -> None:
        key = _norm(text)
        if not key or key in seen:
            return
        seen.add(key)
        rec: dict[str, Any] = {"text": text, "refs": refs, "gen": g}
        if cites:
            rec["cites"] = cites
        if why:
            rec["why"] = why
        out.append(rec)

    for q in new:
        if not isinstance(q, dict):
            continue
        cites = [int(c) for c in (q.get("cites") or []) if isinstance(c, int)]
        refs = [_ref(by_gid[c]) for c in cites if c in by_gid]
        add(str(q.get("text") or "").strip(), str(q.get("why") or "").strip(), cites, refs, gen)

    for q in old:
        if not isinstance(q, dict):
            continue
        text = str(q.get("text") or "").strip()
        refs = [r for r in (q.get("refs") or []) if isinstance(r, dict) and r.get("project_id")]
        if not refs:
            nq = _norm(text)
            hits = [c for nt, c in index if len(nq) >= QUOTE_MIN_CHARS and nq in nt]
            refs = [_ref(hits[0])] if hits else []
        if not refs:
            continue
        raw_gen = q.get("gen")
        g = int(raw_gen) if isinstance(raw_gen, int) and raw_gen > 0 else 0
        add(text, str(q.get("why") or "").strip(), [], refs, g)

    return out[:MAX_QUOTE_LIBRARY]


def to_markdown(content: dict[str, Any], speaker_name: str, meta: str = "") -> str:
    """画像 → Markdown。资产文件与「下载」用同一份渲染，界面与文件不许各说各话。"""

    lines: list[str] = ["# " + (speaker_name or "未命名") + " · 人物画像"]
    if meta:
        lines += ["", "> " + meta]
    if content.get("portrait"):
        lines += ["", "## 一句话画像", "", str(content["portrait"])]
    stats = content.get("stats") or {}
    if stats:
        lines += ["", "## 统计概览", "",
                  "- 发言句数：" + str(stats.get("utterances", 0)),
                  "- 累计时长：" + str(stats.get("seconds", 0)) + " 秒",
                  "- 语速：" + str(stats.get("wpm", 0)) + " 字/分",
                  "- 覆盖工程数：" + str(stats.get("projects", 0))]
    axes = content.get("axes")
    rows = axes.get("items") if isinstance(axes, dict) else None
    if rows:
        lines += ["", "## 表达维度（0~100，分数高只表示用得多，不代表能力高低）", "",
                  "| 维度 | 综合 | 本地基线 | 模型 | 说明 |", "|---|---|---|---|---|"]
        for row in rows:
            if not isinstance(row, dict):
                continue
            local = row.get("local_score")
            model = row.get("model_score")
            lines.append(
                "| " + str(row.get("label")) + " | " + str(row.get("score")) + " | "
                + (str(local) if local is not None else "—") + " | "
                + (str(model) if model is not None else "—") + " | "
                + str(row.get("note") or row.get("desc") or "") + " |"
            )
        basis = axes.get("basis") if isinstance(axes, dict) else None
        if isinstance(basis, str) and basis:
            lines += ["", "　　" + str(basis)]
    if content.get("insufficient"):
        lines += ["", "## 数据不足", "",
                  str(content.get("insufficient_reason") or "语料太少，暂不做人格分析。")]
    jung = content.get("jung")
    function_rows = jung.get("functions") if isinstance(jung, dict) else None
    if isinstance(function_rows, list) and function_rows:
        lines += ["", "## 荣格八功能", "",
                  "| 功能 | 分数 | 置信度 | 支持证据 | 反向证据 |", "|---|---:|---|---|---|"]
        for row in function_rows:
            if not isinstance(row, dict):
                continue
            support = "；".join(str(item.get("text")) for item in (row.get("support") or [])
                                if isinstance(item, dict)) or "—"
            counter = "；".join(str(item.get("text")) for item in (row.get("counter") or [])
                                if isinstance(item, dict)) or "—"
            lines.append("| " + str(row.get("key")) + " " + str(row.get("label") or "")
                         + " | " + str(row.get("score") if row.get("score") is not None else "—")
                         + " | " + str(row.get("confidence") or "low") + " | " + support
                         + " | " + counter + " |")
        stack = jung.get("stack") if isinstance(jung, dict) else None
        if isinstance(stack, list) and stack:
            lines += ["", "**功能栈：** " + " → ".join(
                str(item.get("role")) + " " + str(item.get("key"))
                for item in stack if isinstance(item, dict)
            )]
    mbti = content.get("mbti")
    if isinstance(mbti, dict) and mbti.get("type"):
        lines += ["", "## MBTI 与四轴百分比（依据发言文本推断，非临床诊断）", ""]
        for axis, poles in AXES.items():
            pair = mbti.get(axis)
            if isinstance(pair, dict):
                a, b = poles
                lines.append("- " + str(pair.get(a, 0)) + "% " + a + " ／ "
                             + str(pair.get(b, 0)) + "% " + b)
        lines += ["",
                  "- 类型倾向：**" + str(mbti.get("type")) + "**（置信度："
                  + str(mbti.get("confidence")) + "）"]
        if mbti.get("basis"):
            lines.append("- 依据：" + str(mbti.get("basis")))
    communication = content.get("communication")
    if isinstance(communication, dict) and communication:
        lines += ["", "## 沟通方式", ""]
        if communication.get("summary"):
            lines.append("**概述：** " + str(communication["summary"]))
        for key, title in (("effective", "更有效的做法"), ("avoid", "建议避免")):
            items = communication.get(key)
            if not isinstance(items, list) or not items:
                continue
            lines += ["", "### " + title]
            for item in items:
                if not isinstance(item, dict):
                    continue
                functions = ("（功能：" + "、".join(str(key) for key in item.get("functions", []))
                             + "）") if item.get("functions") else ""
                lines.append("- " + str(item.get("text")) + functions
                             + _cite_label(item.get("cites")))
                if item.get("why"):
                    lines.append("  - 原因：" + str(item["why"]))
        if communication.get("meeting_template"):
            lines += ["", "### 会议沟通模板", "", str(communication["meeting_template"])]
    style = content.get("style")
    if isinstance(style, dict) and style:
        lines += ["", "## 沟通风格", ""]
        for key, label in (("summary", "概述"), ("sentence", "句式"), ("humor", "幽默"),
                           ("directness", "直接程度"), ("tone", "语气")):
            if style.get(key):
                lines.append("- " + label + "：" + str(style[key]))
    if content.get("values"):
        lines += ["", "## 价值主张", ""]
        lines += ["- " + str(v.get("text")) + _cite_label(v.get("cites"))
                   for v in content["values"]]
    if content.get("quotes"):
        lines += ["", "## 金句沉淀", ""]
        for q in content["quotes"]:
            lines += ["> " + str(q.get("text")) + _quote_label(q), ""]
            if q.get("why"):
                lines += ["　　—— " + str(q.get("why")), ""]
    for key, title in (("fillers", "口头禅"), ("top_words", "高频词")):
        rows = content.get(key)
        if rows:
            lines += ["", "## " + title, "",
                      "、".join(str(r.get("text")) + "（" + str(r.get("count")) + "）"
                                for r in rows)]
    if content.get("relations"):
        lines += ["", "## 常对话对象", ""]
        lines += ["- " + str(r.get("name")) + "：邻接 " + str(r.get("turns")) + " 次"
                  for r in content["relations"]]
    if content.get("consistency"):
        lines += ["", "## 观点时间线", ""]
        for item in content["consistency"]:
            lines += ["### " + str(item.get("text"))]
            lines += ["- " + str(p.get("text")) + _cite_label(p.get("cites"))
                      for p in (item.get("points") or [])]
            lines.append("")
    return "\n".join(lines).strip() + "\n"
