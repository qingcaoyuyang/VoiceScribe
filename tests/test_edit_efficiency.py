"""S1 编辑效率的后端契约（T-103 撤销原语 / T-104 批量改派）。

在黄金样本的**隔离副本**上跑（golden_copy），真实改库也不会污染其它用例；
全部本地，不触发任何云端付费调用。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.constants import EMBED_DIM
from src.storage import db, repo_speakers
from src.util.ids import new_id


@pytest.fixture
def client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    """每个用例一个 TestClient（lifespan 在本用例的事件循环里起停）。"""

    from src.api.app import create_app

    src = golden_copy
    db.close_thread_connection()
    db.init_db(src["settings"].db_path)
    with TestClient(create_app(src["settings"])) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def _err(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert body["ok"] is False
    return body


def _speaker(name: str) -> str:
    """直接建一个声纹档案（中心用零向量；本用例只验改派/还原的字段语义）。"""

    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name=name, center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#3B82F6", model_version="test",
    )
    return sid


def _snapshot(client: TestClient, pid: str, uids: list[str]) -> list[dict[str, Any]]:
    """取这几句「说话人相关四列」的当前值（撤销就是把这四列写回去）。"""

    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    by_id = {u["id"]: u for u in tr["utterances"]}
    return [
        {
            "uid": u,
            "speaker_id": by_id[u]["speaker_id"],
            "match_state": by_id[u]["match_state"],
            "corrected": by_id[u]["corrected"],
        }
        for u in uids
    ]


def _seed_uids(client: TestClient, pid: str, n: int) -> list[str]:
    """挑 n 句「有说话人分组」的普通句子当靶子。"""

    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    return [u["id"] for u in tr["utterances"] if u["speaker_raw"] is not None][:n]


def test_batch_assign_then_restore_is_exact(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """T-104 + T-103：批量改派 → 撤销（restore）后，四列逐字段回到旧值。"""

    pid = str(golden_copy["pid"])
    sid = _speaker("张三")
    uids = _seed_uids(client, pid, 3)
    assert len(uids) == 3
    before = _snapshot(client, pid, uids)

    d = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "assign", "speaker_id": sid},
    ))
    assert d["changed"] == 3 and d["skipped"] == 0
    assert d["match_states"]["manual"] == 3

    after = {(r["uid"], r["speaker_id"], r["match_state"], r["corrected"]) for r in _snapshot(client, pid, uids)}
    assert after == {(u, sid, "manual", True) for u in uids}

    # 撤销 = 用旧值再写一次库（DB 是唯一真相，刷新后依然正确）
    r = _data(client.post(
        f"/api/projects/{pid}/utterances/restore",
        json={"items": [
            {"uid": b["uid"], "speaker_id": b["speaker_id"],
             "match_state": b["match_state"], "corrected": b["corrected"]}
            for b in before
        ]},
    ))
    assert r["changed"] == 3 and r["skipped"] == 0
    assert _snapshot(client, pid, uids) == before


def test_restore_does_not_touch_columns_absent_from_body(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """restore 只写请求体里出现过的列：撤文字不该顺手改说话人（T-103 的边界）。"""

    pid = str(golden_copy["pid"])
    sid = _speaker("李四")
    uids = _seed_uids(client, pid, 2)
    _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "assign", "speaker_id": sid},
    ))
    target = uids[0]
    old_text = next(
        u["text"] for u in _data(client.get(f"/api/projects/{pid}/transcript"))["utterances"]
        if u["id"] == target
    )

    _data(client.post(
        f"/api/projects/{pid}/utterances/restore",
        json={"items": [{"uid": target, "text": old_text + "补"}]},
    ))
    row = next(
        u for u in _data(client.get(f"/api/projects/{pid}/transcript"))["utterances"]
        if u["id"] == target
    )
    assert row["text"] == old_text + "补"
    assert row["words"] == [], "改文字必须清空词级时间戳（旧词切分已不匹配）"
    assert row["speaker_id"] == sid and row["match_state"] == "manual", "说话人列不该被碰"


def test_batch_unassign_and_confirm_semantics(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """T-104：unassign 回到「说话人N」；对没有归属的句子 confirm 只跳过不报错。"""

    pid = str(golden_copy["pid"])
    sid = _speaker("王五")
    uids = _seed_uids(client, pid, 2)
    _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "assign", "speaker_id": sid},
    ))

    d = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "unassign"},
    ))
    assert d["changed"] == 2
    rows = {u["id"]: u for u in _data(client.get(f"/api/projects/{pid}/transcript"))["utterances"]}
    for u in uids:
        assert rows[u]["speaker_id"] is None
        assert rows[u]["match_state"] == "new" and rows[u]["corrected"] is True

    # 已经没人可确认了 → 全部跳过，但请求本身仍成功（幂等，不抛错）
    d2 = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "confirm"},
    ))
    assert d2["changed"] == 0 and d2["skipped"] == 2


def test_batch_reassign_guards(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """关卡：缺 speaker_id / 声纹不存在 / 空列表 / 工程不存在。"""

    pid = str(golden_copy["pid"])
    uids = _seed_uids(client, pid, 1)
    base = f"/api/projects/{pid}/utterances/reassign"

    assert client.post(base, json={"uids": uids, "action": "assign"}).status_code == 400
    r = client.post(base, json={"uids": uids, "action": "assign", "speaker_id": "nope"})
    assert r.status_code == 404 and _err(r)["error_code"] == "SPEAKER_NOT_FOUND"
    assert client.post(base, json={"uids": [], "action": "confirm"}).status_code == 400
    r = client.post("/api/projects/nope/utterances/reassign", json={"uids": ["x"], "action": "confirm"})
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_restore_skips_foreign_and_unknown_uids(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """restore 遇到不存在的 uid / 别的工程的 uid 只跳过，不整批失败。"""

    pid = str(golden_copy["pid"])
    uid = _seed_uids(client, pid, 1)[0]
    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    old = next(u["text"] for u in tr["utterances"] if u["id"] == uid)

    d = _data(client.post(
        f"/api/projects/{pid}/utterances/restore",
        json={"items": [{"uid": "nope-nope", "text": "x"}, {"uid": uid, "text": old + "校"}]},
    ))
    assert d["changed"] == 1 and d["skipped"] == 1


def _by_seq(client: TestClient, pid: str) -> dict[int, dict[str, Any]]:
    """逐字稿按 seq 建索引（seq 是 0-based 的库内顺序号，界面 #N = seq+1）。"""

    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    return {u["seq"]: u for u in tr["utterances"]}


