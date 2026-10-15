"""荣格八功能清洗与 MBTI 推导。

模型只负责提供「功能倾向 + 可回溯证据」，最终的类型和四轴百分比由本模块
确定性推导。这里的分数表示会议文本中的证据强度，不表示能力、人格价值或临床诊断。
"""

from __future__ import annotations

import math
from typing import Any

FUNCTION_KEYS: tuple[str, ...] = ("Se", "Si", "Ne", "Ni", "Te", "Ti", "Fe", "Fi")
FUNCTION_LABELS: dict[str, str] = {
    "Se": "外倾感觉",
    "Si": "内倾感觉",
    "Ne": "外倾直觉",
    "Ni": "内倾直觉",
    "Te": "外倾思维",
    "Ti": "内倾思维",
    "Fe": "外倾情感",
    "Fi": "内倾情感",
}
FUNCTION_DESCRIPTIONS: dict[str, str] = {
    "Se": "关注当下事实、现场变化和可观察细节",
    "Si": "依赖经验、先例、稳定性和历史对照",
    "Ne": "提出可能性、替代方案和新连接",
    "Ni": "提炼趋势、隐含模式和长期方向",
    "Te": "关注目标、效率、指标、执行与结果",
    "Ti": "关注定义、逻辑一致性、原理和精确性",
    "Fe": "关注群体感受、共识、关系和外部氛围",
    "Fi": "关注个人价值、真实感、个体影响和内在认同",
}

# 每个类型的典型功能序列：主导、辅助、第三、劣势。
TYPE_STACKS: dict[str, tuple[str, str, str, str]] = {
    "ISTJ": ("Si", "Te", "Fi", "Ne"),
    "ISFJ": ("Si", "Fe", "Ti", "Ne"),
    "INFJ": ("Ni", "Fe", "Ti", "Se"),
    "INTJ": ("Ni", "Te", "Fi", "Se"),
    "ISTP": ("Ti", "Se", "Ni", "Fe"),
    "ISFP": ("Fi", "Se", "Ni", "Te"),
    "INFP": ("Fi", "Ne", "Si", "Te"),
    "INTP": ("Ti", "Ne", "Si", "Fe"),
    "ESTP": ("Se", "Ti", "Fe", "Ni"),
    "ESFP": ("Se", "Fi", "Te", "Ni"),
    "ENFP": ("Ne", "Fi", "Te", "Si"),
    "ENTP": ("Ne", "Ti", "Fe", "Si"),
    "ESTJ": ("Te", "Si", "Ne", "Fi"),
    "ESFJ": ("Fe", "Si", "Ne", "Ti"),
    "ENFJ": ("Fe", "Ni", "Se", "Ti"),
    "ENTJ": ("Te", "Ni", "Se", "Fi"),
}

STACK_WEIGHTS = (0.40, 0.30, 0.20, 0.10)
CONFIDENCE = {"low", "medium", "high"}
MAX_EVIDENCE = 3
MAX_EVIDENCE_CHARS = 240


def _clean_cites(raw: Any, valid_gids: set[int]) -> list[int]:
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for value in raw:
        if isinstance(value, bool):
            continue
        try:
            gid = int(value)
        except (TypeError, ValueError):
            continue
        if gid in valid_gids and gid not in out:
            out.append(gid)
    return out


