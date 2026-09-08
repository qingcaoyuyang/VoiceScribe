"""过度分离检测（T-039，M3 / R9，《03》§3.5 merge_hint 契约）。

同一录音内，云端可能把同一个人拆成两个 speaker 编号。检测办法：
各 speaker 组的加权中心两两余弦 > merge_hint_cos（默认 0.85）→ 提示用户是否同一人。
⚠️ H5：threshold 由调用方从 Settings.merge_hint_cos 传入，函数内不硬编码。
实测黄金样本 6 个中心两两最高 ≈0.659 < 0.85 → 不触发（TC-046/TC-059）。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any

import numpy as np

from src.voice.centroid import l2_normalize


@dataclass
class MergeHint:
    """一对疑似同人的 speaker_raw（cos 越高越像）。"""

    a: int
    b: int
    cos: float

    def to_json(self) -> dict[str, Any]:
        return {"a": self.a, "b": self.b, "cos": round(self.cos, 4)}


def detect_over_separation(
    centroids: dict[int, np.ndarray], threshold: float
) -> list[MergeHint]:
    """各 speaker 中心两两余弦 > threshold → MergeHint 列表（按 cos 降序）。

    centroids: {speaker_raw: (192,) 向量}（未归一化也可，内部先 l2_normalize）。
    threshold: 调用方从 Settings.merge_hint_cos 传入（H5）。
    """

    keys = sorted(centroids)
    if len(keys) < 2:
        return []
    norm = {k: l2_normalize(np.asarray(centroids[k], dtype=np.float32).reshape(-1)) for k in keys}
    hints: list[MergeHint] = []
    for a, b in itertools.combinations(keys, 2):
        c = float(np.dot(norm[a], norm[b]))
        if c > float(threshold):
            hints.append(MergeHint(a=int(a), b=int(b), cos=round(c, 4)))
    hints.sort(key=lambda h: h.cos, reverse=True)
    return hints