def _live(client: TestClient, pid: str) -> dict[str, dict[str, Any]]:
    """按 id 取当前最新一行（改派后重拉，避免拿旧快照断言）。"""

    tr = _data(client.get(f"/api/projects/{pid}/transcript"))
    return {u["id"]: u for u in tr["utterances"]}


def test_reassign_range_is_1_based_closed_interval(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """T-201：按编码区间改派 —— 界面 #1 命中 seq=0（1-based 换算只在后端一处发生）。

    用户原话：「每一行的讲话需要有一个编码，然后我可以指定从编码多少到多少，把这些都
    调成同一个人」。这里钉住「编码 1~3 = 库里前 3 句」这个口径：差 1 是最容易写错的地方。
    """

    pid = str(golden_copy["pid"])
    sid = _speaker("区间甲")
    seqs = _by_seq(client, pid)
    assert {0, 1, 2, 3} <= set(seqs)

    d = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign-range",
        json={"from_seq": 1, "to_seq": 3, "action": "assign", "speaker_id": sid},
    ))
    assert d["selected"] == 3 and d["changed"] == 3 and d["skipped"] == 0
    assert d["from_seq"] == 1 and d["to_seq"] == 3  # 回显口径，前端可如实展示

    live = _live(client, pid)
    for s in (0, 1, 2):
        u = live[seqs[s]["id"]]
        assert u["speaker_id"] == sid
        assert u["match_state"] == "manual" and u["corrected"] is True
    # 闭区间右端：#4（seq=3）不在 1~3 内，不能被顺手带走
    assert live[seqs[3]["id"]]["speaker_id"] != sid


