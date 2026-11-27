"""T-202「无需识别」的后端契约：旁听者不建档、不算待确认、工程能定稿。

用户场景（原话）：「整段音频里，有几个说话人仅仅简单的说了 1 句，实际上是不需要去识别
这几个人的……我也不知道他的名字，无需保存声纹，但工程里会因为这句话的存在而成为一个
未确定的状态。因此我需要快速确认掉这些语句的操作功能。」

三条入口都要钉住（语义必须一致，都是 no_need + corrected=1 + 清空归属 + 撤销样本）：
  * 说话人组标注   POST /speakers/{raw}/resolve   action=no_need
  * 多选批量       POST /utterances/reassign       action=no_need
  * 编码区间批量   POST /utterances/reassign-range action=no_need

在黄金样本的**用例级** pristine 副本上跑（每个用例都从「刚跑完流水线」的形态开始），
全部本地，不触发任何云端付费调用。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.constants import EMBED_DIM
from src.storage import db, repo_speakers, repo_utterances
from src.util.ids import new_id

# 黄金样本的黄金数字（与 test_api_smoke 同源）
UTTERANCES = 352
ENROLLABLE = 240
SHORT_SEGS = 112
# 每组的句数（speaker_raw → 总句数/可建库数），来自 TC-019~TC-026
GROUP_ROWS = {1: (146, 105), 2: (46, 26), 3: (7, 7), 4: (115, 72), 5: (7, 6), 6: (31, 24)}


@pytest.fixture
def env(pristine_golden: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """用例级隔离副本 + TestClient（用例会真实改库：标注 / 定稿流转）。"""

    db.close_thread_connection()
    db.init_db(pristine_golden["settings"].db_path)
    with TestClient(create_app(pristine_golden["settings"])) as c:
        yield {"client": c, "pid": str(pristine_golden["pid"])}
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def _cards(env: dict[str, Any]) -> dict[str, Any]:
    return _data(env["client"].get(f"/api/projects/{env['pid']}/speakers"))


def _card(env: dict[str, Any], raw: int) -> dict[str, Any]:
    got = [c for c in _cards(env)["cards"] if c["speaker_raw"] == raw]
    assert got, f"卡片里没有 speaker_raw={raw}"
    return got[0]


def _rows(env: dict[str, Any], raw: int) -> list[dict[str, Any]]:
    tr = _data(env["client"].get(f"/api/projects/{env['pid']}/transcript"))
    return [u for u in tr["utterances"] if u["speaker_raw"] == raw]


def _speaker(name: str) -> str:
    """直接建一个声纹档案（零向量中心；本文件只验字段语义，不做真实比对）。"""

    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name=name, center=numpy.zeros(EMBED_DIM, dtype=numpy.float32),
        color="#3B82F6", model_version="test",
    )
    return sid


# ---------------- 一、说话人组入口：resolve action=no_need ----------------


def test_resolve_group_no_need_marks_whole_group(env: dict[str, Any]) -> None:
    """整组标「无需识别」：全组 no_need + corrected，归属清空，不算待确认。

    与 unassign 的本质区别：unassign 回到 new（仍算待确认，等着建档）；
    no_need 是终局判定 —— pending 口径（candidate+new）里不再有它。
    """

    pid = env["pid"]
    before = _cards(env)
    assert before["pending_count"] == ENROLLABLE, "空库首跑：240 句可建库全部待标注"
    before_c5 = next(c for c in before["cards"] if c["speaker_raw"] == 5)

    d = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/5/resolve", json={"action": "no_need"}))
    assert d["action"] == "no_need" and d["speaker_raw"] == 5
    n5, e5 = GROUP_ROWS[5]
    assert d["applied"] == n5, "整组 7 句（含短片段）都应被标记"

    for u in _rows(env, 5):
        assert u["match_state"] == "no_need"
        assert u["corrected"] is True, "机器重认（skip_corrected）不得再碰它"
        assert u["speaker_id"] is None and u["candidates"] == []

    after = _cards(env)
    assert after["match_states"]["no_need"] == n5
    assert after["match_states"]["new"] == ENROLLABLE - e5
    assert after["match_states"]["short_follow"] == SHORT_SEGS - (n5 - e5)
    assert after["pending_count"] == ENROLLABLE - e5, "no_need 不算待确认"
    # 组卡片：状态就是 no_need；no_need 不计入「组内未认名」（终局判定，不再催用户）——
    # 标记前这 7 句都算未认名，标记后归零。
    c5 = _card(env, 5)
    assert c5["match_state"] == "no_need" and c5["speaker_id"] is None
    assert before_c5["unnamed_count"] == n5 and c5["unnamed_count"] == 0


def test_resolve_no_need_requires_no_consent_and_is_idempotent(env: dict[str, Any]) -> None:
    """no_need 不写声纹库 → 不需要知情同意；重复标记幂等（applied=0，不报错）。"""

    pid = env["pid"]
    url = f"/api/projects/{pid}/speakers/3/resolve"
    # 不传 consent 也必须成功（对比：confirm/new 缺 consent → 400 CONSENT_REQUIRED）
    d1 = _data(env["client"].post(url, json={"action": "no_need"}))
    n3, _ = GROUP_ROWS[3]
    assert d1["applied"] == n3
    d2 = _data(env["client"].post(url, json={"action": "no_need"}))
    assert d2["applied"] == 0, "已经是无需识别：幂等跳过"
    assert _cards(env)["match_states"]["no_need"] == n3, "重复标记不得多算"


def test_resolve_no_need_single_utterance(env: dict[str, Any]) -> None:
    """apply_all=false + utterance_id → 只标这一句（组里其余句子不动）。"""

    pid = env["pid"]
    rows = _rows(env, 2)
    target = rows[0]
    d = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/2/resolve",
        json={"action": "no_need", "apply_all": False, "utterance_id": target["id"]}))
    assert d["applied"] == 1
    after = {u["id"]: u for u in _rows(env, 2)}
    assert after[target["id"]]["match_state"] == "no_need"
    others = [u for u in after.values() if u["id"] != target["id"]]
    assert others and all(u["match_state"] != "no_need" for u in others), "只动点名的那一句"


def test_no_need_on_named_group_revokes_samples(env: dict[str, Any]) -> None:
    """先误建档再标「无需识别」：入库样本被撤销（revoked），中心重算，库不残留污染。"""

    pid = env["pid"]
    d = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve",
        json={"action": "new", "name": "路人甲", "consent": True}))
    sid = str(d["speaker_id"])
    assert d["samples"] > 0

    db.close_thread_connection()
    db.init_db(env["client"].app.state.vs.settings.db_path)
    assert repo_speakers.get_speaker(sid) is not None

    d2 = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve", json={"action": "no_need"}))
    assert d2["revoked_samples"] == d["samples"], "建档时入库的样本必须全部撤销"
    db.close_thread_connection()
    db.init_db(env["client"].app.state.vs.settings.db_path)
    assert repo_speakers.list_samples(sid) == [], "有效样本归零（revoked=1 仍可审计）"
    assert len(repo_speakers.list_samples(sid, include_revoked=True)) == d["samples"]
    assert all(u["match_state"] == "no_need" for u in _rows(env, 3))


def test_group_confirm_restores_no_need_rows(env: dict[str, Any]) -> None:
    """用户明确把整组认给某人时，旧的 no_need 不能继续残留。

    现场：一组句子先被标成「无需识别」，随后用户确认这组就是某人。旧 SQL 把
    ``corrected=1 AND speaker_id IS NULL`` 一律当成人工撤销保护，导致整组确认只改了
    组内原本自动识别的一句，其余 no_need 原样留着，卡片继续显示「无需识别」。
    """

    pid = env["pid"]
    sid = _speaker("恢复认名-甲")
    n3, _ = GROUP_ROWS[3]
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve", json={"action": "no_need"}
    ))

    d = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve",
        json={"action": "confirm", "speaker_id": sid, "apply_all": True, "consent": True},
    ))
    assert d["applied"] == n3
    assert d["restored_no_need"] == n3, "整组确认要明确报告恢复的无需识别句数"

    for u in _rows(env, 3):
        assert u["speaker_id"] == sid
        assert u["match_state"] == "auto"
        assert u["corrected"] is False
        assert u["candidates"] == []

    card = _card(env, 3)
    assert card["speaker_id"] == sid and card["name"] == "恢复认名-甲"
    assert card["match_state"] == "auto"
    assert card["no_need_count"] == 0


def test_speaker_card_prefers_named_rows_over_stale_no_need(env: dict[str, Any]) -> None:
    """组内已有人名时，卡片不能被一条残留 no_need 抢走代表状态。"""

    pid = env["pid"]
    sid = _speaker("卡片代表-甲")
    n3, _ = GROUP_ROWS[3]
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve", json={"action": "no_need"}
    ))
    uid = _rows(env, 3)[0]["id"]
    repo_utterances.update_utt(
        uid, speaker_id=sid, match_state="auto", confidence=None,
        candidates=[], corrected=False,
    )

    card = _card(env, 3)
    assert card["speaker_id"] == sid and card["name"] == "卡片代表-甲"
    assert card["match_state"] == "auto"
    assert card["no_need_count"] == n3 - 1


def test_speaker_card_separates_own_and_other_named_rows(env: dict[str, Any]) -> None:
    """同一 raw 组里混入其他人员时，卡片要能解释“总段数”和“当前人员段数”的差异。"""

    pid = env["pid"]
    sid_a = _speaker("卡片归属-甲")
    sid_b = _speaker("卡片归属-乙")
    rows = _rows(env, 3)
    n3, _ = GROUP_ROWS[3]
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/3/resolve", json={"action": "no_need"}
    ))

    for row, sid, state in (
        (rows[0], sid_a, "auto"),
        (rows[1], sid_a, "auto"),
        (rows[2], sid_b, "manual"),
    ):
        repo_utterances.update_utt(
            row["id"], speaker_id=sid, match_state=state,
            confidence=None, candidates=[], corrected=(state == "manual"),
        )

    card = _card(env, 3)
    assert card["named_count"] == 3
    assert card["own_named_count"] == 2
    assert card["other_named_count"] == 1
    assert card["no_need_count"] == n3 - 3
    assert card["speaker_id"] == sid_a


def test_all_groups_no_need_finalizes_project(env: dict[str, Any]) -> None:
    """六组全部标「无需识别」→ pending=0 → 工程直接定稿（用户要的就是这个出口）。"""

    pid = env["pid"]
    assert _data(env["client"].get(f"/api/projects/{pid}"))["status"] == "completed_need_review"
    for raw in sorted(GROUP_ROWS):
        _data(env["client"].post(
            f"/api/projects/{pid}/speakers/{raw}/resolve", json={"action": "no_need"}))
    cards = _cards(env)
    assert cards["pending_count"] == 0
    assert cards["match_states"] == {
        "auto": 0, "candidate": 0, "new": 0, "manual": 0,
        "short_follow": 0, "no_need": UTTERANCES,
    }
    assert _data(env["client"].get(f"/api/projects/{pid}"))["status"] == "finalized"


# ---------------- 二、批量 / 区间入口：与多选批量同内核 ----------------


def test_batch_reassign_no_need_then_idempotent(env: dict[str, Any]) -> None:
    """多选批量 action=no_need：改 3 句 → no_need；再来一次全部跳过（幂等）。"""

    pid = env["pid"]
    tr = _data(env["client"].get(f"/api/projects/{pid}/transcript"))
    uids = [u["id"] for u in tr["utterances"][:3]]

    d = _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign", json={"uids": uids, "action": "no_need"}))
    assert d["changed"] == 3 and d["skipped"] == 0
    assert d["match_states"]["no_need"] == 3
    live = {u["id"]: u for u in _data(
        env["client"].get(f"/api/projects/{pid}/transcript"))["utterances"]}
    for u in uids:
        assert live[u]["match_state"] == "no_need" and live[u]["speaker_id"] is None
        assert live[u]["corrected"] is True

    d2 = _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign", json={"uids": uids, "action": "no_need"}))
    assert d2["changed"] == 0 and d2["skipped"] == 3


def test_batch_no_need_revokes_previous_assignment(env: dict[str, Any]) -> None:
    """已改派给某人的句子再标「无需识别」：归属清空 + 样本撤销 + 老中心重算。"""

    pid = env["pid"]
    sid = _speaker("张三")
    tr = _data(env["client"].get(f"/api/projects/{pid}/transcript"))
    uids = [u["id"] for u in tr["utterances"][:2]]
    _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": uids, "action": "assign", "speaker_id": sid}))

    d = _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign", json={"uids": uids, "action": "no_need"}))
    assert d["changed"] == 2 and d["centers_rebuilt"] == 1, "老中心必须重算一次（去重）"
    live = {u["id"]: u for u in _data(
        env["client"].get(f"/api/projects/{pid}/transcript"))["utterances"]}
    for u in uids:
        assert live[u]["speaker_id"] is None and live[u]["match_state"] == "no_need"


def test_range_no_need_is_1_based_closed_interval(env: dict[str, Any]) -> None:
    """编码区间 #1~#3 → seq 0~2 恰好 3 句 no_need；#4 不受影响（口径与改派一致）。"""

    pid = env["pid"]
    d = _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign-range",
        json={"from_seq": 1, "to_seq": 3, "action": "no_need"}))
    assert d["selected"] == 3 and d["changed"] == 3
    tr = _data(env["client"].get(f"/api/projects/{pid}/transcript"))
    by_seq = {u["seq"]: u for u in tr["utterances"]}
    for s in (0, 1, 2):
        assert by_seq[s]["match_state"] == "no_need"
    assert by_seq[3]["match_state"] != "no_need", "闭区间右端之外不得被顺手带走"


