"""工程合并（T-212）：两个真实小工程拼成一个新工程，校验时间轴/编号/认名/样本/产物。

全部离线：静音 wav + 手工造库，绝不触发云端调用（H9）；ffmpeg 只做本地拼接。
最容易错、且线上最难查的三件事，各有一个用例钉住：
  1) **源工程毫发无损** —— utterance id 换新（bulk_upsert 是 INSERT OR REPLACE，
     沿用旧 id 会把源工程的句子「搬走」）；
  2) **样本拷贝真的拷进去且 revoked** —— add_sample 幂等键是 (speaker_id,
     utterance_id)，不换 id 会被静默跳过；拷贝后档案统计数字必须原样；
  3) **时间轴与编号** —— seq 全局连续、第二个工程紧接第一个、speaker_raw 跨工程不撞号。
"""

from __future__ import annotations

import asyncio
import json
import struct
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src import merge
from src.pipeline.errors import InvalidRequest, ProjectNotFound
from src.storage import db, repo_projects, repo_speakers, repo_utterances
from src.storage.files import ProjectFiles
from src.util.ids import new_id


def _silent_wav(path: Path, seconds: float) -> None:
    """写一个 16k/mono/s16 的静音 wav（拼接结果时长可预期）。"""

    n = int(16000 * seconds)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<" + "h" * n, *([0] * n)))


def _make_project(settings: Any, name: str, seconds: float) -> str:
    """造一个已完成转写的工程：静音源音频 + N 句逐字稿（2 个说话人）。

    句子时间轴从 500ms 起（模拟「转写前的静音不搬进新时间轴」），每句 1s 无缝相接；
    奇数句 manual（已确认、corrected），偶数句 candidate（待确认）。返回 pid。
    """

    pid = new_id()
    pf = ProjectFiles(settings.projects_dir, pid)
    pf.ensure()
    _silent_wav(pf.source_path("wav"), seconds)
    repo_projects.create_project(
        pid=pid, name=name, source_path=f"{pid}/source.wav",
        source_kind="audio", source_ext="wav",
        size_bytes=pf.source_path("wav").stat().st_size,
        duration_ms=int(seconds * 1000), sample_rate=16000, channels=1,
    )
    n_utt = int(seconds)
    rows = []
    for i in range(n_utt):
        raw = (i % 2) + 1
        manual = i % 2 == 0
        rows.append(repo_utterances.UttRow(
            id=new_id(), project_id=pid, seq=i,
            start_ms=500 + i * 1000, end_ms=500 + (i + 1) * 1000,
            text=f"{name}第{i}句。",
            words=[{"w": f"{name}第{i}句。", "s": 500 + i * 1000, "e": 500 + (i + 1) * 1000}],
            speaker_raw=raw,
            speaker_id=None, match_state="manual" if manual else "candidate",
            confidence=None, candidates=[],
            seg_path=None, seg_dur_ms=1000, quality=0.9, enrollable=True,
            corrected=manual, embedding=None,
        ))
    repo_utterances.bulk_upsert(rows)
    repo_projects.set_status(pid, "completed_need_review")
    return pid


def _merge(settings: Any, ids: list[str]) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(merge.merge_projects(settings, ids))
    finally:
        loop.close()


@pytest.fixture
def two(tmp_db: Path, test_settings: Any) -> dict[str, Any]:
    """上午会（2 句）+ 下午会（3 句）。"""

    pa = _make_project(test_settings, "上午会", 2.0)
    pb = _make_project(test_settings, "下午会", 3.0)
    return {"settings": test_settings, "a": pa, "b": pb}


def test_merge_timeline_and_numbering(two: dict[str, Any]) -> None:
    """seq 全局连续、时间轴平移后首尾相接、词级时间同步、speaker_raw 不撞号。"""

    out = _merge(two["settings"], [two["a"], two["b"]])
    pid = out["project_id"]

    utts = repo_utterances.all_by_project(pid)
    assert len(utts) == 5 == out["utterance_count"]
    assert [u.seq for u in utts] == list(range(5))
    # 第一个工程 origin=500 → 首句归零；段长 = 2500-500 = 2000ms
    assert utts[0].start_ms == 0 and utts[1].end_ms == 2000
    # 第二个工程紧接：origin=500，delta=2000-500=1500 → 首句 2000..3000
    assert utts[2].start_ms == 2000 and utts[4].end_ms == 5000
    # 词级时间轴同步平移
    for u in utts:
        w = u.words[0]
        assert w["s"] == u.start_ms and w["e"] == u.end_ms
    # speaker_raw 跨工程重排：2+2 = 4 个不同组号
    assert len({u.speaker_raw for u in utts}) == 4


