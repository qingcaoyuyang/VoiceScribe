"""A2：双语逐字稿的数据层、作业、API 与导出契约。

测试全部离线。真实翻译作业用例会替换 `src.translation.runner.chat`，
但仍走与生产相同的仓储、状态机和展示/导出路径。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient


def _seed_project(
    *,
    pid: str = "p-a2",
    texts: tuple[str, ...] = ("你好，世界。", "第二句话。"),
) -> None:
    from src.storage import repo_projects, repo_utterances

    repo_projects.create_project(
        pid=pid,
        name="A2 双语测试",
        source_path=f"{pid}/source.wav",
        source_kind="audio",
        source_ext="wav",
    )
    rows = [
        repo_utterances.UttRow(
            id=f"{pid}-u{i}",
            project_id=pid,
            seq=i,
            start_ms=i * 1000,
            end_ms=i * 1000 + 800,
            text=text,
            words=[],
            speaker_raw=1,
            speaker_id=None,
            match_state="new",
            confidence=None,
            candidates=[],
            seg_path=None,
            seg_dur_ms=None,
            quality=None,
            enrollable=False,
            corrected=False,
            embedding=None,
        )
        for i, text in enumerate(texts)
    ]
    repo_utterances.bulk_upsert(rows)


def test_a2_fresh_db_has_translation_schema(tmp_db: Path) -> None:
    """新库必须直接具备工程开关、目标语言与独立译文表。"""

    from src.storage import db

    cols = {r["name"] for r in db.query("PRAGMA table_info(projects)")}
    assert {"translation_enabled", "translation_lang"} <= cols
    assert "utterance_translations" in db.EXPECTED_TABLES
    assert db.check_tables()["utterance_translations"] is True

    tr_cols = {r["name"] for r in db.query("PRAGMA table_info(utterance_translations)")}
    assert {
        "utterance_id",
        "project_id",
        "lang",
        "text",
        "source_hash",
        "status",
        "provider_id",
        "model",
        "error",
        "updated_at",
    } <= tr_cols
    ids = {r["id"] for r in db.query("SELECT id FROM migrations")}
    assert {"M-24a", "M-24b", "M-24c"} <= ids


def test_a2_legacy_db_migrates_translation_schema(tmp_db: Path) -> None:
    """老库退回 A2 之前：删译文表/工程列/迁移记录，再启动能完整补回。"""

    from src.storage import db

    db.execute("DROP TABLE utterance_translations")
    db.execute("ALTER TABLE projects DROP COLUMN translation_enabled")
    db.execute("ALTER TABLE projects DROP COLUMN translation_lang")
    db.execute("DELETE FROM migrations WHERE id LIKE 'M-24%'")
    db.close_thread_connection()
    db.init_db(tmp_db)

    cols = {r["name"] for r in db.query("PRAGMA table_info(projects)")}
    assert {"translation_enabled", "translation_lang"} <= cols
    assert db.scalar(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type='table' AND name='utterance_translations'"
    ) == 1


def test_a2_project_translation_defaults_are_off_and_english(tmp_db: Path) -> None:
    """双语默认关；开启后的默认目标语言为英语。"""

    from src.storage import repo_projects

    _seed_project()
    proj = repo_projects.get_project("p-a2")
    assert proj is not None
    assert proj.translation_enabled is False
    assert proj.translation_lang == "en"


def test_a2_translation_source_hash_and_upsert_are_idempotent(tmp_db: Path) -> None:
    """同一原文重复保存不制造重复行；主键固定为 (utterance_id, lang)。"""

    from src.storage import repo_translations

    _seed_project()
    uid = "p-a2-u0"
    repo_translations.upsert_result(
        utterance_id=uid,
        project_id="p-a2",
        lang="en",
        text="Hello, world.",
        source_text="你好，世界。",
        status="ok",
        provider_id="prov-1",
        model="model-1",
    )
    repo_translations.upsert_result(
        utterance_id=uid,
        project_id="p-a2",
        lang="en",
        text="Hello, world!",
        source_text="你好，世界。",
        status="ok",
        provider_id="prov-1",
        model="model-1",
    )

    row = repo_translations.get(uid, "en")
    assert row is not None
    assert row.text == "Hello, world!"
    assert row.source_hash == repo_translations.source_hash("你好，世界。")
    assert repo_translations.count_for_utterance(uid) == 1
    with pytest.raises(sqlite3.IntegrityError):
        from src.storage import db

        db.execute(
            "INSERT INTO utterance_translations(utterance_id,project_id,lang,text,"
            "source_hash,status,updated_at) VALUES(?,?,?,?,?,?,?)",
            (uid, "p-a2", "en", "dup", "hash", "ok", 1),
        )


def test_a2_edit_marks_only_changed_utterance_translation_stale(tmp_db: Path) -> None:
    """改一句只让这句译文失效；同文重复保存不能误标 stale。"""

    from src.storage import repo_translations, repo_utterances

    _seed_project()
    for uid, source, translated in [
        ("p-a2-u0", "你好，世界。", "Hello, world."),
        ("p-a2-u1", "第二句话。", "Second sentence."),
    ]:
        repo_translations.upsert_result(
            utterance_id=uid,
            project_id="p-a2",
            lang="en",
            text=translated,
            source_text=source,
            status="ok",
        )

    repo_utterances.update_utt("p-a2-u0", text="你好，世界。")
    assert repo_translations.get("p-a2-u0", "en").status == "ok"  # type: ignore[union-attr]

    repo_utterances.update_utt("p-a2-u0", text="你好，新的世界。")
    assert repo_translations.get("p-a2-u0", "en").status == "stale"  # type: ignore[union-attr]
    assert repo_translations.get("p-a2-u1", "en").status == "ok"  # type: ignore[union-attr]


def test_a2_summary_counts_missing_and_stale(tmp_db: Path) -> None:
    """三句里一成功、一失效、一从未翻译 → 作业只应补后两句。"""

    from src.storage import repo_translations

    _seed_project(texts=("甲", "乙", "丙"))
    repo_translations.upsert_result(
        utterance_id="p-a2-u0",
        project_id="p-a2",
        lang="en",
        text="A",
        source_text="甲",
        status="ok",
    )
    repo_translations.upsert_result(
        utterance_id="p-a2-u1",
        project_id="p-a2",
        lang="en",
        text="B",
        source_text="乙",
        status="stale",
    )
    summary = repo_translations.summary("p-a2", "en")
    assert summary == {
        "total": 3,
        "ok": 1,
        "skipped": 0,
        "stale": 1,
        "failed": 0,
        "pending": 0,
        "missing": 1,
        "needs_work": 2,
    }


def test_a2_delete_utterance_and_project_remove_translations(tmp_db: Path) -> None:
    """句子/工程删除后不能留下无主译文。"""

    from src.storage import db, repo_projects, repo_translations

    _seed_project()
    repo_translations.upsert_result(
        utterance_id="p-a2-u0",
        project_id="p-a2",
        lang="en",
        text="Hello",
        source_text="你好，世界。",
        status="ok",
    )
    db.execute("DELETE FROM utterances WHERE id='p-a2-u0'")
    assert repo_translations.count_for_utterance("p-a2-u0") == 0

    repo_translations.upsert_result(
        utterance_id="p-a2-u1",
        project_id="p-a2",
        lang="en",
        text="Second",
        source_text="第二句话。",
        status="ok",
    )
    repo_projects.delete_project("p-a2", hard=True)
    assert repo_translations.summary("p-a2", "en")["total"] == 0


def test_a2_translation_project_map_keeps_status_and_fallback_text(tmp_db: Path) -> None:
    """逐字稿视图只需要一次映射查询；每行都应带可判断的状态与可用译文。"""

    from src.storage import repo_translations

    _seed_project()
    repo_translations.upsert_result(
        utterance_id="p-a2-u0",
        project_id="p-a2",
        lang="en",
        text="Hello",
        source_text="你好，世界。",
        status="ok",
        provider_id="prov-1",
        model="model-1",
    )
    view = repo_translations.project_map("p-a2", "en")
    assert view["p-a2-u0"]["text"] == "Hello"
    assert view["p-a2-u0"]["status"] == "ok"
    assert view["p-a2-u0"]["lang"] == "en"


def test_a2_translation_prompt_is_json_only_and_contains_language() -> None:
    """批量翻译用紧凑数字编号，并允许注入命中术语。"""

    from src.translation import prompts

    msgs = prompts.build_messages(
        [("p-a2-u0", "你好"), ("p-a2-u1", "再见")],
        target_lang="en",
        glossary=["四定表"],
    )
    blob = json.dumps(msgs, ensure_ascii=False)
    assert len(msgs) == 2
    assert "JSON" in blob
    assert "English" in blob
    payload = json.loads(msgs[1]["content"])
    assert payload["sentences"] == [{"i": 1, "text": "你好"}, {"i": 2, "text": "再见"}]
    assert payload["glossary"] == ["四定表"]
    assert "p-a2-u0" not in msgs[1]["content"]
    assert "\n" not in msgs[1]["content"], "请求体应使用紧凑 JSON，不携带缩进空白"


def test_a2_parse_response_rejects_duplicate_and_out_of_range_indexes() -> None:
    """数字编号协议不能靠猜：重复/越界必须整批拒绝。"""

    from src.pipeline.errors import LlmBadJson
    from src.translation import runner

    with pytest.raises(LlmBadJson, match="重复编号"):
        runner.parse_response(
            '{"translations":[{"i":1,"text":"A"},{"i":1,"text":"B"}]}', 2
        )
    with pytest.raises(LlmBadJson, match="越界编号"):
        runner.parse_response('{"translations":[{"i":3,"text":"C"}]}', 2)
    assert runner.parse_response(
        '{"translations":[{"i":"2","text":"B"}]}', 2
    ) == {2: "B"}
    assert runner.parse_response(
        '{"translations":[{"i":1.5,"text":"A"},{"i":true,"text":"A"},'
        '{"i":2,"text":"B"}]}',
        2,
    ) == {2: "B"}


def test_a2_filler_detection_protects_meaningful_short_answers() -> None:
    """只弱化纯语气词，不误伤「对/好/明白/OK」等有语义的短答。"""

    from src.translation.fillers import is_filler

    for text in ["嗯。", "嗯嗯嗯。", "啊？", "哈哈哈！", "呃……", "嗯，嗯。"]:
        assert is_filler(text), text
    for text in ["对。", "对吧？", "好。", "是的。", "明白。", "OK。", "就是。"]:
        assert not is_filler(text), text


def test_a2_runner_skips_fillers_without_model_call(
    tmp_db: Path, test_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """纯语气词本地标记 skipped；模型只收到有语义的句子。"""

    from src.storage import repo_projects, repo_translations
    from src.translation import runner

    _seed_project(texts=("嗯。", "今天讨论排期。"))
    repo_projects.update_project("p-a2", translation_enabled=True, translation_lang="en")
    provider = _provider()
    seen: list[list[str]] = []

    async def fake_chat(messages: list[dict[str, str]], **kwargs: Any) -> Any:
        payload = json.loads(messages[1]["content"])
        seen.append([item["text"] for item in payload["sentences"]])
        return _chat_result('{"translations":[{"i":1,"text":"We will discuss the schedule today."}]}')

    monkeypatch.setattr(runner, "chat", fake_chat)
    out = _run_translation(test_settings, provider.id)

    assert seen == [["今天讨论排期。"]]
    assert out["translated"] == 1 and out["filler_skipped"] == 1
    assert repo_translations.get("p-a2-u0", "en").status == "skipped"  # type: ignore[union-attr]
    assert repo_translations.get("p-a2-u1", "en").status == "ok"  # type: ignore[union-attr]
    assert repo_translations.summary("p-a2", "en")["needs_work"] == 0


def _provider() -> Any:
    from src.storage import repo_llm

    return repo_llm.create_provider(
        name="A2 翻译 Provider",
        protocol="openai_compatible",
        base_url="https://example.invalid/v1",
        model="translate-model",
        price_in=2.0,
        price_out=4.0,
    )


def _chat_result(text: str, n: int = 1) -> Any:
    from src.llm.client import ChatResult

    return ChatResult(
        text=text,
        call_id=f"call-{n}",
        model="translate-model",
        latency_ms=5,
        usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        cost_yuan=0.001,
    )


def _run_translation(
    test_settings: Any,
    provider_id: str,
    *,
    task_id: str = "task-a2-translation",
) -> Any:
    import asyncio

    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskContext
    from src.storage import repo_projects
    from src.storage.files import ProjectFiles
    from src.translation import runner

    repo_projects.create_task(
        tid=task_id,
        project_id="p-a2",
        kind="translation",
        ref_id=provider_id,
    )
    files = ProjectFiles(test_settings.projects_dir, "p-a2")
    files.ensure()
    ctx = TaskContext(
        project_id="p-a2",
        task_id=task_id,
        settings=test_settings,
        files=files,
        bus=EventBus(),
    )
    return asyncio.run(runner.run(ctx))


def test_a2_runner_only_translates_missing_stale_and_failed(
    tmp_db: Path, test_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功译文不重跑；stale/failed/missing 才进入调用。"""

    from src.storage import repo_projects, repo_translations
    from src.translation import runner

    _seed_project(texts=("甲", "乙", "丙", "丁"))
    for uid, source, translated, status in [
        ("p-a2-u0", "甲", "A", "ok"),
        ("p-a2-u1", "乙", "B-old", "stale"),
        ("p-a2-u2", "丙", "", "failed"),
    ]:
        repo_translations.upsert_result(
            utterance_id=uid,
            project_id="p-a2",
            lang="en",
            text=translated,
            source_text=source,
            status=status,
        )
    repo_projects.update_project("p-a2", translation_enabled=True, translation_lang="en")
    provider = _provider()
    calls: list[dict[str, Any]] = []

    async def fake_chat(messages: list[dict[str, str]], **kwargs: Any) -> Any:
        calls.append({"messages": messages, **kwargs})
        text = json.dumps({
            "translations": [
                {"i": 1, "text": "B-new"},
                {"i": 2, "text": "C"},
                {"i": 3, "text": "D"},
            ]
        }, ensure_ascii=False)
        return _chat_result(text)

    monkeypatch.setattr(runner, "chat", fake_chat)
    out = _run_translation(test_settings, provider.id)

    assert out["translated"] == 3
    assert out["failed"] == 0
    assert len(calls) == 1
    assert calls[0]["purpose"] == "translation"
    assert calls[0]["temperature"] == 0.1
    assert calls[0]["reasoning"] is False
    payload = calls[0]["messages"][1]["content"]
    sentences = json.loads(payload)["sentences"]
    assert [item["text"] for item in sentences] == ["乙", "丙", "丁"]
    assert "甲" not in payload, "成功项不得再次付费"
    assert repo_translations.get("p-a2-u0", "en").text == "A"  # type: ignore[union-attr]
    assert repo_translations.get("p-a2-u1", "en").text == "B-new"  # type: ignore[union-attr]
    assert repo_translations.summary("p-a2", "en")["needs_work"] == 0

    calls.clear()
    out2 = _run_translation(test_settings, provider.id, task_id="task-a2-noop")
    assert out2["translated"] == 0 and out2["skipped"] == 4
    assert calls == [], "全部成功时第二次运行必须零调用"


