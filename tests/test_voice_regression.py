"""TC-041..TC-046：声纹引擎黄金数值回归（《01》§11.4 实测校准的守门员）。

数据源：data/e2e-sample/v4_embeddings.npz —— 真实会议 6 人 240 段的 CAM++ 192 维向量。
阈值一旦有人改动、或模型被替换导致分布漂移，这里会先红。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.config import Settings
from src.voice.centroid import l2_normalize, weighted_centroid

NPZ = Path(__file__).resolve().parents[1] / "data/e2e-sample/v4_embeddings.npz"


@pytest.fixture(scope="module")
def gold() -> dict[str, Any]:
    if not NPZ.exists():
        pytest.skip("缺少 v4_embeddings.npz")
    d = dict(np.load(NPZ, allow_pickle=False))
    d["spk"] = d["speakers"].astype(str).astype(int)
    return d


def test_tc041_same_vs_diff_cosine_distribution(gold: dict[str, Any]) -> None:
    """TC-041：同人 cos ≈ 0.6459±0.02；异人 cos ≈ 0.3154±0.02（阈值 0.62/0.80 的依据）。"""

    embs, spk = gold["embs"], gold["spk"]
    # 全部段对（上三角，不含对角）：与校准脚本同口径 8653 同人对 / 20027 异人对
    sim = embs @ embs.T
    iu, ju = np.triu_indices(len(embs), k=1)
    same_mask = spk[iu] == spk[ju]
    pair_cos = sim[iu, ju]
    same_cos = pair_cos[same_mask]
    diff_cos = pair_cos[~same_mask]
    assert same_cos.size == 8653 and diff_cos.size == 20027
    assert abs(float(same_cos.mean()) - 0.6459) <= 0.02, same_cos.mean()
    assert abs(float(diff_cos.mean()) - 0.3154) <= 0.02, diff_cos.mean()


def test_tc043_far_at_high_threshold(gold: dict[str, Any]) -> None:
    """TC-043：FAR@0.80 ≤ 5% —— 异人余弦超过高阈值的比例（黄金样本实测 0.42%）。"""

    embs, spk = gold["embs"], gold["spk"]
    sim = embs @ embs.T
    diff_mask = spk[:, None] != spk[None, :]
    far = float((sim[diff_mask] >= 0.80).mean())
    assert far <= 0.05, f"FAR@0.80 = {far:.4f}"


def test_tc042_time_split_top1(gold: dict[str, Any]) -> None:
    """TC-042：前 60% 时间建档、后 40% 测试，Top-1 ≥ 90%（黄金实测 91.84%）。"""

    embs, spk, starts = gold["embs"], gold["spk"], gold["starts"]
    # 与校准脚本同口径：每人按时间序取前 60% 建库（段序即时间序），其余做测试
    order = np.argsort(starts, kind="stable")
    enroll_idx: list[int] = []
    test_idx: list[int] = []
    for s in np.unique(spk):
        idx = order[spk[order] == s]
        k = max(1, int(len(idx) * 0.6))
        enroll_idx.extend(idx[:k].tolist())
        test_idx.extend(idx[k:].tolist())
    enroll = np.array(enroll_idx)
    test = np.array(test_idx)
    assert len(enroll) == 142 and len(test) == 98
    ids = np.array(sorted(int(s) for s in np.unique(spk)))
    centers = {}
    for s in ids:
        m = (spk[enroll] == s)
        assert m.sum() > 0, f"说话人 {s} 无建档段"
        centers[int(s)] = l2_normalize(embs[enroll][m].mean(axis=0))
    mat = np.stack([centers[int(s)] for s in ids])
    pred = ids[np.argmax(mat @ embs[test].T, axis=0)]
    hits = int((pred == spk[test]).sum())
    top1 = hits / len(test)
    assert top1 >= 0.90, f"Top-1 = {top1:.4f}"
    assert hits == 90  # 黄金数值钉死：90/98 = 91.84%


def _weighted_centers(embs: np.ndarray, spk: np.ndarray, durs: np.ndarray) -> dict[int, np.ndarray]:
    out = {}
    for s in np.unique(spk):
        m = spk == s
        out[int(s)] = weighted_centroid(
            embs[m], durs[m], np.full(int(m.sum()), 0.9, dtype=np.float32)
        )
    return out


def test_tc044_weighted_centroid_beats_leave_one_out(gold: dict[str, Any]) -> None:
    """TC-044：时长加权中心 Top-1（91.25%）严格优于留一法逐段 max-sim（89.17%）。"""

    embs, spk = gold["embs"], gold["spk"]
    durs = (gold["ends"] - gold["starts"]).astype(np.float32)
    centers = _weighted_centers(embs, spk, durs)
    ids = np.array(sorted(centers))
    mat = np.stack([centers[int(i)] for i in ids])
    hit_w = int((ids[np.argmax(mat @ embs.T, axis=0)] == spk).sum())

    # 留一法：query 对「除自己外」的同库片段取 max-sim（v4c_practical.py 口径）
    hit_loo = 0
    sim = embs @ embs.T
    np.fill_diagonal(sim, -1.0)
    for i in range(len(embs)):
        best_spk, best_score = None, -2.0
        for s in ids:
            m = (spk == s).copy()
            m[i] = False
            sc = float(sim[i, m].max())
            if sc > best_score:
                best_spk, best_score = s, sc
        if best_spk == spk[i]:
            hit_loo += 1
    assert hit_w > hit_loo, f"weighted={hit_w} loo={hit_loo}"
    assert hit_w == 219  # 黄金数值钉死


def test_tc045_per_speaker_cohesion(gold: dict[str, Any]) -> None:
    """TC-045：每人到自己的加权中心 cos 均值 ∈ [0.75, 0.92]（黄金实测 0.777–0.886）。

    ⚠️ 最小值存在 <0.62 的离群段（真实噪声），这是设计内现象 —— 短片段不建库、
    认名以组中心为准，故只断言均值，不断言下界。
    """

    embs, spk = gold["embs"], gold["spk"]
    durs = (gold["ends"] - gold["starts"]).astype(np.float32)
    centers = _weighted_centers(embs, spk, durs)
    for s in np.unique(spk):
        m = spk == s
        means = float((embs[m] @ centers[int(s)]).mean())
        assert 0.75 <= means <= 0.92, f"speaker {s}: {means:.4f}"


def test_tc046_no_merge_hints_on_golden(gold: dict[str, Any]) -> None:
    """TC-046：黄金样本中心间最大 cos = 0.6555 < merge_hint_cos(0.85) → 0 条合并提示。"""

    from src.voice.merge_hint import detect_over_separation

    embs, spk = gold["embs"], gold["spk"]
    durs = (gold["ends"] - gold["starts"]).astype(np.float32)
    centers = _weighted_centers(embs, spk, durs)
    ids = sorted(centers)
    mat = np.stack([centers[i] for i in ids])
    sim = mat @ mat.T
    np.fill_diagonal(sim, -1.0)
    assert float(sim.max()) < 0.85, f"max inter-centroid cos = {sim.max():.4f}"
    s = Settings()
    hints = detect_over_separation(
        {i: centers[i] for i in ids}, threshold=s.merge_hint_cos
    )
    assert len(hints) == 0
