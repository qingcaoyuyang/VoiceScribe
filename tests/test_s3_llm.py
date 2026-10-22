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
from src.util.mdtext import md_to_blocks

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


def test_restore_prefers_bundled_keyfile_over_current_keychain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨机器恢复：包内 .keyfile 是事实源，不能被本机另一套钥匙串密钥覆盖。"""

    from src.util import crypto

    bundled = SecretBox(tmp_path, use_keychain=False)
    expected = bundled.key()
    assert (tmp_path / crypto.KEYFILE_NAME).is_file()

    monkeypatch.setattr(crypto, "_keychain_get", lambda: b"x" * crypto.KEY_LEN)
    crypto.reset_cache()
    restored = crypto.get_box(tmp_path, prefer_file=True)

    assert restored.key() == expected
    assert restored.backend == "file"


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
    """TC-141：每工程只留最近 N 条，且不波及全局调用。"""

    ids = [_call("p1") for _ in range(5)]
    global_id = _call(None)
    assert repo_llm.trim_calls("p1", 2) == 3
    left = repo_llm.list_calls(project_id="p1")
    assert [r.id for r in left] == list(reversed(ids[-2:]))   # 新的在前
    assert repo_llm.spend_summary(project_id="p1")["calls"] == 2
    assert repo_llm.get_call(global_id) is not None
    assert repo_llm.trim_calls("p1", 0) == 0                 # keep<=0 → 不清理


def test_trim_calls_bounds_global_records_too(tmp_db: Path) -> None:
    """TC-141：画像等无工程归属的调用也必须按同一个保留上限裁剪。"""

    global_ids = [_call(None) for _ in range(5)]
    project_id = _call("p1")
    assert repo_llm.trim_calls(None, 2) == 3
    remaining = [c.id for c in repo_llm.list_calls(limit=500) if c.project_id is None]
    assert remaining == list(reversed(global_ids[-2:]))
    assert repo_llm.get_call(project_id) is not None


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


def test_connect_timeout_says_cannot_connect(
    tmp_db: Path, test_settings: Settings, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """连接阶段超时不许写成「超过 N 秒未返回」。

    真实踩过：15 秒连不上被落库成「超过 120 秒未返回」，排查方向被彻底带偏
    （以为模型回得慢去调超时，其实连都没连上）。
    """

    p = _provider(test_settings)

    def boom(req: Any) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow")

    llm_transport(boom)
    with pytest.raises(LlmTimeout) as ei:
        asyncio.run(llm_client.chat([{"role": "user", "content": "x"}],
                                    settings=test_settings, provider=p))
    msg = str(ei.value)
    assert "连不上" in msg and "15" in msg and "120" not in msg
    row = repo_llm.list_calls()[0]
    assert row.status == "timeout" and "ConnectTimeout" in (row.error or "")


def test_read_timeout_reports_the_configured_limit(
    tmp_db: Path, test_settings: Settings, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """读取超时才是「调大超时」能解决的那一类，报文里要带真实上限。"""

    p = _provider(test_settings, timeout_sec=42)

    def boom(req: Any) -> httpx.Response:
        raise httpx.ReadTimeout("too slow")

    llm_transport(boom)
    with pytest.raises(LlmTimeout) as ei:
        asyncio.run(llm_client.chat([{"role": "user", "content": "x"}],
                                    settings=test_settings, provider=p))
    msg = str(ei.value)
    assert "没返回" in msg and "42" in msg and "连不上" not in msg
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


def test_markdown_refusal_and_uncited_conclusions_are_flagged() -> None:
    """拒答不冒充纪要；列表结论无引用时明确告警，越界引用被删除。"""

    assert prompts.looks_like_markdown(
        "# 会议纪要\n\n抱歉，我无法生成这份纪要。"
    ) is False
    assert prompts.looks_like_markdown(
        "# 会议纪要\n\n## 摘要\n本次会议确认了排产计划。\n\n"
        "## 议题\n- 产线切换完成 [12]\n- 交付日期待确认"
    ) is True
    clean, warns = prompts.sanitize_md_cites(
        "# 会议纪要\n\n## 议题\n- 产线切换完成 [12]\n- 交付日期待确认\n- 越界 [999]",
        {12},
    )
    assert "[999]" not in clean and "[12]" in clean
    assert any("1 处" in w for w in warns)
    assert any("没有引用角标" in w for w in warns)
    assert any("引用可定位不等于语义已核实" in w for w in warns)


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
    # 版本号按工程递增：同模块的用例共用一份 golden 副本，写死 v1 会让 notes_vN.md 资产互相覆盖
    note = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                                provider_id=p.id, provider_name=p.name, model=p.model)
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
    before_brief = _count_purpose(pid, "notes_brief")
    out = asyncio.run(notes_runner.run(ctx))

    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "ok"
    assert note.llm_call_id and repo_llm.get_call(note.llm_call_id) is not None
    assert note.provider_name == "纪要-方舟"
    assert "产能爬坡" in (note.markdown or "")
    # T-202：一次生成 = 详细 + 简洁两版 → 两次调用（短稿走一次成稿，不跑 map）
    assert out["calls"] == 2 and out["chunks"] == 0
    assert out["kinds"] == ["detail", "brief"]
    assert _count_purpose(pid, "notes_minutes") == before + 1
    assert _count_purpose(pid, "notes_brief") == before_brief + 1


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


def test_shared_map_is_neutral_for_both_minutes_versions(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """map 用中性模板：自定义详细版模板不能污染简洁版的中间提取。"""

    pid = s3_env["pid"]
    s0 = int(repo_utterances.all_by_project(pid)[0].seq)
    partial = json.dumps({
        "topics": [{"title": "T", "points": [{"text": "p", "cites": [s0]}]}],
        "decisions": [], "actions": [],
    }, ensure_ascii=False)
    systems: list[str] = []

    def handler(req: Any) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        systems.append(str((body.get("messages") or [{}])[0].get("content") or ""))
        if "只提取这一部分里的要点" in systems[-1]:
            return httpx.Response(200, json=_chat_body(partial))
        return httpx.Response(200, json=_chat_body("# 纪要\n" + "议题与结论。" * 40))

    llm_transport(handler)
    s = dataclasses.replace(
        s3_env["settings"], notes_chunk_chars=1000,
        notes_prompt_template="DETAIL_ONLY_TEMPLATE",
        notes_brief_prompt_template="BRIEF_ONLY_TEMPLATE",
    )
    _note_id, ctx = _notes_ctx(s, pid)
    asyncio.run(notes_runner.run(ctx))

    map_systems = [x for x in systems if "只提取这一部分里的要点" in x]
    assert map_systems and all("DETAIL_ONLY_TEMPLATE" not in x for x in map_systems)
    assert any("DETAIL_ONLY_TEMPLATE" in x for x in systems)
    assert any("BRIEF_ONLY_TEMPLATE" in x for x in systems)


def test_long_notes_resume_from_saved_map_partials(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """map 每成功一段就落盘；后续段失败后重试，只补没成功的段。"""

    pid = s3_env["pid"]
    s0 = int(repo_utterances.all_by_project(pid)[0].seq)
    partial = json.dumps({
        "topics": [{"title": "T", "points": [{"text": "p", "cites": [s0]}]}],
        "decisions": [], "actions": [],
    }, ensure_ascii=False)
    good_md = "# 详细纪要\n" + "议题与结论。" * 40
    state = {"map": 0, "reduce": 0, "failed_reduces": 0}

    def handler(req: Any) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        system = str((body.get("messages") or [{}])[0].get("content") or "")
        if "只提取这一部分里的要点" in system:
            state["map"] += 1
            return httpx.Response(200, json=_chat_body(partial))
        if "分段提取结果" in system:
            state["reduce"] += 1
            # 首轮详细版与简洁版的 reduce 都失败：作业结束，但 map 已全部落盘。
            if state["failed_reduces"] < 2:
                state["failed_reduces"] += 1
                return httpx.Response(200, json=_chat_body("抱歉，我无法生成纪要。"))
        return httpx.Response(200, json=_chat_body(good_md))

    llm_transport(handler)
    map_before = _count_purpose(pid, "notes_map")
    note_id, ctx = _notes_ctx(s3_env["settings"], pid, chunk_chars=1000)
    with pytest.raises(LlmBadJson):
        asyncio.run(notes_runner.run(ctx))

    cache = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_map_cache(
        repo_llm.get_note(note_id).version  # type: ignore[union-attr]
    )
    assert cache.exists(), "成功的分段必须已经落盘"
    first_run_calls = _count_purpose(pid, "notes_map") - map_before
    assert first_run_calls >= 2

    # 重试：第一段命中缓存，不再调用 map；只补剩余段与 reduce。
    out = asyncio.run(notes_runner.run(ctx))
    assert out["chunks"] >= 2
    assert _count_purpose(pid, "notes_map") == map_before + out["chunks"]
    assert repo_llm.get_note(note_id).status == "ok"  # type: ignore[union-attr]
    assert state["reduce"] >= 3, "重试只需跑 reduce，不应重新调用 map"


def test_successful_detail_reduce_is_reused_when_brief_retry(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """详细版 reduce 成功后简洁版失败：补跑只调简洁版 reduce，详细版不再付费。"""

    pid = s3_env["pid"]
    s0 = int(repo_utterances.all_by_project(pid)[0].seq)
    partial = json.dumps({
        "topics": [{"title": "T", "points": [{"text": "p", "cites": [s0]}]}],
        "decisions": [], "actions": [],
    }, ensure_ascii=False)
    state = {"map": 0, "detail_reduce": 0, "brief_reduce": 0}

    def handler(req: Any) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        system = str((body.get("messages") or [{}])[0].get("content") or "")
        if "只提取这一部分里的要点" in system:
            state["map"] += 1
            return httpx.Response(200, json=_chat_body(partial))
        if "分段提取结果" in system:
            if "精简版" in system:
                state["brief_reduce"] += 1
                if state["brief_reduce"] <= 2:   # 首次 + 自动重试都失败
                    return httpx.Response(200, json=_chat_body("抱歉，我无法生成纪要。"))
                return httpx.Response(
                    200, json=_chat_body("# 简洁纪要\n" + "一句话结论。" * 40)
                )
            state["detail_reduce"] += 1
            return httpx.Response(
                200, json=_chat_body("# 详细纪要\n" + "议题与结论。" * 40)
            )
        return httpx.Response(200, json=_chat_body("# 纪要\n" + "议题与结论。" * 40))

    llm_transport(handler)
    note_id, ctx = _notes_ctx(s3_env["settings"], pid, chunk_chars=1000)
    out = asyncio.run(notes_runner.run(ctx))
    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "partial"
    assert state["detail_reduce"] == 1
    assert state["brief_reduce"] >= 2          # 首次 + 自动重试一次

    detail_before = _count_purpose(pid, "notes_reduce")
    brief_before = _count_purpose(pid, "notes_brief_reduce")
    map_before = _count_purpose(pid, "notes_map")
    out2 = asyncio.run(notes_runner.run(ctx))

    assert out["brief_ok"] is False and out2["brief_ok"] is True
    assert _count_purpose(pid, "notes_reduce") == detail_before
    assert _count_purpose(pid, "notes_brief_reduce") == brief_before + 1
    assert _count_purpose(pid, "notes_map") == map_before
    fixed = repo_llm.get_note(note_id)
    assert fixed is not None and fixed.status == "ok"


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


def test_provider_api_rejects_protected_extra_headers(api: TestClient) -> None:
    """BUG-42：额外请求头可以配置，但系统认证头与 Cookie 永远不能覆盖。"""

    base = {
        "name": "额外头校验", "protocol": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1", "model": "fake",
    }
    for key in ("Authorization", "Cookie"):
        r = api.post("/api/llm/providers", json={
            **base,
            "extra_headers": json.dumps({key: "must-not-override"}),
        })
        assert r.status_code == 400, r.text
        body = r.json()
        assert body["ok"] is False
        assert "系统管理" in body["message"]
        assert key in body["message"]

    r = api.post("/api/llm/providers", json={
        **base,
        "extra_headers": json.dumps({"X-Request-Source": "voicescribe"}),
    })
    assert r.status_code == 200, r.text
    pid = r.json()["data"]["id"]
    row = repo_llm.get_provider(pid)
    assert row is not None
    assert registry.extra_headers(row) == {"X-Request-Source": "voicescribe"}
    assert api.delete(f"/api/llm/providers/{pid}").status_code == 200


def test_provider_delete_requires_force_when_notes_or_profiles_reference_it(
    api: TestClient, s3_env: dict[str, Any]
) -> None:
    """被纪要/画像引用的 Provider：先 409 说明影响范围，force 后才删除。"""

    p = _provider(s3_env["settings"], name="仍被引用")
    note = repo_llm.create_note(
        project_id=s3_env["pid"], provider_id=p.id, provider_name=p.name, model=p.model,
    )
    assert api.delete(f"/api/llm/providers/{p.id}").status_code == 409
    assert repo_llm.get_provider(p.id) is not None
    data = api.delete(f"/api/llm/providers/{p.id}?force=true").json()["data"]
    assert data["deleted"] == p.id and data["references"]["notes"] >= 1
    assert repo_llm.get_note(note.id) is not None   # 历史纪要保留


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


# ---------------- S9：思考深度 / 空回复 / 模型清单 / md 资产 ----------------


def test_chat_asks_for_high_reasoning_and_audits_it(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """S9：思考深度=高 → 请求带 reasoning_effort=high，且落进「AI 交互记录」。"""

    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json=_chat_body("嗯"))

    llm_transport(handler)
    s = api_settings(api)
    p = _provider(s, name="思考深度")
    res = asyncio.run(llm_client.chat([{"role": "user", "content": "hi"}],
                                      settings=s, provider=p, purpose="s9_reasoning"))

    assert bodies[0]["reasoning_effort"] == "high"
    assert bodies[0]["thinking"] == {"type": "enabled"}
    assert bodies[0]["max_tokens"] >= 16384      # 4096 会被思考内容吃光（纪要失败的真因）
    call = repo_llm.get_call(res.call_id)
    assert call is not None and call.status == "ok"
    params = json.loads(call.request_json)["params"]
    assert params["reasoning_effort"] == "high" and params["thinking"] == {"type": "enabled"}
    assert API_KEY_PLAINTEXT not in call.request_json


def test_chat_can_disable_reasoning_for_deterministic_tasks(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """翻译等确定性任务可显式关闭思考，不能继承 Provider 的 high 档。"""

    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json=_chat_body("translated"))

    llm_transport(handler)
    s = api_settings(api)
    p = _provider(s, name="翻译不思考")
    res = asyncio.run(llm_client.chat(
        [{"role": "user", "content": "translate"}],
        settings=s,
        provider=p,
        purpose="translation",
        temperature=0.1,
        reasoning=False,
    ))

    assert bodies[0]["temperature"] == 0.1
    assert "reasoning_effort" not in bodies[0]
    assert "thinking" not in bodies[0]
    call = repo_llm.get_call(res.call_id)
    assert call is not None
    params = json.loads(call.request_json)["params"]
    assert params["temperature"] == 0.1
    assert "reasoning_effort" not in params and "thinking" not in params


def test_chat_downgrades_when_reasoning_params_are_rejected(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """不认思考参数的兼容口 → 第一次 400 照样落一条 error 记录，摘掉参数重发成功。"""

    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "unknown parameter"}})
        return httpx.Response(200, json=_chat_body("降级成功"))

    llm_transport(handler)
    s = api_settings(api)
    p = _provider(s, name="不认思考参数")
    res = asyncio.run(llm_client.chat([{"role": "user", "content": "hi"}],
                                      settings=s, provider=p, purpose="s9_downgrade"))

    assert res.text == "降级成功"
    assert len(bodies) == 2 and "reasoning_effort" not in bodies[1]
    rows = repo_llm.list_calls(provider_id=p.id, limit=10)
    assert [r.status for r in rows] == ["ok", "error"]     # 最新在前：重发成功的那条
    assert "思考参数" in (rows[1].error or "")


def test_empty_content_with_only_reasoning_is_an_actionable_error(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """纪要「生成失败」的真因：思考内容吃光 max_tokens，正式回复是空串。

    报错必须告诉用户「怎么改」，否则他只会看到失败两个字 —— 线上那次调用
    f5eb47b7b6754b83983e3831b08ce14a 就是这样白跑了 21 秒。
    """

    llm_transport(lambda req: httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": "",
                                 "reasoning_content": "先读逐字稿…配额全用在思考上了"},
                     "finish_reason": "length"}],
        "usage": {"prompt_tokens": 3000, "completion_tokens": 4096, "total_tokens": 7096},
    }))
    s = api_settings(api)
    p = _provider(s, name="思考吃光配额")
    with pytest.raises(LlmError) as ei:
        asyncio.run(llm_client.chat([{"role": "user", "content": "写纪要"}],
                                    settings=s, provider=p, purpose="s9_empty"))
    msg = str(ei.value)
    assert "思考" in msg and "max_tokens" in msg and "32768" in msg and "length" in msg
    latest = repo_llm.list_calls(provider_id=p.id, limit=1)
    assert latest and latest[0].status == "error" and "思考" in (latest[0].error or "")


def test_models_endpoint_lists_models_and_skips_audit(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """S9：模型名点一下就拉出来；元数据探测**不**落 llm_calls（没有 prompt、不计费）。"""

    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"data": [
            {"id": "deepseek-flash", "name": "DeepSeek Flash", "context_window": 1048576,
             "max_output_tokens": 393216,
             "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}},
            {"id": "deepseek-v4-pro"},
            {"noid": True},
        ]})

    llm_transport(handler)
    s = api_settings(api)
    p = _provider(s, name="查模型", base_url="https://api.deepseek.com")
    before = len(repo_llm.list_calls(provider_id=p.id, limit=500))
    r = api.get("/api/llm/models", params={"provider_id": p.id})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert [m["id"] for m in d["items"]] == ["deepseek-flash", "deepseek-v4-pro"]
    assert d["items"][0]["context_window"] == 1048576
    assert d["items"][0]["effort"]["default_level"] == "high"
    assert seen == ["https://api.deepseek.com/models"]
    assert len(repo_llm.list_calls(provider_id=p.id, limit=500)) == before


def test_models_endpoint_falls_back_to_root_when_v1_missing(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """用户常把 base_url 写成 …/v1；有的服务只在根上挂 /models → 自动再试一次。"""

    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path.endswith("/v1/models"):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={"data": [{"id": "m-1"}]})

    llm_transport(handler)
    p = _provider(api_settings(api), name="v1 结尾", base_url="https://api.deepseek.com/v1")
    r = api.get("/api/llm/models", params={"provider_id": p.id})
    assert r.status_code == 200, r.text
    assert [m["id"] for m in r.json()["data"]["items"]] == ["m-1"]
    assert seen == ["https://api.deepseek.com/v1/models", "https://api.deepseek.com/models"]


def test_models_endpoint_surfaces_http_error_with_hint(
    api: TestClient, llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """拉不到就给一条能照着做的提示（很多服务根本没挂 /models，允许手填）。"""

    llm_transport(lambda req: httpx.Response(403, text="forbidden"))
    p = _provider(api_settings(api), name="没挂 models")
    r = api.get("/api/llm/models", params={"provider_id": p.id})
    assert r.status_code >= 400 and "手填" in r.text


def test_sanitize_md_cites_keeps_valid_and_drops_out_of_range() -> None:
    """防幻觉规则1（Markdown 版）：越界角标删掉、合法角标保留、链接写法不误伤。"""

    mixed = "  ".join(["- 结论甲[1]", "- 结论乙[99]", "[1](docs/05.md) 是文档链接"])
    out, warns = prompts.sanitize_md_cites(mixed, {1, 2})
    assert "结论甲[1]" in out and "[99]" not in out
    assert "docs/05.md" in out and "[1](docs/05.md)" in out   # Markdown 链接不是角标
    assert warns and "1 处" in warns[0]

    clean, quiet = prompts.sanitize_md_cites("## 会议纪要 一句话", {1})
    assert clean == "## 会议纪要 一句话"
    assert any("没有任何引用角标" in w for w in quiet)   # 没角标本身也要如实告警


def test_md_to_blocks_maps_headings_bullets_and_meta() -> None:
    """S9：md 资产 → docx 段落块（不引第三方 md 库，只认我们自己规定的结构）。"""

    md = "\n".join([
        "# 月会 · 会议纪要",
        "> 第 1 版 · 由 DeepSeek 于 2026-09-25 生成",
        "",
        "## 摘要",
        "本次达成一致",
        "### 产能爬坡",
        "- 9 月切换产线 [1]",
        "```",
        "# 代码块里的井号不算标题",
        "```",
    ])
    blocks = md_to_blocks(md)
    assert blocks[0] == ("h1", "月会 · 会议纪要")
    assert blocks[1][0] == "meta" and "第 1 版" in blocks[1][1]
    assert ("h1", "摘要") in blocks and ("h2", "产能爬坡") in blocks
    assert ("p", "· 9 月切换产线 [1]") in blocks
    assert ("p", "# 代码块里的井号不算标题") in blocks
    assert all(kind != "title" for kind, _ in blocks)   # title 由调用方补


def test_notes_runner_writes_md_asset_with_version(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """S9：md 正路 —— 模型直接回 Markdown，正文落库 + 落进工程目录 notes_vN.md。"""

    pid = s3_env["pid"]
    md = "，".join(["# 月会纪要 · 关键决议",
                    "本次会议就产能爬坡达成一致：9 月起切换到新产线并输出排期表"])
    llm_transport(lambda req: httpx.Response(200, json=_chat_body(md)))
    note_id, ctx = _notes_ctx(s3_env["settings"], pid)
    out = asyncio.run(notes_runner.run(ctx))

    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "ok"
    body = note.markdown or ""
    assert "关键决议" in body and f"第 {note.version} 版" in body
    assert out["version"] == note.version and out["calls"] == 2   # T-202：详细 + 简洁各一次
    assert len(json.loads(note.call_ids_json)) == 2        # 审计：这一版由哪两次调用产出
    assert json.loads(note.content_json or "{}") == {}     # md 正路不落结构化 content

    asset = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_md(note.version)
    assert asset.exists() and asset.read_text(encoding="utf-8") == body
    # T-202：同版本的简洁纪要也落成一份 md（正文同样是模型直接给的 Markdown）
    brief_asset = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_brief_md(note.version)
    assert brief_asset.exists() and "简洁纪要" in brief_asset.read_text(encoding="utf-8")


def test_note_versions_increment_and_list_newest_first(
    api: TestClient, s3_env: dict[str, Any]
) -> None:
    """S9：每次生成一个新版本号；清单里最新的排第一行（v 越大越新）。"""

    pid = s3_env["pid"]
    v1 = repo_llm.next_note_version(pid)
    a = repo_llm.create_note(project_id=pid, version=v1, provider_id="x",
                             provider_name="P", model="m")
    assert repo_llm.next_note_version(pid) == v1 + 1
    b = repo_llm.create_note(project_id=pid, version=v1 + 1, provider_id="x",
                             provider_name="P", model="m")

    items = api.get(f"/api/projects/{pid}/notes").json()["data"]["items"]
    assert items[0]["id"] == b.id and items[0]["version"] == a.version + 1
    assert {"version", "call_ids", "has_md_file"} <= set(items[0])
    assert items[0]["call_ids"] == []


def test_note_markdown_download_and_patch_syncs_asset(
    api: TestClient, s3_env: dict[str, Any]
) -> None:
    """S9：md 能下载（附件名带工程名与版本号）；手工改 md 会同步进工程目录。"""

    pid = s3_env["pid"]
    note = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                                provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(note.id, status="ok", content_json="{}", markdown="# 初稿 一句话")

    r = api.get(f"/api/notes/{note.id}/markdown")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.text == "# 初稿 一句话"
    assert f"纪要-v{note.version}.md" in unquote(r.headers["content-disposition"])

    patched = api.patch(f"/api/notes/{note.id}", json={"markdown": "# 改过的 一句话"})
    assert patched.status_code == 200, patched.text
    asset = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_md(note.version)
    assert asset.read_text(encoding="utf-8") == "# 改过的 一句话"
    assert api.get(f"/api/notes/{note.id}/markdown").text == "# 改过的 一句话"

    empty = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                                 provider_id="x", provider_name="P", model="m")
    assert api.get(f"/api/notes/{empty.id}/markdown").status_code >= 400   # 没正文就明确报错


# ---------------- T-202：一次生成 = 详细纪要 + 简洁纪要（两份 md 资产） ----------------


def test_notes_brief_failure_is_partial_then_retry_only_reruns_brief(
    s3_env: dict[str, Any], llm_transport: Callable[[Any], httpx.Response]
) -> None:
    """T-202：简洁版失败不让详细版陪葬（status=partial + 记原因）；补跑只调简洁版。"""

    pid = s3_env["pid"]
    seq = 0

    def handler(req: Any) -> httpx.Response:
        nonlocal seq
        seq += 1
        if seq == 1:                       # 详细版：一份正经 Markdown
            return httpx.Response(200, json=_chat_body("# 详细纪要\n" + "议题与结论。" * 40))
        return httpx.Response(200, json=_chat_body("抱歉，我无法生成纪要。"))

    llm_transport(handler)
    note_id, ctx = _notes_ctx(s3_env["settings"], pid)
    out = asyncio.run(notes_runner.run(ctx))

    note = repo_llm.get_note(note_id)
    assert note is not None and note.status == "partial"
    assert note.brief_error and "简洁纪要" in note.brief_error
    assert "详细纪要" in (note.markdown or "")
    assert not (note.markdown_brief or "").strip()
    assert out["brief_ok"] is False and out["brief_error"]
    brief_asset = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_brief_md(note.version)
    assert not brief_asset.exists()

    # 补跑：模型这次听话了 —— 只该再调一次简洁版，map / 详细版一次都不许重跑
    llm_transport(lambda req: httpx.Response(
        200, json=_chat_body("# 简洁纪要\n" + "一句话结论。" * 40)))
    minutes_before = _count_purpose(pid, "notes_minutes")
    map_before = _count_purpose(pid, "notes_map")
    ids_before = len(json.loads(note.call_ids_json))
    out2 = asyncio.run(notes_runner.run(ctx))

    assert out2["kinds"] == ["brief"]
    assert _count_purpose(pid, "notes_minutes") == minutes_before
    assert _count_purpose(pid, "notes_map") == map_before
    fixed = repo_llm.get_note(note_id)
    assert fixed is not None and fixed.status == "ok" and fixed.brief_error == ""
    assert "简洁纪要" in (fixed.markdown_brief or "")
    assert "详细纪要" in (fixed.markdown or "")            # 详细版原样保留，没被清空
    assert len(json.loads(fixed.call_ids_json)) == ids_before + 1   # 调用是追加不是覆盖
    assert brief_asset.exists() and "简洁纪要" in brief_asset.read_text(encoding="utf-8")


def test_note_brief_markdown_download_patch_and_docx(
    api: TestClient, s3_env: dict[str, Any]
) -> None:
    """T-202：简洁版能单独下载 / 手工改（同步工程目录）/ 导出 docx；缺正文时明确报错。"""

    pid = s3_env["pid"]
    note = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                               provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(note.id, status="partial", content_json="{}",
                         markdown="# 详细 一句话", brief_error="上次超时")

    # 还没生成简洁版：下载 / 导出都得明确报错，而不是回一份空文件
    assert api.get(f"/api/notes/{note.id}/markdown", params={"kind": "brief"}).status_code >= 400
    assert api.get(f"/api/notes/{note.id}/export.docx", params={"kind": "brief"}).status_code >= 400
    assert api.get(f"/api/notes/{note.id}/markdown", params={"kind": "nope"}).status_code >= 400

    r = api.patch(f"/api/notes/{note.id}", json={"markdown_brief": "# 简洁 一句话"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["markdown_brief"] == "# 简洁 一句话" and data["has_brief"] is True
    assert data["brief_error"] == ""                     # 用户补上正文 → 失败提示清掉
    brief_asset = ProjectFiles(s3_env["settings"].projects_dir, pid).notes_brief_md(note.version)
    assert brief_asset.read_text(encoding="utf-8") == "# 简洁 一句话"

    dl = api.get(f"/api/notes/{note.id}/markdown", params={"kind": "brief"})
    assert dl.status_code == 200 and dl.text == "# 简洁 一句话"
    assert "简洁纪要" in unquote(dl.headers["content-disposition"])

    dx = api.get(f"/api/notes/{note.id}/export.docx", params={"kind": "brief"})
    assert dx.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dx.content)) as z:
        doc = z.read("word/document.xml").decode("utf-8")
    assert "简洁" in doc


def test_export_notes_docx_can_pick_brief_version(
    api: TestClient, s3_env: dict[str, Any]
) -> None:
    """T-202：工程级导出也能选简洁版；最近一版没简洁正文时给一条人话错误。"""

    pid = s3_env["pid"]
    note = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                               provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(note.id, status="ok",
                         content_json=json.dumps(GOOD_JSON, ensure_ascii=False),
                         markdown=prompts.to_markdown(GOOD_JSON, "月会"),
                         markdown_brief="# 月会 · 简洁纪要\n\n## 一、会议基本信息\n站会")

    brief = api.get(f"/api/projects/{pid}/export/notes.docx", params={"kind": "brief"})
    assert brief.status_code == 200 and "简洁" in unquote(brief.headers["content-disposition"])
    with zipfile.ZipFile(io.BytesIO(brief.content)) as z:
        doc = z.read("word/document.xml").decode("utf-8")
    assert "会议基本信息" in doc

    # 换一版只有详细正文的：导简洁版要明确报错，而不是悄悄给详细版
    plain = repo_llm.create_note(project_id=pid, version=repo_llm.next_note_version(pid),
                                 provider_id="x", provider_name="P", model="m")
    repo_llm.update_note(plain.id, status="ok", content_json="{}", markdown="# 只有详细")
    assert api.get(f"/api/projects/{pid}/export/notes.docx",
                   params={"kind": "brief"}).status_code >= 400
