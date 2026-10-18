"""全局术语表（热词）—— v0.16.0 从「每工程一份」升级为「全系统一套」。

锁死四件事（都是用户当场提出、且**退回会立刻重新长出**的坑）：
  1. 表是全系统唯一一份：在 A 工程改词，B 工程与设置页立刻看到同一份；
  2. 同名归一（NFKC + 去空白 + 小写）由唯一索引兜底，不产生「看着一样的两条」；
  3. 老库里散在各工程 hotwords_json 的词，迁移时必须**合并**进新表（不然用户
     升级完会发现「我填过的词全没了」）；
  4. 转写下发读的是全局表 —— 界面存的词必须真的进入 ASR 请求（否则又是「界面一套、
     转写另一套」的错位）。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.storage import db, repo_glossary, repo_projects
from src.util.ids import new_id


def _mk_project(name: str, hotwords: list[str] | None = None) -> str:
    pid = new_id()
    repo_projects.create_project(
        pid=pid, name=name, source_path=f"{pid}/source.wav",
        source_kind="audio", source_ext="wav", hotwords=hotwords,
    )
    return pid


@pytest.fixture
def client(tmp_db: Path) -> Iterator[TestClient]:
    from src.api.app import create_app
    from tests.conftest import _settings_for

    db.close_thread_connection()
    db.init_db(tmp_db)
    with TestClient(create_app(_settings_for(tmp_db.parent))) as c:
        yield c
    db.close_thread_connection()


def _data(resp):
    body = resp.json()
    assert body.get("ok") is True, body
    return body["data"]


# ---------------- 数据层 ----------------

def test_replace_all_is_whole_set_and_keeps_order(tmp_db: Path) -> None:
    """整组覆盖语义：提交的顺序 = 下发顺序；没提交的词真的离开。"""

    got = repo_glossary.replace_all(["四定表", "颖总", "战略屋"])
    assert got == ["四定表", "颖总", "战略屋"]
    got = repo_glossary.replace_all(["战略屋", "四定表"])   # 换序 + 删一条
    assert got == ["战略屋", "四定表"]


def test_replace_all_keeps_row_id_stable(tmp_db: Path) -> None:
    """★ 不重排 id：只改顺序时，行的 id 不变（界面排序不会每次保存后来回跳）。"""

    repo_glossary.replace_all(["甲词", "乙词"])
    before = {str(r["term"]): str(r["id"]) for r in db.query("SELECT id,term FROM glossary")}
    repo_glossary.replace_all(["乙词", "甲词"])
    after = {str(r["term"]): str(r["id"]) for r in db.query("SELECT id,term FROM glossary")}
    assert before == after


def test_same_name_normalizes_to_one_row(tmp_db: Path) -> None:
    """同名归一：全角/大小写/内部空白都算同一个词，不造第二条。"""

    repo_glossary.replace_all(["Ｑ４", " q4 "])
    assert repo_glossary.list_terms() == ["Ｑ４"]
    # 「四定 表」与「四定表」在用户眼里没有区别
    repo_glossary.replace_all(["四定 表", "四定表"])
    assert repo_glossary.list_terms() == ["四定 表"]
    assert repo_glossary.count() == 1


def test_add_terms_only_appends(tmp_db: Path) -> None:
    """导入 .vsproj 时用 add_terms：只补不删 —— 导别人的包不该抹掉本机的词。"""

    repo_glossary.replace_all(["本机词"])
    repo_glossary.add_terms(["本机词", "外来词"])
    assert repo_glossary.list_terms() == ["本机词", "外来词"]


# ---------------- 迁移 ----------------

def test_migration_merges_historical_project_hotwords(tmp_db: Path) -> None:
    """M-22c：把散在各工程 hotwords_json 里的词合并进全局表（去重、去脏词）。

    模拟「升级前的老库」：直接往 projects.hotwords_json 塞两份有重叠的词，
    再抹掉迁移登记重跑 init_db —— 用户升级完不该丢词。
    """

    p1 = _mk_project("老工程一", hotwords=["颖总", "四定表"])
    _mk_project("老工程二", hotwords=["颖总", "战略屋", "好"])
    # 「好」是单字：与下发口径一致，不该进新表
    db.execute("DELETE FROM migrations WHERE id LIKE 'M-22%'")
    db.execute("DELETE FROM glossary")
    db.close_thread_connection()
    db.init_db(tmp_db)

    terms = repo_glossary.list_terms()
    assert set(terms) == {"颖总", "四定表", "战略屋"}, terms
    assert "好" not in terms, "单字词不该进表（与 build_hotwords 的下发口径一致）"
    assert p1   # 工程本身没被动


def test_migration_is_idempotent(tmp_db: Path) -> None:
    """重跑迁移不报错、不重复插词（唯一索引 + INSERT OR IGNORE 的意义所在）。"""

    _mk_project("幂等工程", hotwords=["颖总"])
    db.execute("DELETE FROM migrations WHERE id LIKE 'M-22%'")
    db.close_thread_connection()
    db.init_db(tmp_db)
    assert repo_glossary.list_terms() == ["颖总"]


# ---------------- API 层 ----------------

def test_api_put_then_get_roundtrip(client: TestClient) -> None:
    d = _data(client.put("/api/glossary", json={"terms": ["颖总", "四定表"]}))
    assert d["items"] == ["颖总", "四定表"] and d["count"] == 2
    got = _data(client.get("/api/glossary"))
    assert got["items"] == ["颖总", "四定表"] and got["max"] == 200


def test_api_rejects_over_max(client: TestClient) -> None:
    r = client.put("/api/glossary", json={"terms": [f"词{i:03d}" for i in range(201)]})
    assert r.status_code == 400, r.text
    assert r.json()["error_code"] == "INVALID_REQUEST"


def test_api_rejects_non_string_list(client: TestClient) -> None:
    r = client.put("/api/glossary", json={"terms": [1, 2]})
    assert r.status_code == 400, r.text


def test_api_put_records_audit(client: TestClient) -> None:
    """改术语要留痕：它在**所有工程**的转写上都会生效，属于全局动作。"""

    _data(client.put("/api/glossary", json={"terms": ["审计词"]}))
    items = _data(client.get("/api/audit-log?limit=50"))["items"]
    assert [it for it in items if it.get("action") == "glossary_update"], items[:3]


def test_patch_project_hotwords_writes_global_table(client: TestClient) -> None:
    """老前端/脚本还在 PATCH hotwords —— 它必须写**全局表**，不能写回工程列。

    否则「两处真相」立刻重现：转写只读全局表，工程页改的那份等于白改。
    """

    pid = _mk_project("兼容工程")
    _data(client.patch(f"/api/projects/{pid}", json={"hotwords": ["兼容词"]}))
    assert repo_glossary.list_terms() == ["兼容词"]
    row = db.query_one("SELECT hotwords_json FROM projects WHERE id=?", (pid,))
    assert json.loads(str(row["hotwords_json"])) == [], "不得再往工程列写 hotwords"
    # 工程视图里仍能读到 hotwords（值就是全局表）—— 前端读法不用改
    view = _data(client.get(f"/api/projects/{pid}"))
    assert view["hotwords"] == ["兼容词"]


def test_project_view_has_no_hotwords_in_list(client: TestClient) -> None:
    """列表页不逐条去查全局表（N+1）；详情页才带 hotwords 与 stats。"""

    pid = _mk_project("列表口径")
    repo_glossary.replace_all(["列表外词"])
    item = next(x for x in _data(client.get("/api/projects"))["items"] if x["id"] == pid)
    assert "hotwords" not in item
    assert "stats" not in item


def test_transcribe_reads_global_glossary(tmp_db: Path) -> None:
    """★ 最关键的一条：转写下发读的是全局表（而不是 projects.hotwords_json）。

    这条断言就是「界面存的词真的会进 ASR 请求」的机器口径 —— 它断了，用户会看到
    「我明明加了『颖总』还是听成『尹总』」，而且无从排查。
    """

    from src.pipeline.stage_transcribe import _build_hotwords

    pid = _mk_project("转写口径", hotwords=["历史遗留词"])
    repo_glossary.replace_all(["全局词"])

    class _Ctx:
        project_id = pid

    words, _ = _build_hotwords(_Ctx())
    assert "全局词" in words
    assert "历史遗留词" not in words, "工程列已不是下发来源"


def test_vsproj_carries_glossary_and_merges_on_import(client: TestClient) -> None:
    """.vsproj 带上当前术语表；导入端是「补进去」而不是「覆盖」。"""

    import io
    import zipfile

    pid = _mk_project("导出术语")
    # 导出走的是真实工程目录（ProjectFiles），所以补一个空目录：本用例只关心 manifest
    (client.app.state.vs.settings.projects_dir / pid).mkdir(parents=True, exist_ok=True)
    repo_glossary.replace_all(["随包词"])
    r = client.post(f"/api/projects/{pid}/export")
    assert r.status_code == 200, r.text[:300]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["glossary"] == ["随包词"]

    # 本机已有别的词 → 导入后两份都在（不被覆盖）
    repo_glossary.replace_all(["本机词"])
    up = {"file": ("p.vsproj", r.content, "application/zip")}
    _data(client.post("/api/projects/import", files=up))
    assert set(repo_glossary.list_terms()) == {"本机词", "随包词"}
