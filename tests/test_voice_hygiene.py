"""声纹库清洗检测（hygiene）的契约。

单元层用合成向量验证三条判据互不串味：
  · 离群样本能标出来，且**不动库**（只读）；
  · 「混进两个人」与「只是换了场次」必须分开 —— 这是本模块存在的核心理由；
  · 动手前预览要拦住「会把档案删空」的动作。

集成层走 TestClient：体检接口零费用零副作用，三个批量动作各自生效且审计留痕。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src.constants import EMBED_DIM
from src.storage import db, repo_speakers, repo_utterances
from src.storage.repo_speakers import emb_to_blob
from src.util.ids import new_id
from src.voice import hygiene
from src.voice.centroid import l2_normalize, weighted_centroid


def _basis(i: int) -> np.ndarray:
    """标准正交基：任意两个余弦恰为 0，合成数据不靠运气。"""
    return np.eye(EMBED_DIM, dtype=np.float32)[i]


def _near(base: np.ndarray, spread: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = base + spread * rng.standard_normal(EMBED_DIM).astype(np.float32)
    return l2_normalize(v).astype(np.float32)


class _Sample:
    """hygiene 只读这几个属性 —— 轻量替身，不碰数据库。"""

    def __init__(
        self, sid: str, emb: np.ndarray, dur_ms: int = 8000,
        source: str = "user_confirmed", quality: float = 1.0,
    ) -> None:
        self.id = sid
        self.embedding = emb
        self.duration_ms = dur_ms
        self.quality = quality
        self.source = source
        self.project_id = "p1"
        self.utterance_id = "u1"
        self.revoked = False
        self.scene = ""
        self.snr = None


class _Speaker:
    def __init__(self, sid: str, name: str, center: np.ndarray) -> None:
        self.id = sid
        self.name = name
        self.center = center
        self.center_version = 1
        self.archived = False


def _inspect(
    speaker: _Speaker,
    samples: list[_Sample],
    lib: list[_Speaker],
    **over: float,
) -> hygiene.HygieneReport:
    mat = np.stack([s.center for s in lib]).astype(np.float32)
    kw: dict[str, float] = {
        "outlier_cos": 0.50,
        "outlier_margin": 0.05,
        "mixed_gap": 0.05,
        "scene_shift_cos": 0.50,
        "polluted_ratio": 0.30,
        "loose_median_cos": 0.60,
    }
    kw.update(over)
    return hygiene.inspect_speaker(speaker, samples, lib, mat, **kw)


# ---------------- 单元层：三条判据 ----------------

def test_clean_archive_has_no_outliers() -> None:
    """一个全是本人样本的档案：不标任何离群，两簇判 clean。"""

    base = _basis(0)
    sp = _Speaker("s1", "甲", base)
    samples = [_Sample(f"x{i}", _near(base, 0.02, i)) for i in range(10)]
    rep = _inspect(sp, samples, [sp])
    assert rep.active == 10
    assert rep.outliers == []
    assert rep.impact is not None and rep.impact.removable == 0
    assert rep.cluster is not None and rep.cluster.verdict == "clean"


def test_outlier_is_flagged_but_not_removed() -> None:
    """混入一条别人的声音：必须标出来，且报告里样本一条不少（只读）。"""

    base = _basis(0)
    other = _basis(1)
    sp = _Speaker("s1", "甲", base)
    lib = [sp, _Speaker("s2", "乙", other)]
    samples = [_Sample(f"x{i}", _near(base, 0.02, i)) for i in range(9)]
    samples.append(_Sample("bad", _near(other, 0.02, 99)))
    rep = _inspect(sp, samples, lib)

    ids = {f.sample_id for f in rep.outliers}
    assert "bad" in ids
    assert len(rep.findings) == 10          # 样本没被偷偷删掉
    bad = next(f for f in rep.findings if f.sample_id == "bad")
    assert bad.best_other_name == "乙"
    assert "更像「乙」" in bad.reasons
    # 剔除后中心几乎不变：一条离群不该把中心带偏
    assert rep.impact is not None
    assert rep.impact.removable == 1
    assert rep.impact.cos_old_new is not None and rep.impact.cos_old_new > 0.99


def test_mixed_archive_is_detected() -> None:
    """档案里真混进另一个人：判 mixed，并指认出是谁。"""

    base = _basis(0)
    other = _basis(1)
    sp = _Speaker("s1", "甲", base)
    lib = [sp, _Speaker("s2", "乙", other)]
    mine = [_Sample(f"m{i}", _near(base, 0.02, i)) for i in range(10)]
    theirs = [_Sample(f"t{i}", _near(other, 0.02, 50 + i)) for i in range(8)]
    # 中心取两人混合（模拟已被写脏的档案）
    mixed_center = weighted_centroid(
        np.stack([s.embedding for s in mine + theirs]),
        np.array([8000] * 18, dtype=np.float32),
        np.array([1.0] * 18, dtype=np.float32),
    )
    sp.center = mixed_center
    rep = _inspect(sp, mine + theirs, lib)
    assert rep.cluster is not None
    assert rep.cluster.verdict == "mixed"
    assert rep.cluster.minor_other_name in ("甲", "乙")
    assert rep.cluster.gap > 0.05


def test_scene_shift_is_not_mistaken_for_mixed() -> None:
    """换了场次（两簇差得远，但小簇**不**像库里任何人）→ 判 scene_shift，不判 mixed。

    这是本模块最关键的边界：跨工程样本天然会分成两簇，
    只看子中心余弦会把「换场次」误判成「混档」，进而诱导用户删掉半个真人。
    """

    base = _basis(0)
    # 第二簇落在一个库里**没有**的方向上
    unseen = _basis(7)
    sp = _Speaker("s1", "甲", base)
    lib = [sp, _Speaker("s2", "乙", _basis(1))]
    mine = [_Sample(f"m{i}", _near(base, 0.02, i)) for i in range(10)]
    shifted = [_Sample(f"s{i}", _near(unseen, 0.02, 50 + i)) for i in range(8)]
    center = weighted_centroid(
        np.stack([s.embedding for s in mine + shifted]),
        np.array([8000] * 18, dtype=np.float32),
        np.array([1.0] * 18, dtype=np.float32),
    )
    sp.center = center
    rep = _inspect(sp, mine + shifted, lib)
    assert rep.cluster is not None
    assert rep.cluster.sub_cos < 0.5           # 两簇确实差得远
    assert rep.cluster.verdict == "scene_shift"
    assert rep.cluster.gap <= 0.05


def test_impact_blocks_when_removal_would_empty_archive() -> None:
    """剔除后剩不下足够样本 → blocked，且必须给出理由。"""

    base = _basis(0)
    other = _basis(1)
    sp = _Speaker("s1", "甲", base)
    lib = [sp, _Speaker("s2", "乙", other)]
    mine = [_Sample(f"m{i}", _near(base, 0.02, i)) for i in range(3)]
    theirs = [_Sample(f"t{i}", _near(other, 0.02, 50 + i)) for i in range(4)]
    rep = _inspect(sp, mine + theirs, lib)
    assert rep.impact is not None
    assert rep.impact.blocked is True
    assert rep.impact.reason


def test_polluted_archive_is_flagged_even_when_nobody_matches() -> None:
    """档案大半离群、但两簇都指认不出具体是谁 → 离散度判据必须独立报警。

    实测现场案例：某 16 条样本的档案 12 条离群（75%），两簇里没有哪簇像库里任何
    人，cluster 判成 scene_shift —— 只看 cluster 会让用户以为「没事，只是换了场次」。
    """

    base = _basis(0)
    unseen = _basis(7)
    # 中心保持「他自己」：模拟档案曾被正确建档，之后被一批别人的声音写脏。
    # 若用混合样本重算中心，中心会被那批脏样本拉过去，离群反而测不出来 ——
    # 真实库里也正是这样：中心还留在原处，脏样本与它对不上。
    sp = _Speaker("s1", "甲", base)
    lib = [sp, _Speaker("s2", "乙", _basis(1))]
    mine = [_Sample(f"m{i}", _near(base, 0.02, i)) for i in range(3)]
    junk = [_Sample(f"j{i}", _near(unseen, 0.02, 50 + i)) for i in range(9)]
    rep = _inspect(sp, mine + junk, lib)
    assert rep.spread is not None
    assert rep.spread.verdict == "polluted"
    assert rep.spread.outlier_ratio > 0.30
    assert rep.spread.reason
    # cluster 判不出具体是谁，但离散度补上了这一刀
    assert rep.cluster is not None and rep.cluster.verdict != "mixed"


def test_loose_archive_is_flagged_by_median() -> None:
    """余弦中位数偏低 → 判 loose：提醒「像不像本人」在这份档案上不可靠。"""

    base = _basis(0)
    sp = _Speaker("s1", "甲", base)
    samples = [_Sample(f"x{i}", _near(base, 0.02, i)) for i in range(10)]
    rep = _inspect(sp, samples, [sp], loose_median_cos=0.99)
    assert rep.spread is not None
    assert rep.spread.verdict in ("loose", "polluted")


def test_clean_archive_spread_is_ok() -> None:
    """健康档案：离散度判 ok，不报警。"""

    base = _basis(0)
    sp = _Speaker("s1", "甲", base)
    samples = [_Sample(f"x{i}", _near(base, 0.02, i)) for i in range(10)]
    rep = _inspect(sp, samples, [sp])
    assert rep.spread is not None and rep.spread.verdict == "ok"


def test_too_few_samples_short_circuits() -> None:
    """样本不足 MIN_SAMPLES：不做体检，直接说明原因（不硬算）。"""

    base = _basis(0)
    sp = _Speaker("s1", "甲", base)
    rep = _inspect(sp, [_Sample("a", base), _Sample("b", base)], [sp])
    assert rep.findings == []
    assert rep.impact is not None and rep.impact.blocked is True


def test_thresholds_come_from_caller_not_hardcoded() -> None:
    """同一批样本，换阈值就该换结论 —— 证明没有写死裸数字。"""

    base = _basis(0)
    sp = _Speaker("s1", "甲", base)
    # 与本人中心余弦约 0.45 的样本：介于两档阈值之间
    rng = np.random.default_rng(7)
    ortho = rng.standard_normal(EMBED_DIM).astype(np.float32)
    ortho = ortho - base * float(np.dot(ortho, base))
    ortho = ortho / np.linalg.norm(ortho)
    mid = l2_normalize(0.45 * base + np.sqrt(1 - 0.45**2) * ortho).astype(np.float32)
    samples = [_Sample(f"x{i}", _near(base, 0.02, i)) for i in range(9)] + [_Sample("mid", mid)]

    loose = _inspect(sp, samples, [sp], outlier_cos=0.30)
    tight = _inspect(sp, samples, [sp], outlier_cos=0.80)
    assert "mid" not in {f.sample_id for f in loose.outliers}
    assert "mid" in {f.sample_id for f in tight.outliers}


# ---------------- 集成层：接口零副作用 + 三个动作 ----------------

@pytest.fixture
def client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(golden_copy['settings'].db_path)
    with TestClient(create_app(golden_copy['settings'])) as c:
        c.golden_pid = golden_copy['pid']    # type: ignore[attr-defined]
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f'{resp.status_code} {resp.text[:400]}'
    body = resp.json()
    assert body['ok'] is True
    return body['data']


def _make_speaker(name: str, center: np.ndarray) -> str:
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name=name, center=center, color="#3B82F6",
        model_version="sherpa-onnx-1.13.7/campplus-zh-cn-16k",
    )
    return sid


def _add_samples(
    sid: str, vecs: list[np.ndarray], pid: str, source: str = "user_confirmed"
) -> list[str]:
    ids = []
    for v in vecs:
        sample_id = new_id()
        repo_speakers.add_sample(
            sample_id=sample_id, speaker_id=sid, embedding=v, duration_ms=8000,
            project_id=pid, utterance_id=None, quality=1.0, source=source,
        )
        ids.append(sample_id)
    repo_speakers.recount_speaker(sid)
    return ids


def test_hygiene_endpoint_is_read_only(client: TestClient) -> None:
    """体检接口：零费用、不写库 —— 调两次返回一致，样本数不变。"""

    base = _basis(0)
    pid = client.golden_pid
    sid = _make_speaker("体检甲", base)
    _add_samples(sid, [_near(base, 0.02, i) for i in range(8)], pid)
    before = repo_speakers.sample_count(sid)
    ver_before = repo_speakers.get_speaker(sid).center_version

    d1 = _data(client.get(f"/api/speakers/{sid}/hygiene"))
    d2 = _data(client.get(f"/api/speakers/{sid}/hygiene"))
    assert d1["active"] == before
    assert [f["sample_id"] for f in d1["findings"]] == [f["sample_id"] for f in d2["findings"]]
    assert repo_speakers.sample_count(sid) == before
    assert repo_speakers.get_speaker(sid).center_version == ver_before
    assert d1["thresholds"]["outlier_cos"] == 0.50


def test_hygiene_flags_outlier_and_impact_previews(client: TestClient) -> None:
    """混进一条别人的声音：体检标出来，并给出动手前预览。"""

    base, other = _basis(0), _basis(1)
    pid = client.golden_pid
    mine_id = _make_speaker("体检乙", base)
    theirs_id = _make_speaker("体检丙", other)
    good = _add_samples(mine_id, [_near(base, 0.02, i) for i in range(9)], pid)
    bad = _add_samples(mine_id, [_near(other, 0.02, 99)], pid)

    d = _data(client.get(f"/api/speakers/{mine_id}/hygiene"))
    flagged = {f["sample_id"] for f in d["outliers"]}
    assert set(bad) <= flagged
    assert not (set(good) & flagged)
    assert d["impact"]["removable"] >= 1
    assert d["impact"]["blocked"] is False
    # 别人的档案也在库里 → 离群样本要指认出是谁
    hit = next(f for f in d["outliers"] if f["sample_id"] == bad[0])
    assert hit["best_other_id"] == theirs_id


def test_hygiene_revoke_removes_and_rebuilds(client: TestClient) -> None:
    """剔除动作：样本 revoked、中心重算、有效样本数下降。"""

    base, other = _basis(0), _basis(1)
    pid = client.golden_pid
    sid = _make_speaker("剔除甲", base)
    _add_samples(sid, [_near(base, 0.02, i) for i in range(9)], pid)
    bad = _add_samples(sid, [_near(other, 0.02, 99)], pid)
    before = repo_speakers.sample_count(sid)

    d = _data(client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": bad, "action": "revoke"},
    ))
    assert d["action"] == "revoke" and d["applied"] == 1
    assert repo_speakers.sample_count(sid) == before - 1
    assert repo_speakers.get_sample(bad[0]).revoked is True


def test_hygiene_reassign_moves_to_other_speaker(client: TestClient) -> None:
    """改判归属：样本迁到目标档案，两边中心都重算。"""

    base, other = _basis(0), _basis(1)
    pid = client.golden_pid
    mine_id = _make_speaker("改判甲", base)
    theirs_id = _make_speaker("改判乙", other)
    _add_samples(mine_id, [_near(base, 0.02, i) for i in range(9)], pid)
    bad = _add_samples(mine_id, [_near(other, 0.02, 99)], pid)
    _add_samples(theirs_id, [_near(other, 0.02, i) for i in range(5)], pid)
    mine_before = repo_speakers.sample_count(mine_id)
    theirs_before = repo_speakers.sample_count(theirs_id)

    d = _data(client.post(
        f"/api/speakers/{mine_id}/samples/hygiene",
        json={"sample_ids": bad, "action": "reassign",
              "to_speaker_id": theirs_id, "consent": True},
    ))
    assert d["applied"] == 1
    assert repo_speakers.get_sample(bad[0]).speaker_id == theirs_id
    assert repo_speakers.sample_count(mine_id) == mine_before - 1
    assert repo_speakers.sample_count(theirs_id) == theirs_before + 1


def test_hygiene_reassign_requires_consent(client: TestClient) -> None:
    """改判归属跨档案迁移声音：没有同意必须拒绝。"""

    base, other = _basis(0), _basis(1)
    pid = client.golden_pid
    mine_id = _make_speaker("同意甲", base)
    theirs_id = _make_speaker("同意乙", other)
    _add_samples(mine_id, [_near(base, 0.02, i) for i in range(9)], pid)
    bad = _add_samples(mine_id, [_near(other, 0.02, 99)], pid)

    resp = client.post(
        f"/api/speakers/{mine_id}/samples/hygiene",
        json={"sample_ids": bad, "action": "reassign", "to_speaker_id": theirs_id},
    )
    assert resp.status_code != 200
    assert repo_speakers.get_sample(bad[0]).speaker_id == mine_id


def test_hygiene_keep_confirms_without_touching_samples(client: TestClient) -> None:
    """确认是本人：样本不动，只写 confirmed_at（从待确认清单里消掉）。"""

    base = _basis(0)
    pid = client.golden_pid
    sid = _make_speaker("保留甲", base)
    ids = _add_samples(sid, [_near(base, 0.02, i) for i in range(8)], pid)
    before = repo_speakers.sample_count(sid)

    d = _data(client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": ids[:3], "action": "keep"},
    ))
    assert d["applied"] == 3
    assert d["confirmed_samples"] == 3
    assert repo_speakers.sample_count(sid) == before
    assert all(not repo_speakers.get_sample(i).revoked for i in ids)
    assert all(repo_speakers.get_sample(i).confirmed_at for i in ids[:3])
    assert all(repo_speakers.get_sample(i).confirmed_at is None for i in ids[3:])


def test_hygiene_keep_hides_confirmed_from_findings(client: TestClient) -> None:
    """确认过的样本：体检仍返回，但带 confirmed_at，前端据此筛掉。"""

    base = _basis(0)
    pid = client.golden_pid
    sid = _make_speaker("待确认甲", base)
    ids = _add_samples(sid, [_near(base, 0.02, i) for i in range(8)], pid)

    d0 = _data(client.get(f"/api/speakers/{sid}/hygiene"))
    assert d0["confirmed"] == 0
    assert all(f["confirmed_at"] is None for f in d0["findings"])

    client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": ids[:3], "action": "keep"},
    )
    d1 = _data(client.get(f"/api/speakers/{sid}/hygiene"))
    assert d1["confirmed"] == 3
    done = {f["sample_id"] for f in d1["findings"] if f["confirmed_at"]}
    assert done == set(ids[:3])


def test_hygiene_unconfirm_puts_it_back(client: TestClient) -> None:
    """撤销确认：confirmed_at 清空，这条重新回到待确认清单。"""

    base = _basis(0)
    pid = client.golden_pid
    sid = _make_speaker("撤销甲", base)
    ids = _add_samples(sid, [_near(base, 0.02, i) for i in range(8)], pid)

    client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": ids[:2], "action": "keep"},
    )
    d = _data(client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": ids[:2], "action": "unconfirm"},
    ))
    assert d["applied"] == 2
    assert d["confirmed_samples"] == 0
    assert all(repo_speakers.get_sample(i).confirmed_at is None for i in ids)


def test_hygiene_rejects_foreign_samples(client: TestClient) -> None:
    """给了不属于这个档案的样本 id → 拒绝，不做任何改动。"""

    base, other = _basis(0), _basis(1)
    pid = client.golden_pid
    mine_id = _make_speaker("越权甲", base)
    theirs_id = _make_speaker("越权乙", other)
    _add_samples(mine_id, [_near(base, 0.02, i) for i in range(8)], pid)
    foreign = _add_samples(theirs_id, [_near(other, 0.02, i) for i in range(8)], pid)

    resp = client.post(
        f"/api/speakers/{mine_id}/samples/hygiene",
        json={"sample_ids": foreign, "action": "revoke"},
    )
    assert resp.status_code != 200
    assert all(not repo_speakers.get_sample(i).revoked for i in foreign)


def test_hygiene_revoke_refuses_last_sample(client: TestClient) -> None:
    """剔除到一条不剩 → 拒绝（中心无法重算）。"""

    base = _basis(0)
    pid = client.golden_pid
    sid = _make_speaker("仅剩甲", base)
    ids = _add_samples(sid, [_near(base, 0.02, i) for i in range(6)], pid)
    resp = client.post(
        f"/api/speakers/{sid}/samples/hygiene",
        json={"sample_ids": ids, "action": "revoke"},
    )
    assert resp.status_code != 200
    assert repo_speakers.sample_count(sid) == 6


# ---------------- 自动入库闸门 ----------------

def test_auto_enroll_gate_blocks_outlier_samples() -> None:
    """自动入库闸门：与本人中心差得离谱的句子不入库，正常的照入。"""

    from src.pipeline import stage_match

    base, other = _basis(0), _basis(1)
    sp = _Speaker("s1", "闸门甲", base)

    class _Row:
        def __init__(self, uid: str, emb: np.ndarray) -> None:
            self.id = uid
            self.embedding = emb_to_blob(emb)
            self.enrollable = 1
            self.seg_dur_ms = 8000
            self.quality = 1.0
            self.start_ms = 0
            self.end_ms = 8000
            self.corrected = False

    class _Ctx:
        project_id = "p1"
        scene = ""

        class settings:
            outlier_cos = 0.50
            emb_update_w = 0.2

    rows = [_Row(f"ok{i}", _near(base, 0.02, i)) for i in range(4)]
    rows += [_Row(f"bad{i}", _near(other, 0.02, 50 + i)) for i in range(3)]

    added: list[str] = []
    real_add = repo_speakers.add_sample
    real_get = repo_speakers.get_speaker
    real_bump = repo_speakers.bump_center
    real_touch = repo_speakers.touch_seen

    def fake_add(**kw: Any) -> bool:
        added.append(str(kw["utterance_id"]))
        return True

    try:
        repo_speakers.add_sample = fake_add          # type: ignore[assignment]
        repo_speakers.get_speaker = lambda _sid: sp   # type: ignore[assignment]
        repo_speakers.bump_center = lambda *a, **k: None   # type: ignore[assignment]
        repo_speakers.touch_seen = lambda *a, **k: None   # type: ignore[assignment]
        stage_match._auto_enroll(_Ctx(), "s1", rows)
    finally:
        repo_speakers.add_sample = real_add          # type: ignore[assignment]
        repo_speakers.get_speaker = real_get         # type: ignore[assignment]
        repo_speakers.bump_center = real_bump        # type: ignore[assignment]
        repo_speakers.touch_seen = real_touch        # type: ignore[assignment]

    assert len(added) == 4
    assert all(a.startswith("ok") for a in added)


def test_outlier_thresholds_are_validated(tmp_path: Path) -> None:
    """新阈值进 TUNABLE_KEYS 且非法值被拒（守 H5 口径）。"""

    from src.config import TUNABLE_KEYS, ConfigError, Settings, _validate

    for key in ("outlier_cos", "outlier_margin", "mixed_gap", "scene_shift_cos"):
        assert key in TUNABLE_KEYS

    s = Settings(
        data_dir=tmp_path, model_path=tmp_path / "m.onnx",
        speech_api_key="k", tos_ak="a", tos_sk="s", tos_bucket="b",
    )
    _validate(s)          # 默认值必须合法
    with pytest.raises(ConfigError):
        _validate(type(s)(**{**s.__dict__, "outlier_margin": -0.1}))


# ---------------- v0.32 确认闸门 ----------------
# 用户原话：「我做确认时，都是听了一部分之后才确认的……如果在后段混了其他人的声音，
# 我可能没有听到，因此而都确认为同一个人」。
# 整组确认是用户无法逐句把关的路径 —— 闸门只守这一条。

def _gate_project(client: TestClient, tag: str) -> tuple[str, str, list[str], list[str]]:
    """造一个「一个编号里混了两个人」的工程组：返回 (pid, sid, 本人句 uid, 别人句 uid)。

    tag 用来给名字去重 —— 本模块共用一份库副本，名字撞了会 UNIQUE constraint failed。
    """

    pid = client.golden_pid
    base, other = _basis(0), _basis(1)
    sid = _make_speaker("闸门" + tag, base)
    _add_samples(sid, [_near(base, 0.02, i) for i in range(6)], pid)

    # 挑一个还没认名的组，把它的句子按「本人 / 别人」重写嵌入，模拟云端混人
    rows = repo_utterances.all_by_project(pid)
    raw = next(int(r.speaker_raw) for r in rows if not r.speaker_id and r.enrollable)
    mine, theirs = [], []
    for i, r in enumerate(repo_utterances.rows_by_speaker_raw(pid, raw)):
        if not r.enrollable or not r.embedding:
            continue
        vec = _near(base, 0.02, 100 + i) if i % 2 == 0 else _near(other, 0.02, 200 + i)
        repo_utterances.update_utt(r.id, embedding=emb_to_blob(vec))
        (mine if i % 2 == 0 else theirs).append(r.id)
    assert mine and theirs, "构造混组失败：需要两种句子都存在"
    return pid, sid, mine, theirs


def test_confirm_gate_blocks_other_voice_from_library(client: TestClient) -> None:
    """整组确认混组：别人的声音**不入库**，本人声音照常入库。"""

    pid, sid, mine, theirs = _gate_project(client, "甲")
    raw = int(repo_utterances.get(mine[0]).speaker_raw)
    before = repo_speakers.sample_count(sid)

    d = _data(client.post(
        f"/api/projects/{pid}/speakers/{raw}/resolve",
        json={"action": "confirm", "speaker_id": sid, "apply_all": True, "consent": True},
    ))
    assert d["action"] == "confirm"
    # 认名照写：闸门只管声纹库，不改句子归属
    assert all(repo_utterances.get(u).speaker_id == sid for u in mine + theirs)
    # 别人的声音被拦下，且明细原样返回给界面
    blocked = {b["utterance_id"] for b in d["gate_blocked"]}
    assert blocked, "闸门必须拦下不像本人的句子"
    assert set(theirs) <= blocked, "别人的声音必须全部拦下"
    assert not (set(mine) & blocked), "本人的声音不该被误伤"
    # 库里只多了本人的样本
    added = repo_speakers.sample_count(sid) - before
    assert 0 < added <= len(mine)
    assert d["enrolled_samples"] == added


def test_confirm_gate_keeps_center_clean(client: TestClient) -> None:
    """闸门同时管住**中心增量** —— 只拦入库、不拦中心等于白拦。"""

    pid, sid, mine, _theirs = _gate_project(client, "乙")
    raw = int(repo_utterances.get(mine[0]).speaker_raw)
    before = repo_speakers.get_speaker(sid).center

    _data(client.post(
        f"/api/projects/{pid}/speakers/{raw}/resolve",
        json={"action": "confirm", "speaker_id": sid, "apply_all": True, "consent": True},
    ))
    after = repo_speakers.get_speaker(sid).center
    # 中心不能被别人的声音带偏：与确认前的中心仍高度一致
    assert float(np.dot(before, after)) > 0.95


def test_confirm_gate_reports_each_blocked_utterance(client: TestClient) -> None:
    """拦下的明细要能直接给用户看：句子文本、时间、余弦都在。"""

    pid, sid, mine, _theirs = _gate_project(client, "丙")
    raw = int(repo_utterances.get(mine[0]).speaker_raw)
    d = _data(client.post(
        f"/api/projects/{pid}/speakers/{raw}/resolve",
        json={"action": "confirm", "speaker_id": sid, "apply_all": True, "consent": True},
    ))
    assert d["gate_cos"] == 0.50
    for b in d["gate_blocked"]:
        assert set(b) >= {"utterance_id", "seq", "start_ms", "end_ms", "text", "own_cos"}
        # 余弦可以是负的（正交基构造的「别人」与本人中心近乎垂直），只要求低于闸门
        assert -1.0 <= b["own_cos"] < d["gate_cos"]
