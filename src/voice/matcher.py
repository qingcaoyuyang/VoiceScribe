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
    """一个候选人员：原始余弦 + 相对概率（含「库外」基线，见 softmax_pct 注释）。"""

    speaker_id: str
    name: str
    color: str
    score: float  # 原始余弦 ∈ [-1,1]（入库 utterances.confidence 的也是它）
    pct: float    # 含库外基线的相对概率 ∈ [0,1]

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


def softmax_pct(
    scores: np.ndarray, temperature: float, outside_ref: float | None = None
) -> np.ndarray:
    """→ 相对可能性，和为 1（含「库外」基线）。T=0.1（实测校准，来自 Settings.softmax_t，H5）。

    ⚠️ 数值稳定：先减 max 再 exp（分数差 8 倍时 exp 直接溢出）。

    outside_ref=None（旧口径，回归测试用）：K 个候选 pct 之和 = 100%。
    outside_ref=阈值参照分（生产路径）：分母里额外加一项 exp((ref-max)/T)，
    代表「这个人不在库里」的参照分。没有它时，库里只有 1 人或分数极低时
    Top-1 会显示 100%/96% 这类误导性百分比（用户实测吐槽「1%、0% 都认一个人」
    的观感来源之一）；有了它，分数远低于 low 时 Top-1 百分比自然趋近 0，
    与「低于 30% 宁可显示说话人N」的三档契约自洽。
    """

    arr = np.asarray(scores, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return arr.astype(np.float32)
    t = max(float(temperature), 1e-6)
    mx = float(arr.max())
    z = (arr - mx) / t
    if outside_ref is None:
        e = np.exp(z)
        return np.asarray(e / e.sum(), dtype=np.float32)
    outside = (float(outside_ref) - mx) / t
    e = np.exp(np.concatenate([z, [outside]]))
    return np.asarray(e[: arr.size] / e.sum(), dtype=np.float32)


def enrollable_dur_ms(rows: list[Any]) -> float:
    """组内**可建库**片段的总时长（ms）。

    与加权中心用的是同一条筛选（enrollable=1 且带嵌入）与同一个下限（≥1ms），
    所以 T-113 短句治理与「匹配排行」里的时长口径永远一致 —— 两处各写一遍
    迟早会漂移（《05》§6 坑 7 的同一类问题）。
    """

    return sum(
        max(1.0, float(r.seg_dur_ms or (r.end_ms - r.start_ms)))
        for r in rows
        if bool(r.enrollable) and r.embedding
    )


def group_query(rows: list[Any]) -> tuple[np.ndarray, float] | None:
    """一组的比对 query = 加权中心（唯一口径在 centroid.group_centroid）+ 可建库总时长。

    一个可用片段都没有 → None：调用方判「无依据」，绝不硬猜（与 match_one 的 NEW 一致）。
    query 只由中心构成（H4：绝不遍历 speaker_samples 取 max）。
    """

    from src.voice.centroid import group_centroid

    query = group_centroid(rows)
    if query is None:
        return None
    return query, enrollable_dur_ms(rows)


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
    best >= threshold_high 且 Top-1 相对概率 >= auto_confirm_pct
                                    → AUTO      （相似度与相对概率双达标才自动认名）
    threshold_low <= best < high，或 best >= high 但相对概率不足
                                    → CANDIDATE （Top-K + 相对概率，交用户听判）
    best <  threshold_low         → NEW         （宁可显示「说话人N」，不乱安人名）
    全部候选 pct < min_pct_show    → NEW 且不带候选（T-114 展示下限）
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
    # 生产口径：带「库外」基线（参照分 = threshold_low - 0.05）
    pcts = softmax_pct(scores[top_idx], s.softmax_t, outside_ref=s.threshold_low - 0.05)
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

    # T-114 展示下限：相对概率 < min_pct_show 的候选一律不露人名。
    # 用户实测吐槽「还有 1%、0% 都认一个」——那是因为旧口径只在库内做 softmax，
    # 库越大 Top-1 越被稀释。宁可显示「说话人N」让用户指认，也不给一个误导性人名。
    visible = [c for c in cands if c.pct >= s.min_pct_show]
    if not visible:
        return MatchResult(state=MatchState.NEW, speaker_id=None,
                           confidence=round(best, 4), candidates=[])

    if best >= s.threshold_high:
        # 相似度达标但相对概率不足（库里有多个相近的人）→ 降级待确认，
        # 交给用户试听决定（2026-09 优化点4：「低于 60% 都应该让用户确认」）。
        if visible[0].pct >= s.auto_confirm_pct:
            return MatchResult(
                state=MatchState.AUTO,
                speaker_id=visible[0].speaker_id,
                confidence=round(best, 4),
                candidates=visible[:1],
            )
        return MatchResult(
            state=MatchState.CANDIDATE,
            speaker_id=visible[0].speaker_id,
            confidence=round(best, 4),
            candidates=visible,
        )
    if best >= s.threshold_low:
        return MatchResult(
            state=MatchState.CANDIDATE,
            speaker_id=visible[0].speaker_id,
            confidence=round(best, 4),
            candidates=visible,
        )
    # NEW：仍带 Top-K 供 UI 参考（分数低于 low，不自动关联）
    return MatchResult(state=MatchState.NEW, speaker_id=None, confidence=round(best, 4),
                       candidates=visible)


@dataclass
class RankedCandidate:
    """全库排行里的一个成员：原始余弦 + **全库**相对概率（同样计入「库外」基线）。"""

    speaker_id: str
    name: str
    color: str
    # None = 未比对（该组没有可建库片段，算不出相似度）——不是 0 分，前端要区分显示。
    score: float | None
    pct: float | None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RankResult:
    """一个说话人组对**整个声纹库**的排行 + 能不能直接采纳的建议。"""

    items: list[RankedCandidate] = field(default_factory=list)
    suggestion: RankedCandidate | None = None
    reason: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "items": [c.to_json() for c in self.items],
            "suggestion": self.suggestion.to_json() if self.suggestion else None,
            "reason": self.reason,
        }