def _clean_evidence(raw: Any, valid_gids: set[int], warnings: list[str], label: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    dropped = 0
    for item in raw:
        if not isinstance(item, dict):
            dropped += 1
            continue
        text = str(item.get("text") or "").strip()
        cites = _clean_cites(item.get("cites"), valid_gids)
        if not text or not cites:
            dropped += 1
            continue
        out.append({"text": text[:MAX_EVIDENCE_CHARS], "cites": cites})
        if len(out) >= MAX_EVIDENCE:
            break
    if dropped:
        warnings.append(label + "中有 " + str(dropped) + " 条证据缺少有效引用，已丢弃")
    return out


def _score(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, min(100, round(float(value))))


def clean_function_rows(
    raw: Any, valid_gids: set[int], warnings: list[str]
) -> list[dict[str, Any]]:
    """清洗模型给出的八功能证据，始终返回八个稳定顺序的行。"""

    source = raw if isinstance(raw, dict) else {}
    rows: list[dict[str, Any]] = []
    for key in FUNCTION_KEYS:
        item = source.get(key)
        item = item if isinstance(item, dict) else {}
        confidence = str(item.get("confidence") or "").strip().lower()
        if confidence not in CONFIDENCE:
            if confidence:
                warnings.append(key + " 的置信度无效，已按 low 处理")
            confidence = "low"
        row: dict[str, Any] = {
            "key": key,
            "label": FUNCTION_LABELS[key],
            "desc": FUNCTION_DESCRIPTIONS[key],
            "score": _score(item.get("score")),
            "confidence": confidence,
            "support": _clean_evidence(item.get("support"), valid_gids, warnings, key + " 支持证据"),
            "counter": _clean_evidence(item.get("counter"), valid_gids, warnings, key + " 反向证据"),
        }
        note = item.get("note")
        if isinstance(note, str) and note.strip():
            row["note"] = note.strip()[:240]
        rows.append(row)
    return rows


def _stack_score(score_map: dict[str, int], stack: tuple[str, ...]) -> float | None:
    weighted = 0.0
    weight_total = 0.0
    for key, weight in zip(stack, STACK_WEIGHTS, strict=True):
        if key not in score_map:
            continue
        weighted += score_map[key] * weight
        weight_total += weight
    return weighted / weight_total if weight_total else None


def _axis_from_type(type_name: str, index: int) -> tuple[str, str]:
    positive = type_name[index]
    pair = {0: ("E", "I"), 1: ("S", "N"), 2: ("T", "F"), 3: ("J", "P")}[index]
    return pair if positive in pair else (pair[1], pair[0])


def _percentages(type_scores: dict[str, float]) -> dict[str, dict[str, int]]:
    if not type_scores:
        return {axis: {a: 50, b: 50} for axis, (a, b) in {
            "EI": ("E", "I"), "SN": ("S", "N"), "TF": ("T", "F"), "JP": ("J", "P")
        }.items()}
    peak = max(type_scores.values())
    weights = {name: math.exp((score - peak) / 12.0) for name, score in type_scores.items()}
    total = sum(weights.values()) or 1.0
    axes: dict[str, dict[str, int]] = {}
    for index, (axis, poles) in enumerate({
        "EI": ("E", "I"), "SN": ("S", "N"), "TF": ("T", "F"), "JP": ("J", "P")
    }.items()):
        positive = sum(weight for name, weight in weights.items() if name[index] == poles[0])
        first = round(100 * positive / total)
        axes[axis] = {poles[0]: first, poles[1]: 100 - first}
    return axes


def derive_mbti(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """从八功能分数推导 MBTI 类型、四轴百分比和不确定性。"""

    score_map = {
        str(row.get("key")): int(row["score"])
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("score"), int)
        and str(row.get("key")) in FUNCTION_KEYS
    }
    scored = {
        name: value for name, stack in TYPE_STACKS.items()
        if (value := _stack_score(score_map, stack)) is not None
    }
    if not scored:
        return {
            "type": "????", "label": "数据不足", "derived_from": "jung_functions",
            "EI": {"E": 50, "I": 50}, "SN": {"S": 50, "N": 50},
            "TF": {"T": 50, "F": 50}, "JP": {"J": 50, "P": 50},
            "axis_confidence": {axis: "low" for axis in ("EI", "SN", "TF", "JP")},
            "unstable_axes": ["EI", "SN", "TF", "JP"], "confidence": "low",
            "basis": "没有足够的八功能分数，暂时无法形成稳定类型倾向",
        }
    ranked = sorted(scored.items(), key=lambda item: (-item[1], item[0]))
    type_name, top_score = ranked[0]
    second_score = ranked[1][1] if len(ranked) > 1 else top_score
    axes = _percentages(scored)
    unstable = [axis for axis, pair in axes.items() if abs(pair[next(iter(pair))] - pair[list(pair)[1]]) < 12]
    valid_count = len(score_map)
    axis_confidence = {
        axis: ("high" if abs(pair[next(iter(pair))] - pair[list(pair)[1]]) >= 30 and valid_count >= 7
               else "medium" if abs(pair[next(iter(pair))] - pair[list(pair)[1]]) >= 12 and valid_count >= 5
               else "low")
        for axis, pair in axes.items()
    }
    if valid_count < 6 or len(unstable) >= 2 or top_score - second_score < 5:
        confidence = "low"
    elif len(unstable) or valid_count < 8 or top_score - second_score < 10:
        confidence = "medium"
    else:
        confidence = "high"
    return {
        "type": type_name,
        "label": type_name + " 倾向",
        "derived_from": "jung_functions",
        **axes,
        "axis_confidence": axis_confidence,
        "unstable_axes": unstable,
        "confidence": confidence,
        "basis": "类型和四轴百分比由八功能功能栈匹配度在本地推导",
    }
