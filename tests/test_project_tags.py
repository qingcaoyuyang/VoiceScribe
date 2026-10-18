"""S11（T-232）：工程标签 —— 数据层 + API 层。

为什么单独给工程开一张表、而不是复用语声标签的 tags：
  * 语义域不同 —— 声纹标签分「人」（部门/角色/内外部），工程标签分「事」（客户/季度/评审）。
    混在一张表里，选人时筛选条上会冒出「2026Q4 复盘」这种对人不成立的词。
  * 计数口径不同 —— 声纹标签数「未归档人数」，工程标签数「未删除工程数」，同一列算不出两个口径。

但「什么叫同一个标签名」必须是同一把尺子（repo_speakers.name_key）：否则
「客户」「客户 」两张看着一样的标签会在筛选条上并排，用户不知道该点哪个。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.storage import db, repo_project_tags, repo_projects
from src.util.ids import new_id


def _mk_project(name: str) -> str:
    pid = new_id()
    repo_projects.create_project(
        pid=pid, name=name, source_path=f"{pid}/source.wav",
        source_kind="audio", source_ext="wav",
    )
    return pid


# ---------------- 数据层 ----------------

def test_project_tag_create_and_name_softmatch(tmp_db: Path) -> None:
    """同名（归一后）直接复用，不报错、不造第二行 —— 与声纹标签同一口径。"""

    a = repo_project_tags.create_tag("客户A")
    b = repo_project_tags.create_tag(" 客户A ")
    assert a.id == b.id
    assert len(repo_project_tags.list_tags()) == 1
    # NFKC 全角/大小写也要归一
    c = repo_project_tags.create_tag("Ｑ４")
    d = repo_project_tags.create_tag("q4")
    assert c.id == d.id


def test_project_tag_link_and_filter(tmp_db: Path) -> None:
    """贴标签 → 列表按标签筛；整组覆盖语义（提交最终集合，不是差量）。"""

    p1 = _mk_project("十月复盘")
    p2 = _mk_project("十一月周会")
    t = repo_project_tags.create_tag("月度复盘")

    repo_project_tags.set_project_tags(p1, [t.id])
    assert [r.id for r in repo_project_tags.tags_of_project(p1)] == [t.id]

    got = repo_projects.list_projects(tag=t.id)
    assert [r.id for r in got] == [p1]
    assert repo_projects.count_projects(tag=t.id) == 1

    # 整组覆盖：再贴一次只给 p2，p1 的关联必须消失
    repo_project_tags.set_project_tags(p1, [])
    repo_project_tags.set_project_tags(p2, [t.id])
    assert [r.id for r in repo_projects.list_projects(tag=t.id)] == [p2]

    # 状态 + 标签 组合筛选：p2 是 created，不是 completed_named
    assert repo_projects.list_projects(tag=t.id, status="completed_named") == []
    assert [r.id for r in repo_projects.list_projects(tag=t.id, status="created")] == [p2]


def test_project_tag_counts_only_existing_projects(tmp_db: Path) -> None:
    """计数只算真实存在的工程：删工程后标签数要跟着掉，否则筛选条上的数字骗人。"""

    p1 = _mk_project("甲")
    t = repo_project_tags.create_tag("季度会")
    repo_project_tags.set_project_tags(p1, [t.id])
    assert repo_project_tags.list_tags()[0].count == 1

    repo_projects.delete_project(p1, hard=True)
    assert repo_project_tags.list_tags()[0].count == 0


def test_project_tag_delete_unlinks_not_deletes_project(tmp_db: Path) -> None:
    """删标签只解除关联：标签是索引不是权限，绝不能连工程一起删。"""

    p1 = _mk_project("乙")
    t = repo_project_tags.create_tag("临时")
    repo_project_tags.set_project_tags(p1, [t.id])

    n = repo_project_tags.delete_tag(t.id)
    assert n == 1
    assert repo_project_tags.get_tag(t.id) is None
    assert repo_projects.get_project(p1) is not None      # 工程还在
    assert repo_project_tags.tags_of_project(p1) == []


def test_project_tag_rename_conflict_raises(tmp_db: Path) -> None:
    t1 = repo_project_tags.create_tag("甲组").id
    t2 = repo_project_tags.create_tag("乙组").id
    with pytest.raises(ValueError):
        repo_project_tags.update_tag(t2, name=" 甲组 ")
    # 自己改自己不算冲突
    assert repo_project_tags.update_tag(t1, name="甲组 A") is not None


# ---------------- API 层 ----------------

@pytest.fixture
def client(tmp_db: Path) -> Iterator[TestClient]:
    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(tmp_db)
    from tests.conftest import _settings_for

    with TestClient(create_app(_settings_for(tmp_db.parent))) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def test_api_project_tag_crud_and_filter(client: TestClient) -> None:
    pid = _mk_project("API-工程甲")
    _mk_project("API-工程乙")

    t = _data(client.post("/api/project-tags", json={"name": "S11客户方"}))
    assert t["existed"] is False
    tid = t["tag"]["id"]

    again = _data(client.post("/api/project-tags", json={"name": " s11客户方 "}))
    assert again["existed"] is True
    assert again["tag"]["id"] == tid

    patched = _data(client.patch(f"/api/projects/{pid}", json={"tags": [tid]}))
    assert [x["id"] for x in patched["tags"]] == [tid]

    listed = _data(client.get("/api/projects", params={"tag": tid}))
    assert [x["id"] for x in listed["items"]] == [pid]
    assert listed["total"] == 1

    detail = _data(client.get(f"/api/projects/{pid}"))
    assert [x["id"] for x in detail["tags"]] == [tid]

    # 卡片上带的标签（列表接口一次带回，不让前端 N+1）
    assert any(x["id"] == tid and x["count"] == 1 for x in _data(client.get("/api/project-tags"))["items"])

    # 改名撞车 → 400 + 人话
    other = _data(client.post("/api/project-tags", json={"name": "S11供应商"}))["tag"]["id"]
    bad = client.patch(f"/api/project-tags/{other}", json={"name": "S11客户方"})
    assert bad.status_code == 400

    # tags 传脏值 → 400（不许写进库，否则筛选条上会出现空名标签）
    assert client.patch(f"/api/projects/{pid}", json={"tags": "not-a-list"}).status_code == 400
    assert client.patch(f"/api/projects/{pid}", json={"tags": [1, 2]}).status_code == 400

    rm = _data(client.request("DELETE", f"/api/project-tags/{tid}"))
    assert rm["unlinked"] == 1
    assert _data(client.get(f"/api/projects/{pid}"))["tags"] == []


def test_api_unknown_tag_filter_returns_empty(client: TestClient) -> None:
    """不存在的标签 id 筛选 → 空列表，而不是 500（前端可能拿到过期 id）。"""

    _mk_project("API-工程丙")
    got = _data(client.get("/api/projects", params={"tag": "nosuchtag"}))
    assert got["items"] == [] and got["total"] == 0


def test_api_stale_tag_id_is_ignored_not_500(client: TestClient) -> None:
    """贴一个**已被删掉**的标签 id：忽略它，其余标签照常落库。

    真实路径：用户开着两个标签页，在 A 页删掉某标签，回 B 页保存（B 页的清单是旧的）。
    修复前这里会撞 FOREIGN KEY constraint failed，冒成 500「服务内部错误」，整组标签全存不进去。
    断言的正是「合法标签不受牵连」：只忽略那一个死 id，不是整单失败。
    """

    pid = _mk_project("API-过期标签")
    alive = _data(client.post("/api/project-tags", json={"name": "S11还活着"}))["tag"]["id"]
    doomed = _data(client.post("/api/project-tags", json={"name": "S11待删"}))["tag"]["id"]
    _data(client.request("DELETE", "/api/project-tags/" + doomed))

    payload = {"tags": [alive, doomed, "never-existed"]}
    resp = client.patch("/api/projects/" + pid, json=payload)
    assert resp.status_code == 200, str(resp.status_code) + " " + resp.text[:300]
    got = _data(client.patch("/api/projects/" + pid, json=payload))
    assert [x["id"] for x in got["tags"]] == [alive]
    # 死 id 不该被写进关联表（写进去也指不到任何标签，筛选条会永远空一个）
    assert _data(client.get("/api/projects", params={"tag": doomed}))["items"] == []


def test_set_project_tags_dedupes_keeping_order(tmp_db: Path) -> None:
    """重复提交同一个标签只留一条（关联表是复合主键，靠 INSERT OR IGNORE 兜底）。

    注意 tags_of_project 是按标签名排序返回的（不是插入序），所以比集合而不是比序列。
    """

    p1 = _mk_project("去重")
    a = repo_project_tags.create_tag("甲标签").id
    b = repo_project_tags.create_tag("乙标签").id
    repo_project_tags.set_project_tags(p1, [a, b, a, b, a])
    got = repo_project_tags.tags_of_project(p1)
    assert sorted(t.id for t in got) == sorted([a, b])
    assert len(got) == 2      # 重复项没变成 5 行

