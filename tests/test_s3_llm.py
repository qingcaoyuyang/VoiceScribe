"""S3 内容增值（《05》§4 T-121~T-133）契约测试。

《05》§10.4 的四条专项里有两条落在这里，都是「不许被后续改动破坏」的门禁：
  * H12：每一次 chat() 都必须落一条 llm_calls，且记录里不含 Authorization / 明文 Key；
  * 防幻觉：越界或无引用的结论必须被丢弃并告警，owner 不在花名册必须置空。
另两条：加密往返在 CryptoTest，迁移幂等在 test_migrations.py。

全部离线 —— HTTP 层用 httpx.MockTransport 顶掉，不打云端、不花钱。
golden_copy 用例前会重指全局 db（同模块里 tmp_db 用例会把它切到临时库）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import re
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import numpy
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import Settings
from src.constants import EMBED_DIM, STAGE_NOTES, TaskKind
from src.llm import client as llm_client
from src.llm import prompts, registry
from src.notes import runner as notes_runner
from src.pipeline.errors import LlmBadJson, LlmError, LlmTimeout, ProviderNotFound
from src.pipeline.events import EventBus
from src.pipeline.orchestrator import TaskContext
from src.storage import db, repo_llm, repo_projects, repo_utterances
from src.storage.files import ProjectFiles
from src.util.crypto import CryptoError, SecretBox
from src.util.docxwriter import make_docx
from src.util.ids import new_id

API_KEY_PLAINTEXT = "sk-ark-0123456789abcdef"
GOOD_JSON: dict[str, Any] = {
    "summary": "本次会议就产能爬坡达成一致",
    "topics": [{"title": "产能爬坡", "points": [{"text": "9 月切换到新产线", "cites": [1]}]}],
    "decisions": [{"text": "9 月起切换产线", "cites": [1]}],
    "actions": [{"item": "输出排期表", "owner": "", "due": "下周五", "cites": [1]}],
}


# ---------------- 通用小工具 ----------------


def _chat_body(text: str, *, p: int = 100, c: int = 50) -> dict[str, Any]:
    """OpenAI 兼容协议的响应体（方舟 / DeepSeek / 本地 Ollama 的 /v1 都是这个形状）。"""

    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c},
    }


def _provider(settings: Settings, **over: Any) -> repo_llm.ProviderRow:
    base: dict[str, Any] = {
        "name": "测试-方舟", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1", "model": "doubao-seed-1-6",
        "api_key_enc": registry.encrypt_key(settings, API_KEY_PLAINTEXT),
        "price_in": 0.8, "price_out": 2.0, "is_default": 1,
    }
    base.update(over)
    return repo_llm.create_provider(**base)


def _call(pid: str | None, *, cost: float = 0.0, tokens: int = 0, status: str = "ok") -> str:
    return repo_llm.record_call(
        provider_id="prov", provider_name="P", model="m", purpose="chat", project_id=pid,
        request_json="{}", status=status, cost_yuan=cost, total_tokens=tokens,
    )


def api_settings(api: TestClient) -> Settings:
    """从已启动的 app 里取实际 Settings（避免用例自己拼一份对不上的）。"""

    return api.app.state.vs.settings  # type: ignore[attr-defined]


@pytest.fixture
def llm_transport() -> Iterator[Callable[[Any], httpx.Response]]:
    """把 LLM 客户端的 HTTP 层换成 mock：代码路径（含落库）完全不变，只是不发真网络。"""

    def use(handler: Any) -> None:
        llm_client.set_transport(httpx.MockTransport(handler))

    yield use
    llm_client.set_transport(None)


# ---------------- T-121 / T-161：加密 ----------------


def test_crypto_roundtrip_text_and_bytes(tmp_path: Path) -> None:
    """TC-131 / §10.4-3：明文不进密文，文本与二进制两条路径都逐位往返一致。"""

    box = SecretBox(tmp_path, use_keychain=False)
    blob = box.encrypt(API_KEY_PLAINTEXT)
    assert API_KEY_PLAINTEXT.encode() not in blob
    assert box.decrypt(blob) == API_KEY_PLAINTEXT

    payload = numpy.arange(EMBED_DIM, dtype=numpy.float32).tobytes()
    enc = box.encrypt_bytes(payload)
    assert payload not in enc
    assert box.decrypt_bytes(enc) == payload


def test_crypto_rejects_wrong_key_and_truncated_blob(tmp_path: Path) -> None:
    a = SecretBox(tmp_path / "a", use_keychain=False)
    b = SecretBox(tmp_path / "b", use_keychain=False)
    with pytest.raises(CryptoError):
        b.decrypt(a.encrypt("hello"))
    with pytest.raises(CryptoError):
        a.decrypt(b"short")
    with pytest.raises(CryptoError):
        a.decrypt_bytes(b"short")


def test_keyfile_is_private_and_reused(tmp_path: Path) -> None:
    """T-161：主密钥落 data/.keyfile 时权限必须是 600，且同目录复用同一把。"""

    path = tmp_path / ".keyfile"
    first = SecretBox(tmp_path, use_keychain=False)
    first.encrypt("x")
    assert path.is_file()
    assert (path.stat().st_mode & 0o777) == 0o600
    again = SecretBox(tmp_path, use_keychain=False)
    assert again.key() == first.key()
    assert again.decrypt(first.encrypt("y")) == "y"


# ---------------- T-131：docx（不引 python-docx）----------------


def test_docx_is_a_readable_ooxml_package() -> None:
    body = make_docx([("title", "张总 <月会> & 纪事"), ("h1", "摘要"), ("p", "正文"), ("p", "")])
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= set(z.namelist())
        doc = z.read("word/document.xml").decode("utf-8")
    assert "<w:document" in doc
    assert "张总 &lt;月会&gt; &amp; 纪事" in doc


# ---------------- T-121/T-125/T-133：repo_llm ----------------


def test_only_one_default_provider_survives(tmp_db: Path, test_settings: Settings) -> None:
    a = _provider(test_settings, name="A", is_default=1)
    b = _provider(test_settings, name="B", is_default=1)
    default = repo_llm.get_default_provider()
    assert default is not None and default.id == b.id
    assert repo_llm.get_provider(a.id).is_default == 0  # type: ignore[union-attr]

    repo_llm.update_provider(a.id, is_default=1)
    assert repo_llm.get_provider(b.id).is_default == 0  # type: ignore[union-attr]


def test_deleting_default_promotes_another(tmp_db: Path, test_settings: Settings) -> None:
    a = _provider(test_settings, name="A", is_default=1)
    b = _provider(test_settings, name="B", is_default=0)
    assert repo_llm.delete_provider(a.id) is True
    assert repo_llm.get_provider(b.id).is_default == 1  # type: ignore[union-attr]
    assert repo_llm.delete_provider("nope") is False


def test_trim_calls_keeps_newest_and_spares_connectivity_tests(tmp_db: Path) -> None:
    """TC-141：每工程只留最近 N 条；连通性测试（project_id 为空）不占任何工程配额。"""

    ids = [_call("p1") for _ in range(5)]
    _call(None)
    assert repo_llm.trim_calls("p1", 2) == 3
    left = repo_llm.list_calls(project_id="p1")
    assert [r.id for r in left] == list(reversed(ids[-2:]))   # 新的在前
    assert repo_llm.spend_summary(project_id="p1")["calls"] == 2
    assert repo_llm.spend_summary()["calls"] == 3            # 测试记录仍在
    assert repo_llm.trim_calls("p1", 0) == 0                 # keep<=0 → 不清理


def test_spend_summary_splits_by_project_and_month(tmp_db: Path, test_settings: Settings) -> None:
    """TC-153：能按工程/月度切，失败调用单独计数。"""

    p = _provider(test_settings)
    old = _call("p1", cost=1.5, tokens=1000)
    _call("p1", cost=0.5, tokens=500, status="error")
    _call("p2", cost=2.0, tokens=2000)
    db.execute("UPDATE llm_calls SET created_at=? WHERE id=?",
               (repo_llm.month_start_sec() - 86_400, old))

    assert repo_llm.spend_summary(project_id="p1", since_sec=repo_llm.month_start_sec()) == {
        "calls": 1, "tokens": 500, "cost_yuan": 0.5, "failed": 1,
    }
    month = repo_llm.spend_summary(since_sec=repo_llm.month_start_sec())
    assert month["calls"] == 2 and round(month["cost_yuan"], 4) == 2.5

    from src.llm.cost import compute_cost_yuan

    # 单价口径：元 / 百万 token，输入输出各按自己的价
    assert compute_cost_yuan(prompt_tokens=1_000_000, completion_tokens=500_000,
                             price_in=p.price_in, price_out=p.price_out) == pytest.approx(1.8)


def test_usage_of_understands_both_protocols() -> None:
    from src.llm.cost import usage_of

    assert usage_of({"prompt_tokens": 3, "completion_tokens": 4})["total_tokens"] == 7
    assert usage_of({"prompt_eval_count": 5, "eval_count": 6}) == {
        "prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11,
    }
    assert usage_of(None) == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


# ---------------- H12 门禁：chat() 是唯一出口，且必定留痕 ----------------


def test_every_chat_call_lands_in_llm_calls(
    tmp_db: Path, test_settings: Settings, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    p = _provider(test_settings)
    llm_transport(lambda req: httpx.Response(200, json=_chat_body("OK")))
    res = asyncio.run(llm_client.chat(
        [{"role": "user", "content": "hi"}], settings=test_settings, provider=p, purpose="unit_chat",
    ))

    assert res.text == "OK" and res.call_id
    assert res.usage["total_tokens"] == 150
    rows = repo_llm.list_calls()
    assert len(rows) == 1 and rows[0].purpose == "unit_chat"
    assert rows[0].cost_yuan == pytest.approx(100 / 1e6 * 0.8 + 50 / 1e6 * 2.0)

    detail = repo_llm.get_call(rows[0].id)
    assert detail is not None and detail.response_text == "OK"
    # H12 的另一半：记录里绝不能出现 Authorization / 明文 Key（§4.5）
    assert "Authorization" not in detail.request_json
    assert API_KEY_PLAINTEXT not in detail.request_json
    assert json.loads(detail.request_json)["params"]["max_tokens"] == p.max_tokens


def test_http_error_is_readable_and_recorded(
    tmp_db: Path, test_settings: Settings, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """TC-135：Provider 的原始返回要进错误消息（key 错 / 模型错一眼可辨）并落库。"""

    p = _provider(test_settings)
    llm_transport(lambda req: httpx.Response(401, text='{"error":"invalid api key"}'))
    with pytest.raises(LlmError):
        asyncio.run(llm_client.chat([{"role": "user", "content": "x"}],
                                    settings=test_settings, provider=p))
    row = repo_llm.list_calls()[0]
    assert row.status == "error" and "401" in (row.error or "")


def test_timeout_is_classified_as_timeout(
    tmp_db: Path, test_settings: Settings, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """TC-134：超时与网络错分开报，前者可用「调大超时」解决。"""

    p = _provider(test_settings)

    def boom(req: Any) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow")

    llm_transport(boom)
    with pytest.raises(LlmTimeout):
        asyncio.run(llm_client.chat([{"role": "user", "content": "x"}],
                                    settings=test_settings, provider=p))
    assert repo_llm.list_calls()[0].status == "timeout"


def test_no_provider_configured_says_what_to_do(tmp_db: Path, test_settings: Settings) -> None:
    with pytest.raises(ProviderNotFound) as ei:
        registry.resolve(test_settings)
    assert "设置" in str(ei.value)


def test_extra_headers_survive_broken_json(tmp_db: Path, test_settings: Settings) -> None:
    p = _provider(test_settings, extra_headers="{坏掉的 JSON")
    assert registry.extra_headers(p) == {}
    repo_llm.update_provider(p.id, extra_headers='{"X-Trace": "1"}')
    updated = repo_llm.get_provider(p.id)
    assert updated is not None and registry.extra_headers(updated) == {"X-Trace": "1"}


# ---------------- 防幻觉门禁（T-128 / §4.3 三条规则）----------------


def test_validate_drops_out_of_range_cites_and_blank_unknown_owner() -> None:
    content, warns = prompts.validate({
        "summary": "一句话",
        "topics": [
            {"title": "有要点", "points": [
                {"text": "正常", "cites": [2, 99, 2]},        # 99 越界 → 剔除；重复 → 去重
                {"text": "只有越界引用", "cites": [777]},      # → 丢
                {"text": "压根没引用"},                        # → 丢
            ]},
            {"title": "要点全被丢掉", "points": [{"text": "x"}]},  # 议题失去全部要点 → 整个丢弃
        ],
        "decisions": [{"text": "决议", "cites": [3]}],
        "actions": [{"item": "做事", "owner": "张三", "due": "周五", "cites": [1]}],
    }, {1, 2, 3}, {"李四"})

    assert content["summary"] == "一句话"
    assert [t["title"] for t in content["topics"]] == ["有要点"]
    assert content["topics"][0]["points"] == [{"text": "正常", "cites": [2]}]
    assert content["decisions"] == [{"text": "决议", "cites": [3]}]
    action = content["actions"][0]
    assert action["owner"] == "" and action["owner_unresolved"] is True
    assert action["due"] == "周五"
    assert any("防幻觉规则1" in w for w in warns)
    assert any("张三" in w for w in warns)


def test_parse_json_tolerates_code_fence_but_rejects_prose() -> None:
    fence = chr(96) * 3          # 三个反引号，避免与文档格式打架
    assert prompts.parse_json(fence + 'json\n{"a": 1}\n' + fence) == {"a": 1}
    assert prompts.parse_json('前言 {"a": 2} 后语') == {"a": 2}
    with pytest.raises(LlmBadJson):
        prompts.parse_json("抱歉，我无法生成纪要。")


def test_split_chunks_never_splits_a_sentence() -> None:
    class R:
        def __init__(self, i: int) -> None:
            self.seq = i
            self.text = "字" * 40

    rows = [R(i) for i in range(1, 21)]
    chunks = prompts.split_chunks(rows, 200)
    assert sum(len(c) for c in chunks) == 20
    assert all(chunks)
    assert [r.seq for c in chunks for r in c] == list(range(1, 21))


def test_markdown_renders_cites_and_unresolved_owner() -> None:
    md = prompts.to_markdown({
        "summary": "s",
        "topics": [{"title": "T", "points": [{"text": "p", "cites": [3, 5]}]}],
        "decisions": [], "actions": [{"item": "i", "owner": "", "due": "", "cites": [1]}],
    }, "月会")
    assert "月会 · 会议纪要" in md and "（引用 3、5）" in md
    assert "（未识别负责人）" in md


# ---------------- 纪要作业（T-127/T-128）----------------


@pytest.fixture
def s3_env(golden_copy: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """把全局 db 重指到本模块的 golden 副本（同模块里 tmp_db 用例会把它切走）。"""

    db.close_thread_connection()
    db.init_db(golden_copy["settings"].db_path)
    yield golden_copy
    db.close_thread_connection()


@pytest.fixture
def api(s3_env: dict[str, Any]) -> Iterator[TestClient]:
    with TestClient(create_app(s3_env["settings"])) as c:
        yield c


def _count_purpose(pid: str, purpose: str) -> int:
    return sum(1 for c in repo_llm.list_calls(project_id=pid, limit=500) if c.purpose == purpose)


def _notes_ctx(settings: Settings, pid: str, *,
               chunk_chars: int | None = None) -> tuple[str, TaskContext]:
    """组装一次纪要作业环境：Provider + note + tasks 行 + TaskContext（与编排器同构）。"""

    s = settings if chunk_chars is None else dataclasses.replace(
        settings, notes_chunk_chars=chunk_chars)
    p = _provider(s, name="纪要-方舟")
    note = repo_llm.create_note(project_id=pid, provider_id=p.id,
                                provider_name=p.name, model=p.model)
    tid = new_id()
    repo_projects.create_task(tid=tid, project_id=pid, stage=STAGE_NOTES,
                              kind=TaskKind.NOTES.value, ref_id=note.id)
    ctx = TaskContext(project_id=pid, task_id=tid, settings=s,
                      files=ProjectFiles(s.projects_dir, pid), bus=EventBus())
    return note.id, ctx


def test_notes_runner_ok_writes_note_and_call(s3_env: dict[str, Any],
                                             llm_transport: Callable[[Any], httpx.Response]) -> None:
    """TC-139/TC-142：成稿纪要落库，且生成它的那次调用可回查。"""

    pid = s3_env["pid"]
    s0 = int(repo_utterances.all_by_project(pid)[0].seq)
    body = {**GOOD_JSON,
            "topics": [{"title": "产能爬坡", "points": [{"text": "切新产线", "cites": [s0]}]}],
            "decisions": [{"text": "9 月切换", "cites": [s0]}],
            "actions": [{"item": "输出排期", "owner": "", "due": "", "cites": [s0]}]}
    llm_transport(lambda req: httpx.Response(
        200, json=_chat_body(json.dumps(body, ensure_ascii=False))))

    note_id, ctx = _notes_ctx(s3_env["settings"], pid)
    before = _count_purpose(pid, "notes_minutes")
    out = asyncio.run(notes_runner.run(ctx))

    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "ok"
    assert note.llm_call_id and repo_llm.get_call(note.llm_call_id) is not None
    assert note.provider_name == "纪要-方舟"
    assert "产能爬坡" in (note.markdown or "")
    assert out["calls"] == 1 and out["chunks"] == 0
    assert _count_purpose(pid, "notes_minutes") == before + 1


def test_notes_runner_retries_bad_json_then_fails(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """规则 3：JSON 解析失败带错重试 1 次；两次都坏 → 作业失败但钱照记（可查两次）。"""

    pid = s3_env["pid"]
    llm_transport(lambda req: httpx.Response(200, json=_chat_body("抱歉，我无法生成纪要。")))
    note_id, ctx = _notes_ctx(s3_env["settings"], pid)
    before = _count_purpose(pid, "notes_minutes")

    with pytest.raises(LlmBadJson):
        asyncio.run(notes_runner.run(ctx))

    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "failed"
    assert _count_purpose(pid, "notes_minutes") == before + 2


def test_long_transcript_goes_map_reduce(s3_env: dict[str, Any],
                                        llm_transport: Callable[[Any], httpx.Response]) -> None:
    """TC-145：超长逐字稿走 map → reduce，两次调用都落 llm_calls（费用透明）。"""

    pid = s3_env["pid"]
    s0 = int(repo_utterances.all_by_project(pid)[0].seq)
    partial = json.dumps({"topics": [{"title": "T", "points": [{"text": "p", "cites": [s0]}]}],
                          "decisions": [], "actions": []}, ensure_ascii=False)
    llm_transport(lambda req: httpx.Response(200, json=_chat_body(partial)))

    map_before = _count_purpose(pid, "notes_map")
    red_before = _count_purpose(pid, "notes_reduce")
    note_id, ctx = _notes_ctx(s3_env["settings"], pid, chunk_chars=1000)
    out = asyncio.run(notes_runner.run(ctx))

    assert out["chunks"] >= 2
    assert _count_purpose(pid, "notes_map") == map_before + out["chunks"]
    assert _count_purpose(pid, "notes_reduce") == red_before + 1
    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "ok"


def test_notes_fail_without_transcript(s3_env: dict[str, Any]) -> None:
    """没有逐字稿时明确报错，并留下 failed 记录（不留半截纪要）。"""

    empty = repo_projects.create_project(pid="noteempty0001", name="空工程",
                                        source_path="noteempty0001/source.wav",
                                        source_kind="audio", source_ext="wav", size_bytes=1)
    note = repo_llm.create_note(project_id=empty.id, provider_id="x", provider_name="P", model="m")
    tid = new_id()
    repo_projects.create_task(tid=tid, project_id=empty.id, stage=STAGE_NOTES,
                              kind=TaskKind.NOTES.value, ref_id=note.id)
    ctx = TaskContext(project_id=empty.id, task_id=tid, settings=s3_env["settings"],
                      files=ProjectFiles(s3_env["settings"].projects_dir, empty.id), bus=EventBus())
    with pytest.raises(Exception, match="逐字稿"):
        asyncio.run(notes_runner.run(ctx))
    failed = repo_llm.get_note(note.id)
    assert failed is not None and failed.status == "failed"


def test_post_notes_enqueues_a_notes_task(api: TestClient, s3_env: dict[str, Any],
                                         llm_transport: Callable[[Any], httpx.Response]) -> None:
    """T-127：生成纪要是作业（kind=notes + ref_id），不是同步请求。"""

    llm_transport(lambda req: httpx.Response(
        200, json=_chat_body(json.dumps(GOOD_JSON, ensure_ascii=False))))
    created = api.post("/api/llm/providers", json={
        "name": "方舟", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1", "model": "doubao-seed-1-6",
        "api_key": API_KEY_PLAINTEXT, "is_default": True,
    })
    assert created.status_code == 200

    r = api.post(f"/api/projects/{s3_env['pid']}/notes", json={})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    task = repo_projects.get_task(data["task_id"])
    assert task is not None and task.kind == "notes" and task.ref_id == data["note_id"]


# ---------------- T-123：Provider API（打码 / 测试落记录）----------------


def test_provider_api_never_returns_plaintext_key(api: TestClient) -> None:
    """TC-131/TC-132：GET/PUT 一律回打码值；库里存的是密文。"""

    r = api.post("/api/llm/providers", json={
        "name": "火山方舟", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1/", "model": "doubao-seed-1-6",
        "api_key": API_KEY_PLAINTEXT,
    })
    assert r.status_code == 200, r.text
    pid = r.json()["data"]["id"]
    assert r.json()["data"]["base_url"] == "http://127.0.0.1:9/v1"   # 末尾斜杠已归一
    assert r.json()["data"]["api_key"] == "sk-a***"

    got = api.get(f"/api/llm/providers/{pid}").json()["data"]
    assert got["api_key"] == "sk-a***" and got["has_api_key"] is True
    assert API_KEY_PLAINTEXT not in json.dumps(got)

    stored = db.query_one("SELECT api_key_enc FROM llm_providers WHERE id=?", (pid,))
    assert stored is not None and API_KEY_PLAINTEXT.encode() not in stored["api_key_enc"]
    row = repo_llm.get_provider(pid)
    assert row is not None and registry.api_key(row, api_settings(api)) == API_KEY_PLAINTEXT

    assert api.put(f"/api/llm/providers/{pid}", json={"temperature": 0.9}).json(
    )["data"]["temperature"] == 0.9
    assert api.delete(f"/api/llm/providers/{pid}").json()["data"]["deleted"] == pid
    assert api.get(f"/api/llm/providers/{pid}").status_code >= 400


def test_connectivity_test_lands_in_llm_calls(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """TC-136/TC-138：ping 验连通（含 Ollama 原生协议），且「测试」也留痕。"""

    pid = api.post("/api/llm/providers", json={
        "name": "本机 Ollama", "protocol": "ollama",
        "base_url": "http://127.0.0.1:9", "model": "qwen2.5",
    }).json()["data"]["id"]
    llm_transport(lambda req: httpx.Response(200, json={
        "message": {"role": "assistant", "content": "OK"},
        "prompt_eval_count": 8, "eval_count": 2,
    }))
    r = api.post(f"/api/llm/providers/{pid}/test", json={"mode": "ping"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["latency_ms"] >= 0 and data["sample"].startswith("OK")
    row = repo_llm.get_call(data["call_id"])
    assert row is not None and row.status == "ok"
    assert row.purpose == "connectivity_test" and row.project_id is None
    assert row.total_tokens == 10


def test_json_mode_is_the_real_check(api: TestClient,
                                     llm_transport: Callable[[Any], httpx.Response]) -> None:
    """§4.3：json 模式验结构化输出能力 —— 能聊天但吐不出 JSON 的 Provider 必须被判不合格。"""

    pid = api.post("/api/llm/providers", json={
        "name": "只会聊天的模型", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1", "model": "x",
    }).json()["data"]["id"]

    llm_transport(lambda req: httpx.Response(
        200, json=_chat_body('{"ok": true, "echo": "VoiceScribe"}')))
    good = api.post(f"/api/llm/providers/{pid}/test", json={"mode": "json"})
    assert good.status_code == 200, good.text
    assert good.json()["data"]["parsed"]["ok"] is True

    llm_transport(lambda req: httpx.Response(200, json=_chat_body("好的，我来帮您整理纪要。")))
    bad = api.post(f"/api/llm/providers/{pid}/test", json={"mode": "json"})
    assert bad.status_code >= 400 and "JSON" in bad.text
    # 失败的测试同样落库（不然用户不知道刚才那次测试干了什么）
    latest = repo_llm.list_calls(provider_id=pid, limit=1)
    assert latest and latest[0].status == "error"


# ---------------- T-131/T-132：导出与跨工程检索 ----------------


def _stamps(text: str, sep: str) -> list[int]:
    out: list[int] = []
    for mm in re.finditer(rf"(\d{{2}}):(\d{{2}}):(\d{{2}}){re.escape(sep)}(\d{{3}})", text):
        h, m, sec, ms = (int(x) for x in mm.groups())
        out.append(((h * 60 + m) * 60 + sec) * 1000 + ms)
    return out


def test_subtitle_exports_are_wellformed(api: TestClient, s3_env: dict[str, Any]) -> None:
    """TC-149：srt/vtt 时间轴格式合法且**单调递增**（播放器靠它）。"""

    pid = s3_env["pid"]
    srt = api.get(f"/api/projects/{pid}/export/transcript.srt")
    assert srt.status_code == 200 and ".srt" in srt.headers["content-disposition"]
    assert re.match(r"^1\n\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}\n\S.*\n",
                    srt.text)
    starts = _stamps(srt.text, ",")[::2]
    assert len(starts) == 352 and starts == sorted(starts)

    vtt = api.get(f"/api/projects/{pid}/export/transcript.vtt")
    assert vtt.status_code == 200 and vtt.text.startswith("WEBVTT\n\n")
    assert _stamps(vtt.text, ".")[::2] == starts


def test_docx_exports_are_zip_packages(api: TestClient, s3_env: dict[str, Any]) -> None:
    """TC-150：逐字稿与纪要的 docx 都是能被 Word 打开的最小 OOXML 包。"""

    pid = s3_env["pid"]
    tr = api.get(f"/api/projects/{pid}/export/transcript.docx")
    assert tr.status_code == 200
    with zipfile.ZipFile(io.BytesIO(tr.content)) as z:
        assert "word/document.xml" in z.namelist()

    note = repo_llm.create_note(project_id=pid, provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(note.id, status="ok",
                         content_json=json.dumps(GOOD_JSON, ensure_ascii=False),
                         markdown=prompts.to_markdown(GOOD_JSON, "月会"))
    nd = api.get(f"/api/projects/{pid}/export/notes.docx")
    assert nd.status_code == 200
    assert "纪要" in unquote(nd.headers["content-disposition"])
    with zipfile.ZipFile(io.BytesIO(nd.content)) as z:
        doc = z.read("word/document.xml").decode("utf-8")
    assert "产能爬坡" in doc and "9 月切换到新产线" in doc


def test_notes_read_patch_delete(api: TestClient, s3_env: dict[str, Any]) -> None:
    """T-129：纪要可读、可改；改了 content 就重渲染 markdown（不出现两份真相）。"""

    pid = s3_env["pid"]
    note = repo_llm.create_note(project_id=pid, provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(note.id, status="ok", content_json="{}", markdown="旧")

    r = api.patch(f"/api/notes/{note.id}", json={"content": {
        "summary": "改过的一句话", "topics": [], "decisions": [], "actions": [],
    }})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["content"]["summary"] == "改过的一句话"
    assert "改过的一句话" in r.json()["data"]["markdown"]

    listed = api.get(f"/api/projects/{pid}/notes").json()["data"]
    assert any(n["id"] == note.id for n in listed["items"])
    assert api.get(f"/api/notes/{note.id}").status_code == 200
    assert api.delete(f"/api/notes/{note.id}").status_code == 200
    assert api.delete(f"/api/notes/{note.id}").status_code >= 400


def test_search_across_projects_and_empty_query(api: TestClient, s3_env: dict[str, Any]) -> None:
    """TC-151/TC-152：跨工程命中带工程名与时间点；空词/无命中返回空而不是报错。"""

    pid = s3_env["pid"]
    needle = repo_utterances.all_by_project(pid)[3].text.strip()[:6]
    r = api.get("/api/search", params={"q": needle})
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["total"] >= 1 and data["items"][0]["project_id"] == pid
    hit = data["items"][0]["hits"][0]
    assert {"id", "seq", "text", "start_ms", "end_ms", "speaker"} <= set(hit)
    assert "月会" in data["items"][0]["project_name"]

    assert api.get("/api/search", params={"q": ""}).json()["data"]["total"] == 0
    assert api.get("/api/search", params={"q": "绝不存在的字符串zzz"}).json()["data"]["items"] == []
