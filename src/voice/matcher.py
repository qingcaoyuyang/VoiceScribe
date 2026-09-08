"""⑦ 比对与三档判定（T-037/T-038，《03》§3.5 matcher 契约）。

⚠️ H4：只与 speakers.center_embedding 比对，绝不遍历 speaker_samples 取 max
   （《01》§11.4-4 实测：加权中心 Top-1 91.25% > 取 max 89.17%，且认错分数更低）。
⚠️ H5：全部阈值从 Settings 读，本文件不出现裸 0.80/0.62。
⚠️ archived=1 的人员不参与比对（调用方经 repo_speakers.active_centers() 已过滤，
   这里再防御一次）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from src.constants import MatchState
from src.pipeline.errors import ModelVersionMismatch

if TYPE_CHECKING:
    from src.config import Settings


@dataclass
class Candidate:
    """一个候选人员：原始余弦 + softmax 百分比（TC-048：Top-K pct 和 = 100%±0.5）。"""

    speaker_id: str
    name: str
    color: str
    score: float  # 原始余弦 ∈ [-1,1]（入库 utterances.confidence 的也是它）
    pct: float    # softmax 后相对可能性 ∈ [0,1]

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MatchResult:
    """一个 speaker_raw 组的认名结论。"""

    state: MatchState
    speaker_id: str | None = None
    confidence: float | None = None       # best 原始余弦（AUTO/CANDIDATE 时有值）
    candidates: list[Candidate] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "speaker_id": self.speaker_id,
            "confidence": self.confidence,
            "candidates": [c.to_json() for c in self.candidates],
        }


def softmax_pct(scores: np.ndarray, temperature: float) -> np.ndarray:
    """→ 相对可能性，和为 1。T=0.1（实测校准，来自 Settings.softmax_t，H5）。

    ⚠️ 数值稳定：先减 max 再 exp（分数差 8 倍时 exp 直接溢出）。
    """

    arr = np.asarray(scores, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return arr.astype(np.float32)
    t = max(float(temperature), 1e-6)
    z = (arr - arr.max()) / t
    e = np.exp(z)
    return np.asarray(e / e.sum(), dtype=np.float32)


def _check_versions(speakers: list[Any], s: Settings) -> None:
    """DR3：库由旧模型建立 → 抛 ModelVersionMismatch，提示重算而不是静默出错。"""

    for sp in speakers:
        mv = getattr(sp, "model_version", "") or ""
        if mv and mv != s.model_version:
            raise ModelVersionMismatch(expected=s.model_version, actual=mv)


def match_one(
    query: np.ndarray,
    center_matrix: np.ndarray,
    speakers: list[Any],
    s: Settings,
) -> MatchResult:
    """单 query（某 speaker_raw 组的加权中心）对全库比对 → 三档判定。

    scores = center_matrix @ query（两侧均已 L2 归一化，点积即余弦）
    best >= threshold_high        → AUTO      （pct = softmax([best]/T)[0]）
    threshold_low <= best < high  → CANDIDATE （Top-K + softmax 百分比）
    best <  threshold_low         → NEW
    """

    _check_versions(speakers, s)
    rows = [sp for sp in speakers if not getattr(sp, "archived", False)]
    if not rows or center_matrix is None or center_matrix.shape[0] == 0:
        return MatchResult(state=MatchState.NEW)

    q = np.asarray(query, dtype=np.float32).reshape(-1)
    mat = np.asarray(center_matrix[: len(rows)], dtype=np.float32)
    scores = mat @ q
    best_i = int(np.argmax(scores))
    best = float(scores[best_i])

    k = max(1, int(s.topk))
    top_idx = np.argsort(scores)[::-1][: min(k, len(rows))]
    pcts = softmax_pct(scores[top_idx], s.softmax_t)
    cands = [
        Candidate(
            speaker_id=str(rows[i].id),
            name=str(rows[i].name),
            color=str(rows[i].color),
            score=round(float(scores[i]), 4),
            pct=round(float(p), 4),
        )
        for i, p in zip(top_idx, pcts, strict=False)
    ]

    if best >= s.threshold_high:
        # AUTO：pct 用 best 单独 softmax（单人 → 100%），confidence 存原始余弦
        return MatchResult(
            state=MatchState.AUTO,
            speaker_id=cands[0].speaker_id,
            confidence=round(best, 4),
            candidates=cands[:1],
        )
    if best >= s.threshold_low:
        return MatchResult(
            state=MatchState.CANDIDATE,
            speaker_id=cands[0].speaker_id,
            confidence=round(best, 4),
            candidates=cands,
        )
    # NEW：仍带 Top-K 供 UI 参考（分数低于 low，不自动关联）
    return MatchResult(state=MatchState.NEW, speaker_id=None, confidence=round(best, 4),
                       candidates=cands)


def match_project(
    utts: list[Any],
    centers: np.ndarray,
    speakers: list[Any],
    s: Settings,
) -> dict[int, MatchResult]:
    """整工程认名（T-038）：

    1) 按 speaker_raw 分组（已是 int，H1）
    2) 每组用 enrollable 片段的时长×质量加权中心做 query
    3) 组内 <min_seg_sec 片段 → SHORT_FOLLOW，继承本组结论（由 stage_match 写回，M4）
    4) 返回 {speaker_raw: MatchResult}，供 bulk_update_match 批量写回
    ⚠️ 组内无任何 enrollable 片段 → 该组判 NEW（无可靠依据，不硬猜）
    """

    from src.storage.repo_speakers import blob_to_emb
    from src.voice.centroid import weighted_centroid

    groups: dict[int, list[Any]] = {}
    for u in utts:
        groups.setdefault(int(u.speaker_raw), []).append(u)

    out: dict[int, MatchResult] = {}
    for raw in sorted(groups):
        rows = groups[raw]
        embs: list[np.ndarray] = []
        durs: list[float] = []
        quals: list[float] = []
        for u in rows:
            if not bool(u.enrollable) or not u.embedding:
                continue
            vec = blob_to_emb(u.embedding)
            if vec is None:
                continue
            embs.append(vec)
            durs.append(max(1.0, float(u.seg_dur_ms or (u.end_ms - u.start_ms))))
            quals.append(float(u.quality) if u.quality else 1.0)
        if not embs:
            out[raw] = MatchResult(state=MatchState.NEW)
            continue
        query = weighted_centroid(
            np.stack(embs), np.array(durs, dtype=np.float32), np.array(quals, dtype=np.float32)
        )
        out[raw] = match_one(query, centers, speakers, s)
    return out
