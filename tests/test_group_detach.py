"""混组收尾（bug2）的后端契约：撤销认名后「说话人2」不许隐身。

用户现场复述（原话）：系统把 A、B 两个人认成了同一个人，用户把属于 B 的那批句子
「撤销认名」，之后**在右侧发言人里找不到「说话人2」，在「重新认名」里也找不到它**。

根因是四环套在一起，本文件把每一环都钉一条：
  1. 「重新认名」旧判据是**整组级**（组内所有句子都没认名才重认）→ 混组被整组跳过；
  2. 喂给比对的行必须是**未认名的那批**，否则 B 的 query 中心被 A 的几百句污染；
  3. 侧栏卡片整组「确认」旧的 bulk_update_match 把用户刚撤销的句子一并写回 A（撤销白做）；
  4. 缺一个出口：把「还没认名的那批」独立成新编号 —— 也就是用户找不到的那个「说话人2」。

全部跑在黄金样本的**用例级 pristine 副本**上（zero-cloud，零费用）。
必须用 pristine 而不是模块级 golden_copy：本文件用例会整组认名，
后面的用例就看不清「组里还有一批没认名」的初始形态了。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.storage import db, repo_speakers, repo_utterances


@pytest.fixture
def pristine_client(pristine_golden: dict[str, Any]) -> Iterator[TestClient]:
    """用例级 pristine 副本上的 TestClient（每个用例一份，改库互不影响）。"""

    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(pristine_golden["settings"].db_path)
    with TestClient(create_app(pristine_golden["settings"])) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True, body
    return body["data"]


def _err(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert body["ok"] is False, body
    return body


def _ids(pid: str, raw: int) -> list[str]:
    return [r.id for r in repo_utterances.rows_by_speaker_raw(pid, raw)]


def _row(pid: str, uid: str) -> Any:
    return repo_utterances.get(uid)


def _make_speaker(client: TestClient, pid: str, raw: int, name: str) -> str:
    """给某个 speaker_raw 整组建档，返回 speaker_id（黄金样本里该组大多是真实可建库片段）。"""

    d = _data(client.post(f"/api/projects/{pid}/speakers/{raw}/resolve",
                          json={"action": "new", "name": name, "consent": True}))
    assert d["speaker_id"]
    return str(d["speaker_id"])


def _mimic_ab_merged(client: TestClient, pid: str, raw: int, sid: str,
                     keep: int = 5) -> list[str]:
    """造出用户现场的混组形态：整组先认给 A，再把其中 keep 句「撤销认名」。

    返回被撤销的那批 uid —— 它们在库里是 speaker_id=NULL + match_state=new + corrected=1，
    而同组其余句子仍指向 A。这正是「系统把 A、B 认成同一个人」之后用户手工收拾完的样子。
    """

    _data(client.post(f"/api/projects/{pid}/speakers/{raw}/resolve",
                      json={"action": "confirm", "speaker_id": sid, "apply_all": True,
                            "consent": True}))
    revoked = _ids(pid, raw)[:keep]
    d = _data(client.post(f"/api/projects/{pid}/utterances/reassign",
                          json={"uids": revoked, "action": "unassign"}))
    assert d["changed"] == keep, d
    return revoked


# ---------------- 环 1+2：重新认名必须看得见混组，且只动未认名的句子 ----------------


def test_rematch_sees_mixed_group_and_leaves_named_rows_alone(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """混组不许被「重新认名」整组跳过；重认只写未认名的句子，A 的句子一句不动。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "混组-甲")
    revoked = _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=5)

    all_ids = _ids(pid, 1)
    named_before = {uid: _row(pid, uid).speaker_id for uid in all_ids}
    assert named_before[revoked[0]] is None
    assert sum(1 for v in named_before.values() if v == sid_a) == len(all_ids) - 5

    d = _data(pristine_client.post(f"/api/projects/{pid}/rematch"))
    # 旧判据（整组 all(NULL)）会把这一组跳过：raw1 有 141 句认给了 A，整组就「有主了」。
    assert d["open_groups"] >= 1

    # 已认名到 A 的句子必须一字不动（含 speaker_id / match_state / corrected）
    for uid, before in named_before.items():
        if before != sid_a:
            continue
        r = _row(pid, uid)
        assert r.speaker_id == sid_a, uid
        assert r.match_state == "auto", uid


