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
from src.storage import (
    db,
    repo_knowledge_index,
    repo_llm,
    repo_projects,
    repo_utterances,
)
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
    project: str = "",
    region: str = "",
    endpoint: str = "",
    semantic: bool = True,
) -> dict:
    response = api.put("/api/knowledge/config", json={
        "api_key": api_key,
        "ak": ak,
        "sk": sk,
        "collection_name": collection,
        "project": project,
        "region": region,
        "endpoint": endpoint,
        "semantic_enabled": semantic,
        "rerank_enabled": True,
    })
    return _data(response)


def test_config_is_encrypted_masked_and_blank_fields_preserve_secrets(
    client: TestClient,
) -> None:
    initial = _data(client.get("/api/knowledge/config"))
    assert initial["configured"] is False
    assert initial["collection_name"] == ""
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


def test_viking_help_redirects_are_allowlisted(client: TestClient) -> None:
    redirected = client.get("/api/help/viking/api-key", follow_redirects=False)
    assert redirected.status_code == 307
    assert redirected.headers["location"].startswith(
        "https://console.volcengine.com/vikingdb/knowledge/"
    )
    unknown = client.get("/api/help/viking/open-redirect", follow_redirects=False)
    assert unknown.status_code == 400
    assert unknown.json()["error_code"] == "INVALID_REQUEST"


def test_collection_name_is_not_hard_coded_and_aksk_can_stage_setup(
    client: TestClient,
) -> None:
    """先列库再填 Key 是合法流程；库名必须来自用户选择，而不是固定默认值。"""

    no_credentials = client.put("/api/knowledge/config", json={
        "collection_name": "",
        "api_key": None,
        "ak": None,
        "sk": None,
    })
    assert no_credentials.status_code == 400

    staged = _data(client.put("/api/knowledge/config", json={
        "collection_name": "",
        "api_key": None,
        "ak": AK,
        "sk": SK,
        "project": "",
        "semantic_enabled": True,
        "rerank_enabled": True,
    }))
    assert staged["configured"] is False
    assert staged["has_management_credentials"] is True
    assert staged["collection_name"] == ""
    assert staged["connection_status"] == "not_configured"

    viking_client.set_transport(httpx.MockTransport(
        lambda _request: httpx.Response(200, json={
            "code": 0,
            "data": {"collection_list": [{
                "collection_name": "actual_team_knowledge",
                "description": "用户实际选择的知识库",
                "project": "default",
            }]},
        })
    ))
    listed = _data(client.post("/api/knowledge/config/list-bases"))
    assert listed["items"][0]["collection_name"] == "actual_team_knowledge"

    selected = _data(client.put("/api/knowledge/config", json={
        "collection_name": "actual_team_knowledge",
        "api_key": None,
        "ak": None,
        "sk": None,
        "project": "default",
        "semantic_enabled": True,
        "rerank_enabled": True,
    }))
    assert selected["collection_name"] == "actual_team_knowledge"
    assert selected["has_management_credentials"] is True
    assert selected["configured"] is False
    assert selected["connection_status"] == "not_configured"

    missing_collection = client.put("/api/knowledge/config", json={
        "collection_name": "",
        "api_key": "replacement-key-789",
        "ak": None,
        "sk": None,
    })
    assert missing_collection.status_code == 400
    assert "真实知识库名称" in missing_collection.json()["message"]


def test_management_auth_failure_is_not_reported_as_an_api_key_error(
    client: TestClient,
) -> None:
    _data(client.put("/api/knowledge/config", json={
        "collection_name": "",
        "api_key": None,
        "ak": AK,
        "sk": SK,
        "project": "",
        "semantic_enabled": True,
        "rerank_enabled": True,
    }))
    viking_client.set_transport(httpx.MockTransport(
        lambda _request: httpx.Response(400, json={
            "code": 1000001,
            "message": "signature auth failed",
            "request_id": "req-list-auth",
        })
    ))

    failed = client.post("/api/knowledge/config/list-bases")
    assert failed.status_code == 401
    body = failed.json()
    assert body["error_code"] == "KNOWLEDGE_AUTH_FAILED"
    assert "AK/SK" in body["message"]
    assert "Viking 知识库 API Key" not in body["message"]
    assert body["detail"]["provider_code"] == "1000001"
    assert body["detail"]["http_status"] == 400