def test_a2_runner_partial_failure_is_retryable_without_repeating_success(
    tmp_db: Path, test_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次漏译只把缺的那句标 failed；重试只带 failed 项。"""

    from src.pipeline.errors import TranslationFailed
    from src.storage import repo_projects, repo_translations
    from src.translation import runner

    _seed_project(texts=("甲", "乙"))
    repo_projects.update_project("p-a2", translation_enabled=True, translation_lang="en")
    provider = _provider()
    seen: list[list[str]] = []

    async def first_chat(messages: list[dict[str, str]], **kwargs: Any) -> Any:
        payload = json.loads(messages[1]["content"])
        seen.append([x["text"] for x in payload["sentences"]])
        return _chat_result(json.dumps({
            "translations": [{"i": 1, "text": "A"}]
        }))

    monkeypatch.setattr(runner, "chat", first_chat)
    with pytest.raises(TranslationFailed):
        _run_translation(test_settings, provider.id)

    assert repo_translations.get("p-a2-u0", "en").status == "ok"  # type: ignore[union-attr]
    assert repo_translations.get("p-a2-u1", "en").status == "failed"  # type: ignore[union-attr]

    async def retry_chat(messages: list[dict[str, str]], **kwargs: Any) -> Any:
        payload = json.loads(messages[1]["content"])
        seen.append([x["text"] for x in payload["sentences"]])
        return _chat_result(json.dumps({
            "translations": [{"i": 1, "text": "B"}]
        }), n=2)

    monkeypatch.setattr(runner, "chat", retry_chat)
    out = _run_translation(test_settings, provider.id, task_id="task-a2-retry")
    assert out["translated"] == 1 and out["failed"] == 0
    assert seen == [["甲", "乙"], ["乙"]]
    assert repo_translations.get("p-a2-u0", "en").text == "A"  # type: ignore[union-attr]
    assert repo_translations.get("p-a2-u1", "en").text == "B"  # type: ignore[union-attr]


@pytest.fixture
def a2_client(test_settings: Any) -> Iterator[TestClient]:
    from src.api.app import create_app
    from src.storage import db

    # TestClient 复用线程局部 SQLite 连接；上一个 API 用例可能仍指向另一份
    # tmp 数据库。先关连接，确保每个用例真正从自己的 test_settings 开始。
    db.close_thread_connection()
    with TestClient(create_app(test_settings)) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def test_a2_estimate_is_read_only_and_post_requires_confirmation(
    a2_client: TestClient, test_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """免费预检不写库；未显式确认不得开启或入队付费翻译。"""

    from src.storage import db, repo_projects, repo_translations

    _seed_project(texts=("甲", "乙", "丙"))
    provider = _provider()
    _data(a2_client.put("/api/settings", json={
        "values": {"translation_default_lang": "en", "translation_display_mode": "bilingual"}
    }))

    tr_before = repo_translations.summary("p-a2", "en")
    calls_before = db.scalar("SELECT COUNT(*) FROM llm_calls", default=0)
    est = _data(a2_client.get(
        "/api/projects/p-a2/translation/estimate",
        params={"lang": "en", "provider_id": provider.id},
    ))
    assert est["lang"] == "en"
    assert est["items"] == 3 and est["chars"] == 3
    assert est["cost_estimate"]["priced"] is True
    assert est["cost_estimate"]["call_count"] >= 1
    assert repo_translations.summary("p-a2", "en") == tr_before
    assert db.scalar("SELECT COUNT(*) FROM llm_calls", default=0) == calls_before

    st = a2_client.app.state.vs
    enqueue = AsyncMock(return_value="task-a2-api")
    monkeypatch.setattr(st.orchestrator, "enqueue", enqueue)
    rejected = a2_client.post(
        "/api/projects/p-a2/translation",
        json={"lang": "en", "provider_id": provider.id, "confirm": False},
    )
    assert rejected.status_code == 400
    assert "确认" in rejected.json()["message"]
    enqueue.assert_not_awaited()
    assert repo_projects.get_project("p-a2").translation_enabled is False  # type: ignore[union-attr]

    accepted = _data(a2_client.post(
        "/api/projects/p-a2/translation",
        json={"lang": "en", "provider_id": provider.id, "confirm": True},
    ))
    assert accepted["task_id"] == "task-a2-api"
    assert accepted["status"]["needs_work"] == 3
    enqueue.assert_awaited_once()
    kwargs = enqueue.await_args.kwargs
    assert kwargs["kind"] == "translation" and kwargs["ref_id"] == provider.id
    proj = repo_projects.get_project("p-a2")
    assert proj.translation_enabled is True and proj.translation_lang == "en"  # type: ignore[union-attr]

    view = _data(a2_client.get("/api/projects/p-a2"))
    assert view["translation"]["enabled"] is True
    assert view["translation"]["lang"] == "en"
    disabled = _data(a2_client.delete("/api/projects/p-a2/translation"))
    assert disabled["enabled"] is False
    assert repo_projects.get_project("p-a2").translation_enabled is False  # type: ignore[union-attr]


def test_a2_filler_only_project_skips_model_and_enables_bilingual(
    a2_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整篇只有语气词时也要能开启双语，但不能白跑一次模型任务。"""

    from src.storage import repo_projects, repo_translations

    _seed_project(texts=("嗯。", "啊？"))
    provider = _provider()
    estimate = _data(a2_client.get(
        "/api/projects/p-a2/translation/estimate",
        params={"lang": "en", "provider_id": provider.id},
    ))
    assert estimate["items"] == 0
    assert estimate["filler_items"] == 2

    st = a2_client.app.state.vs
    enqueue = AsyncMock(return_value="must-not-run")
    monkeypatch.setattr(st.orchestrator, "enqueue", enqueue)
    result = _data(a2_client.post(
        "/api/projects/p-a2/translation",
        json={"lang": "en", "provider_id": provider.id, "confirm": True},
    ))
    assert result["task_id"] is None and result["already_complete"] is True
    enqueue.assert_not_awaited()
    assert repo_projects.get_project("p-a2").translation_enabled is True  # type: ignore[union-attr]
    summary = repo_translations.summary("p-a2", "en")
    assert summary["skipped"] == 2 and summary["missing"] == 0
    assert summary["needs_work"] == 0

    transcript = _data(a2_client.get("/api/projects/p-a2/transcript"))
    assert all(item["is_filler"] for item in transcript["utterances"])


def _seed_display_project() -> None:
    from src.storage import repo_projects, repo_translations

    _seed_project(texts=("你好，世界。", "第二句话。"))
    repo_projects.update_project("p-a2", translation_enabled=True, translation_lang="en")
    repo_translations.upsert_result(
        utterance_id="p-a2-u0",
        project_id="p-a2",
        lang="en",
        text="Hello, world.",
        source_text="你好，世界。",
        status="ok",
    )
    repo_translations.upsert_result(
        utterance_id="p-a2-u1",
        project_id="p-a2",
        lang="en",
        text="Old translation",
        source_text="第二句话。",
        status="stale",
    )


def test_a2_transcript_returns_translation_layers_and_fallback_status(
    a2_client: TestClient,
) -> None:
    _seed_display_project()
    _data(a2_client.put("/api/settings", json={
        "values": {"translation_display_mode": "bilingual"}
    }))

    tr = _data(a2_client.get("/api/projects/p-a2/transcript"))
    assert tr["project"]["translation"] == {
        "enabled": True,
        "lang": "en",
        "display_mode": "bilingual",
    }
    by_id = {u["id"]: u for u in tr["utterances"]}
    assert by_id["p-a2-u0"]["translation"] == {
        "lang": "en",
        "text": "Hello, world.",
        "status": "ok",
        "usable": True,
    }
    assert by_id["p-a2-u1"]["translation"]["status"] == "stale"
    assert by_id["p-a2-u1"]["translation"]["usable"] is False
    assert by_id["p-a2-u1"]["translation"]["text"] == ""


def test_a2_txt_and_markdown_follow_display_mode_with_fallback(
    a2_client: TestClient,
) -> None:
    _seed_display_project()
    _data(a2_client.put("/api/settings", json={
        "values": {"translation_display_mode": "bilingual"}
    }))

    bilingual = a2_client.get("/api/projects/p-a2/export/transcript.txt")
    assert bilingual.status_code == 200
    txt = bilingual.content.decode("utf-8")
    assert "你好，世界。" in txt and "Hello, world." in txt
    assert "第二句话。" in txt and "Old translation" not in txt, "stale 译文必须回退原文"

    md_bilingual = a2_client.get("/api/projects/p-a2/export/transcript.md")
    assert md_bilingual.status_code == 200
    assert ".md" in md_bilingual.headers["content-disposition"]
    md = md_bilingual.content.decode("utf-8")
    assert md.startswith("# A2 双语测试")
    assert "你好，世界。" in md and "Hello, world." in md
    assert "第二句话。" in md

    _data(a2_client.put("/api/settings", json={
        "values": {"translation_display_mode": "second_only"}
    }))
    second = a2_client.get("/api/projects/p-a2/export/transcript.txt")
    text2 = second.content.decode("utf-8")
    assert "Hello, world." in text2
    assert "你好，世界。" not in text2, "second_only 的主位置不显示已成功翻译的原文"
    assert "第二句话。" in text2, "缺译/失效必须回退原文，不能隐藏句子"
    assert "Old translation" not in text2

    md_second = a2_client.get("/api/projects/p-a2/export/transcript.md")
    md2 = md_second.content.decode("utf-8")
    assert "Hello, world." in md2 and "你好，世界。" not in md2
    assert "第二句话。" in md2


def test_a2_subtitle_pdf_and_docx_use_same_display_mode(
    a2_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import zipfile

    _seed_display_project()
    _data(a2_client.put("/api/settings", json={
        "values": {"translation_display_mode": "bilingual"}
    }))

    srt = a2_client.get("/api/projects/p-a2/export/transcript.srt")
    assert srt.status_code == 200
    srt_text = srt.content.decode("utf-8")
    assert "你好，世界。" in srt_text and "Hello, world." in srt_text
    assert "第二句话。" in srt_text and "Old translation" not in srt_text

    vtt = a2_client.get("/api/projects/p-a2/export/transcript.vtt")
    assert vtt.status_code == 200
    assert "WEBVTT" in vtt.text and "Hello, world." in vtt.text

    captured: list[str] = []

    def fake_pdf(title: str, lines: list[str]) -> bytes:
        captured.append(title)
        captured.extend(lines)
        return b"%PDF-fake"

    monkeypatch.setattr("src.util.pdfwriter.make_pdf", fake_pdf)
    pdf = a2_client.get("/api/projects/p-a2/export/transcript.pdf")
    assert pdf.status_code == 200 and pdf.content == b"%PDF-fake"
    blob = "\n".join(captured)
    assert "你好，世界。" in blob and "Hello, world." in blob
    assert "Old translation" not in blob

    docx = a2_client.get("/api/projects/p-a2/export/transcript.docx")
    assert docx.status_code == 200
    with zipfile.ZipFile(io.BytesIO(docx.content)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    assert "Hello, world." in xml and "你好，世界。" in xml
    assert "Old translation" not in xml