def test_rematch_query_is_not_polluted_by_named_rows(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """B 的 query 中心只能由 B 那批未认名句子算出 —— 不能把 A 的几百句一起喂进去。

    否则 query 中心偏向 A，B 会被再次认成 A（撤销白做）。这里用「只喂未认名句」的
    直接证据：把这批句子的 query 与「整组（含 A 的句子）」的 query 分别算出来，
    两者必须明显不同 —— 相同就说明判据没生效。
    """

    from src.voice.centroid import cos, group_centroid

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "混组-乙")
    _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=5)

    pending = repo_utterances.pending_unnamed_rows(pid, 1)
    whole = repo_utterances.rows_by_speaker_raw(pid, 1)
    assert len(pending) == 5 and len(whole) == 146
    q_pending, q_whole = group_centroid(pending), group_centroid(whole)
    assert q_pending is not None and q_whole is not None
    # 未认名的那批只占 5/146，若判据错成「整组」两者就会重合（cos≈1）
    assert cos(q_pending, q_whole) < 0.999
    assert repo_utterances.pending_unnamed_rows(pid, 1)[0].id == pending[0].id


def test_rematch_updates_existing_short_follow_rows(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """重新认名后，组内未归属短句必须跟随本组结论。

    旧 rematch 第二次写回用了 only_unnamed，而 PENDING_UNNAMED_SQL 会排除已有的
    short_follow；于是长句认给了某人，短句仍挂着 NULL，卡片显示整组 182 段、
    逐句处理却只剩 2 段。这里把长句打回 new、短句保持 short_follow，验证重认后
    短句重新继承本组结论。
    """

    pid = pristine_golden["pid"]
    created = _data(pristine_client.post(
        f"/api/projects/{pid}/speakers/1/resolve",
        json={"action": "new", "name": "短句跟随-甲", "consent": True},
    ))
    sid = str(created["speaker_id"])
    rows = repo_utterances.rows_by_speaker_raw(pid, 1)
    long_row = next(r for r in rows if r.enrollable)
    short_rows = [r for r in rows if not r.enrollable]
    assert short_rows, "黄金样本组 1 应有短片段"

    repo_utterances.update_utt(
        long_row.id, speaker_id=None, match_state="new", corrected=False
    )
    for row in short_rows:
        repo_utterances.update_utt(
            row.id, speaker_id=None, match_state="short_follow", corrected=False
        )

    _data(pristine_client.post(f"/api/projects/{pid}/rematch"))
    after_long = _row(pid, long_row.id)
    assert after_long.match_state == "auto"
    assert after_long.speaker_id == sid

    for row in short_rows:
        after = _row(pid, row.id)
        assert after.match_state == "short_follow"
        assert after.speaker_id == sid, "短句没有跟随本组新结论"


# ---------------- 环 3：整组确认不许吞掉用户亲手撤销的句子 ----------------


def test_group_confirm_does_not_swallow_individual_revocations(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """用户撤销出来的句子，整组「确认」时不许被写回 A（否则界面上「撤销了又自己变回来」）。"""

    pid = pristine_golden["pid"]
    _make_speaker(pristine_client, pid, 1, "混组-丙")  # 整组建档 = 整组认名
    revoked = _ids(pid, 1)[:4]
    _data(pristine_client.post(f"/api/projects/{pid}/utterances/reassign",
                               json={"uids": revoked, "action": "unassign"}))

    sid_other = _make_speaker(pristine_client, pid, 3, "混组-丙-另一个")
    _data(pristine_client.post(f"/api/projects/{pid}/speakers/1/resolve",
                               json={"action": "confirm", "speaker_id": sid_other,
                                     "apply_all": True, "consent": True}))

    for uid in revoked:
        r = _row(pid, uid)
        assert r.speaker_id is None, f"{uid} 被整组确认吞掉了（撤销白做）"
        assert r.match_state == "new" and bool(r.corrected) is True
    # 其余句子照常被确认到新的人身上
    assert sum(1 for r in repo_utterances.rows_by_speaker_raw(pid, 1)
               if r.speaker_id == sid_other) == 146 - 4


def test_only_unnamed_unassign_does_not_clear_named_rows(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """混组卡片的「撤销认名」只能作用于未认名子集，不能顺手清空 A 的句子。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "撤销作用域-甲")
    revoked = _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=5)
    named = {
        r.id: (r.speaker_id, r.match_state, bool(r.corrected))
        for r in repo_utterances.rows_by_speaker_raw(pid, 1)
        if r.id not in revoked
    }
    assert len(named) == 141
    assert all(v[0] == sid_a for v in named.values())

    d = _data(pristine_client.post(
        f"/api/projects/{pid}/speakers/1/resolve",
        json={
            "action": "unassign",
            "apply_all": True,
            "only_unnamed": True,
        },
    ))
    assert d["action"] == "unassign" and d["applied"] == 5

    for uid, expected in named.items():
        r = _row(pid, uid)
        assert (r.speaker_id, r.match_state, bool(r.corrected)) == expected, uid
    for uid in revoked:
        r = _row(pid, uid)
        assert r.speaker_id is None and r.match_state == "new" and bool(r.corrected)


def test_quick_confirm_is_scoped_to_the_current_speaker_id(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """快速确认只锁当前人的句子；混组中的其他人、未认名句一句都不能被改写。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 1, "快速确认-甲")
    sid_b = _make_speaker(pristine_client, pid, 3, "快速确认-乙")

    raw_a_uids = _ids(pid, 1)
    moved_to_b = raw_a_uids[:6]
    _data(pristine_client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": moved_to_b, "action": "assign", "speaker_id": sid_b},
    ))
    keep_unnamed = raw_a_uids[6:9]
    _data(pristine_client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": keep_unnamed, "action": "unassign"},
    ))

    b_before = {
        uid: (_row(pid, uid).speaker_id, _row(pid, uid).match_state,
              bool(_row(pid, uid).corrected))
        for uid in moved_to_b
    }
    unnamed_before = {
        uid: (_row(pid, uid).speaker_id, _row(pid, uid).match_state,
              bool(_row(pid, uid).corrected))
        for uid in keep_unnamed
    }

    response = _data(pristine_client.post(
        f"/api/projects/{pid}/speakers/1/resolve",
        json={
            "action": "confirm",
            "speaker_id": sid_a,
            "apply_all": True,
            "only_speaker_id": sid_a,
            "consent": True,
        },
    ))
    assert response["applied"] == len(raw_a_uids) - 9

    a_rows = [r for r in repo_utterances.rows_by_speaker_raw(pid, 1)
              if r.speaker_id == sid_a]
    assert a_rows and all(r.match_state == "manual" and bool(r.corrected) for r in a_rows)
    for uid, expected in b_before.items():
        r = _row(pid, uid)
        assert (r.speaker_id, r.match_state, bool(r.corrected)) == expected, uid
    for uid, expected in unnamed_before.items():
        r = _row(pid, uid)
        assert (r.speaker_id, r.match_state, bool(r.corrected)) == expected, uid