def test_connection_test_records_success_and_auth_failure(
    client: TestClient,
) -> None:
    _save(client, project="proj-knowledge")
    state = {"auth_ok": True}
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == viking_client.SEARCH_PATH
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        captured.update(json.loads(request.content))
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
    assert captured["project"] == "proj-knowledge"
    row = db.query_one(
        "SELECT connection_status,last_tested_at,last_error_code "
        "FROM knowledge_connector_config WHERE id=1"
    )
    assert row is not None
    assert row["connection_status"] == "connected"
    assert row["last_tested_at"]
    assert row["last_error_code"] == ""

    # 管理面 AK/SK 只影响列库，不应把已验证的语义检索连接打回“待测试”。
    with_management = _save(
        client,
        api_key=None,
        ak=AK,
        sk=SK,
        project="proj-knowledge",
    )
    assert with_management["connection_status"] == "connected"
    assert with_management["has_management_credentials"] is True

    state["auth_ok"] = False
    failed = client.post("/api/knowledge/config/test")
    assert failed.status_code == 401
    assert failed.json()["error_code"] == "KNOWLEDGE_AUTH_FAILED"
    assert "Viking 知识库 API Key" in failed.json()["message"]
    assert "方舟推理 Key" in failed.json()["message"]
    assert failed.json()["detail"]["provider_code"] == "1000001"
    assert failed.json()["detail"]["http_status"] == 401
    assert failed.json()["detail"]["request_id"] == "req-denied"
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


def test_api_key_discovers_bound_project_and_retries_search(
    client: TestClient,
) -> None:
    """用户只填 Key/库名时，自动从 Key 可见库补齐 project，避免 1000001。"""

    _save(client)
    bound_project = "volcengine_standalone_project_test_platform_"
    search_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        if request.url.path == viking_client.LIST_PATH:
            return httpx.Response(200, json={
                "code": 0,
                "request_id": "req-discover",
                "data": {"collection_list": [{
                    "collection_name": "voicescribe_knowledge",
                    "resource_id": "kb-test-resource",
                    "project": bound_project,
                    "description": "for voicescribe",
                }]},
            })
        assert request.url.path == viking_client.SEARCH_PATH
        payload = json.loads(request.content)
        search_payloads.append(payload)
        if payload.get("project") != bound_project:
            return httpx.Response(400, json={
                "code": 1000001,
                "message": "api key auth failed",
                "request_id": "req-project",
            })
        return httpx.Response(200, json={
            "code": 0,
            "request_id": "req-project-ok",
            "data": {"result_list": []},
        })

    viking_client.set_transport(httpx.MockTransport(handler))
    result = _data(client.post("/api/knowledge/config/test"))
    assert result["connection_status"] == "connected"
    assert result["auto_discovered_project"] == bound_project
    assert result["project"] == bound_project
    assert search_payloads == [{
        "name": "voicescribe_knowledge",
        "query": "VoiceScribe 连接测试",
        "limit": 1,
        "pre_processing": {"return_token_usage": True},
        "post_processing": {
            "rerank_switch": False,
            "rerank_model": "base-multilingual-rerank",
            "retrieve_count": 1,
            "chunk_group": False,
        },
        "project": bound_project,
    }]
    row = db.query_one("SELECT project FROM knowledge_connector_config WHERE id=1")
    assert row is not None
    assert row["project"] == bound_project


