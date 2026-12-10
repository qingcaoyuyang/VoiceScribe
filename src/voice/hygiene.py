"""声纹库清洗检测（只读 · 零费用 · 绝不自动改库）。

回答三个互相独立的问题，**每一个都要用户点确认才动手**：

  1. **哪些样本离群**（outlier）：这条声音与本人中心的余弦明显低于其它样本，
     或者它更像库里的另一个人。离群 ≠ 有罪：同一场收音里混入的旁人半句、
     远场低质量片段都会离群，所以只标不删。
  2. **这个档案是不是混进了两个人**（mixed）：把样本做 2-means 分成两簇，
     看**小簇是否更像库里的另一个人**。这是判别「混入」与「只是换了场次」的唯一
     口径 —— 跨工程样本天然会分成两簇（实测同一工程内样本两两余弦中位 0.819、
     跨工程只有 0.538），只看子中心余弦会把「换了场次」误判成「混入」。
  3. **剔除这些样本后中心会怎么变**（impact）：中心变了多少、还剩几条有效样本。
     实测有档案剔除一半样本后中心余弦掉到 0.87 —— 那是把半个真人删掉了，
     不是清洗污染，所以这一项必须先给人看。

⚠️ 与 contamination.py 的分工：那边查的是**某个工程某个说话人组**里混进了谁；
   这里查的是**声纹库档案本身**有没有被写脏。两边都只读、只建议。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from src.voice.centroid import cos, l2_normalize, weighted_centroid
from src.voice.split import two_means

# 参与检测的最小样本数：两条以下谈不上「离群」，也无法做 2-means。
MIN_SAMPLES = 5
# 小簇至少这么多条才参与「混入」判定：2 条算出来的子中心是噪声。
MIN_MINOR_CLUSTER = 2
# 离群判定的两个门槛（都从 Settings 传，这里只放默认值）：
#   own < outlier_cos            → 与本人中心差得离谱
#   other - own > outlier_margin → 明显更像另一个人


@dataclass
class SampleFinding:
    """一条样本的体检结论。"""

    sample_id: str
    own_cos: float                     # 与本人中心的余弦
    best_other_id: str | None          # 库里最像的「别人」（没有别人时为 None）
    best_other_name: str | None
    best_other_cos: float
    outlier: bool                      # 是否判定为离群（只建议）
    reasons: list[str] = field(default_factory=list)
    duration_ms: int = 0
    quality: float | None = None
    source: str = ""
    project_id: str | None = None
    utterance_id: str | None = None
    revoked: bool = False
    confirmed_at: int | None = None      # 人工确认「这就是本人」的时间；None = 待确认

    def to_json(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "own_cos": round(self.own_cos, 4),
            "best_other_id": self.best_other_id,
            "best_other_name": self.best_other_name,
            "best_other_cos": round(self.best_other_cos, 4),
            "outlier": self.outlier,
            "reasons": list(self.reasons),
            "duration_ms": int(self.duration_ms),
            "quality": self.quality,
            "source": self.source,
            "project_id": self.project_id,
            "utterance_id": self.utterance_id,
            "revoked": bool(self.revoked),
            "confirmed_at": self.confirmed_at,
        }


@dataclass
class ClusterVerdict:
    """档案里两簇的对照结论 —— 区分「混入他人」与「只是换了场次」。"""

    sub_cos: float                     # 两子中心余弦
    minor_n: int
    major_n: int
    minor_sec: float
    major_sec: float
    minor_own_cos: float               # 小簇与本人中心的余弦
    minor_other_id: str | None
    minor_other_name: str | None
    minor_other_cos: float
    gap: float                         # minor_other_cos - minor_own_cos
    verdict: str                       # mixed | scene_shift | clean | insufficient

    def to_json(self) -> dict[str, Any]:
        return {
            "sub_cos": round(self.sub_cos, 4),
            "minor_n": int(self.minor_n),
            "major_n": int(self.major_n),
            "minor_sec": round(self.minor_sec, 1),
            "major_sec": round(self.major_sec, 1),
            "minor_own_cos": round(self.minor_own_cos, 4),
            "minor_other_id": self.minor_other_id,
            "minor_other_name": self.minor_other_name,
            "minor_other_cos": round(self.minor_other_cos, 4),
            "gap": round(self.gap, 4),
            "verdict": self.verdict,
        }


@dataclass
class Spread:
    """档案整体离散度 —— 与两簇判定**互补**的第二只眼睛。

    为什么需要它：两簇判定只能回答「小簇像不像库里的另一个人」。当档案被写脏到
    **多数样本都离群**时，两簇里没有哪一簇像某个具体的别人（小簇与任何人的余弦都不高），
    会被判成「只是换了场次」—— 实测一个 16 条样本、12 条离群（75%）的档案正是如此。
    那个档案其实已经烂掉了：12 条与本人中心只有 0.39，本该让人警觉。

    所以这里补一个不依赖「能否指认出谁」的判据：离群比例 + 与本人中心的余弦分布。
    """

    outlier_ratio: float               # 离群样本占比
    median_own_cos: float              # 样本与本人中心余弦的中位数
    p25_own_cos: float
    verdict: str                       # ok | loose | polluted
    reason: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "outlier_ratio": round(self.outlier_ratio, 4),
            "median_own_cos": round(self.median_own_cos, 4),
            "p25_own_cos": round(self.p25_own_cos, 4),
            "verdict": self.verdict,
            "reason": self.reason,
        }


@dataclass
class Impact:
    """剔除离群样本后中心会怎么变（给人看的「动手前预览」）。"""

    removable: int
    remain: int
    cos_old_new: float | None          # None = 剩不下足够样本，无法重算
    blocked: bool                      # True = 剩不到 MIN_SAMPLES，不该动手
    reason: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "removable": int(self.removable),
            "remain": int(self.remain),
            "cos_old_new": (None if self.cos_old_new is None else round(self.cos_old_new, 4)),
            "blocked": bool(self.blocked),
            "reason": self.reason,
        }


@dataclass
class HygieneReport:
    """一个档案的完整体检结果。"""

    speaker_id: str
    name: str
    active: int                        # 有效样本数（revoked=0）
    findings: list[SampleFinding] = field(default_factory=list)
    outliers: list[SampleFinding] = field(default_factory=list)
    cluster: ClusterVerdict | None = None
    spread: Spread | None = None
    impact: Impact | None = None
    truncated: bool = False            # findings 太多被截断过

    def to_json(self) -> dict[str, Any]:
        return {
            "speaker_id": self.speaker_id,
            "name": self.name,
            "active": int(self.active),
            "findings": [f.to_json() for f in self.findings],
            "outliers": [f.to_json() for f in self.outliers],
            "outlier_count": len(self.outliers),
            "cluster": (self.cluster.to_json() if self.cluster else None),
            "spread": (self.spread.to_json() if self.spread else None),
            "impact": (self.impact.to_json() if self.impact else None),
            "truncated": bool(self.truncated),
        }


def _stack(samples: list[Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """样本 → 归一化矩阵 + 时长 + 质量（口径与 centroid.rebuild_centroid 一致）。"""

    embs = np.stack(
        [l2_normalize(np.asarray(s.embedding, dtype=np.float32).reshape(-1)) for s in samples]
    )
    durs = np.array([max(1, int(s.duration_ms)) for s in samples], dtype=np.float32)
    quals = np.array(
        [float(s.quality) if s.quality else 1.0 for s in samples], dtype=np.float32
    )
    return embs, durs, quals


def inspect_speaker(
    speaker: Any,
    samples: list[Any],
    speakers: list[Any],
    centers: np.ndarray,
    *,
    outlier_cos: float,
    outlier_margin: float,
    mixed_gap: float,
    scene_shift_cos: float,
    polluted_ratio: float,
    loose_median_cos: float,
    max_findings: int = 400,
) -> HygieneReport:
    """对一个人的档案做体检（纯计算，不写库）。

    speaker     目标档案（需 .id / .name / .center）
    samples     该档案的样本（只传 revoked=0 的；调用方负责）
    speakers    全库活跃档案（center_matrix 的行顺序与它一致）
    centers     全库中心矩阵 (N,192)

    polluted_ratio    离群样本占比 ≥ 此值 → 判「档案已写脏」（实测校准见下）
    loose_median_cos  样本与本人中心余弦中位数 < 此值 → 判「档案偏松」

    阈值全部由调用方从 Settings 传入（H5：这里不写裸数字）。
    """

    sid = str(speaker.id)
    report = HygieneReport(speaker_id=sid, name=str(speaker.name), active=len(samples))
    if len(samples) < MIN_SAMPLES:
        report.impact = Impact(
            removable=0, remain=len(samples), cos_old_new=None, blocked=True,
            reason=f"有效样本只有 {len(samples)} 条，不足 {MIN_SAMPLES} 条，不做体检",
        )
        return report

    ids = [str(sp.id) for sp in speakers]
    own_idx = ids.index(sid) if sid in ids else None
    mat = np.asarray(centers[: len(ids)], dtype=np.float32)
    if own_idx is None or mat.shape[0] == 0:
        report.impact = Impact(
            removable=0, remain=len(samples), cos_old_new=None, blocked=True,
            reason="声纹库里找不到这个档案的中心，无法体检",
        )
        return report

    embs, durs, quals = _stack(samples)
    own_center = l2_normalize(np.asarray(speaker.center, dtype=np.float32).reshape(-1))
    scores = embs @ mat.T                      # (n, N)
    own = scores[:, own_idx]
    masked = scores.copy()
    masked[:, own_idx] = -9.0                  # 「别人」不含自己
    other_idx = masked.argmax(axis=1)
    other = masked[np.arange(len(samples)), other_idx]

    findings: list[SampleFinding] = []
    for i, sm in enumerate(samples):
        reasons: list[str] = []
        o_cos = float(own[i])
        b_cos = float(other[i])
        b_id = ids[int(other_idx[i])]
        b_name = str(speakers[int(other_idx[i])].name)
        if o_cos < float(outlier_cos):
            reasons.append("与本人中心余弦偏低")
        if b_cos - o_cos > float(outlier_margin):
            reasons.append(f"更像「{b_name}」")
        findings.append(SampleFinding(
            sample_id=str(sm.id),
            own_cos=o_cos,
            best_other_id=b_id,
            best_other_name=b_name,
            best_other_cos=b_cos,
            outlier=bool(reasons),
            reasons=reasons,
            duration_ms=int(sm.duration_ms),
            quality=(float(sm.quality) if sm.quality is not None else None),
            source=str(sm.source or ""),
            project_id=(str(sm.project_id) if sm.project_id else None),
            utterance_id=(str(sm.utterance_id) if sm.utterance_id else None),
            revoked=bool(getattr(sm, "revoked", False)),
            confirmed_at=(
                int(sm.confirmed_at)
                if getattr(sm, "confirmed_at", None) is not None else None
            ),
        ))

    report.outliers = [f for f in findings if f.outlier]
    # findings 按「最该先看」排序：更像别人的排前面，其次与本人中心最远的。
    findings.sort(key=lambda f: (not f.outlier, -f.best_other_cos + f.own_cos))
    report.truncated = len(findings) > max_findings
    report.findings = findings[:max_findings]

    # ---- 整体离散度：离群比例 + 余弦分布（不依赖「能否指认出谁」）----
    ratio = len(report.outliers) / max(1, len(findings))
    median_own = float(np.median(own))
    p25_own = float(np.percentile(own, 25))
    if ratio >= float(polluted_ratio):
        s_verdict = "polluted"
        s_reason = (
            f"{len(report.outliers)}/{len(findings)} 条样本离群（{ratio * 100:.0f}%）—— "
            "这个档案大半不可信，即使两簇都指认不出具体是谁，也建议逐条试听后重整"
        )
    elif median_own < float(loose_median_cos):
        s_verdict = "loose"
        s_reason = (
            f"样本与本人中心余弦中位数只有 {median_own:.2f} —— 档案本身偏松，"
            "「像不像本人」的判据在这份档案上不太可靠"
        )
    else:
        s_verdict = "ok"
        s_reason = ""
    report.spread = Spread(
        outlier_ratio=ratio, median_own_cos=median_own, p25_own_cos=p25_own,
        verdict=s_verdict, reason=s_reason,
    )

    # ---- 两簇对照：混入他人 vs 只是换了场次 ----
    labels = two_means(embs)
    if labels is not None:
        n0 = int((labels == 0).sum())
        n1 = int((labels == 1).sum())
        minor = 0 if n0 <= n1 else 1
        major = 1 - minor
        minor_mask = labels == minor
        major_mask = labels == major
        if int(minor_mask.sum()) >= MIN_MINOR_CLUSTER and int(major_mask.sum()) >= MIN_MINOR_CLUSTER:
            sub = [weighted_centroid(embs[m], durs[m], quals[m]) for m in (minor_mask, major_mask)]
            minor_center = sub[0]
            sc = mat @ minor_center
            m_own = float(sc[own_idx])
            sc_other = sc.copy()
            sc_other[own_idx] = -9.0
            bo = int(sc_other.argmax())
            m_other = float(sc_other[bo])
            gap = m_other - m_own
            sub_cos = cos(sub[0], sub[1])
            if gap > float(mixed_gap):
                verdict = "mixed"
            elif sub_cos < float(scene_shift_cos):
                verdict = "scene_shift"
            else:
                verdict = "clean"
            report.cluster = ClusterVerdict(
                sub_cos=sub_cos,
                minor_n=int(minor_mask.sum()),
                major_n=int(major_mask.sum()),
                minor_sec=float(durs[minor_mask].sum()) / 1000.0,
                major_sec=float(durs[major_mask].sum()) / 1000.0,
                minor_own_cos=m_own,
                minor_other_id=ids[bo],
                minor_other_name=str(speakers[bo].name),
                minor_other_cos=m_other,
                gap=gap,
                verdict=verdict,
            )
        else:
            report.cluster = ClusterVerdict(
                sub_cos=1.0, minor_n=min(n0, n1), major_n=max(n0, n1),
                minor_sec=0.0, major_sec=0.0, minor_own_cos=1.0,
                minor_other_id=None, minor_other_name=None, minor_other_cos=-1.0,
                gap=0.0, verdict="insufficient",
            )

    # ---- 动手前预览：剔除离群样本后中心怎么变 ----
    # findings 已被排过序，重新按 sample_id 对齐回 embs 的行序。
    by_id = {f.sample_id: f for f in findings}
    keep = np.array([not by_id[str(sm.id)].outlier for sm in samples])
    removable = int((~keep).sum())
    remain = int(keep.sum())
    if remain < MIN_SAMPLES:
        report.impact = Impact(
            removable=removable, remain=remain, cos_old_new=None, blocked=True,
            reason=f"剔除 {removable} 条后只剩 {remain} 条有效样本，不足 {MIN_SAMPLES} 条，"
                   "不能重算中心 —— 这多半不是离群，而是档案本身混了两个人",
        )
    else:
        new_center = weighted_centroid(embs[keep], durs[keep], quals[keep])
        report.impact = Impact(
            removable=removable, remain=remain,
            cos_old_new=cos(own_center, new_center), blocked=False,
            reason="",
        )
    return report
