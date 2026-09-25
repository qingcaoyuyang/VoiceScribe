"""人物画像的多维度评分（S7-new2 T-191）：本地词表基线 + 与模型评分融合。

为什么要有「维度」：单看 MBTI 四个字母信息量太低，也容易被误读成性格诊断。
八个维度都锚在**可数的事实**上（用词密度、疑问句比例），既给出可比较的分数，
每条分数还能翻回具体是哪些句子贡献的 —— 用户核对得动，模型也没法凭感觉瞎给分。

分工：
  * 本地词表（本模块，¥0、确定性、可复现）给出基线分；
  * 大模型在同一把尺子上给一个分（它读得到上下文，比词表准）；
  * 两者等权平均成最终分，界面上同时摊开「本地 / 模型」两个数，不做黑箱。

⚠️ 边界与 stats.py 一致：只看**文本**，不碰语速、音色等声学线索（VoiceBase X2）。
这里也不评估「能力高低」—— 分数高不等于强，只表示这种表达方式用得多。
"""

from __future__ import annotations

from typing import Any

# 评分口径：命中密度（每百字命中几次）→ 分数 = 100 * d/(d+k)，k 是「半分线」。
# k 越小越灵敏；高频词汇（我们 / 一起）与小众词汇（战略 / 指标）不能共用一把尺子，
# 所以逐维度给 k，值取自实际会议语料的经验密度。
AXIS_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "data", "label": "数据导向", "desc": "用数字、指标、事实说话的程度",
        "terms": ("数据", "指标", "增长", "下降", "同比", "环比", "百分比", "报表",
                  "统计", "成本", "利润", "效率", "产能", "占比", "多少", "几倍",
                  "百分之", "个点", "第一季", "第二季", "预算", "测算", "折算"),
        "k": 1.2,
    },
    {
        "key": "structure", "label": "结构化表达", "desc": "分点、分层、先总后分的习惯",
        "terms": ("首先", "其次", "最后", "第一", "第二", "第三", "一是", "二是", "三是",
                  "一方面", "另一方面", "总结", "分三点", "两个层面", "三个维度", "接下来",
                  "总的来说", "归纳", "逻辑", "前提", "结论"),
        "k": 1.5,
    },
    {
        "key": "decision", "label": "决断力度", "desc": "拍板、给主张、划底线的强度",
        "terms": ("必须", "一定要", "就这么定", "定下来", "马上", "立刻", "立即",
                  "不能", "不行", "禁止", "决定", "拍板", "坚决", "务必", "绝不", "要求",
                  "下周就", "明天就", "尽快", "责任人"),
        "k": 1.2,
    },
    {
        "key": "warmth", "label": "协作亲和", "desc": "共情、照顾他人、把团队放进句子里",
        "terms": ("谢谢", "感谢", "辛苦", "大家", "我们一起", "咱们", "帮忙", "请教", "麻烦",
                  "理解", "不容易", "没关系", "支持", "配合", "照顾", "辛苦了", "拜托"),
        "k": 3.0,
    },
    {
        "key": "risk", "label": "风险意识", "desc": "提前想坏情况、留兜底",
        "terms": ("风险", "隐患", "万一", "可能会导致", "注意", "兜底", "底线", "保险起见",
                  "最坏", "边界", "合规", "把住", "不能出", "先把住", "谨慎", "复核", "检查"),
        "k": 1.5,
    },
    {
        "key": "pragmatic", "label": "务实落地", "desc": "落到执行、责任人与时间点",
        "terms": ("落地", "执行", "推进", "闭环", "交付", "上线", "具体", "怎么做", "做到",
                  "跟进", "排期", "下周", "这周", "今天", "按天", "按周", "试点", "先做",
                  "马上做", "落地到"),
        "k": 2.0,
    },
    {
        "key": "vision", "label": "格局视野", "desc": "拉到长期、行业、全局去看问题",
        "terms": ("战略", "长期", "未来", "行业", "趋势", "格局", "客户价值", "市场", "赛道",
                  "三年", "五年", "方向", "定位", "取舍", "体系", "生态", "护城河", "本质"),
        "k": 1.2,
    },
    {
        "key": "inquiry", "label": "追问探索", "desc": "提问、确认、把边界问清楚",
        "terms": ("为什么", "怎么", "能不能", "可不可以", "是不是", "有没有", "是否", "行不行",
                  "什么原因", "搞清楚", "确认一下", "我的理解是", "对吗", "怎么样"),
        "k": 1.2, "question_weight": 0.5,   # 一半看词，一半看疑问句比例
    },
)

AXIS_KEYS: tuple[str, ...] = tuple(str(s["key"]) for s in AXIS_SPECS)

QUESTION_MARKS = ("？", "?", "吗", "呢", "吧")
MAX_REFS = 3          # 每个维度最多列三条「贡献最大的原话」
SNIPPET_CHARS = 60


def _chars(text: str) -> int:
    """有效字数（去空白）—— 密度分母，用「每百字命中次数」口径。"""

    return len("".join((text or "").split()))


