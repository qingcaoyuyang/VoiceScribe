"""会议逐字稿 → Viking 云端索引的离线闭环。

HTTP 全部由 httpx.MockTransport 截获，TOS 由内存假客户端替代；测试不访问真实火山。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.cloud import viking_client
from src.config import Settings
from src.constants import MatchState, TaskKind
from src.knowledge import runner as index_runner
from src.storage import db, repo_knowledge_index, repo_projects, repo_utterances
from src.storage.repo_utterances import UttRow

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
API_KEY = "viking-index-secret"


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key="test-key-123456",
        tos_ak="AKLTtest123456",
        tos_sk="test-sk-123456",
        tos_bucket="test-bucket",
    )


def _utt(uid: str, seq: int, text: str, start_ms: int) -> UttRow:
    return UttRow(
        id=uid,
        project_id="idx-project",
        seq=seq,
        start_ms=start_ms,
        end_ms=start_ms + 4_000,
        text=text,
        words=[],
        speaker_raw=1,
        speaker_id=None,
        match_state=MatchState.MANUAL.value,
        confidence=None,
        candidates=[],
        seg_path=None,
        seg_dur_ms=4_000,
        quality=0.9,
        enrollable=True,
        corrected=False,
        embedding=None,
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    db.close_thread_connection()
    db.init_db(tmp_path / "voicescribe.db")
    repo_projects.create_project(
        pid="idx-project",
        name="索引闭环会议",
        source_path="idx-project/source.wav",
        source_kind="audio",
        source_ext="wav",
        duration_ms=10 * 60_000,
    )
    repo_utterances.bulk_upsert([
        _utt("idx-u1", 0, "九月上线新产品，目标提升三成。", 0),
        _utt("idx-u2", 1, "预算由绝味公司下周提交财务复核。", 5_000),
    ])
    repo_projects.set_status("idx-project", "completed_named")
    with TestClient(create_app(_settings(tmp_path))) as api:
        yield api
    viking_client.set_transport(None)
    db.close_thread_connection()


def _save_config(api: TestClient) -> None:
    response = api.put("/api/knowledge/config", json={
        "api_key": API_KEY,
        "collection_name": "voicescribe_knowledge",
        "project": "default",
        "region": "cn-beijing",
        "endpoint": "api-knowledgebase.mlp.cn-beijing.volces.com",
        "semantic_enabled": True,
        "rerank_enabled": True,
    })
    assert response.status_code == 200, response.text


def test_document_contains_local_locators_and_hash_tracks_edits(
    client: TestClient,
) -> None:
    markdown1, hash1 = index_runner.build_markdown("idx-project")
    assert "# 索引闭环会议" in markdown1
    assert "[U:idx-u1]" in markdown1
    assert "[U:idx-u2]" in markdown1
    assert "[00:00:00-00:00:04]" in markdown1
    assert "说话人1" in markdown1
    markdown2, hash2 = index_runner.build_markdown("idx-project")
    assert markdown1 == markdown2
    assert hash1 == hash2

    repo_utterances.update_utt("idx-u2", text="预算改为本周提交。")
    markdown3, hash3 = index_runner.build_markdown("idx-project")
    assert "预算改为本周提交" in markdown3
    assert hash3 != hash1


def test_failed_refresh_keeps_previous_active_document(client: TestClient) -> None:
    collection = "voicescribe_knowledge"
    first = repo_knowledge_index.begin_attempt(
        project_id="idx-project",
        collection_name=collection,
        content_hash="hash-v1",
        doc_id="vs-old",
        generation=1,
    )
    assert first.status == "queued"
    repo_knowledge_index.activate(
        project_id="idx-project",
        collection_name=collection,
        doc_id="vs-old",
        generation=1,
        content_hash="hash-v1",
    )

    repo_knowledge_index.begin_attempt(
        project_id="idx-project",
        collection_name=collection,
        content_hash="hash-v2",
        doc_id="vs-new",
        generation=2,
    )
    repo_knowledge_index.mark_failed("idx-project", "vs-new", "cloud parse failed")

    state = repo_knowledge_index.get_state("idx-project")
    assert state is not None
    assert state.status == "failed"
    assert state.active_doc_id == "vs-old"
    active = repo_knowledge_index.active_docs(["idx-project"])
    assert [(item["active_doc_id"], item["content_hash"]) for item in active] == [
        ("vs-old", "hash-v1")
    ]


def test_index_status_and_sync_run_as_global_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save_config(client)
    initial = client.get("/api/knowledge/index/status")
    assert initial.status_code == 200, initial.text
    before = initial.json()["data"]
    assert before["local_total"] == 1
    assert before["not_indexed"] == 1
    assert before["indexed"] == 0

    uploaded: dict[str, str] = {}
    deleted: list[str] = []

    class FakeTos:
        def __init__(self, _settings: Settings) -> None:
            pass

        async def upload(self, local: Path, key: str, **_kwargs: Any) -> int:
            uploaded["key"] = key
            uploaded["text"] = local.read_text(encoding="utf-8")
            return len(uploaded["text"].encode())

        async def presign_async(self, _key: str, ttl_sec: int | None = None) -> str:
            assert ttl_sec and ttl_sec >= 600
            return "https://tos.example.test/signed-index.md"

        async def delete(self, key: str) -> bool:
            deleted.append(key)
            return True

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == viking_client.DOC_ADD_PATH:
            body = json.loads(request.content)
            assert body["collection_name"] == "voicescribe_knowledge"
            assert body["doc_id"].startswith("vs_")
            assert body["doc_type"] == "markdown"
            assert body["add_type"] == "url"
            assert body["url"].startswith("https://")
            return httpx.Response(200, json={
                "code": 0, "message": "success", "request_id": "req-add",
            })
        if request.url.path == viking_client.DOC_INFO_PATH:
            body = json.loads(request.content)
            assert body["doc_id"].startswith("vs_")
            return httpx.Response(200, json={
                "code": 0,
                "request_id": "req-info",
                "data": {
                    "doc_id": body["doc_id"],
                    "status": {"process_status": 0, "status": "success"},
                    "token_usage": {"embedding_token_usage": {"total_tokens": 24}},
                },
            })
        return httpx.Response(404, json={"code": 1000003, "message": "unexpected"})

    monkeypatch.setattr(index_runner, "TosClient", FakeTos)
    viking_client.set_transport(httpx.MockTransport(handler))

    not_confirmed = client.post("/api/knowledge/index/sync", json={
        "scope": "project",
        "project_ids": ["idx-project"],
        "confirm": False,
    })
    assert not_confirmed.status_code == 400
    assert "确认" in not_confirmed.json()["message"]

    response = client.post("/api/knowledge/index/sync", json={
        "scope": "project",
        "project_ids": ["idx-project"],
        "confirm": True,
    })
    assert response.status_code == 200, response.text
    queued = response.json()["data"]
    assert queued["queued"] == 1
    task_id = queued["tasks"][0]["task_id"]

    deadline = time.time() + 8
    while time.time() < deadline:
        task = client.get(f"/api/tasks/{task_id}").json()["data"]
        if task["status"] != "running":
            break
        time.sleep(0.05)
    assert task["status"] == "succeeded", task
    assert task["kind"] == TaskKind.KNOWLEDGE_INDEX.value
    assert task["progress"] == pytest.approx(1.0)

    after = client.get("/api/knowledge/index/status").json()["data"]
    assert after["indexed"] == 1
    assert after["not_indexed"] == 0
    assert after["items"][0]["active_doc_id"].startswith("vs_")
    assert "[U:idx-u1]" in uploaded["text"]
    assert uploaded["key"].startswith("knowledge/")
    assert deleted

    # 内容未变化的再次同步不重复上传；重新生成才强制新版本。
    skipped = client.post("/api/knowledge/index/sync", json={
        "scope": "project",
        "project_ids": ["idx-project"],
        "confirm": True,
    }).json()["data"]
    assert skipped["queued"] == 0
    assert skipped["skipped"][0]["reason"] == "already_indexed"


def test_viking_document_protocol_and_doc_filter_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured[request.url.path] = body
        if request.url.path == viking_client.DOC_ADD_PATH:
            return httpx.Response(200, json={"code": 0, "request_id": "add"})
        if request.url.path == viking_client.DOC_INFO_PATH:
            return httpx.Response(200, json={
                "code": 0,
                "request_id": "info",
                "data": {"doc_id": body["doc_id"], "status": {"process_status": 2}},
            })
        if request.url.path == viking_client.DOC_DELETE_PATH:
            return httpx.Response(200, json={"code": 0, "request_id": "delete"})
        if request.url.path == viking_client.SEARCH_PATH:
            return httpx.Response(200, json={
                "code": 0,
                "request_id": "search",
                "data": {"token_usage": {}, "result_list": []},
            })
        return httpx.Response(404)

    viking_client.set_transport(httpx.MockTransport(handler))
    import asyncio

    async def run() -> None:
        await viking_client.add_document(
            api_key=API_KEY,
            collection_name="voicescribe_knowledge",
            doc_id="vs_doc_1",
            doc_name="会议",
            url="https://signed.example/doc.md",
            project="default",
        )
        status = await viking_client.get_document_info(
            api_key=API_KEY,
            collection_name="voicescribe_knowledge",
            doc_id="vs_doc_1",
            project="default",
        )
        assert status.pending and status.process_status == 2
        await viking_client.delete_document(
            api_key=API_KEY,
            collection_name="voicescribe_knowledge",
            doc_id="vs_doc_1",
            project="default",
        )
        await viking_client.search_knowledge(
            api_key=API_KEY,
            collection_name="voicescribe_knowledge",
            project="default",
            query="预算",
            doc_ids=["vs_doc_1"],
            rerank=False,
        )

    asyncio.run(run())
    assert captured[viking_client.DOC_ADD_PATH]["doc_id"] == "vs_doc_1"
    assert captured[viking_client.DOC_INFO_PATH]["return_token_usage"] is True
    assert captured[viking_client.DOC_DELETE_PATH]["doc_id"] == "vs_doc_1"
    assert captured[viking_client.SEARCH_PATH]["query_param"]["doc_filter"] == {
        "op": "must", "field": "doc_id", "conds": ["vs_doc_1"],
    }