# ---------------- 三、与机器路径的边界：rematch 不碰 no_need ----------------


def test_rematch_never_touches_no_need(env: dict[str, Any]) -> None:
    """重新认名（skip_corrected=1）不得推翻用户的「无需识别」判定。"""

    pid = env["pid"]
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/5/resolve", json={"action": "no_need"}))
    # rematch 要求声纹库非空：用 resolve 建档（model_version 自动与设置一致，
    # 避免直接 create_speaker 的 "test" 版本触发 _check_versions 抛异常）
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/6/resolve",
        json={"action": "new", "name": "库里有个人", "consent": True}))

    d = _data(env["client"].post(f"/api/projects/{pid}/rematch"))
    assert d["states"]["no_need"] == GROUP_ROWS[5][0], "rematch 后 no_need 计数不得变化"
    for u in _rows(env, 5):
        assert u["match_state"] == "no_need" and u["speaker_id"] is None


def test_full_rematch_can_restore_no_need_after_mistake(env: dict[str, Any]) -> None:
    """全量重认 + include_no_need=true 能把误标的一整批恢复后再匹配。"""

    pid = env["pid"]
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/5/resolve", json={"action": "no_need"}))
    _data(env["client"].post(
        f"/api/projects/{pid}/speakers/6/resolve",
        json={"action": "new", "name": "全量重认-库内人", "consent": True}))

    before = _data(env["client"].get(f"/api/projects/{pid}/speakers"))["match_states"]["no_need"]
    assert before == GROUP_ROWS[5][0]
    d = _data(env["client"].post(
        f"/api/projects/{pid}/rematch",
        json={"scope": "all", "preserve_manual": True, "include_no_need": True},
    ))
    assert d["scope"] == "all"
    assert d["reset_count"] >= before
    assert d["included_no_need"] is True
    assert d["states"]["no_need"] == 0, "误标的 no_need 应已被恢复并重新匹配"


