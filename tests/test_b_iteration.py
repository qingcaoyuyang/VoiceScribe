"""B 迭代（检索、章节、引用问答、实体、样本治理、全局任务坞）离线回归。"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.chapters import prompts as chapter_prompts
from src.chapters import runner as chapter_runner
from src.config import Settings
from src.constants import EMBED_DIM, MatchState, TaskKind, TaskStatus
from src.llm import client as llm_client
from src.pipeline.errors import LlmBadJson
from src.storage import (
    db,
    repo_chapters,
    repo_knowledge,
    repo_llm,
    repo_projects,
    repo_speakers,
    repo_utterances,
)
from src.storage.repo_utterances import UttRow

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key="test-key-123456",
        tos_ak="AKLTtest123456",
        tos_sk="test-sk-123456",
        tos_bucket="test-bucket",
    )


def _project(pid: str = "b-project") -> None:
    repo_projects.create_project(
        pid=pid, name="B 迭代测试会议",
        source_path=f"{pid}/source.wav", source_kind="audio", source_ext="wav",
        duration_ms=10 * 60_000,
    )


def _utt(
    uid: str, seq: int, text: str, start_ms: int, *,
    pid: str = "b-project", speaker_raw: int = 1,
) -> UttRow:
    return UttRow(
        id=uid, project_id=pid, seq=seq, start_ms=start_ms, end_ms=start_ms + 4_000,
        text=text, words=[], speaker_raw=speaker_raw, speaker_id=None,
        match_state=MatchState.NEW.value, confidence=None, candidates=[],
        seg_path=None, seg_dur_ms=4_000, quality=0.9, enrollable=True,
        corrected=False, embedding=None,
    )


@pytest.fixture
def clean_db(tmp_path: Path) -> Iterator[Path]:
    db.close_thread_connection()
    repo_speakers.set_secret_box(None, required=False)
    db.init_db(tmp_path / "voicescribe.db")
    try:
        yield tmp_path / "voicescribe.db"
    finally:
        repo_speakers.set_secret_box(None, required=False)
        db.close_thread_connection()
        llm_client.set_transport(None)


def test_fts5_triggers_keep_search_index_in_sync(clean_db: Path) -> None:
    _project()
    repo_utterances.bulk_upsert([
        _utt("u1", 0, "会议决定九月上线新产品", 0),
        _utt("u2", 1, "预算控制在三十万元以内", 5_000),
    ])

    hits = repo_utterances.search_text("九月上线")
    assert [r["id"] for r in hits] == ["u1"]
    assert repo_utterances.search_text("九月", project_id="b-project")
    assert not repo_utterances.search_text("九月", project_id="other")

    repo_utterances.update_utt("u1", text="会议改到十一月上线新产品")
    assert not repo_utterances.search_text("九月上线")
    assert [r["id"] for r in repo_utterances.search_text("十一月上线")] == ["u1"]

    repo_projects.delete_project("b-project", hard=True)
    assert not repo_utterances.search_text("十一月上线")


def test_active_tasks_endpoint_lists_cross_project_progress(
    clean_db: Path, tmp_path: Path
) -> None:
    _project()
    with TestClient(create_app(_settings(tmp_path))) as api:
        running = repo_projects.create_task(
            tid="task-running", project_id="b-project", kind=TaskKind.TRANSLATION,
            stage=104, stage_label="逐句翻译",
        )
        repo_projects.update_task(running.id, progress=0.62)
        failed = repo_projects.create_task(
            tid="task-failed", project_id="b-project", kind=TaskKind.NOTES,
            stage=101, stage_label="生成纪要",
        )
        repo_projects.finish_task(
            failed.id, TaskStatus.FAILED,
            error_code="LLM_TIMEOUT", error="模型超时",
        )

        r = api.get("/api/tasks/active")
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["running"] == 1
        by_kind = {item["kind"]: item for item in data["items"]}
        assert by_kind["translation"]["progress"] == pytest.approx(0.62)
        assert by_kind["translation"]["project_name"] == "B 迭代测试会议"
        assert by_kind["translation"]["kind_label"] == "双语翻译"
        assert by_kind["translation"]["execution_state"] == "running"
        assert by_kind["notes"]["status"] == "failed"
        assert by_kind["notes"]["error"] == "模型超时"

        # 统一任务坞必须是一份可回看的历史，而不是成功后 12 秒就消失。
        old = repo_projects.create_task(
            tid="task-old-chapters", project_id="b-project", kind=TaskKind.CHAPTERS,
            stage=105, stage_label="整理章节",
        )
        repo_projects.finish_task(old.id, TaskStatus.SUCCEEDED)
        old_ts = int(time.time()) - 3_600
        repo_projects.update_task(
            old.id, started_at=old_ts - 120, finished_at=old_ts, progress=1.0
        )
        history = api.get("/api/tasks/active").json()["data"]["items"]
        old_view = next(item for item in history if item["id"] == old.id)
        assert old_view["status"] == "succeeded"
        assert old_view["kind"] == "chapters"
        assert old_view["kind_label"] == "整理章节"


def test_chapters_are_generated_editable_and_index_entities(
    clean_db: Path, tmp_path: Path
) -> None:
    _project()
    repo_utterances.bulk_upsert([
        _utt("c1", 0, "会议开始，今天讨论产能爬坡和交付计划", 0),
        _utt("c2", 1, "因此决定九月切换到新产线，目标是提升百分之三十", 5_000),
        _utt("c3", 2, "休息之后进入预算议题，绝味公司申请三十万元", 120_000),
        _utt("c4", 3, "结论是下周提交正式预算表，再由财务复核", 126_000),
    ])
    repo_projects.set_status("b-project", "completed_named")
    repo_llm.create_provider(
        name="章节测试模型", protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1", model="mock", is_default=1,
    )
    with TestClient(create_app(_settings(tmp_path))) as api:
        llm_client.set_transport(_mock_chat(json.dumps({
            "chapters": [
                {
                    "start_seq": 0, "title": "产能爬坡与交付计划",
                    "summary": "确认九月切换产线并提升产能。",
                    "points": ["九月切换新产线", "目标提升百分之三十"],
                },
                {
                    "start_seq": 2, "title": "预算申请与复核",
                    "summary": "明确预算金额和后续复核动作。",
                    "points": ["申请三十万元", "下周提交预算表"],
                },
            ],
        }, ensure_ascii=False)))
        estimate = api.get("/api/projects/b-project/chapters/estimate")
        assert estimate.status_code == 200, estimate.text
        assert estimate.json()["data"]["readiness"]["can_generate"] is True

        r = api.post(
            "/api/projects/b-project/chapters/generate",
            json={"confirm": True},
        )
        assert r.status_code == 200, r.text
        task_id = r.json()["data"]["task_id"]
        deadline = time.time() + 5
        task = {}
        while time.time() < deadline:
            task = api.get(f"/api/tasks/{task_id}").json()["data"]
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task["status"] == "succeeded", task
        assert task_id not in api.get("/api/health").json()["queue"]["running"].values()

        listed = api.get("/api/projects/b-project/chapters")
        assert listed.status_code == 200, listed.text
        items = listed.json()["data"]["items"]
        assert len(items) == 2
        assert items[0]["start_utterance_id"] == "c1"
        assert items[0]["summary"]
        assert items[0]["points"] == ["九月切换新产线", "目标提升百分之三十"]
        assert items[1]["end_seq"] == 3
        assert items[1]["start_utterance_id"] == "c3"

        patch = api.patch(
            f"/api/projects/b-project/chapters/{items[0]['id']}",
            json={
                "title": "产能与交付",
                "summary": "确认九月切换产线",
                "points": ["确认切换时间", "补充交付里程碑"],
            },
        )
        assert patch.status_code == 200
        assert patch.json()["data"]["title"] == "产能与交付"
        assert patch.json()["data"]["points"] == ["确认切换时间", "补充交付里程碑"]

        entities = api.get("/api/knowledge/entities", params={"project_id": "b-project"})
        assert entities.status_code == 200, entities.text
        names = {item["name"] for item in entities.json()["data"]["items"]}
        assert any("绝味公司" in name for name in names)
        assert any("三十万元" in name for name in names)

        # 首次打开知识库走的是「全部工程」，也必须能查询；旧 SQL 在这里会因
        # 未 JOIN mention 表而报 no such column: ue.utterance_id。
        all_entities = api.get("/api/knowledge/entities")
        assert all_entities.status_code == 200, all_entities.text
        assert any(
            "绝味公司" in item["name"]
            for item in all_entities.json()["data"]["items"]
        )


def test_chapters_require_a_completed_or_finalized_project(
    clean_db: Path, tmp_path: Path
) -> None:
    _project()
    repo_utterances.bulk_upsert([
        _utt("u1", 0, "还有一句说话人没有确认", 0),
    ])
    repo_projects.set_status("b-project", "completed_need_review")
    with TestClient(create_app(_settings(tmp_path))) as api:
        listed = api.get("/api/projects/b-project/chapters")
        assert listed.status_code == 200, listed.text
        readiness = listed.json()["data"]["readiness"]
        assert readiness["can_generate"] is False
        assert "待确认" in readiness["reason"]

        rejected = api.post(
            "/api/projects/b-project/chapters/generate",
            json={"confirm": True},
        )
        assert rejected.status_code == 400
        assert "待确认" in rejected.json()["message"]


def test_chapter_materialization_covers_every_sentence(
    clean_db: Path,
) -> None:
    """模型漏开场时本地补齐；seq 有缺号时也按真实句子位置连续覆盖。"""

    rows = [
        _utt("m1", 10, "开场介绍今天的会议目标", 0),
        _utt("m2", 11, "先讨论产能问题", 5_000),
        _utt("m3", 20, "结论是九月切换产线", 10_000),
        _utt("m4", 21, "最后确认预算和交付时间", 15_000),
    ]
    got = chapter_runner._materialize([
        {
            "start_seq": 20, "title": "预算与交付",
            "summary": "确认预算和交付时间。",
            "points": ["确认预算", "确认交付时间"],
        },
    ], rows)
    assert [item["start_seq"] for item in got] == [10, 20]
    assert [item["end_seq"] for item in got] == [11, 21]
    assert got[0]["start_utterance_id"] == "m1"
    assert got[1]["start_utterance_id"] == "m3"


def test_relation_graph_has_typed_evidence_backed_edges(
    clean_db: Path, tmp_path: Path
) -> None:
    """FEAT-19：图谱同时表达同句强关系与同章弱关系，且每条边带证据。"""

    _project()
    repo_utterances.bulk_upsert([
        _utt("g1", 0, "绝味公司今天讨论九月预算", 0, speaker_raw=1),
        _utt("g2", 1, "下周提交三十万元预算表", 5_000, speaker_raw=2),
    ])
    repo_chapters.replace_chapters("b-project", [{
        "start_seq": 0,
        "end_seq": 1,
        "title": "预算与交付",
        "summary": "确认预算金额与提交时间。",
        "points": ["确认预算", "下周提交"],
        "start_ms": 0,
        "end_ms": 9_000,
        "start_utterance_id": "g1",
    }], method="test-graph")
    indexed = repo_knowledge.rebuild_project("b-project")
    assert indexed["mentions"] >= 6

    with TestClient(create_app(_settings(tmp_path))) as api:
        r = api.get("/api/knowledge/graph", params={"project_id": "b-project"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["stats"]["entities"] >= 6
        assert data["stats"]["relations"] >= 3
        by_name = {node["name"]: node for node in data["nodes"]}
        assert by_name["说话人1"]["kind"] == "person"
        assert by_name["预算与交付"]["kind"] == "topic"
        assert by_name["预算与交付"]["chapter_count"] == 1

        same_sentence = [
            edge for edge in data["edges"] if edge["scope"] == "same_sentence"
        ]
        same_chapter = [
            edge for edge in data["edges"] if edge["scope"] == "same_chapter"
        ]
        assert same_sentence and same_chapter
        assert any(edge["evidence"].get("utterance_id") for edge in same_sentence)
        assert any(edge["evidence"].get("chapter_title") for edge in same_chapter)
        assert any(edge["sentence_count"] > 0 for edge in same_sentence)

        filtered = api.get(
            "/api/knowledge/graph",
            params={"project_id": "b-project", "q": "绝味"},
        )
        assert filtered.status_code == 200, filtered.text
        filtered_names = {
            node["name"] for node in filtered.json()["data"]["nodes"]
        }
        assert "绝味公司" in filtered_names
        assert all("绝味" in name for name in filtered_names)


def test_chapter_failure_keeps_existing_chapters(
    clean_db: Path, tmp_path: Path
) -> None:
    """模型输出连续失败时只让任务失败，不能删除上一次成功生成的章节。"""

    from src.storage import repo_chapters

    _project()
    repo_utterances.bulk_upsert([
        _utt("f1", 0, "开场确认今天讨论交付和预算", 0),
        _utt("f2", 1, "决定下周提交预算表", 5_000),
    ])
    repo_projects.set_status("b-project", "completed_named")
    repo_chapters.replace_chapters("b-project", [{
        "start_seq": 0,
        "end_seq": 1,
        "title": "上一版章节",
        "summary": "保留这次成功生成的结果。",
        "points": ["保留旧结果", "失败不删除"],
        "start_ms": 0,
        "end_ms": 9_000,
        "start_utterance_id": "f1",
    }], method="test-old")
    repo_llm.create_provider(
        name="章节失败测试模型", protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1", model="mock", is_default=1,
    )
    with TestClient(create_app(_settings(tmp_path))) as api:
        llm_client.set_transport(_mock_chat('{"chapters":[]}'))
        r = api.post(
            "/api/projects/b-project/chapters/generate",
            json={"confirm": True},
        )
        assert r.status_code == 200, r.text
        task_id = r.json()["data"]["task_id"]
        deadline = time.time() + 5
        task = {}
        while time.time() < deadline:
            task = api.get(f"/api/tasks/{task_id}").json()["data"]
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task["status"] == "failed", task
        assert task["error_code"] == "CHAPTERS_FAILED"

        listed = api.get("/api/projects/b-project/chapters").json()["data"]["items"]
        assert len(listed) == 1
        assert listed[0]["title"] == "上一版章节"


def test_chapter_prompt_rejects_invented_sequences_and_thin_sections() -> None:
    with pytest.raises(LlmBadJson, match="可用章节"):
        chapter_prompts.parse_chapters(json.dumps({
            "chapters": [{
                "start_seq": 999,
                "title": "不存在的章节",
                "summary": "不应通过",
                "points": ["假事项一", "假事项二"],
            }],
        }, ensure_ascii=False), {0, 1, 2})
    with pytest.raises(LlmBadJson, match="可用章节"):
        chapter_prompts.parse_chapters(json.dumps({
            "chapters": [{
                "start_seq": 0,
                "title": "只有一条明细",
                "summary": "不应通过",
                "points": ["单独一条"],
            }],
        }, ensure_ascii=False), {0, 1, 2})


def _mock_chat(text: str) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
        })
    return httpx.MockTransport(handler)


def test_knowledge_ask_accepts_only_verifiable_citations(
    clean_db: Path, tmp_path: Path
) -> None:
    _project()
    repo_utterances.bulk_upsert([
        _utt("q1", 0, "会议决定在九月上线新产品，负责人下周提交排期", 0),
        _utt("q2", 1, "预算控制在三十万元以内", 5_000),
    ])
    repo_llm.create_provider(
        name="离线测试模型", protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1", model="mock", is_default=1,
    )
    with TestClient(create_app(_settings(tmp_path))) as api:
        llm_client.set_transport(_mock_chat(json.dumps({
            "answer": "会议决定九月上线新产品 [E1]",
            "citations": [{"evidence_id": "E1", "quote": "九月上线新产品"}],
        }, ensure_ascii=False)))
        r = api.post("/api/knowledge/ask", json={
            "question": "会议什么时候上线新产品？", "confirm": True,
        })
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["refused"] is False
        assert data["answer"].startswith("会议决定")
        assert data["citations"][0]["utterance_id"] == "q1"
        assert data["citations"][0]["quote"] == "九月上线新产品"
        purpose = db.scalar(
            "SELECT purpose FROM llm_calls WHERE id=?", (data["call_id"],)
        )
        assert purpose == "knowledge_qa"

        llm_client.set_transport(_mock_chat(json.dumps({
            "answer": "这是没有依据的回答 [E1]",
            "citations": [{"evidence_id": "E1", "quote": "原文里没有这句话"}],
        }, ensure_ascii=False)))
        bad = api.post("/api/knowledge/ask", json={
            "question": "会议什么时候上线新产品？", "confirm": True,
        })
        assert bad.status_code == 200
        assert bad.json()["data"]["refused"] is True
        assert bad.json()["data"]["reason"] == "INVALID_CITATIONS"

    before = int(db.scalar("SELECT COUNT(*) FROM llm_calls", (), 0))
    with TestClient(create_app(_settings(tmp_path))) as api:
        no_evidence = api.post("/api/knowledge/ask", json={
            "question": "量子卫星的推进剂配方是什么？", "confirm": True,
        })
        assert no_evidence.status_code == 200
        assert no_evidence.json()["data"]["refused"] is True
        assert no_evidence.json()["data"]["reason"] == "NO_EVIDENCE"
    assert int(db.scalar("SELECT COUNT(*) FROM llm_calls", (), 0)) == before


def _unit(seed: int) -> np.ndarray:
    vec = np.zeros(EMBED_DIM, dtype=np.float32)
    vec[seed % EMBED_DIM] = 1.0
    return vec


def test_sample_governance_revokes_restores_and_rebuilds_center(
    clean_db: Path, tmp_path: Path
) -> None:
    _project()
    repo_speakers.create_speaker(
        sid="spk-b", name="样本治理", center=_unit(1), color="#2563eb",
        model_version="test",
    )
    for idx, seed in enumerate((1, 2, 3), 1):
        assert repo_speakers.add_sample(
            sample_id=f"sm-{idx}", speaker_id="spk-b", embedding=_unit(seed),
            duration_ms=4_000, quality=0.9 if idx != 3 else 0.2,
            snr=18.0 if idx != 3 else 4.0, source="auto_enroll", scene="会议",
        )
    with TestClient(create_app(_settings(tmp_path))) as api:
        listed = api.get("/api/speakers/spk-b/samples?include_revoked=true")
        assert listed.status_code == 200, listed.text
        data = listed.json()["data"]
        assert data["active"] == 3
        assert any(item["anomaly"] for item in data["items"])

        r = api.patch("/api/speakers/spk-b/samples/sm-3", json={"revoked": True})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["active_samples"] == 2
        assert r.json()["data"]["center_version"] >= 2

        r = api.patch("/api/speakers/spk-b/samples/sm-3", json={"revoked": False})
        assert r.status_code == 200
        assert r.json()["data"]["active_samples"] == 3

        for sid in ("sm-1", "sm-2"):
            assert api.patch(
                f"/api/speakers/spk-b/samples/{sid}", json={"revoked": True}
            ).status_code == 200
        last = api.patch("/api/speakers/spk-b/samples/sm-3", json={"revoked": True})
        assert last.status_code == 400