def test_api_key_discovery_lists_bound_collection(client: TestClient) -> None:
    _save(client)
    viking_client.set_transport(httpx.MockTransport(
        lambda request: httpx.Response(200, json={
            "code": 0,
            "request_id": "req-discover-only",
            "data": {"collection_list": [{
                "collection_name": "voicescribe_knowledge",
                "project": "project-from-key",
                "description": "bound collection",
            }]},
        }) if request.url.path == viking_client.LIST_PATH else httpx.Response(404)
    ))
    found = _data(client.post("/api/knowledge/config/discover"))
    assert found["total"] == 1
    assert found["items"][0]["collection_name"] == "voicescribe_knowledge"
    assert found["items"][0]["project"] == "project-from-key"


def test_region_and_endpoint_are_configurable(client: TestClient) -> None:
    configured = _save(
        client,
        region="cn-shanghai",
        endpoint="api-knowledgebase.mlp.cn-shanghai.volces.com",
    )
    assert configured["region"] == "cn-shanghai"
    assert configured["endpoint"] == "api-knowledgebase.mlp.cn-shanghai.volces.com"
    assert configured["connection_status"] == "untested"

    invalid = client.put("/api/knowledge/config", json={
        "api_key": None,
        "collection_name": "voicescribe_knowledge",
        "region": "cn-shanghai",
        "endpoint": "https://example.com/steal",
    })
    assert invalid.status_code == 400
    assert invalid.json()["error_code"] == "INVALID_REQUEST"


def test_management_credentials_load_signed_collection_list(
    client: TestClient,
) -> None:
    _save(client)
    no_management = client.post("/api/knowledge/config/list-bases")
    assert no_management.status_code == 400
    assert no_management.json()["error_code"] == "KNOWLEDGE_NOT_CONFIGURED"
    assert "不能枚举" in no_management.json()["message"]

    configured = _save(client, api_key=None, ak=AK, sk=SK, project="proj-knowledge")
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
    assert json.loads(body) == {"brief": True, "project": "proj-knowledge"}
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


def _mark_active_index(
    *, doc_id: str = "doc-42", content_hash: str = "indexed-hash"
) -> None:
    repo_knowledge_index.begin_attempt(
        project_id="knowledge-project",
        collection_name="voicescribe_knowledge",
        content_hash=content_hash,
        doc_id=doc_id,
        generation=1,
    )
    repo_knowledge_index.activate(
        project_id="knowledge-project",
        collection_name="voicescribe_knowledge",
        doc_id=doc_id,
        generation=1,
        content_hash=content_hash,
    )


def test_semantic_failure_degrades_to_local_evidence(client: TestClient) -> None:
    _project_and_utterances()
    _mark_active_index()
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


def test_semantic_hits_map_back_to_local_transcript(
    client: TestClient,
) -> None:
    _project_and_utterances()
    _mark_active_index()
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
                    "content": (
                        "[U:kq1][00:00:00-00:00:04][说话人1] "
                        "会议决定在九月上线新产品"
                    ),
                    "rerank_score": 0.91,
                    "point_id": "v-point-1",
                    "chunk_title": "交付复盘",
                    "doc_info": {"doc_id": "doc-42", "doc_name": "供应链月会"},
                }],
            },
        })
    ))
    llm_client.set_transport(_chat_answer(
        "会议决定在九月上线新产品 [V1]", "V1", "九月上线新产品"
    ))

    result = _data(client.post("/api/knowledge/ask", json={
        "question": "产品发布窗口是哪天？",
        "project_ids": ["knowledge-project"],
        "confirm": True,
    }))
    assert result["refused"] is False
    assert result["retrieval"]["semantic"]["status"] == "used"
    citation = next(item for item in result["citations"] if item["evidence_id"] == "V1")
    assert citation["source_kind"] == "viking"
    assert citation["project_id"] == "knowledge-project"
    assert citation["utterance_id"] == "kq1"
    assert citation["doc_name"] == "供应链月会"
    assert citation["chunk_title"] == "交付复盘"