def test_full_rematch_preserves_manual_confirmations(env: dict[str, Any]) -> None:
    """全量重认默认保护人工确认，不允许机器把 manual 结论翻掉。"""

    pid = env["pid"]
    created = _data(env["client"].post(
        f"/api/projects/{pid}/speakers/6/resolve",
        json={"action": "new", "name": "全量重认-人工保护", "consent": True}))
    sid = str(created["speaker_id"])
    row = _rows(env, 5)[0]
    _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign",
        json={"uids": [row["id"]], "action": "assign", "speaker_id": sid},
    ))

    d = _data(env["client"].post(
        f"/api/projects/{pid}/rematch",
        json={"scope": "all", "preserve_manual": True, "include_no_need": False},
    ))
    assert d["preserved_manual"] is True
    live = next(u for u in _rows(env, 5) if u["id"] == row["id"])
    assert live["speaker_id"] == sid
    assert live["match_state"] == "manual"
    assert live["corrected"] is True


# ---------------- 四、restore（撤销栈）能把 no_need 写回去 ----------------


def test_restore_can_undo_no_need(env: dict[str, Any]) -> None:
    """前端撤销栈走 restore 写回旧三列 —— no_need 也必须能被 Cmd+Z 回退。"""

    pid = env["pid"]
    tr = _data(env["client"].get(f"/api/projects/{pid}/transcript"))
    u = next(x for x in tr["utterances"] if x["speaker_raw"] == 5)
    before = {"speaker_id": u["speaker_id"], "match_state": u["match_state"],
              "corrected": u["corrected"]}
    _data(env["client"].post(
        f"/api/projects/{pid}/utterances/reassign", json={"uids": [u["id"]], "action": "no_need"}))
    d = _data(env["client"].post(
        f"/api/projects/{pid}/utterances/restore",
        json={"items": [{"uid": u["id"], **before}]}))
    assert d["changed"] == 1
    live = next(x for x in _data(
        env["client"].get(f"/api/projects/{pid}/transcript"))["utterances"] if x["id"] == u["id"])
    assert live["match_state"] == before["match_state"] and live["corrected"] == before["corrected"]
