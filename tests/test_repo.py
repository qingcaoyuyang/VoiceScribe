"""TC-027/028/029 + repo_* 契约：级联删除、WAL、幂等 upsert、列名别名、审计。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.constants import MatchState
from src.storage import db, repo_projects, repo_speakers, repo_utterances
from src.storage.repo_utterances import UttRow
from src.util.ids import new_id


def _utt(pid: str, seq: int, **kw: Any) -> UttRow:
    base: dict[str, Any] = dict(
        id=new_id(), project_id=pid, seq=seq, start_ms=seq * 1000,
        end_ms=seq * 1000 + 3000, text=f"第{seq}句", words=[{"w": "测", "s": 0, "e": 10}],
        speaker_raw=1, speaker_id=None, match_state="new", confidence=None,
        candidates=[], seg_path=None, seg_dur_ms=3000, quality=0.9,
        enrollable=True, corrected=False, embedding=None,
    )
    base.update(kw)
    return UttRow(**base)


def _proj(tmp_db: Path, name: str = "测试工程") -> str:
    pid = new_id()
    repo_projects.create_project(
        pid=pid, name=name, source_path=f"{pid}/source.wav",
        source_kind="audio", source_ext="wav",
    )
    return pid


def test_tc027_hard_delete_cascades_keeps_speakers(tmp_db: Path) -> None:
    """TC-027：物理删工程 → utterances/tasks 级联删；speakers 库保留（跨工程资产）。"""

    pid = _proj(tmp_db)
    repo_utterances.bulk_upsert([_utt(pid, i) for i in range(5)])
    tid = repo_projects.create_task(tid=new_id(), project_id=pid, stage=1)
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name="张三", center=l2(np.random.default_rng(0).standard_normal(192)),
        color="#3B82F6", model_version="mv",
    )
    repo_utterances.bulk_update_match(pid, 1, speaker_id=sid, match_state=MatchState.AUTO)

    repo_projects.delete_project(pid, hard=True)
    assert repo_projects.get_project(pid) is None
    assert repo_utterances.count_by_project(pid) == 0        # 级联删
    assert repo_projects.get_task(tid.id) is None            # 级联删
    assert repo_speakers.get_speaker(sid) is not None        # 保留


def l2(v: np.ndarray) -> np.ndarray:
    return (v / np.linalg.norm(v)).astype(np.float32)


def test_tc028_wal_and_foreign_keys(tmp_db: Path) -> None:
    """TC-028：journal_mode=wal（并发读不阻塞）；foreign_keys=1（级联真生效）。"""

    jm = db.scalar("PRAGMA journal_mode")
    assert str(jm).lower() == "wal"
    fk = db.scalar("PRAGMA foreign_keys")
    assert int(fk) == 1


def test_tc029_clear_plus_bulk_upsert_idempotent(tmp_db: Path) -> None:
    """TC-029：重跑解析不翻倍 —— clear_project + bulk_upsert 两次仍是同一批行。"""

    pid = _proj(tmp_db)
    rows = [_utt(pid, i) for i in range(352)]
    n1 = repo_utterances.bulk_upsert(rows)
    assert n1 == 352
    repo_utterances.clear_project(pid)
    n2 = repo_utterances.bulk_upsert(rows)
    assert n2 == 352
    assert repo_utterances.count_by_project(pid) == 352


def test_bulk_upsert_replace_same_id(tmp_db: Path) -> None:
    """INSERT OR REPLACE：同 id 再写 → 覆盖不重复。"""

    pid = _proj(tmp_db)
    u = _utt(pid, 0, text="旧")
    repo_utterances.bulk_upsert([u])
    repo_utterances.bulk_upsert([UttRow(**{**u.__dict__, "text": "新"})])
    rows = repo_utterances.all_by_project(pid)
    assert len(rows) == 1 and rows[0].text == "新"


def test_update_utt_aliases_and_bool_coercion(tmp_db: Path) -> None:
    """update_utt：embedding/words/candidates 别名落真实列；bool 自动转 0/1。"""

    pid = _proj(tmp_db)
    u = _utt(pid, 0)
    repo_utterances.bulk_upsert([u])
    emb = np.float32(np.random.default_rng(1).standard_normal(192)).tobytes()
    repo_utterances.update_utt(
        u.id,
        embedding=emb,
        words=[{"w": "新", "s": 1, "e": 2}],
        candidates=[{"speaker_id": "x", "name": "甲", "color": "#fff", "score": 0.7, "pct": 1.0}],
        enrollable=True,
        corrected=False,
        match_state=MatchState.MANUAL,   # enum 也接受
    )
    row = repo_utterances.get(u.id)
    assert row is not None
    assert row.embedding == emb
    assert row.words == [{"w": "新", "s": 1, "e": 2}]
    assert row.candidates[0]["name"] == "甲"
    assert row.enrollable is True and row.corrected is False
    assert row.match_state == "manual"


def test_update_utt_unknown_column_raises(tmp_db: Path) -> None:
    """拼错列名立刻 ValueError，不把 SQL 错误埋进任务失败信息。"""

    pid = _proj(tmp_db)
    u = _utt(pid, 0)
    repo_utterances.bulk_upsert([u])
    with pytest.raises(ValueError, match="不可更新字段"):
        repo_utterances.update_utt(u.id, no_such_col=1)


def test_match_state_counts_all_six_init_zero(tmp_db: Path) -> None:
    """空工程也返回全部 6 个状态键（前端不必判 KeyError）。"""

    pid = _proj(tmp_db)
    counts = repo_utterances.match_state_counts(pid)
    assert set(counts) == {"auto", "candidate", "new", "manual", "short_follow", "no_need"}
    assert all(v == 0 for v in counts.values())


def test_create_speaker_dim_guard_and_active_centers(tmp_db: Path) -> None:
    """create_speaker 维度≠192 → ValueError；active_centers 过滤归档。"""

    with pytest.raises(ValueError, match="维度"):
        repo_speakers.create_speaker(
            sid=new_id(), name="坏", center=np.zeros(64, dtype=np.float32),
            color="#000", model_version="mv",
        )
    s1 = repo_speakers.create_speaker(
        sid=new_id(), name="甲", center=l2(np.random.default_rng(2).standard_normal(192)),
        color="#111", model_version="mv",
    )
    s2 = repo_speakers.create_speaker(
        sid=new_id(), name="乙", center=l2(np.random.default_rng(3).standard_normal(192)),
        color="#222", model_version="mv",
    )
    repo_speakers.archive_speaker(s2.id)
    rows, mat = repo_speakers.active_centers()
    assert [r.id for r in rows] == [s1.id]
    assert mat.shape == (1, 192)


def test_duplicate_active_name_blocked_by_db(tmp_db: Path) -> None:
    """idx_speakers_name_active：未归档同名 → IntegrityError（API 层转 409）。"""

    repo_speakers.create_speaker(
        sid=new_id(), name="重名", center=l2(np.random.default_rng(4).standard_normal(192)),
        color="#333", model_version="mv",
    )
    with pytest.raises(sqlite3.IntegrityError):
        repo_speakers.create_speaker(
            sid=new_id(), name="重名",
            center=l2(np.random.default_rng(5).standard_normal(192)),
            color="#444", model_version="mv",
        )
    # 归档后同名可复用
    first = repo_speakers.get_speaker_by_name("重名")
    assert first is not None
    repo_speakers.archive_speaker(first.id)
    s = repo_speakers.create_speaker(
        sid=new_id(), name="重名", center=l2(np.random.default_rng(6).standard_normal(192)),
        color="#555", model_version="mv",
    )
    assert s.name == "重名"


def test_add_sample_bumps_counts_and_revoke(tmp_db: Path) -> None:
    """add_sample 同步 sample_count/total_dur_ms；revoke 后统计口径可重算。"""

    pid = _proj(tmp_db)
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name="丙", center=l2(np.random.default_rng(7).standard_normal(192)),
        color="#666", model_version="mv",
    )
    v = np.random.default_rng(8).standard_normal(192).astype(np.float32)
    repo_speakers.add_sample(
        sample_id=new_id(), speaker_id=sid, embedding=v, duration_ms=3000, project_id=pid,
    )
    sp = repo_speakers.get_speaker(sid)
    assert sp is not None and sp.sample_count == 1 and sp.total_dur_ms == 3000
    samples = repo_speakers.list_samples(sid)
    assert len(samples) == 1
    repo_speakers.revoke_sample(samples[0].id)
    assert repo_speakers.list_samples(sid) == []
    assert len(repo_speakers.list_samples(sid, include_revoked=True)) == 1


def test_costs_summary_shape(tmp_db: Path) -> None:
    """付费审计汇总：总花费/付费次数/复用次数/最近明细。"""

    pid = _proj(tmp_db)
    repo_projects.record_asr_call(
        cid=new_id(), project_id=pid, asr_task_id="t1", audio_dur_ms=1800_000,
        cost_yuan=0.4, status_code="20000000", reused_archive=False,
    )
    repo_projects.record_asr_call(
        cid=new_id(), project_id=pid, asr_task_id="t1", audio_dur_ms=1800_000,
        cost_yuan=0.0, status_code="20000000", reused_archive=True,
    )
    summ = repo_projects.costs_summary()
    assert summ["total_cost_yuan"] == 0.4
    assert summ["paid_calls"] == 1
    assert summ["reused_archive_calls"] == 1
    assert len(summ["recent"]) == 2


def test_project_stats_shape(tmp_db: Path) -> None:
    pid = _proj(tmp_db)
    repo_utterances.bulk_upsert(
        [_utt(pid, 0, text="你好世界", speaker_raw=1), _utt(pid, 1, text="嗨", speaker_raw=2,
                                                            end_ms=1000 + 500, seg_dur_ms=500,
                                                            enrollable=False)]
    )
    st = repo_utterances.project_stats(pid)
    assert st["utterance_count"] == 2
    assert st["speaker_count"] == 2
    assert st["char_count"] == 5  # 你好世界 + 嗨
    assert st["short_seg_count"] == 1


def test_count_by_project_matches_list_under_every_filter(tmp_db: Path) -> None:
    """分页 total 与列表共用同一套 WHERE（回归：「列表 37 条、total 352 条」）。

    q（搜索词）与 speaker_raw（原声组）曾只过滤列表、不过滤总数，
    前端于是显示全工程的句数，翻页永远翻不到头。
    """

    pid = _proj(tmp_db)
    repo_utterances.bulk_upsert(
        [_utt(pid, i, text=f"会议第{i}句", speaker_raw=1, match_state="new") for i in range(3)]
        + [_utt(pid, 3 + i, text=f"客户沟通{i}", speaker_raw=2, match_state="auto") for i in range(2)]
        + [_utt(pid, 5, text="会议总结", speaker_raw=2, match_state="manual")]
    )

    for kw in (
        {},
        {"speaker_raw": 1},
        {"speaker_raw": 2},
        {"match_state": "auto"},
        {"q": "会议"},
        {"speaker_raw": 2, "q": "会议"},
        {"speaker_raw": 2, "match_state": "manual", "q": "总结"},
        {"q": "zz查不到zz"},          # 命中 0：total 也必须是 0，不能退回全量
    ):
        listed = repo_utterances.list_by_project(pid, **kw)
        assert repo_utterances.count_by_project(pid, **kw) == len(listed), f"口径漂移：{kw}"

    assert repo_utterances.count_by_project(pid) == 6      # 无筛选时 = 全工程


def test_add_sample_idempotent_per_utterance(tmp_db: Path) -> None:
    """同 (speaker_id, utterance_id) 只入一条样本（回归：阶段⑦重跑把中心越推越偏）。"""

    pid = _proj(tmp_db)
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name="甲", center=l2(np.random.default_rng(1).standard_normal(192)),
        color="#111", model_version="mv",
    )
    u = _utt(pid, 0)
    repo_utterances.bulk_upsert([u])
    v = np.random.default_rng(2).standard_normal(192).astype(np.float32)
    for _ in range(3):
        repo_speakers.add_sample(
            sample_id=new_id(), speaker_id=sid, embedding=v, duration_ms=3000,
            project_id=pid, utterance_id=u.id,
        )
    sp = repo_speakers.get_speaker(sid)
    assert sp is not None and sp.sample_count == 1 and sp.total_dur_ms == 3000
    assert len(repo_speakers.list_samples(sid)) == 1

    # 用户手动确认/建档不带 utterance_id：那是「又确认了一次」的显式动作，仍照收
    repo_speakers.add_sample(
        sample_id=new_id(), speaker_id=sid, embedding=v, duration_ms=3000, project_id=pid,
    )
    sp2 = repo_speakers.get_speaker(sid)
    assert sp2 is not None and sp2.sample_count == 2


def test_set_status_clear_error(tmp_db: Path) -> None:
    """取消/重跑能抹掉上次失败文案（回归：取消后工程仍挂着早就不成立的错误）。"""

    pid = _proj(tmp_db)
    repo_projects.set_status(pid, "failed", error="AUDIO_UNSUPPORTED：格式不支持")
    row = repo_projects.get_project(pid)
    assert row is not None and row.error is not None

    repo_projects.set_status(pid, "processing")        # 不传 error：保留原文案
    row = repo_projects.get_project(pid)
    assert row is not None and row.error is not None

    repo_projects.set_status(pid, "created", clear_error=True)
    row = repo_projects.get_project(pid)
    assert row is not None and row.status == "created" and row.error is None
