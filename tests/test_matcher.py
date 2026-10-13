"""TC-047/TC-048：三档阈值判定边界 + softmax 百分比归一。"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pytest

from src.config import Settings
from src.constants import MatchState
from src.pipeline.errors import ModelVersionMismatch
from src.voice.matcher import match_one, softmax_pct

DIM = 192


@dataclass
class _Speaker:
    id: str
    name: str
    color: str = "#3B82F6"
    archived: bool = False
    model_version: str = "sherpa-onnx-1.13.7/campplus-zh-cn-16k"


def _unit(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(DIM, dtype=np.float32)
    return v / np.linalg.norm(v)


def _query_with_cos_to(center: np.ndarray, target: float, seed: int = 99) -> np.ndarray:
    """构造单位向量 q，使 dot(center, q) == target（在 center 张成的平面内旋转）。"""

    ortho = _unit(seed)
    ortho = ortho - center * float(np.dot(ortho, center))
    ortho = ortho / np.linalg.norm(ortho)
    q = target * center + np.sqrt(max(0.0, 1.0 - target * target)) * ortho
    return (q / np.linalg.norm(q)).astype(np.float32)


def _best_by_match(center_matrix: np.ndarray, q: np.ndarray) -> float:
    """按 match_one 的实现口径算 best（float32 `mat @ q` 后取最大值）。

    BLAS 实现差异会让「正好等于阈值」的构造值在别的平台跨线，
    因此涉及边界的用例一律以这个真实点积为期望依据。
    """

    mat = np.asarray(center_matrix, dtype=np.float32)
    return float(np.max(mat @ np.asarray(q, dtype=np.float32).reshape(-1)))


def test_tc047_auto_at_or_above_high() -> None:
    """best >= threshold_high(0.80) → AUTO，candidates 只留 1 个，confidence=round(best,4)。"""

    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, _unit(1), _unit(2)])
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙"), _Speaker("sp2", "丙")]
    q = _query_with_cos_to(c0, 0.8000001)  # 略高于阈值，避开浮点边界抖动
    res = match_one(q, centers, speakers, s)
    # 目标余弦与阈值只差 1e-7：macOS/Accelerate 与 Linux/OpenBLAS 的 float32
    # 归约顺序不同，点积可能落在阈值两侧。被测契约是「实现算出的 best」，
    # 所以期望档位按同一个点积算，而不是拿构造用的目标值当期望（CI 曾因此变红）。
    actual = _best_by_match(centers, q)
    expected = MatchState.AUTO if actual >= s.threshold_high else MatchState.CANDIDATE
    assert res.state == expected, f"best={actual!r}"
    assert res.speaker_id == "sp0"
    assert len(res.candidates) == 1
    assert res.confidence == round(actual, 4)


def test_tc047_candidate_between_low_and_high() -> None:
    """threshold_low(0.62) < best < high(0.80) → CANDIDATE，带 Top-K。"""

    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, _unit(1), _unit(2)])
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙"), _Speaker("sp2", "丙")]
    # 取远离阈值的两个点，边界值另见 test_tc047_at_low_boundary
    for target in (0.7999, 0.70):
        q = _query_with_cos_to(c0, target)
        res = match_one(q, centers, speakers, s)
        assert res.state == MatchState.CANDIDATE, f"target={target}"
        assert res.speaker_id == "sp0"
        # T-114：只展示 pct ≥ min_pct_show(0.30) 的候选 —— 低分不给误导性人名
        assert res.candidates, "Top-1 分数远高于库外基线，应可见"
        assert all(c.pct >= s.min_pct_show for c in res.candidates)


def test_tc047_at_low_boundary() -> None:
    """正好压在 low(0.62) 上：实现口径是 `best >= low → CANDIDATE`。

    best 是 float32 点积，末位随 BLAS 归约顺序浮动（macOS/Accelerate vs
    Linux/OpenBLAS），所以这里只钉死「档位与实现算出的 best 自洽」，
    不把恰好跨线的构造值当成回归（CI 曾因此变红）。
    """

    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, _unit(1), _unit(2)])
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙"), _Speaker("sp2", "丙")]
    q = _query_with_cos_to(c0, 0.62)
    actual = _best_by_match(centers, q)
    res = match_one(q, centers, speakers, s)
    assert res.confidence == round(actual, 4)
    if actual >= s.threshold_low:
        assert res.state == MatchState.CANDIDATE
        assert res.speaker_id == "sp0"
        assert res.candidates
    else:
        # 差一两个 ULP 掉到线下：宁可显示「说话人N」也不自动关联人名
        assert res.state == MatchState.NEW
        assert res.speaker_id is None


def test_tc047_new_below_low() -> None:
    """best < threshold_low(0.62) → NEW，speaker_id=None；候选只留 pct ≥ 0.30 的。"""

    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, _unit(1), _unit(2)])
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙"), _Speaker("sp2", "丙")]
    q = _query_with_cos_to(c0, 0.6199)
    res = match_one(q, centers, speakers, s)
    assert res.state == MatchState.NEW
    assert res.speaker_id is None
    assert res.confidence == round(0.6199, 4)
    # 0.6199 的 Top-1 相对概率仍 ~62% → 可见（交用户听判），但绝不自动关联人名
    assert all(c.pct >= s.min_pct_show for c in res.candidates)
    low = match_one(_query_with_cos_to(c0, 0.30), centers, speakers, s)
    assert low.state == MatchState.NEW
    assert low.candidates == [], "低于展示下限的人名一个都不露"


def test_empty_library_is_new() -> None:
    """空库（第一个工程）→ NEW，不报错（设计内路径）。"""

    s = Settings()
    res = match_one(_unit(0), np.empty((0, DIM), dtype=np.float32), [], s)
    assert res.state == MatchState.NEW
    assert res.speaker_id is None


def test_archived_speakers_filtered() -> None:
    """归档人员不参与比对：即便其中心最接近也不会被选中。"""

    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, _unit(1)])
    speakers = [_Speaker("sp0", "甲", archived=True), _Speaker("sp1", "乙")]
    q = _query_with_cos_to(c0, 0.9)
    res = match_one(q, centers, speakers, s)
    # sp0 归档 → 只剩 sp1；q 与 sp1 基本正交 → NEW
    assert res.speaker_id != "sp0"
    assert all(c.speaker_id != "sp0" for c in res.candidates)


def test_model_version_mismatch_raises() -> None:
    """DR3：库由旧模型建立 → ModelVersionMismatch，提示重算而非静默出错。"""

    s = Settings()
    speakers = [_Speaker("sp0", "甲", model_version="old-model-v0")]
    with pytest.raises(ModelVersionMismatch):
        match_one(_unit(0), np.stack([_unit(0)]), speakers, s)


def test_tc048_softmax_pct_sums_to_one_and_desc() -> None:
    """TC-048：Top-K pct 之和 = 1 ± 0.005，且按分数降序。"""

    s = Settings()
    scores = np.array([0.9, 0.7, 0.5, 0.1], dtype=np.float32)
    pct = softmax_pct(scores, s.softmax_t)
    assert abs(float(pct.sum()) - 1.0) < 0.005
    assert np.all(np.diff(pct) <= 1e-6)  # 降序
    assert pct.dtype == np.float32


def test_softmax_pct_empty_and_extreme() -> None:
    assert softmax_pct(np.array([]), 0.1).size == 0
    # 分数差 8 倍仍不溢出（先减 max）
    pct = softmax_pct(np.array([10.0, 2.0]), 0.1)
    assert abs(float(pct.sum()) - 1.0) < 1e-5
    assert pct[0] > pct[1]


def test_candidate_pct_rounded_and_json_serializable() -> None:
    s = Settings()
    c0 = _unit(0)
    centers = np.stack([c0, c0, c0])  # 三个近乎相同的中心 → Top-K 全在展示下限之上
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙"), _Speaker("sp2", "丙")]
    res = match_one(_query_with_cos_to(c0, 0.70), centers, speakers, s)
    j = res.to_json()
    assert j["state"] == "candidate"
    assert len(j["candidates"]) == 3
    for c in j["candidates"]:
        assert set(c) == {"speaker_id", "name", "color", "score", "pct"}


def test_new_below_low_has_pct_far_under_preselect() -> None:
    """优化点4 新契约：best < threshold_low(0.62) → NEW，且 Top-1 相对概率

    明显低于前端预选线（30%）。旧口径下库内仅 1 人时 softmax 归一必给
    Top-1=100%（用户吐槽「1%、0% 都认一个人」的来源）；加「库外」基线后，
    低分 0.30 的相对概率只剩 ~6%，与「宁可显示说话人N也不乱安人名」自洽。
    """

    s = Settings()
    c0 = _unit(0)
    res = match_one(_query_with_cos_to(c0, 0.30), np.stack([c0]), [_Speaker("sp0", "甲")], s)
    assert res.state == MatchState.NEW
    assert res.speaker_id is None
    # T-114 展示下限：低于 30% 连候选都不给，直接显示「说话人N」
    assert res.candidates == []


def test_auto_downgraded_when_top_candidates_indistinguishable() -> None:
    """优化点4 新契约：best ≥ high 但 Top-1 相对概率 < auto_confirm_pct → 降级 CANDIDATE。

    「双达标才 AUTO」的反例：库里两个近乎相同的中心（score≈1.0），softmax 后
    各自相对概率 ~50%，都够不到 60% → 不自动认名，交用户听判（防库里多人相似时乱认）。
    """

    s = Settings()
    c0 = _unit(0)
    c1 = 0.999 * c0 + 0.0447 * _unit(5)
    c1 = c1 / np.linalg.norm(c1)
    centers = np.stack([c0, c1])
    speakers = [_Speaker("sp0", "甲"), _Speaker("sp1", "乙")]
    res = match_one(c0, centers, speakers, s)
    assert res.state == MatchState.CANDIDATE, "相似度达标但相对概率不足 → 不自动"
    assert res.confidence is not None and res.confidence >= s.threshold_high
    assert len(res.candidates) == 2
    assert res.candidates[0].pct < s.auto_confirm_pct


def test_softmax_pct_with_outside_ref() -> None:
    """softmax_pct 带 outside_ref（生产口径）：K 项和 < 1；分数远低于参照趋 0，远高于趋 1。

    不带 outside_ref（回归测试口径）：K 项和 = 1，保持旧行为不变。
    """

    s = Settings()
    ref = s.threshold_low - 0.05
    low = softmax_pct(np.array([0.30]), s.softmax_t, outside_ref=ref)
    high = softmax_pct(np.array([0.95]), s.softmax_t, outside_ref=ref)
    assert float(low.sum()) < 1.0, "加库外基线后 K 项和 < 1"
    assert float(low[0]) < 0.30, "分数远低于参照 → 相对概率趋 0"
    assert float(high[0]) > 0.90, "分数远高于参照 → 相对概率趋 1"
    plain = softmax_pct(np.array([0.30, 0.20]), s.softmax_t)
    assert abs(float(plain.sum()) - 1.0) < 0.005, "不带 outside_ref 时仍归一到 1"