def test_reassign_range_subset_and_unassign(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """T-201：区间是真子集（只动区间内的句子）；unassign 把区间放回「说话人N」。

    口径提醒：请求里的 from_seq/to_seq 是**界面编码**（1-based）。所以「#5~#8」= seq 4~7 ——
    下面用 code - 1 显式换算，免得把接口自己的 1-based 又当成 0-based 再错一次。
    """

    pid = str(golden_copy["pid"])
    sid = _speaker("区间乙")
    seqs = _by_seq(client, pid)
    assert {4, 5, 6, 7} <= set(seqs)

    d0 = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign-range",
        json={"from_seq": 5, "to_seq": 8, "action": "assign", "speaker_id": sid},
    ))
    assert d0["selected"] == 4 and d0["changed"] == 4

    d1 = _data(client.post(
        f"/api/projects/{pid}/utterances/reassign-range",
        json={"from_seq": 6, "to_seq": 7, "action": "unassign"},
    ))
    assert d1["selected"] == 2 and d1["changed"] == 2

    live = _live(client, pid)
    for code in (5, 8):  # 区间两端仍在，证明子区间没有越界到大区间
        assert live[seqs[code - 1]["id"]]["speaker_id"] == sid
    for code in (6, 7):  # 「#6~#7」被撤销，回到空白
        u = live[seqs[code - 1]["id"]]
        assert u["speaker_id"] is None and u["match_state"] == "new"
        assert u["corrected"] is True


def test_reassign_range_guards(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """关卡：反向区间 / 越界区间 / 缺 speaker_id / 声纹不存在 / 工程不存在 / 编码 < 1。"""

    pid = str(golden_copy["pid"])
    base = f"/api/projects/{pid}/utterances/reassign-range"
    total = len(_data(client.get(f"/api/projects/{pid}/transcript"))["utterances"])

    # 反向：起点大于终点 → 400（提示里给出实际收到的两端）
    r = client.post(base, json={"from_seq": 9, "to_seq": 3, "action": "unassign"})
    assert r.status_code == 400
    assert "9" in _err(r)["message"] and "3" in _err(r)["message"]

    # 越界：全在工程序号之外 → 400，且把「本工程共 N 句」告诉用户，便于自查
    r = client.post(base, json={"from_seq": total + 1, "to_seq": total + 9,
                                "action": "unassign"})
    assert r.status_code == 400
    assert str(total) in _err(r)["message"]

    # 编码下界是 1（库内 seq 从 0 起，但界面不暴露 #0）
    r = client.post(base, json={"from_seq": 0, "to_seq": 1, "action": "unassign"})
    assert r.status_code == 400 and _err(r)["error_code"] == "INVALID_REQUEST"

    # assign 必须给 speaker_id；给的档案不存在 → SPEAKER_NOT_FOUND
    assert client.post(base, json={"from_seq": 1, "to_seq": 2,
                                   "action": "assign"}).status_code == 400
    r = client.post(base, json={"from_seq": 1, "to_seq": 2, "action": "assign",
                                "speaker_id": "nope"})
    assert r.status_code == 404 and _err(r)["error_code"] == "SPEAKER_NOT_FOUND"

    # 工程不存在
    r = client.post("/api/projects/nope/utterances/reassign-range",
                    json={"from_seq": 1, "to_seq": 2, "action": "confirm"})
    assert r.status_code == 404 and _err(r)["error_code"] == "PROJECT_NOT_FOUND"


def test_reassign_range_is_undoable(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """T-201 + T-103：区间改派走的是同一套改派语义 —— 因此可用 restore 精确回退。"""

    pid = str(golden_copy["pid"])
    sid = _speaker("区间丙")
    uids = _seed_uids(client, pid, 2)
    before = _snapshot(client, pid, uids)

    _data(client.post(
        f"/api/projects/{pid}/utterances/reassign-range",
        json={"from_seq": 1, "to_seq": 2, "action": "assign", "speaker_id": sid},
    ))
    after = _snapshot(client, pid, uids)
    assert all(r["speaker_id"] == sid for r in after)

    _data(client.post(
        f"/api/projects/{pid}/utterances/restore",
        json={"items": [{"uid": u, **{k: v for k, v in b.items() if k != "uid"}}
                        for u, b in zip(uids, before, strict=True)]},
    ))
    assert _snapshot(client, pid, uids) == before