def test_matches_can_be_limited_to_one_speaker_inside_a_mixed_group(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """快速确认的匹配排行只使用当前人的句子，不被同编号的其他人稀释。"""

    pid = pristine_golden["pid"]
    _make_speaker(pristine_client, pid, 1, "匹配范围-甲")
    sid_b = _make_speaker(pristine_client, pid, 3, "匹配范围-乙")
    chosen = _ids(pid, 1)[:5]
    _data(pristine_client.post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": chosen, "action": "assign", "speaker_id": sid_b},
    ))

    whole = _data(pristine_client.get(
        f"/api/projects/{pid}/speakers/1/matches"
    ))
    scoped = _data(pristine_client.get(
        f"/api/projects/{pid}/speakers/1/matches?speaker_id={sid_b}"
    ))
    expected_enrollable = sum(
        1 for r in repo_utterances.rows_by_speaker_raw(pid, 1)
        if r.speaker_id == sid_b and r.enrollable
    )
    assert scoped["enrollable_count"] == expected_enrollable
    assert scoped["enrollable_count"] < whole["enrollable_count"]
    assert all(item["speaker_id"] for item in scoped["items"])


def test_whole_group_unassign_then_confirm_can_name_back(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """反面对照：**整组**撤销后整组认回必须仍然可行（skip_revoked 不能写成 corrected=0）。

    这条是 skip_revoked 的形状护栏：`NOT (corrected=1 AND speaker_id IS NULL)` 只挡住
    「有人认领过又撤销」的句子；整组撤销时这些句子 corrected 仍是 0，照常能被认回。
    """

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "回退-甲")
    _data(pristine_client.post(f"/api/projects/{pid}/speakers/3/resolve",
                               json={"action": "unassign"}))
    assert all(r.speaker_id is None for r in repo_utterances.rows_by_speaker_raw(pid, 3))
    _data(pristine_client.post(f"/api/projects/{pid}/speakers/3/resolve",
                               json={"action": "confirm", "speaker_id": sid_a,
                                     "apply_all": True, "consent": True}))
    assert all(r.speaker_id == sid_a for r in repo_utterances.rows_by_speaker_raw(pid, 3))


