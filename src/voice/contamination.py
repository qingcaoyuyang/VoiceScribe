"""组内混入检测（A 编号里混进了已建档的 B）。

这不是阈值问题：ASR 的 speaker_raw 分组已经把一个编号切成了多人，单靠提高
全局认名阈值只会让 A 自己的句子也更多掉进待确认，无法把 B 从句内拆出来。

这里的口径只回答一个窄问题：
    「某个已认名组里，有没有若干句在声纹库中明显更像另一位已建档人员？」

只读、只建议；改判必须由用户点确认，不能自动改 speaker_raw。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from src.storage.repo_speakers import blob_to_emb
from src.voice.centroid import cos


@dataclass
class ContaminationHit:
    """一组疑似属于另一位已建档人员的句子。"""

    speaker_id: str
    name: str
    color: str
    uids: list[str] = field(default_factory=list)
    total_ms: int = 0
    max_score: float = 0.0
    score_sum: float = 0.0

    @property
    def count(self) -> int:
        return len(self.uids)

    @property
    def avg_score(self) -> float:
        return self.score_sum / self.count if self.count else 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "speaker_id": self.speaker_id,
            "name": self.name,
            "color": self.color,
            "count": self.count,
            "uids": self.uids,
            "total_ms": self.total_ms,
            "max_score": round(self.max_score, 4),
            "avg_score": round(self.avg_score, 4),
        }


def detect_contamination(
    rows: list[Any],
    speakers: list[Any],
    centers: np.ndarray,
    *,
    current_speaker_id: str | None,
    group_center: np.ndarray | None,
    threshold: float,
    margin: float,
    min_items: int = 2,
    min_total_ms: int = 1500,
) -> list[ContaminationHit]:
    """找出组内更像其他已建档人员的句子。

    current_speaker_id 是这一组已认名的人；group_center 是该组的加权中心。
    对每个有嵌入的句子：
      * 若它最像的人不是 current_speaker_id；
      * 且 best >= threshold（足够像库里的另一个人）；
      * 且 best - current >= margin（不是 A、B 都很像的模糊句）；
    则计入目标人员。

    至少 min_items 句、合计 min_total_ms 才提示，避免一两句噪声触发拆组。
    同一句只归入得分最高的目标人员，避免 A/B 同时被建议。
    """

    active = [sp for sp in speakers if not getattr(sp, "archived", False)]
    if not active or centers is None or getattr(centers, "shape", (0,))[0] == 0:
        return []

    mat = np.asarray(centers[: len(active)], dtype=np.float32)
    ids = [str(sp.id) for sp in active]
    current_idx = ids.index(current_speaker_id) if current_speaker_id in ids else None

    by_target: dict[str, ContaminationHit] = {}
    for row in rows:
        if not row.embedding:
            continue
        if str(getattr(row, "match_state", "")) == "no_need":
            continue
        vec = blob_to_emb(row.embedding)
        if vec is None:
            continue
        scores = mat @ vec
        best_i = int(np.argmax(scores))
        best_sid = ids[best_i]
        if current_speaker_id and best_sid == current_speaker_id:
            continue

        best = float(scores[best_i])
        if current_idx is not None:
            current_score = float(scores[current_idx])
        elif group_center is not None:
            current_score = cos(vec, group_center)
        else:
            # 没有当前组中心就没有“相对更像”的基准，宁可不提示。
            continue
        if best < float(threshold) or (best - current_score) < float(margin):
            continue

        sp = active[best_i]
        hit = by_target.get(best_sid)
        if hit is None:
            hit = ContaminationHit(
                speaker_id=best_sid,
                name=str(sp.name),
                color=str(getattr(sp, "color", "") or "#3b82f6"),
            )
            by_target[best_sid] = hit
        hit.uids.append(str(row.id))
        hit.total_ms += max(1, int(row.seg_dur_ms or (row.end_ms - row.start_ms)))
        hit.max_score = max(hit.max_score, best)
        hit.score_sum += best

    out = [
        hit for hit in by_target.values()
        if hit.count >= min_items and hit.total_ms >= min_total_ms
    ]
    out.sort(key=lambda h: (h.count, h.max_score), reverse=True)
    return out
