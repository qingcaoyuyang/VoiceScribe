"""Viking 知识库连接器离线契约。

真实密钥不进入测试。HTTP 全部由 httpx.MockTransport 截获，覆盖：
密文落库/打码回显、连接测试状态、AK/SK 签名列库、失败降级与凭据损坏恢复。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.cloud import viking_client
from src.config import Settings
from src.constants import MatchState
from src.llm import client as llm_client
from src.storage import db, repo_llm, repo_projects, repo_utterances
from src.storage.repo_utterances import UttRow

REPO_ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
API_KEY = "viking-key-secret-123456"
AK = "AKLTknowledge123456"
SK = "knowledge-secret-987654"


def _settings(data_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        model_path=MODEL_PATH,
        speech_api_key="test-key-123456",
        tos_ak="AKLTtest123456",
        tos_sk="test-sk-123456",
        tos_bucket="test-bucket",
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    db.close_thread_connection()
    db.init_db(tmp_path / "voicescribe.db")
    with TestClient(create_app(_settings(tmp_path))) as api:
        yield api
    viking_client.set_transport(None)
    llm_client.set_transport(None)
    db.close_thread_connection()


def _data(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True, body
    return body["data"]


def _save(
    api: TestClient,
    *,
    api_key: str | None = API_KEY,
    ak: str | None = None,
    sk: str | None = None,
    collection: str = "voicescribe_knowledge",
    semantic: bool = True,
) -> dict:
    response = api.put("/api/knowledge/config", json={
        "api_key": api_key,
        "ak": ak,
        "sk": sk,
        "collection_name": collection,
        "project": "",
        "semantic_enabled": semantic,
        "rerank_enabled": True,
    })
    return _data(response)


def test_config_is_encrypted_masked_and_blank_fields_preserve_secrets(
    client: TestClient,
) -> None:
    initial = _data(client.get("/api/knowledge/config"))
    assert initial["configured"] is False
    assert initial["connection_status"] == "not_configured"
    assert initial["has_api_key"] is False

    missing = client.put("/api/knowledge/config", json={
        "collection_name": "voicescribe_knowledge",
    })
    assert missing.status_code == 400
    assert missing.json()["error_code"] == "INVALID_REQUEST"
    assert "API Key" in missing.json()["message"]

    saved = _save(client)
    assert saved["configured"] is True
    assert saved["has_api_key"] is True
    assert saved["api_key_masked"]
    assert API_KEY not in json.dumps(saved, ensure_ascii=False)
    assert saved["capabilities"]["semantic_search"] is True
    assert saved["capabilities"]["load_collections"] is False

    row = db.query_one("SELECT api_key_enc FROM knowledge_connector_config WHERE id=1")
    assert row is not None and row["api_key_enc"]
    assert API_KEY.encode() not in bytes(row["api_key_enc"])

    # 密码框留空 = 保留密文；修改非敏感偏好不要求用户重新输入 Key。
    preserved = _save(client, api_key=None, semantic=False)
    assert preserved["configured"] is True
    assert preserved["semantic_enabled"] is False
    assert API_KEY not in json.dumps(preserved, ensure_ascii=False)
    fresh = _data(client.get("/api/knowledge/config"))
    assert fresh["has_api_key"] is True
    assert API_KEY not in client.get("/api/knowledge/config").text


def test_connection_test_records_success_and_auth_failure(
    client: TestClient,
) -> None:
    _save(client)
    state = {"auth_ok": True}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == viking_client.SEARCH_PATH
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        if state["auth_ok"]:
            return httpx.Response(200, json={
                "code": 0,
                "request_id": "req-ok",
                "data": {
                    "result_list": [{
                        "content": "连接测试命中的知识库切片",
                        "score": 0.88,
                        "point_id": "p1",
                        "doc_info": {"doc_id": "d1", "doc_name": "测试文档"},
                    }],
                    "token_usage": {"embedding_tokens": 5},
                },
            })
        return httpx.Response(401, json={
            "code": 1000001,
            "message": "invalid api key",
            "request_id": "req-denied",
        })

    viking_client.set_transport(httpx.MockTransport(handler))
    first = _data(client.post("/api/knowledge/config/test"))
    assert first["connection_status"] == "connected"
    assert first["hit_count"] == 1
    row = db.query_one(
        "SELECT connection_status,last_tested_at,last_error_code "
        "FROM knowledge_connector_config WHERE id=1"
    )
    assert row is not None
    assert row["connection_status"] == "connected"
    assert row["last_tested_at"]
    assert row["last_error_code"] == ""

    state["auth_ok"] = False
    failed = client.post("/api/knowledge/config/test")
    assert failed.status_code == 401
    assert failed.json()["error_code"] == "KNOWLEDGE_AUTH_FAILED"
    assert "API Key" in failed.json()["message"]
    row = db.query_one(
        "SELECT connection_status,last_error_code "
        "FROM knowledge_connector_config WHERE id=1"
    )
    assert row is not None
    assert row["connection_status"] == "auth_failed"
    assert row["last_error_code"] == "auth_failed"

    # 凭据或目标库变动后，旧测试结果必须失效，不能继续挂着「已连接」。
    changed = _save(client, api_key=None, collection="another_knowledge")
    assert changed["connection_status"] == "untested"
    assert changed["last_tested_at"] is None
    assert changed["last_error_code"] == ""


def test_management_credentials_load_signed_collection_list(
    client: TestClient,
) -> None:
    _save(client)
    no_management = client.post("/api/knowledge/config/list-bases")
    assert no_management.status_code == 400
    assert no_management.json()["error_code"] == "KNOWLEDGE_NOT_CONFIGURED"
    assert "不能枚举" in no_management.json()["message"]

    configured = _save(client, api_key=None, ak=AK, sk=SK)
    assert configured["has_management_credentials"] is True
    assert configured["capabilities"]["load_collections"] is True

    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={
            "code": 0,
            "request_id": "req-list",
            "data": {
                "collection_list": [{
                    "collection_name": "voicescribe_knowledge",
                    "description": "会议知识",
                    "resource_id": "res-1",
                    "project": "default",
                    "version": 3,
                    "data_type": "text",
                }],
            },
        })

    viking_client.set_transport(httpx.MockTransport(handler))
    listed = _data(client.post("/api/knowledge/config/list-bases"))
    assert listed["total"] == 1
    assert listed["items"][0]["collection_name"] == "voicescribe_knowledge"
    body = bytes(captured["body"])
    assert json.loads(body) == {"brief": True}
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["x-content-sha256"] == hashlib.sha256(body).hexdigest()
    assert headers["x-date"].endswith("Z")
    assert headers["authorization"].startswith(f"HMAC-SHA256 Credential={AK}/")
    assert "SignedHeaders=content-type;host;x-content-sha256;x-date" in headers["authorization"]

    # 清除 AK/SK 不能影响库级 API Key；列库能力则应立即消失。
    cleared = _data(client.put("/api/knowledge/config", json={
        "api_key": None,
        "ak": None,
        "sk": None,
        "clear_management_credentials": True,
        "collection_name": "voicescribe_knowledge",
        "project": "",
        "semantic_enabled": True,
        "rerank_enabled": True,
    }))
    assert cleared["configured"] is True
    assert cleared["has_management_credentials"] is False
    assert cleared["capabilities"]["load_collections"] is False


def test_corrupt_ciphertext_is_reported_and_can_be_replaced(
    client: TestClient,
) -> None:
    _save(client)
    db.execute(
        "UPDATE knowledge_connector_config SET api_key_enc=? WHERE id=1",
        (b"not-a-valid-ciphertext",),
    )
    view = _data(client.get("/api/knowledge/config"))
    assert view["configured"] is False
    assert view["has_api_key"] is True
    assert "无法解密" in view["configuration_error"]

    blocked = client.put("/api/knowledge/config", json={
        "api_key": None,
        "collection_name": "voicescribe_knowledge",
    })
    assert blocked.status_code == 400
    assert blocked.json()["error_code"] == "KNOWLEDGE_NOT_CONFIGURED"
    assert "重新填写" in blocked.json()["message"]

    fixed = client.put("/api/knowledge/config", json={
        "api_key": "replacement-key-789",
        "collection_name": "voicescribe_knowledge",
    })
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["data"]["configured"] is True
    assert fixed.json()["data"]["configuration_error"] == ""


def _project_and_utterances() -> None:
    repo_projects.create_project(
        pid="knowledge-project",
        name="知识库问答测试会议",
        source_path="knowledge-project/source.wav",
        source_kind="audio",
        source_ext="wav",
        duration_ms=60_000,
    )
    repo_utterances.bulk_upsert([
        UttRow(
            id="kq1", project_id="knowledge-project", seq=0, start_ms=0, end_ms=4_000,
            text="会议决定在九月上线新产品", words=[], speaker_raw=1, speaker_id=None,
            match_state=MatchState.NEW.value, confidence=None, candidates=[],
            seg_path=None, seg_dur_ms=4_000, quality=0.9, enrollable=True,
            corrected=False, embedding=None,
        ),
    ])


def _chat_answer(answer: str, citation_id: str, quote: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {
                "role": "assistant",
                "content": json.dumps({
                    "answer": answer,
                    "citations": [{"evidence_id": citation_id, "quote": quote}],
                }, ensure_ascii=False),
            }}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
        })
    return httpx.MockTransport(handler)


def test_semantic_failure_degrades_to_local_evidence(client: TestClient) -> None:
    _project_and_utterances()
    repo_llm.create_provider(
        name="离线知识问答模型", protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1", model="mock", is_default=1,
    )
    _save(client)
    viking_client.set_transport(httpx.MockTransport(
        lambda _request: httpx.Response(503, json={
            "code": 1000003,
            "message": "service unavailable",
            "request_id": "req-down",
        })
    ))
    llm_client.set_transport(_chat_answer(
        "会议决定在九月上线新产品 [E1]", "E1", "九月上线新产品"
    ))

    result = _data(client.post("/api/knowledge/ask", json={
        "question": "九月上线什么产品？",
        "project_ids": ["knowledge-project"],
        "confirm": True,
    }))
    assert result["refused"] is False
    assert result["retrieval"]["local_count"] >= 1
    assert result["retrieval"]["semantic"]["status"] == "degraded"
    assert result["retrieval"]["semantic"]["error_code"] == "invalid_request"
    assert result["citations"][0]["source_kind"] == "transcript"


def test_semantic_hits_can_be_cited_without_fake_transcript_links(
    client: TestClient,
) -> None:
    _project_and_utterances()
    repo_llm.create_provider(
        name="离线语义问答模型", protocol="openai_compatible",
        base_url="http://127.0.0.1:9/v1", model="mock", is_default=1,
    )
    _save(client)
    viking_client.set_transport(httpx.MockTransport(
        lambda _request: httpx.Response(200, json={
            "code": 0,
            "request_id": "req-semantic",
            "data": {
                "result_list": [{
                    "content": "知识库记录：九月切换新产线，交付周期缩短两周。",
                    "rerank_score": 0.91,
                    "point_id": "v-point-1",
                    "chunk_title": "交付复盘",
                    "doc_info": {"doc_id": "doc-42", "doc_name": "供应链月会"},
                }],
            },
        })
    ))
    llm_client.set_transport(_chat_answer(
        "知识库记录显示九月切换新产线 [V1]", "V1", "九月切换新产线"
    ))

    result = _data(client.post("/api/knowledge/ask", json={
        "question": "九月产线有什么变化？",
        "project_ids": ["knowledge-project"],
        "confirm": True,
    }))
    assert result["refused"] is False
    assert result["retrieval"]["semantic"]["status"] == "used"
    citation = next(item for item in result["citations"] if item["evidence_id"] == "V1")
    assert citation["source_kind"] == "viking"
    assert citation["project_id"] == ""
    assert citation["utterance_id"] == ""
    assert citation["doc_name"] == "供应链月会"
    assert citation["chunk_title"] == "交付复盘"