def rank_all(
    query: np.ndarray,
    center_matrix: np.ndarray,
    speakers: list[Any],
    s: Settings,
) -> RankResult:
    """把一个组的加权中心与**库里每个人**逐个比对 → 降序排行（给人看的可解释口径）。

    与 match_one 的分工：match_one 是机器判定的状态机（Top-K + 展示下限 + 三档归并）；
    这里是「让用户自己指定」的看板 —— 库里**每个人都要出现**，分数很低的也在，
    用户才能确认「确实不是他」，也才敢放心新建档。两者共用同一套余弦 + softmax
    相对概率（H4 只用中心；H5 阈值只从 Settings 读）。

    相对概率在**全库**上算（不是 Top-K 内算）：否则库从 4 人涨到 40 人时，
    「他 78%」这个数字的含义会跟着库大小变，用户没法横向比较。

    建议（suggestion）复用 AUTO 的双达标：score >= threshold_high 且 pct >= auto_confirm_pct。
    只满足前一半（分数够、但库里还有同样像的人）就**不下结论** —— 让用户先听对比，
    这正是《01》§6.2 那条「低于 60% 都应该让用户确认」的边界，只是搬到了看板上。
    """

    _check_versions(speakers, s)
    rows = [sp for sp in speakers if not getattr(sp, "archived", False)]
    if not rows or center_matrix is None or center_matrix.shape[0] == 0:
        return RankResult(reason="声纹库还是空的：先在别处认名建档，再回来比对")

    q = np.asarray(query, dtype=np.float32).reshape(-1)
    mat = np.asarray(center_matrix[: len(rows)], dtype=np.float32)
    scores = mat @ q
    order = np.argsort(scores)[::-1]
    pcts = softmax_pct(scores[order], s.softmax_t, outside_ref=s.threshold_low - 0.05)
    items = [
        RankedCandidate(
            speaker_id=str(rows[i].id),
            name=str(rows[i].name),
            color=str(rows[i].color),
            score=round(float(scores[i]), 4),
            pct=round(float(p), 4),
        )
        for i, p in zip(order, pcts, strict=False)
    ]
    top = items[0]
    # 本函数的 items 全部带分数；None 只出现在「无可比片段」的兜底列表（routes 层），不进这里。
    top_score = float(top.score or 0.0)
    top_pct = float(top.pct or 0.0)
    if top_score < s.threshold_low:
        return RankResult(
            items=items,
            reason="库里最高分都没到「可能是他」的下限 —— 建议新建档，别硬认",
        )
    if top_score < s.threshold_high:
        return RankResult(
            items=items,
            reason="库里没有足够像的人（未达自动认名线）—— 交你听判后再定",
        )
    if top_pct < s.auto_confirm_pct:
        return RankResult(
            items=items,
            reason="库里有两个人分数接近 —— 别急着认，先试听对比",
        )
    return RankResult(
        items=items,
        suggestion=top,
        reason=f"建议认给「{top.name}」：声纹相似度 {top_score:.2f}、相对概率 {top_pct * 100:.0f}%",
    )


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

    groups: dict[int, list[Any]] = {}
    for u in utts:
        groups.setdefault(int(u.speaker_raw), []).append(u)

    out: dict[int, MatchResult] = {}
    for raw in sorted(groups):
        gq = group_query(groups[raw])
        if gq is None:
            out[raw] = MatchResult(state=MatchState.NEW)
            continue
        query, total_ms = gq
        res = match_one(query, centers, speakers, s)
        # T-113 短句治理：整组可建库总时长不足 auto_name_min_ms 的，不自动认名。
        # 典型受害场景：某人只说了「是」「好的」，云端把它切成独立 speaker 编号，
        # 该组嵌入噪声大却偶尔撞上库里某人 → 整组被安上别人的名字。降级为待确认。
        if res.state == MatchState.AUTO and total_ms < s.auto_name_min_ms:
            res.state = MatchState.CANDIDATE
        out[raw] = res
    return out
