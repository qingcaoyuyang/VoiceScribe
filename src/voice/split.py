"""S2 分离复核 · 欠分离（一组其实是两个人）拆分建议（《05》§3.2 T-112）。

组内可建库片段的嵌入做 2 聚类：
    cos(c1, c2) < split_cos（默认 0.45）且 min(m1, m2) >= split_min_sec（默认 60s）→ 建议拆分；
    两侧片段 id 一并返回，用户确认后由路由 move_group 另起 speaker 编号。

⚠️ 只建议、绝不自动拆：拆错要把两组手工合回来，代价不对称。
⚠️ 不误报靠「子中心余弦」这一条：同一人不同句子的嵌入余弦通常 0.6+，
   两个人混在一组时两个子中心余弦明显偏低（测试里有合成向量与真实工程两条用例）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from src.voice.centroid import cos, l2_normalize, weighted_centroid

MIN_ROWS = 4     # 少于 4 条谈不上「两组」，拆分建议没有统计意义
MIN_SIDE_ROWS = 3   # 每侧至少 3 条：2 条算出来的子中心是噪声，拆错代价不对称
MAX_ITERS = 25   # Lloyd 迭代上限：几十条 192 维数据 5 次内必收敛


@dataclass
class SplitSuggestion:
    """一组 vs 两组的证据（cos 越低越像两个人；两侧时长是第二道闸门）。"""

    cos: float
    m1_sec: float
    m2_sec: float
    uids_a: list[str]
    uids_b: list[str]

    def to_json(self) -> dict[str, Any]:
        return {
            "cos": round(self.cos, 4),
            "m1_sec": round(self.m1_sec, 1),
            "m2_sec": round(self.m2_sec, 1),
            "uids_a": self.uids_a,
            "uids_b": self.uids_b,
        }


def two_means(x: np.ndarray) -> np.ndarray | None:
    """2-means 硬分配 → (n,) 的 0/1 标签；无法分成两簇（含空簇）→ None。

    确定性：初始两点取「最不相似的一对」，之后 Lloyd 迭代到稳定。
    不做随机重启 —— 组内就几十条向量，随机性只会让同一个工程每次复核给出
    不同建议，用户会以为系统不稳定。
    """

    n = int(x.shape[0])
    if n < 2:
        return None
    sim = x @ x.T
    # 自己和自己相似度恒为 1：要选「最不相似的一对」就得把对角线抬到 +inf 排掉。
    # 填 -inf 会让 argmin 永远选中对角线（i == j）→ 两个种子是同一条向量 →
    # 所有点归到一个簇 → 白填了 MAX_ITERS 次循环后返回 None（拆分建议从不触发）。
    np.fill_diagonal(sim, np.inf)
    i, j = np.unravel_index(int(np.argmin(sim)), sim.shape)
    centers = np.stack([x[int(i)], x[int(j)]])
    labels: np.ndarray | None = None
    for _ in range(MAX_ITERS):
        assign = np.asarray((x @ centers.T).argmax(axis=1))
        if labels is not None and bool((assign == labels).all()):
            break
        labels = assign
        if len(np.unique(labels)) < 2:
            return None   # 一边被吃空 → 这一组不是「两个人」
        centers = np.stack([l2_normalize(x[labels == k].mean(axis=0)) for k in (0, 1)])
    if labels is None or len(np.unique(labels)) < 2:
        return None
    return labels


def suggest_split(
    rows: list[Any], *, cos_max: float, min_sec: float
) -> SplitSuggestion | None:
    """组内欠分离检测；不满足双条件 → None（不打扰用户）。

    rows 是该 speaker_raw 组的 utterance 行；只有 enrollable=1 且有嵌入的参与。
    """

    from src.storage.repo_speakers import blob_to_emb

    embs: list[np.ndarray] = []
    durs: list[float] = []
    quals: list[float] = []
    uids: list[str] = []
    for r in rows:
        if not bool(r.enrollable) or not r.embedding:
            continue
        vec = blob_to_emb(r.embedding)
        if vec is None:
            continue
        embs.append(vec)
        durs.append(float(r.seg_dur_ms or (r.end_ms - r.start_ms)))
        quals.append(float(r.quality) if r.quality else 1.0)
        uids.append(str(r.id))
    if len(embs) < MIN_ROWS:
        return None

    # 逐行归一化：l2_normalize 是「拍平成一维」的语义，直接喂矩阵会把 (n,192)
    # 压成 (n*192,) —— two_means 于是拿到一维输入，np.fill_diagonal 直接抛错。
    e = np.stack(embs)
    x = e / np.maximum(np.linalg.norm(e, axis=1, keepdims=True), 1e-12)
    labels = two_means(x)
    if labels is None:
        return None
    if min(int((labels == 0).sum()), int((labels == 1).sum())) < MIN_SIDE_ROWS:
        return None   # 一侧只有一两条：中心不可信，宁可不提示

    d = np.array(durs, dtype=np.float32)
    q = np.array(quals, dtype=np.float32)
    centers = [weighted_centroid(x[labels == k], d[labels == k], q[labels == k]) for k in (0, 1)]
    c = cos(centers[0], centers[1])
    m1 = float(d[labels == 0].sum()) / 1000.0
    m2 = float(d[labels == 1].sum()) / 1000.0
    if c >= float(cos_max) or min(m1, m2) < float(min_sec):
        return None

    return SplitSuggestion(
        cos=c,
        m1_sec=m1,
        m2_sec=m2,
        uids_a=[uids[int(k)] for k in np.flatnonzero(labels == 0)],
        uids_b=[uids[int(k)] for k in np.flatnonzero(labels == 1)],
    )