def _saturate(density: float, k: float) -> float:
    """密度 → 0..1 的饱和曲线。收益递减是刻意的：用得多不代表程度线性上升。"""

    return density / (density + k) if density > 0 else 0.0


def _is_question(text: str) -> bool:
    return (text or "").strip().endswith(QUESTION_MARKS)


def local_axes(corpus: list[dict[str, Any]]) -> dict[str, Any]:
    """本地词表基线：每个维度给 0~100 分 + 贡献最大的原话（可回链）。

    corpus 为空时返回全 0 分 —— 不编造，也不给「平均分」这种没依据的中间值。
    """

    total_chars = sum(_chars(str(c.get("text") or "")) for c in corpus)
    n_utt = len(corpus)
    n_question = sum(1 for c in corpus if _is_question(str(c.get("text") or "")))
    items: list[dict[str, Any]] = []

    for spec in AXIS_SPECS:
        per_utt: list[tuple[int, dict[str, Any], list[str]]] = []
        hits = 0
        term_count: dict[str, int] = {}
        for c in corpus:
            text = str(c.get("text") or "")
            n = 0
            for term in spec["terms"]:
                got = text.count(str(term))
                if got:
                    n += got
                    term_count[str(term)] = term_count.get(str(term), 0) + got
            if n:
                per_utt.append((n, c, [k for k in spec["terms"] if str(k) in text]))
            hits += n

        density = hits / (total_chars / 100) if total_chars else 0.0
        score_terms = _saturate(density, float(spec["k"]))
        qw = float(spec.get("question_weight") or 0.0)
        score = score_terms
        if qw:
            ratio = (n_question / n_utt) if n_utt else 0.0
            score = (1 - qw) * score_terms + qw * (ratio / (ratio + 0.18))

        top_terms = sorted(term_count.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        # refs 带上 (project_id, seq, start_ms, end_ms)：维度明细里的「看原话」要能直接回听，
        # 只给 gid/clock 的话前端还得自己把两套编号映射回去，跨工程时容易指错句子。
        refs = [
            {"gid": int(c.get("gid") or 0), "text": str(c.get("text") or "")[:SNIPPET_CHARS],
             "clock": str(c.get("clock") or ""),
             "project_id": str(c.get("project_id") or ""),
             "seq": int(c.get("seq") or 0),
             "start_ms": int(c.get("start_ms") or 0),
             "end_ms": int(c.get("end_ms") or 0)}
            for _n, c, _t in sorted(per_utt, key=lambda x: (-x[0], int(x[1].get("gid") or 0)))[:MAX_REFS]
        ]
        items.append({
            "key": str(spec["key"]), "label": str(spec["label"]), "desc": str(spec["desc"]),
            "score": round(100 * score), "hits": hits,
            "terms": [t for t, _c in top_terms],
            "refs": refs,
        })

    return {
        "items": items,
        "basis": "本地词表基线：按每百字命中密度换算（0~100），仅统计用词习惯，不代表能力高低。",
        "chars": total_chars,
        "questions": n_question,
    }


def merge_model(
    model_axes: Any, local: dict[str, Any], notes: Any = None
) -> dict[str, Any]:
    """把模型给的分数并到本地基线上：等权平均，两个数都留着给用户看。

    模型缺项 / 给非法值时，该维度退回本地分（不把整张雷达图拖垮）。
    """

    raw = model_axes if isinstance(model_axes, dict) else {}
    note_map = notes if isinstance(notes, dict) else {}
    items: list[dict[str, Any]] = []
    for item in local.get("items") or []:
        key = str(item.get("key"))
        local_score = int(item.get("score") or 0)
        model_score: int | None = None
        val = raw.get(key)
        if isinstance(val, bool):
            val = None
        if isinstance(val, (int, float)):
            model_score = max(0, min(100, round(float(val))))
        final = local_score if model_score is None else round((local_score + model_score) / 2)
        out = dict(item)
        out["local_score"] = local_score
        out["model_score"] = model_score
        out["score"] = final
        note = note_map.get(key)
        if isinstance(note, str) and note.strip():
            out["note"] = note.strip()[:40]
        items.append(out)
    return {
        "items": items,
        "basis": str(local.get("basis") or ""),
        "chars": int(local.get("chars") or 0),
        "questions": int(local.get("questions") or 0),
        "model_used": any(i.get("model_score") is not None for i in items),
    }


def axis_scores(axes: Any) -> dict[str, int]:
    """从画像视图里抽出「维度 → 分数」，给雷达图与版本对比用。"""

    out: dict[str, int] = {}
    rows = axes.get("items") if isinstance(axes, dict) else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "")
        if key:
            out[key] = int(row.get("score") or 0)
    return out


def render_local_axes(local: dict[str, Any]) -> str:
    """给提示词看的本地维度基线（模型据此在**同一把尺子**上给分，避免各说各话）。"""

    lines: list[str] = []
    for item in local.get("items") or []:
        terms = "、".join(str(t) for t in (item.get("terms") or [])) or "（无命中）"
        lines.append("- " + str(item.get("label")) + "（" + str(item.get("key")) + "）：本地基线 "
                     + str(item.get("score")) + " 分，命中的词有 " + terms)
    return "\n".join(lines)