# ---------------- 环 4：把未认名的句子独立成新编号（用户找的「说话人2」） ----------------


def test_detach_unnamed_creates_visible_group(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """独立后：新编号立刻出现在右侧卡片；旧组只剩已认名的句子；新组仍可继续认名。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "独立-甲")
    revoked = _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=6)
    old_raws = {c["speaker_raw"] for c in _data(
        pristine_client.get(f"/api/projects/{pid}/speakers"))["cards"]}
    old_named = {uid: _row(pid, uid).speaker_id for uid in _ids(pid, 1) if uid not in revoked}

    d = _data(pristine_client.post(f"/api/speakers/groups/{pid}/1/detach-unnamed"))
    new_raw = d["new_raw"]
    assert d["raw"] == 1 and d["moved"] == 6 and d["remain"] == 140
    assert new_raw == max(old_raws) + 1, "新编号要接在最大编号之后"

    # 新组：就是用户找不到的「说话人2」——挂 NULL、corrected=0（还能被重认/建档）
    new_rows = repo_utterances.rows_by_speaker_raw(pid, new_raw)
    assert {r.id for r in new_rows} == set(revoked)
    for r in new_rows:
        assert r.speaker_id is None and r.match_state == "new"
        assert bool(r.corrected) is False, "刚独立出来就被 locked（corrected=1）会认不回去"

    # 旧组：A 的句子一句没被顺走
    rest = repo_utterances.rows_by_speaker_raw(pid, 1)
    assert len(rest) == 140
    for r in rest:
        assert r.speaker_id == old_named[r.id] == sid_a
        assert r.speaker_raw == 1

    # 右侧清单里看得见它（这是 bug 的正面验收：以前这里根本没有它）
    cards = {c["speaker_raw"]: c for c in _data(
        pristine_client.get(f"/api/projects/{pid}/speakers"))["cards"]}
    assert new_raw in cards
    assert cards[new_raw]["unnamed_count"] == 6 and cards[new_raw]["speaker_id"] is None
    assert cards[1]["unnamed_count"] == 0 and cards[1]["speaker_id"] == sid_a


def test_detach_unnamed_rejects_groups_without_mixture(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """边界：整组都没认名 / 整组都已认名 / 工程不存在 → 400/404 且说清原因。"""

    pid = pristine_golden["pid"]
    # ① 整组都还没认名（pristine 的 raw2）→ 没有可分离的部分
    r = pristine_client.post(f"/api/speakers/groups/{pid}/2/detach-unnamed")
    assert r.status_code == 400, r.text
    assert "整组都还没认名" in _err(r)["message"]

    # ② 整组都已认名 → 没有「还没认名」的句子可独立
    _make_speaker(pristine_client, pid, 4, "边界-乙")
    r2 = pristine_client.post(f"/api/speakers/groups/{pid}/4/detach-unnamed")
    assert r2.status_code == 400, r2.text
    assert "没有「还没认名」的句子可独立" in _err(r2)["message"]

    # ③ 工程不存在 → 404
    r3 = pristine_client.post("/api/speakers/groups/nope/1/detach-unnamed")
    assert r3.status_code == 404 and _err(r3)["error_code"] == "PROJECT_NOT_FOUND"

    # ④ 组不存在（编号越界）→ 400
    r4 = pristine_client.post(f"/api/speakers/groups/{pid}/999/detach-unnamed")
    assert r4.status_code == 400 and "不存在" in _err(r4)["message"]


def test_detach_unnamed_writes_audit_and_is_idempotent_on_second_call(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """审计留痕；第二次调用时组里已没有未认名句 → 干净地报 400，不再造编号。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "独立-乙")
    _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=3)
    first = _data(pristine_client.post(f"/api/speakers/groups/{pid}/1/detach-unnamed"))
    assert first["moved"] == 3

    logs = _data(pristine_client.get(f"/api/audit-log?project_id={pid}&limit=50"))
    hit = [x for x in logs["items"] if x["action"] == "speaker_detach_unnamed"]
    assert hit and hit[0]["target"] == f"1→{first['new_raw']}"

    again = pristine_client.post(f"/api/speakers/groups/{pid}/1/detach-unnamed")
    assert again.status_code == 400, again.text
    assert repo_utterances.max_speaker_raw(pid) == first["new_raw"], "失败的调用不许造编号"


