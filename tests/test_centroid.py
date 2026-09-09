"""TC-035/TC-049：加权中心、增量更新、重算中心的数值契约。"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pytest

from src.pipeline.errors import NoEnrollableSegment
from src.voice.centroid import (
    cos,
    incremental_update,
    l2_normalize,
    rebuild_centroid,
    weighted_centroid,
)

DIM = 192


def _rand(n: int, dim: int = DIM, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal((n, dim), dtype=np.float32)


def test_weighted_centroid_is_unit_vector() -> None:
    embs = l2_normalize(_rand(10, seed=1)).reshape(10, DIM)
    embs = np.stack([l2_normalize(e) for e in embs])
    c = weighted_centroid(embs, np.full(10, 2000.0), np.full(10, 0.9))
    assert c.shape == (DIM,)
    assert abs(float(np.linalg.norm(c)) - 1.0) < 1e-5


def test_weighted_centroid_weights_by_duration_and_quality() -> None:
    """权重 = max(dur,1)*max(quality,1e-3)：长且高质量的片段主导中心方向。"""

    a = np.zeros(DIM, dtype=np.float32)
    a[0] = 1.0
    b = np.zeros(DIM, dtype=np.float32)
    b[1] = 1.0
    embs = np.stack([a, b])
    # a: 10s 高质量；b: 1s 低质量 → 中心应更靠近 a
    c = weighted_centroid(embs, np.array([10000.0, 1000.0]), np.array([1.0, 0.1]))
    assert cos(c, a) > cos(c, b)


def test_weighted_centroid_empty_raises_no_enrollable() -> None:
    """TC-036：空输入 → NoEnrollableSegment（逐字稿仍保留，不炸整条流水线）。"""

    with pytest.raises(NoEnrollableSegment):
        weighted_centroid(np.empty((0, DIM), dtype=np.float32), np.empty(0), np.empty(0))


def test_weighted_centroid_floors_degenerate_weights() -> None:
    """权重下限 max(dur,1)*max(q,1e-3)：dur/quality 全 0 也仍产出单位中心（不炸）。"""

    e = l2_normalize(_rand(1, seed=2)[0])
    c = weighted_centroid(np.stack([e]), np.array([0.0]), np.array([0.0]))
    assert abs(float(np.linalg.norm(c)) - 1.0) < 1e-5
    assert cos(c, e) > 0.999


def test_weighted_centroid_bad_dim_and_len_mismatch() -> None:
    with pytest.raises(ValueError, match="维度"):
        weighted_centroid(_rand(3, dim=64, seed=3), np.full(3, 1000.0), np.full(3, 1.0))
    with pytest.raises(ValueError, match="不一致"):
        weighted_centroid(_rand(3, seed=4), np.full(2, 1000.0), np.full(3, 1.0))


def test_incremental_update_norm_and_weight_guard() -> None:
    """TC-049：结果 L2 范数 = 1±1e-6；w 越界立即 ValueError（H5 不写裸 0.2）。"""

    old = l2_normalize(_rand(1, seed=5)[0])
    new = l2_normalize(_rand(1, seed=6)[0])
    c = incremental_update(old, new, w=0.2)
    assert abs(float(np.linalg.norm(c)) - 1.0) < 1e-6
    for bad_w in (0.0, 1.0, -0.1, 1.5):
        with pytest.raises(ValueError, match=r"\(0,1\)"):
            incremental_update(old, new, w=bad_w)


def test_incremental_update_moves_toward_new() -> None:
    old = l2_normalize(_rand(1, seed=7)[0])
    new = l2_normalize(_rand(1, seed=8)[0])
    c = incremental_update(old, new, w=0.2)
    # 更新后离 new 更近一点点，但仍主要贴着 old
    assert cos(c, old) > cos(old, new)
    assert cos(c, new) > cos(old, new)


@dataclass
class _Sample:
    embedding: np.ndarray
    duration_ms: int
    quality: float
    revoked: bool = False


def test_rebuild_centroid_skips_revoked() -> None:
    a = l2_normalize(_rand(1, seed=9)[0])
    b = l2_normalize(_rand(1, seed=10)[0])
    samples = [
        _Sample(a, 3000, 0.9),
        _Sample(b, 3000, 0.9, revoked=True),  # 应被跳过
    ]
    c = rebuild_centroid(samples)
    assert cos(c, a) > 0.999  # 只剩 a → 中心≈a
    with pytest.raises(NoEnrollableSegment):
        rebuild_centroid([_Sample(a, 3000, 0.9, revoked=True)])


def test_cos_and_normalize_zero_safe() -> None:
    z = np.zeros(DIM, dtype=np.float32)
    assert np.array_equal(l2_normalize(z), z)  # 零向量原样返回，不 0/0
    v = _rand(1, seed=11)[0]
    assert abs(cos(v, v) - 1.0) < 1e-5
    assert abs(cos(v, -v) + 1.0) < 1e-5
    # cos 对未归一化输入也安全
    assert abs(cos(v * 3.0, v * 0.5) - 1.0) < 1e-5
