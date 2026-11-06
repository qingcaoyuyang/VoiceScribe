"""待生成中心：纪要与画像候选的只读推导契约。

这一层只回答“有哪些值得生成”，绝不创建 note/profile/task/llm_call。
真正的付费仍由用户点“确认生成”后调用既有单条接口完成。
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import Settings
from src.constants import EMBED_DIM, MatchState, TaskKind
from src.pending_generation import pending_generation
from src.pipeline.events import EventBus
from src.pipeline.orchestrator import TaskContext, TaskOrchestrator
from src.profile import sync as profile_sync
from src.storage import db, repo_llm, repo_profiles, repo_projects, repo_speakers, repo_utterances
from src.storage.files import ProjectFiles
from src.util.ids import new_id


class _FakeOrch:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def enqueue(self, project_id: str, **kw: Any) -> str:
        self.calls.append({"project_id": project_id, **kw})
        return "task-" + str(len(self.calls))


class _FakeState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.orchestrator = _FakeOrch()


def _project(name: str, status: str) -> repo_projects.ProjectRow:
    pid = new_id()
    row = repo_projects.create_project(
        pid=pid,
        name=name,
        source_path=pid + "/source.wav",
        source_kind="audio",
        source_ext="wav",
        size_bytes=1,
        duration_ms=60_000,
    )
    repo_projects.set_status(pid, status)
    return row


def _utterances(pid: str, sid: str, count: int, *, start_seq: int = 0) -> None:
    rows = [
        repo_utterances.UttRow(
            id=new_id(),
            project_id=pid,
            seq=start_seq + i,
            start_ms=i * 10_000,
            end_ms=(i + 1) * 10_000,
            text="这是一段用于画像汇总的确认发言，内容足够长。",
            words=[],
            speaker_raw=1,
            speaker_id=sid,
            match_state=MatchState.AUTO.value,
            confidence=0.9,
            candidates=[],
            seg_path=None,
            seg_dur_ms=10_000,
            quality=0.9,
            enrollable=True,
            corrected=False,
            embedding=None,
        )
        for i in range(count)
    ]
    repo_utterances.bulk_upsert(rows)


@pytest.fixture
def pending_env(tmp_db: Any, test_settings: Settings) -> Iterator[dict[str, Any]]:
    db.close_thread_connection()
    db.init_db(tmp_db)
    repo_speakers.set_secret_box(None, required=False)
    p1 = _project("项目甲", "completed_named")
    p2 = _project("项目乙", "finalized")
    p3 = _project("项目丙", "completed_need_review")
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid,
        name="张三",
        center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#3B82F6",
        model_version="test",
    )
    empty_sid = new_id()
    repo_speakers.create_speaker(
        sid=empty_sid,
        name="无稳定语料",
        center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#64748B",
        model_version="test",
    )
    _utterances(p1.id, sid, 12)
    _utterances(p2.id, sid, 12)
    _utterances(p3.id, sid, 1)
    provider = repo_llm.create_provider(
        name="测试模型",
        protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1",
        model="test-model",
        price_in=1.0,
        price_out=2.0,
        is_default=1,
    )
    yield {
        "settings": test_settings,
        "p1": p1.id,
        "p2": p2.id,
        "p3": p3.id,
        "sid": sid,
        "empty_sid": empty_sid,
        "provider": provider.id,
    }
    repo_speakers.set_secret_box(None, required=False)
    db.close_thread_connection()


def _counts() -> dict[str, int]:
    return {
        "notes": int(db.scalar("SELECT COUNT(*) FROM notes", (), 0) or 0),
        "profiles": int(db.scalar("SELECT COUNT(*) FROM speaker_profiles", (), 0) or 0),
        "tasks": int(db.scalar("SELECT COUNT(*) FROM tasks", (), 0) or 0),
        "calls": int(db.scalar("SELECT COUNT(*) FROM llm_calls", (), 0) or 0),
    }


def test_pending_endpoint_is_read_only_and_lists_project_sources(
    pending_env: dict[str, Any],
) -> None:
    """候选按现有数据实时推导：稳定的会议 + 语料够的画像；一次读不写任何付费表。"""

    before = _counts()
    with TestClient(create_app(pending_env["settings"])) as api:
        response = api.get("/api/tasks/pending")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert _counts() == before

    notes = [item for item in data["items"] if item["kind"] == TaskKind.NOTES.value]
    assert {item["project_id"] for item in notes} == {pending_env["p1"], pending_env["p2"]}
    assert data["summary"]["notes"] == 2

    profiles = [item for item in data["items"] if item["kind"] == TaskKind.PROFILE.value]
    assert len(profiles) == 1
    profile = profiles[0]
    assert profile["speaker_id"] == pending_env["sid"]
    assert all(item["source_projects"] for item in profiles), "没有稳定来源的画像不应进入待生成"
    assert pending_env["empty_sid"] not in {item["speaker_id"] for item in profiles}
    assert {src["project_id"] for src in profile["source_projects"]} == {
        pending_env["p1"], pending_env["p2"],
    }
    by_project = {src["project_id"]: src for src in profile["source_projects"]}
    assert by_project[pending_env["p1"]]["sentences"] == 12
    assert by_project[pending_env["p2"]]["sentences"] == 12
    assert pending_env["p3"] not in by_project, "待确认工程不能提前进入画像来源"
    assert profile["eligible"] is True
    assert data["provider"]["name"] == "测试模型"
    assert data["summary"]["priced"] is True
    assert data["summary"]["unpriced"] == 0
    assert data["summary"]["est_cost_max_yuan"] >= data["summary"]["est_cost_yuan"] > 0


def test_pending_cancel_hides_until_new_evidence_and_never_deletes_business_data(
    pending_env: dict[str, Any],
) -> None:
    """取消只记住当前候选指纹；新增确认语料后同一任务会自动重新出现。"""

    before = _counts()
    with TestClient(create_app(pending_env["settings"])) as api:
        data = api.get("/api/tasks/pending").json()["data"]
        note = next(
            item for item in data["items"]
            if item["kind"] == TaskKind.NOTES.value and item["project_id"] == pending_env["p1"]
        )
        cancelled = api.post(
            "/api/tasks/pending/cancel",
            json={"keys": [note["key"]], "all": False},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["data"] == {"cancelled": 1, "remaining": 2}

        visible = api.get("/api/tasks/pending").json()["data"]
        note_keys = {
            item["key"] for item in visible["items"] if item["kind"] == TaskKind.NOTES.value
        }
        assert note["key"] not in note_keys

        _utterances(pending_env["p1"], pending_env["sid"], 1, start_seq=12)
        reopened = api.get("/api/tasks/pending").json()["data"]
        note_keys = {
            item["key"] for item in reopened["items"] if item["kind"] == TaskKind.NOTES.value
        }
        assert note["key"] in note_keys

        all_cancelled = api.post(
            "/api/tasks/pending/cancel", json={"all": True, "keys": []}
        )
        assert all_cancelled.status_code == 200, all_cancelled.text
        assert all_cancelled.json()["data"]["remaining"] == 0
    assert _counts() == before


def test_pending_cancel_rejects_empty_target(pending_env: dict[str, Any]) -> None:
    with TestClient(create_app(pending_env["settings"])) as api:
        response = api.post("/api/tasks/pending/cancel", json={"keys": [], "all": False})
    assert response.status_code == 400
    assert "至少选择一个" in response.json()["message"]


def test_pending_never_shows_profile_that_cannot_meet_the_corpus_threshold(
    pending_env: dict[str, Any],
) -> None:
    """语料不足的画像不进入待生成：它不是可执行待办，只会制造无效打扰。"""

    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid,
        name="语料不足的人",
        center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#64748B",
        model_version="test",
    )
    _utterances(pending_env["p1"], sid, 7)

    data = pending_generation(pending_env["settings"])
    profiles = [item for item in data["items"] if item["kind"] == TaskKind.PROFILE.value]
    assert sid not in {item["speaker_id"] for item in profiles}
    assert data["summary"]["profiles"] == 1
    assert all(item["eligible"] for item in profiles)


def test_new_projects_extend_one_profile_candidate_instead_of_creating_duplicates(
    pending_env: dict[str, Any],
) -> None:
    """同一人的新工程只扩充原画像任务的来源，不再生成第二条画像任务。"""

    p3 = _project("项目丁", "finalized")
    p4 = _project("项目戊", "completed_named")
    repo_profiles.upsert_profile(
        pending_env["sid"],
        status="ok",
        generation=1,
        evidence_json={
            "projects": [
                {"project_id": pending_env["p1"], "sentences": 12,
                 "corpus_ms": 120_000, "chars": 480},
                {"project_id": pending_env["p2"], "sentences": 12,
                 "corpus_ms": 120_000, "chars": 480},
            ],
        },
        content_json={},
    )

    _utterances(p3.id, pending_env["sid"], 12)
    first = pending_generation(pending_env["settings"])
    profiles = [item for item in first["items"] if item["kind"] == TaskKind.PROFILE.value]
    assert len(profiles) == 1
    item = profiles[0]
    key = item["key"]
    assert {src["project_id"] for src in item["source_projects"]} == {
        pending_env["p1"], pending_env["p2"], p3.id,
    }
    assert item["new_project_ids"] == [p3.id]

    _utterances(p4.id, pending_env["sid"], 12)
    second = pending_generation(pending_env["settings"])
    profiles = [item for item in second["items"] if item["kind"] == TaskKind.PROFILE.value]
    assert len(profiles) == 1, "新工程不能给同一个人再建第二条画像任务"
    assert profiles[0]["key"] == key
    assert {src["project_id"] for src in profiles[0]["source_projects"]} == {
        pending_env["p1"], pending_env["p2"], p3.id, p4.id,
    }
    assert set(profiles[0]["new_project_ids"]) == {p3.id, p4.id}


def test_pending_hides_running_jobs_and_marks_no_provider(
    pending_env: dict[str, Any],
) -> None:
    """运行中的项目/画像不重复出现；没有 Provider 时仍展示原因但一律不可生成。"""

    note = repo_llm.create_note(
        project_id=pending_env["p2"],
        version=repo_llm.next_note_version(pending_env["p2"]),
        provider_id=pending_env["provider"],
        provider_name="测试模型",
        model="test-model",
    )
    repo_llm.update_note(note.id, status="pending")
    repo_profiles.upsert_profile(pending_env["sid"], status="running")
    assert repo_llm.delete_provider(pending_env["provider"])

    with TestClient(create_app(pending_env["settings"])) as api:
        data = api.get("/api/tasks/pending").json()["data"]
    notes = [item for item in data["items"] if item["kind"] == TaskKind.NOTES.value]
    assert [item["project_id"] for item in notes] == [pending_env["p1"]]
    assert data["provider"] is None
    assert data["summary"]["eligible"] == 0
    assert all(item["eligible"] is False for item in data["items"])
    assert all("Provider" in item["disabled_reason"] for item in data["items"])


def test_unpriced_provider_is_not_reported_as_free(pending_env: dict[str, Any]) -> None:
    """单价为 0/未填时，汇总必须明确为“无法估算”，不能显示成 ¥0 免费。"""

    repo_llm.update_provider(pending_env["provider"], price_in=0, price_out=0)
    with TestClient(create_app(pending_env["settings"])) as api:
        data = api.get("/api/tasks/pending").json()["data"]
    assert data["summary"]["eligible"] > 0
    assert data["summary"]["priced"] is False
    assert data["summary"]["unpriced"] == data["summary"]["eligible"]
    assert all(
        item["cost"]["priced"] is False
        for item in data["items"]
        if item["eligible"]
    )


def test_auto_switches_do_not_enqueue_paid_profile_jobs(
    pending_env: dict[str, Any],
) -> None:
    """定稿钩子只更新待生成视图，不再调用模型；历史开关开着也不排队。"""

    repo_projects.set_status(pending_env["p1"], "finalized")
    st = _FakeState(
        dataclasses.replace(
            pending_env["settings"], profile_auto_update=True, profile_auto_create=True
        )
    )
    out = asyncio.run(profile_sync.on_project_finalized(st, pending_env["p1"]))
    assert st.orchestrator.calls == []
    assert out["enqueued_count"] == 0
    assert repo_profiles.get_profile(pending_env["sid"]) is None


def test_auto_switches_only_filter_the_pending_view(pending_env: dict[str, Any]) -> None:
    """开关只决定候选是否出现；关闭时也不得改写任何业务或任务表。"""

    settings = dataclasses.replace(
        pending_env["settings"],
        auto_notes=False,
        profile_auto_create=False,
    )
    before = _counts()
    data = pending_generation(settings)
    assert data["items"] == []
    assert data["summary"]["total"] == 0
    assert _counts() == before

    enabled = dataclasses.replace(settings, auto_notes=True, profile_auto_create=True)
    data = pending_generation(enabled)
    assert data["summary"]["notes"] == 2
    assert data["summary"]["profiles"] == 1
    assert _counts() == before


def test_auto_notes_hook_never_creates_paid_jobs(
    pending_env: dict[str, Any],
) -> None:
    """流水线终态只剩“加入待生成”的实时推导，旧自动纪要钩子不得再写 note/task。"""

    tid = new_id()
    repo_projects.create_task(
        tid=tid,
        project_id=pending_env["p1"],
        kind=TaskKind.PIPELINE.value,
    )
    settings = dataclasses.replace(pending_env["settings"], auto_notes=True)
    ctx = TaskContext(
        project_id=pending_env["p1"],
        task_id=tid,
        settings=settings,
        files=ProjectFiles(settings.projects_dir, pending_env["p1"]),
        bus=EventBus(),
    )
    orch = TaskOrchestrator(settings, EventBus(), _FakeState(settings))
    before = _counts()
    asyncio.run(orch._auto_notes(ctx))
    assert _counts() == before