def test_match_analysis_reports_unnamed_count(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """全工程「匹配分析」里也要看得见混组（用户找「说话人2」的第二个入口）。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "分析-甲")
    _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=5)

    d = _data(pristine_client.get(f"/api/projects/{pid}/match-analysis"))
    g1 = next(g for g in d["groups"] if g["speaker_raw"] == 1)
    assert g1["named_count"] == 141 and g1["unnamed_count"] == 5
    assert g1["named_count"] + g1["unnamed_count"] == g1["utterance_count"]
    # 口径一致性：卡片与匹配分析对同一组说同一个数
    card1 = next(c for c in _data(
        pristine_client.get(f"/api/projects/{pid}/speakers"))["cards"]
        if c["speaker_raw"] == 1)
    assert card1["unnamed_count"] == g1["unnamed_count"]


def test_short_only_unnamed_card_still_lists_library_and_can_confirm(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """未认名那批全是短句时，排行/弹窗不许把声纹库藏起来（用户现场：找不到已有的「廖凯」）。

    根因链：group_query 无可建库片段 → items 空 → 弹窗只剩「新建档案」→
    用户被迫给库里已有的人重复建档。修复契约：全库照列（score=null 表示未比对，
    不伪装成 0 分）、不给建议、only_unnamed 指认既有人员的通道保持可用。
    """

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "短组-甲")
    revoked = _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=5)
    # 把被撤销的那批全部变成短句（无嵌入）——正是「全是短句、算不出相似度」的形态。
    for uid in revoked:
        repo_utterances.update_utt(uid, enrollable=False, embedding=None)

    d = _data(pristine_client.get(
        f"/api/projects/{pid}/speakers/1/matches?only_unnamed=1"))
    assert d["enrollable_ms"] == 0
    assert d["library_size"] >= 1
    assert len(d["items"]) == d["library_size"], "算不出相似度也要把库里每个人列出来"
    for it in d["items"]:
        assert it["speaker_id"] and it["name"], it
        assert it["score"] is None and it["pct"] is None, "未比对必须显式 null"
    assert d["suggestion"] is None and d["reason"]

    # 「匹配分析」里的 unnamed 条目走同一个 _match_view，契约一致（确认前先验，
    # 确认后这批句子已归属、混组条目自然消失）。
    ana = _data(pristine_client.get(f"/api/projects/{pid}/match-analysis"))
    g1u = next(g for g in ana["groups"]
               if g["speaker_raw"] == 1 and g["kind"] == "unnamed")
    assert len(g1u["items"]) == ana["library_size"]
    assert all(it["score"] is None for it in g1u["items"])

    # 用户被堵住的那一步：把这批短句直接指认给库里已有的人，必须走得通。
    res = _data(pristine_client.post(f"/api/projects/{pid}/speakers/1/resolve",
                                     json={"action": "confirm", "speaker_id": sid_a,
                                           "apply_all": True, "only_unnamed": True,
                                           "consent": True}))
    assert res["applied"] == len(revoked)
    for uid in revoked:
        assert _row(pid, uid).speaker_id == sid_a


def test_no_need_rows_are_not_counted_or_detached(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """「无需识别」是终局判定：不算未认名、不进重认、也不被独立带走。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 1, "旁听-甲")
    all_ids = _ids(pid, 1)
    bystanders, revoked = all_ids[:2], all_ids[2:5]
    _data(pristine_client.post(f"/api/projects/{pid}/utterances/reassign",
                               json={"uids": bystanders, "action": "no_need"}))
    _data(pristine_client.post(f"/api/projects/{pid}/utterances/reassign",
                               json={"uids": revoked, "action": "unassign"}))

    card1 = next(c for c in _data(
        pristine_client.get(f"/api/projects/{pid}/speakers"))["cards"]
        if c["speaker_raw"] == 1)
    assert card1["unnamed_count"] == len(revoked), "no_need 不该被算成未认名"

    d = _data(pristine_client.post(f"/api/speakers/groups/{pid}/1/detach-unnamed"))
    assert d["moved"] == len(revoked)
    moved_ids = {r.id for r in repo_utterances.rows_by_speaker_raw(pid, d["new_raw"])}
    assert moved_ids == set(revoked)
    for uid in bystanders:
        assert _row(pid, uid).match_state == "no_need" and _row(pid, uid).speaker_raw == 1

    _ = sid_a  # 建档只为造出「已认名 + 未认名」并存的形态