def test_merge_preserves_decisions_and_sources(two: dict[str, Any]) -> None:
    """认名结论原样带走；**源工程一句都不能少**（id 必须换新，否则被 REPLACE 搬走）。"""

    before_a = repo_utterances.all_by_project(two["a"])
    before_b = repo_utterances.all_by_project(two["b"])
    out = _merge(two["settings"], [two["a"], two["b"]])

    utts = repo_utterances.all_by_project(out["project_id"])
    assert sum(1 for u in utts if u.match_state == "manual") == 3   # 上午1 + 下午2
    assert sum(1 for u in utts if u.corrected) == 3
    assert [u.text for u in utts] == [u.text for u in before_a] + [u.text for u in before_b]
    # 新句 id 与源不重叠（重叠 = INSERT OR REPLACE 把源行搬走的信号）
    src_ids = {u.id for u in before_a} | {u.id for u in before_b}
    assert not src_ids & {u.id for u in utts}
    # 源工程原封不动
    assert len(repo_utterances.all_by_project(two["a"])) == len(before_a)
    assert len(repo_utterances.all_by_project(two["b"])) == len(before_b)

    row = repo_projects.get_project(out["project_id"])
    assert row is not None and row.name == "上午会"          # 名字取第一个
    assert row.status == "completed_need_review"              # 有 candidate → 待确认
    assert row.duration_ms >= 4900                            # 2s+3s 拼接（ffmpeg 舍入容忍）


def test_merge_artifacts_and_audit(two: dict[str, Any]) -> None:
    """transcript/meta/stage_1..8 落盘；peaks 不预生成；审计留痕。"""

    out = _merge(two["settings"], [two["a"], two["b"]])
    pf = ProjectFiles(two["settings"].projects_dir, out["project_id"])
    assert pf.source_path("wav").exists()
    assert pf.transcript.exists() and pf.meta.exists()
    assert not pf.peaks.exists()
    tj = json.loads(pf.transcript.read_text(encoding="utf-8"))
    assert len(tj["utterances"]) == 5 and tj["utterances"][0]["seq"] == 0
    meta = json.loads(pf.meta.read_text(encoding="utf-8"))
    assert meta["kind"] == "merged-project" and len(meta["sources"]) == 2
    for stage in range(1, 9):
        assert pf.stage_file(stage).exists()
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='project_merge'", ()) == 1


def test_merge_copies_samples_as_revoked(two: dict[str, Any]) -> None:
    """样本拷贝到新工程但 revoked：档案统计数字原样、源样本不被撤销。"""

    sid = new_id()
    emb = np.zeros(192, dtype=np.float32)
    emb[0] = 1.0
    repo_speakers.create_speaker(
        sid=sid, name="张三", center=emb, color="#3b82f6", model_version="campplus",
    )
    utt_a = repo_utterances.all_by_project(two["a"])[0]
    assert repo_speakers.add_sample(
        sample_id=new_id(), speaker_id=sid, embedding=emb, duration_ms=1000,
        project_id=two["a"], utterance_id=utt_a.id, quality=0.9, snr=20.0,
        source="auto_enroll", scene="meeting",
    )
    assert repo_speakers.get_speaker(sid).sample_count == 1  # type: ignore[union-attr]

    out = _merge(two["settings"], [two["a"], two["b"]])

    after = repo_speakers.get_speaker(sid)
    assert after is not None and after.sample_count == 1, "revoked 拷贝不得计入统计"
    samples = repo_speakers.list_samples(sid, include_revoked=True)
    copied = [s for s in samples if s.project_id == out["project_id"]]
    assert len(copied) == 1 and copied[0].revoked, "新工程里的样本必须是 revoked 留档"
    # 拷贝的 utterance_id 指向**新工程的新句**（试听才能从合并时间轴切片）
    new_uids = {u.id for u in repo_utterances.all_by_project(out["project_id"])}
    assert copied[0].utterance_id in new_uids
    src = [s for s in samples if s.project_id == two["a"] and not s.revoked]
    assert len(src) == 1, "源工程样本不得被撤销"


@pytest.mark.parametrize("bad", ["only_one", "duplicate", "missing", "empty"])
def test_merge_validation_errors(two: dict[str, Any], bad: str) -> None:
    """校验不过 → 明确报错，整体失败一个不合，不留半截工程。"""

    if bad == "only_one":
        with pytest.raises(InvalidRequest):
            _merge(two["settings"], [two["a"]])
    elif bad == "duplicate":
        with pytest.raises(InvalidRequest):
            _merge(two["settings"], [two["a"], two["a"]])
    elif bad == "missing":
        with pytest.raises(ProjectNotFound):
            _merge(two["settings"], [two["a"], "no-such-project-id-000000000000"])
    else:
        empty_pid = new_id()
        repo_projects.create_project(
            pid=empty_pid, name="空壳", source_path="", source_kind="empty", source_ext="",
        )
        with pytest.raises(InvalidRequest):
            _merge(two["settings"], [two["a"], empty_pid])
    # 库里只剩两个源工程（+ empty 用例自己造的空壳）
    ids = {r.id for r in repo_projects.list_projects(limit=100)}
    assert two["a"] in ids and two["b"] in ids
    assert len(ids) == (3 if bad == "empty" else 2)


def test_merge_api_endpoint(two: dict[str, Any]) -> None:
    """HTTP 层：POST /api/projects/merge → 200 + 完整工程视图；参数不合法 → 400。"""

    from fastapi.testclient import TestClient

    from src.api.app import create_app

    with TestClient(create_app(two["settings"])) as c:
        r = c.post("/api/projects/merge", json={"project_ids": [two["a"], two["b"]]})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["merged_count"] == 2 and data["utterance_count"] == 5
        assert data["project"]["name"] == "上午会"
        r2 = c.post("/api/projects/merge", json={"project_ids": [two["a"]]})
        assert r2.status_code == 400, "app 把入参校验统一转成 400 信封（见 app.py 处理器）"
        assert r2.json()["ok"] is False