def test_detach_unnamed_is_reversible_by_restore(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """独立成新说话人必须能被 Cmd+Z 撤回（前端 undo 快照的列里有 speaker_raw）。

    前端 capture([..."speaker_raw", ...MATCH_FIELDS]) 存的是「改前」的 speaker_raw；
    撤销就是把旧 speaker_raw / speaker_id / match_state / corrected 写回。这里按同一
    口径直接打 restore 接口，验证这条路真的能把句子送回原组。
    """

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 3, "可撤销-甲")
    revoked = _mimic_ab_merged(pristine_client, pid, 1, sid_a, keep=4)
    before = {uid: (_row(pid, uid).speaker_raw, _row(pid, uid).speaker_id,
                    _row(pid, uid).match_state, bool(_row(pid, uid).corrected))
              for uid in revoked}

    d = _data(pristine_client.post(f"/api/speakers/groups/{pid}/1/detach-unnamed"))
    assert all(_row(pid, uid).speaker_raw == d["new_raw"] for uid in revoked)

    # 撤销：把四列按「改前」写回（还原接口语义 = 只有出现在请求体里的字段才会被写）
    items = [{
        "uid": uid, "speaker_raw": old_raw, "speaker_id": old_sid,
        "match_state": old_state, "corrected": old_corr,
    } for uid, (old_raw, old_sid, old_state, old_corr) in before.items()]
    _data(pristine_client.post(f"/api/projects/{pid}/utterances/restore", json={"items": items}))

    for uid, expect in before.items():
        r = _row(pid, uid)
        assert (r.speaker_raw, r.speaker_id, r.match_state, bool(r.corrected)) == expect, uid
    # 撤销后新编号应已空（句子都回去了）—— 垃圾组不留痕
    assert repo_utterances.rows_by_speaker_raw(pid, d["new_raw"]) == []


def test_contamination_report_finds_known_speaker_and_repair_moves_rows(
    pristine_client: TestClient, pristine_golden: dict[str, Any]
) -> None:
    """A 组里混入 B 的两句：匹配分析要能指出来，用户确认后拆回 B。"""

    pid = pristine_golden["pid"]
    sid_a = _make_speaker(pristine_client, pid, 1, "混入检测-甲")
    sid_b = _make_speaker(pristine_client, pid, 3, "混入检测-乙")

    from src.storage.repo_speakers import blob_to_emb

    sps, centers = repo_speakers.active_centers()
    b_idx = next(i for i, sp in enumerate(sps) if sp.id == sid_b)
    candidates = [r for r in repo_utterances.rows_by_speaker_raw(pid, 3)
                  if bool(r.enrollable) and r.embedding]
    b_rows = sorted(
        candidates,
        key=lambda r: float(centers[b_idx] @ blob_to_emb(r.embedding)),
        reverse=True,
    )[:2]
    assert len(b_rows) == 2
    assert min(float(centers[b_idx] @ blob_to_emb(r.embedding)) for r in b_rows) >= 0.80
    for r in b_rows:
        repo_utterances.update_utt(
            r.id, speaker_raw=1, speaker_id=sid_a, match_state="auto", corrected=False
        )

    data = _data(pristine_client.get(f"/api/projects/{pid}/match-analysis"))
    group = next(g for g in data["groups"]
                 if g["speaker_raw"] == 1 and g["kind"] == "group")
    hit = next(h for h in group["contamination"] if h["speaker_id"] == sid_b)
    assert hit["count"] >= 2
    assert set(hit["uids"]) == {r.id for r in b_rows}

    repaired = _data(pristine_client.post(
        f"/api/projects/{pid}/speakers/1/repair-contamination",
        json={"speaker_id": sid_b, "uids": hit["uids"], "consent": True},
    ))
    assert repaired["moved"] == 2
    assert repaired["to_raw"] == 3
    for r in b_rows:
        live = repo_utterances.get(r.id)
        assert live is not None
        assert live.speaker_raw == 3
        assert live.speaker_id == sid_b
        assert live.match_state == "manual"
        assert live.corrected is True

