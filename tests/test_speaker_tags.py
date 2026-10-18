"""S10：声纹属性（性别/生日/爱好）、标签管理与自动配色（T-221~T-223）。

三条线各自的「为什么」：
  * 属性 —— 画像是拿发言文本推断人格，加上「已知事实（性别/年龄/爱好）」能让推断更准，
    但这些字段**不进任何识别链路**，缺失也不能让建档、导入、还原失败（老库 25 条档案
    建库时还没有这些列，一律是空串）。
  * 标签 —— 声纹一多，「翻十几屏找一个人」是主要痛点；标签是索引，不是权限，
    所以删标签只解除关联、绝不删人。
  * 配色 —— 旧的 10 色循环到第 11 个人就撞色，色块区分说话人直接失效，
    这不是「色板不好看」而是信息丢失。新口径是「离库里已有色最远」，且全程无随机数。
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy
import pytest
from fastapi.testclient import TestClient

from src.storage import db, repo_speakers
from src.util.ids import new_id


def _center(seed: int) -> numpy.ndarray:
    v = numpy.random.default_rng(seed).standard_normal(192).astype(numpy.float32)
    return v / numpy.linalg.norm(v)


def _mk(name: str, *, color: str = "#3B82F6", seed: int = 1, **extra: Any) -> str:
    sid = new_id()
    repo_speakers.create_speaker(
        sid=sid, name=name, center=_center(seed), color=color,
        model_version="mv-test", **extra,
    )
    return sid


# ---------------- 属性 ----------------

def test_speaker_attrs_roundtrip(tmp_db: Path) -> None:
    """性别/生日/爱好能存能读；不传时是空串（不是 NULL —— 前端不必处理两种「空」）。"""

    sid = _mk("张总", gender="male", birthday="1985-03-12", hobbies="钓鱼、越野")
    s = repo_speakers.get_speaker(sid)
    assert s is not None
    assert (s.gender, s.birthday, s.hobbies) == ("male", "1985-03-12", "钓鱼、越野")

    plain = repo_speakers.get_speaker(_mk("李工", seed=2))
    assert plain is not None
    assert (plain.gender, plain.birthday, plain.hobbies) == ("", "", "")


def test_attr_update_via_repo_whitelist(tmp_db: Path) -> None:
    """属性走 update_speaker 的白名单更新；空串是合法值（用户可以清空爱好）。"""

    sid = _mk("王小明", gender="other")
    repo_speakers.update_speaker(sid, hobbies="羽毛球")
    s = repo_speakers.get_speaker(sid)
    assert s is not None and s.hobbies == "羽毛球"
    repo_speakers.update_speaker(sid, hobbies="")
    s2 = repo_speakers.get_speaker(sid)
    assert s2 is not None and s2.hobbies == ""


# ---------------- 标签 CRUD ----------------

def test_tag_crud_and_counts(tmp_db: Path) -> None:
    """建/改/删 + count 只数未归档的人（否则「标签下 5 人」点进去只有 3 个）。"""

    a = _mk("甲", seed=1)
    b = _mk("乙", seed=2)
    t = repo_speakers.create_tag("客户方")
    repo_speakers.set_speaker_tags(a, [t.id])
    repo_speakers.set_speaker_tags(b, [t.id])
    repo_speakers.archive_speaker(b)

    rows = repo_speakers.list_tags(with_counts=True)
    assert [(r.name, r.count) for r in rows] == [("客户方", 1)]

    renamed = repo_speakers.update_tag(t.id, name="甲方")
    assert renamed is not None and renamed.name == "甲方"
    assert repo_speakers.get_tag_by_name("甲方") is not None

    n = repo_speakers.delete_tag(t.id)
    assert n == 2                      # 两处关联（含归档的那位）都要解除
    assert repo_speakers.get_tag(t.id) is None
    assert repo_speakers.tags_of_speaker(a) == []


def test_tag_same_name_reuses_existing(tmp_db: Path) -> None:
    """同名（归一后）不报错，返回已有标签 —— 用户「新建」一个已存在的名字，意图是「用它」。"""

    first = repo_speakers.create_tag("内部同事")
    again = repo_speakers.create_tag(" 内部同事 ")          # 前后空格也该折成同一个
    assert again.id == first.id
    assert len(repo_speakers.list_tags(with_counts=False)) == 1


def test_tag_rename_conflict_raises(tmp_db: Path) -> None:
    """改名撞到别的标签 → ValueError（路由转 400 人话），不会静默合并两个人共用的分类。"""

    t1 = repo_speakers.create_tag("客户")
    t2 = repo_speakers.create_tag("供应商")
    with pytest.raises(ValueError, match="已经有"):
        repo_speakers.update_tag(t2.id, name="客户")
    assert repo_speakers.get_tag(t1.id) is not None      # 原标签没被动
    assert repo_speakers.get_tag(t2.id) is not None


def test_tag_empty_name_rejected(tmp_db: Path) -> None:
    """空名标签无处可辨，直接拒（否则列表里会出现一个点不动的空白 chip）。"""

    with pytest.raises(ValueError, match="不能为空"):
        repo_speakers.create_tag("   ")


def test_set_speaker_tags_is_full_overwrite(tmp_db: Path) -> None:
    """整组覆盖：前端提交的是「最终选中集合」，连点两次结果一致（幂等，不会越加越多）。"""

    sid = _mk("甲")
    t1, t2, t3 = (repo_speakers.create_tag(n).id for n in ("A", "B", "C"))
    repo_speakers.set_speaker_tags(sid, [t1, t2])
    assert [t.name for t in repo_speakers.tags_of_speaker(sid)] == ["A", "B"]
    repo_speakers.set_speaker_tags(sid, [t2, t3])
    assert [t.name for t in repo_speakers.tags_of_speaker(sid)] == ["B", "C"]
    repo_speakers.set_speaker_tags(sid, [t2, t3])
    assert [t.name for t in repo_speakers.tags_of_speaker(sid)] == ["B", "C"]
    repo_speakers.set_speaker_tags(sid, [])
    assert repo_speakers.tags_of_speaker(sid) == []


def test_set_speaker_tags_ignores_stale_tag_id(tmp_db: Path) -> None:
    """已被删掉的标签 id 要忽略，不能让整组标签保存失败（与工程标签同一口径）。

    修复前：DELETE FROM speaker_tags 之后 INSERT 一个死 tag_id 会撞 ON DELETE CASCADE
    外键，冒成 500「服务内部错误」。多标签页里拿着过期清单提交是正常路径，
    该忽略而不是报错。
    """

    sid = _mk("过期标签人")
    alive = repo_speakers.create_tag("活着的").id
    doomed = repo_speakers.create_tag("待删的").id
    repo_speakers.delete_tag(doomed)

    repo_speakers.set_speaker_tags(sid, [alive, doomed, "never-existed"])
    assert [t.id for t in repo_speakers.tags_of_speaker(sid)] == [alive]


def test_tags_map_is_batched_and_speaker_ids_with_tag_filters_archived(tmp_db: Path) -> None:
    """列表页用的批量取标签 + 按标签筛人（默认排除归档）。"""

    a, b = _mk("甲", seed=1), _mk("乙", seed=2)
    c = _mk("丙", seed=3)
    t = repo_speakers.create_tag("客户方").id
    for sid in (a, b, c):
        repo_speakers.set_speaker_tags(sid, [t])
    repo_speakers.archive_speaker(c)

    m = repo_speakers.tags_map([a, b, new_id()])
    assert [x.name for x in m[a]] == ["客户方"]
    assert m[b] and not m[next(k for k in m if k not in (a, b))]

    live = repo_speakers.speaker_ids_with_tag(t)
    assert set(live) == {a, b}
    assert set(repo_speakers.speaker_ids_with_tag(t, include_archived=True)) == {a, b, c}


# ---------------- 配色引擎 ----------------

def test_palette_no_collision_beyond_ten() -> None:
    """旧口径（10 色循环）第 11 个人撞第 1 个，新口径 40 人两两不重色、且最坏一对仍可辨。

    顺带钉死「贪心必须优于黄金角」：黄金角只保证色相不挨着，25 人时最坏一对色差只有
    6.6、40 人掉到 3.75（已低于「看着是同一个色」的界线）。若有人把 distinct_colors
    退回黄金角，这条断言会立刻失败。
    """

    from src.constants import SPEAKER_PALETTE
    from src.util.color import delta_e, distinct_colors, palette_color_at

    def worst_pair(cols: list[str]) -> float:
        return min(
            delta_e(cols[i], cols[j]) for i in range(len(cols)) for j in range(i + 1, len(cols))
        )

    # 对照基线是**旧口径**：10 色循环到第 11 个人就与第 1 个人同色，这正是要修的问题。
    # 直接对历史色板取模复现，而不是断言新函数会撞（新口径本就不该撞）。
    old_cycle = [SPEAKER_PALETTE[i % len(SPEAKER_PALETTE)] for i in range(12)]
    assert old_cycle[10] == old_cycle[0], "旧口径的 10 色循环确实会撞（对照基线）"

    for n, floor in ((25, 10.0), (40, 7.0)):
        cols = distinct_colors(n)
        assert len(set(cols)) == n, f"{n} 个人里有重复颜色"
        got, golden = worst_pair(cols), worst_pair([palette_color_at(i) for i in range(n)])
        assert got >= floor, f"{n} 人时最接近的一对色差只有 {got:.2f}，用户会看错"
        assert got > golden, f"{n} 人时贪心({got:.2f}) 不比黄金角({golden:.2f}) 更能分开人"


def test_suggest_color_maximizes_min_distance_and_is_deterministic() -> None:
    """核心口径：最大化的不是平均距离而是**最小距离** —— 决定看错与否的是最近的那一对。"""

    from src.util.color import delta_e, suggest_color

    existing = ["#D03939", "#39D065", "#9139D0", "#3975D0"]
    pick = suggest_color(existing)
    assert pick == suggest_color(existing), "同一份库必须给同一个答案（无随机数）"
    got = min(delta_e(pick, c) for c in existing)
    # 穷举候选：任何一个候选都不能给出更大的「最小距离」
    from src.util.color import _candidates

    best = max(min(delta_e(c, e) for e in existing) for c in _candidates())
    assert got == pytest.approx(best, abs=1e-9)


def test_suggest_color_empty_and_invalid_input() -> None:
    """空库给 0 号色；非法历史色**不参与计算**（不是按中灰顶一个位置）。

    回归场景：库里有一条乱码色，若按中灰算，它就成了一个假的「已占用」竞争者，
    会把新人的颜色往旁边挤走 —— 结果与「这条脏数据不存在」不一致。
    """

    from src.util.color import palette_color_at, suggest_color

    assert suggest_color(None) == palette_color_at(0)
    assert suggest_color([]) == palette_color_at(0)
    assert suggest_color("not-a-color") == palette_color_at(0)
    # 三条脏数据全部淘汰 == 与空库等价；而不是按中灰挤出一个别的色
    assert suggest_color(["", "not-a-color", "#GGGGGG"]) == palette_color_at(0)
    # 脏数据混在好数据里时，结果只由好数据决定
    assert suggest_color(["#D03939", "junk"]) == suggest_color(["#D03939"])


def test_color_helpers_norm_and_parse() -> None:
    """归一入库：'3b82f6' / ' 3B82F6 ' → '#3B82F6'；非法 → None（调用方据此走自动配色）。"""

    from src.util.color import norm_hex, parse_hex

    assert parse_hex("#3b82f6") == (59, 130, 246)
    assert parse_hex("3B82F6") == (59, 130, 246)
    assert parse_hex("  #3b82f6  ") == (59, 130, 246)
    assert parse_hex("") is None and parse_hex(None) is None and parse_hex("#12345") is None
    assert norm_hex("3b82f6") == "#3B82F6"
    assert norm_hex("zzz") is None


def test_channel_to_byte_rounds_half_up_not_bankers() -> None:
    """刻意用「.5 向上」而不是内置 round()：后者是银行家舍入，会和 JS Math.round 差 1，
    前后端就变两个颜色（前端 paletteColor 与后端 palette_color 必须逐字节一致）。"""

    from src.util.color import _channel_to_byte

    assert _channel_to_byte(0.5 / 255.0) == 1      # round() 会给 0
    assert _channel_to_byte(1.5 / 255.0) == 2      # round() 会给 2（同）
    assert _channel_to_byte(2.5 / 255.0) == 3      # round() 会给 2（银行家：取偶）
    assert _channel_to_byte(0.0) == 0 and _channel_to_byte(1.0) == 255


def test_recolor_speakers_reassigns_and_is_idempotent(tmp_db: Path) -> None:
    """整库重排：撞色的老库被重排开；再点一次「改了 0 人」（用户不会怀疑按钮没生效）。"""

    for i in range(12):
        _mk(f"人{i:02d}", color="#3B82F6", seed=100 + i)     # 12 个人全同色 = 最坏情况
    r1 = repo_speakers.recolor_speakers()
    assert r1 == {"changed": 12, "total": 12}
    colors = [str(x["color"]) for x in db.query("SELECT color FROM speakers ORDER BY created_at,id")]
    assert len(set(colors)) == 12
    assert repo_speakers.recolor_speakers() == {"changed": 0, "total": 12}


def test_colors_in_use_excludes_archived(tmp_db: Path) -> None:
    """归档的人不再出现在工程页卡片上，他们的颜色不该继续压缩新人的选色空间。"""

    a = _mk("甲", color="#111111")
    b = _mk("乙", color="#222222", seed=2)
    repo_speakers.archive_speaker(b)
    assert repo_speakers.colors_in_use() == ["#111111"]
    assert set(repo_speakers.colors_in_use(include_archived=True)) == {"#111111", "#222222"}
    assert a


# ---------------- 画像 prompt 注入 ----------------

def test_render_speaker_info_empty_and_filled() -> None:
    """已知事实段落：全空返回空串（prompt 里不留一段空标题）；有值时带上性别/年龄/爱好，
    并明确标注这是**自述事实**，不是从发言推断出来的结论。"""

    from src.profile.prompts import render_speaker_info

    assert render_speaker_info(None) == ""
    assert render_speaker_info({}) == ""
    assert render_speaker_info({"gender": "", "birthday": "", "hobbies": ""}) == ""

    txt = render_speaker_info({"gender": "male", "birthday": "1985-03-12", "hobbies": "钓鱼"})
    assert "男" in txt and "1985-03-12" in txt and "钓鱼" in txt
    assert "自述" in txt, "必须写明这是用户提供的自述事实"
    # 全填时不许出现空标题：段落里不能有「- 性别：」后面什么都没有这种行
    assert "- ：" not in txt
    # 单字段各自也能成段（用户只填了性别是最常见的形态）
    only_gender = render_speaker_info({"gender": "other"})
    assert "其他" in only_gender and "生日" not in only_gender


def test_render_speaker_info_does_not_guess_age_from_partial_birthday() -> None:
    """只填了 MM-DD（不知道年份）时**不推算年龄** —— 猜一个数字塞进画像依据里比不填更糟。"""

    from src.profile.prompts import render_speaker_info

    txt = render_speaker_info({"gender": "female", "birthday": "03-12"})
    assert "岁" not in txt
    assert "女" in txt


def test_profile_prompt_requires_facts_not_be_used_as_personality_evidence() -> None:
    """性别/年龄/爱好是「背景」不是「证据」：提示词必须写死不得据此下人格结论。"""

    from src.profile import prompts

    sys_p = prompts.PROFILE_SYSTEM_PROMPT
    assert "背景已知信息" in sys_p or "自述" in sys_p
    assert "结论" in sys_p


# ---------------- API 层（golden 隔离副本 + TestClient）----------------

@pytest.fixture
def client(golden_copy: dict[str, Any]) -> Iterator[TestClient]:
    from src.api.app import create_app

    db.close_thread_connection()
    db.init_db(golden_copy["settings"].db_path)
    with TestClient(create_app(golden_copy["settings"])) as c:
        yield c
    db.close_thread_connection()


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, f"{resp.status_code} {resp.text[:400]}"
    body = resp.json()
    assert body["ok"] is True
    return body["data"]


def _enrollable_raws(client: TestClient, pid: str) -> list[int]:
    """黄金工程里可建库的 speaker_raw（建档需要有 ≥1.5s 的片段）。

    建档没有独立的 "POST /api/speakers" —— 真实入口是工程内的两个：
    整组 resolve 与单句 enroll。这里用前者（整组一次就能建出完整档案）。
    """

    cards = _data(client.get(f"/api/projects/{pid}/speakers"))["cards"]
    out = [int(c["speaker_raw"]) for c in cards if c["enrollable_count"] > 0]
    assert len(out) >= 2, f"黄金工程应至少有 2 个可建库的说话人组，实为 {out}"
    return out


def _build(client: TestClient, pid: str, raw: int, name: str, **extra: Any) -> Any:
    """整组件档（builder：走真实的 resolve 入口）。返回原始响应，好断言 400/409。"""

    body: dict[str, Any] = {"action": "new", "name": name, "consent": True}
    body.update(extra)
    return client.post(f"/api/projects/{pid}/speakers/{raw}/resolve", json=body)


def test_api_tags_crud_and_filter(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """标签接口全链路：建（同名复用 existed=true）→ 打给人 → ?tag= 筛 → 改名 → 删（解除关联）。"""

    pid = golden_copy["pid"]
    raw = _enrollable_raws(client, pid)[0]
    sid = _data(_build(client, pid, raw, "S10-标签甲", gender="male"))["speaker_id"]
    t = _data(client.post("/api/tags", json={"name": "S10客户方"}))
    assert t["existed"] is False
    tid = t["tag"]["id"]

    again = _data(client.post("/api/tags", json={"name": " s10客户方 "}))
    assert again["existed"] is True and again["tag"]["id"] == tid

    patched = client.patch(f"/api/speakers/{sid}", json={"tags": [tid]})
    assert patched.status_code == 200, patched.text
    assert [x["name"] for x in _data(patched)["tags"]] == ["S10客户方"]

    got = _data(client.get(f"/api/speakers/{sid}"))
    assert [x["id"] for x in got["tags"]] == [tid]
    listed = _data(client.get("/api/speakers", params={"tag": tid}))
    assert sid in [x["id"] for x in listed["items"]]
    not_in = _data(client.get("/api/speakers", params={"tag": "nosuchtag"}))
    assert sid not in [x["id"] for x in not_in["items"]]
    assert any(x["id"] == tid and x["count"] == 1 for x in _data(client.get("/api/tags"))["items"])

    conflict_tag = _data(client.post("/api/tags", json={"name": "S10供应商"}))["tag"]["id"]
    bad = client.patch(f"/api/tags/{conflict_tag}", json={"name": "S10客户方"})
    assert bad.status_code == 400 and "已经有" in bad.text

    rm = _data(client.request("DELETE", f"/api/tags/{tid}"))
    assert rm["unlinked"] == 1
    assert _data(client.get(f"/api/speakers/{sid}"))["tags"] == []


def test_api_gender_whitelist_but_legacy_records_still_pass(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """性别口径（S10 最关键的一条兼容决策）：

      * **完全不传 gender 字段** → 照常建档，落库为空串。库里 25 条历史档案是在
        这个字段出现之前建的，脚本化导入、.vsproj 还原、老调用方也都不带它 ——
        在这里硬性必填会把这些路径一起挡在门外；
      * **显式传了空值** → 400「性别为必填项」（表单漏选，不能悄悄存成空档）；
      * 非法值 → 400；生日格式错 → 400；合法属性 → 往返无损。
    """

    pid = golden_copy["pid"]
    raw = _enrollable_raws(client, pid)[0]

    bad = _build(client, pid, raw, "S10-坏性别", gender="unknown")
    assert bad.status_code == 400 and "性别" in bad.text

    blank = _build(client, pid, raw, "S10-空性别", gender="")
    assert blank.status_code == 400 and "必填" in blank.text

    ok_legacy = _build(client, pid, raw, "S10-老接口不带性别")
    assert ok_legacy.status_code == 200, ok_legacy.text
    assert repo_speakers.get_speaker(_data(ok_legacy)["speaker_id"]) is not None
    assert _data(client.get(f"/api/speakers/{_data(ok_legacy)['speaker_id']}"))["gender"] == ""

    # 生日：分隔符 - 与 / 都收（补零后统一存 YYYY-MM-DD），真假日期要分得清
    bad_birthday = _build(client, pid, raw, "S10-坏生日", birthday="1985年3月12日")
    assert bad_birthday.status_code == 400 and "生日" in bad_birthday.text
    assert _build(client, pid, raw, "S10-假生日", birthday="1985-02-30").status_code == 400
    assert _build(client, pid, raw, "S10-粘连生日", birthday="198503-12").status_code == 400

    sid = _data(_build(client, pid, raw, "S10-属性全填", gender="female",
                       birthday="1990-07-01", hobbies="阅读"))["speaker_id"]
    got = _data(client.get(f"/api/speakers/{sid}"))
    assert (got["gender"], got["birthday"], got["hobbies"]) == ("female", "1990-07-01", "阅读")


def test_api_auto_color_and_recolor(client: TestClient, golden_copy: dict[str, Any]) -> None:
    """不传 color → 后端现算（离库里已有色最远）；/api/speakers/recolor 一条命令重排全库。"""

    from src.util.color import norm_hex

    pid = golden_copy["pid"]
    raws = _enrollable_raws(client, pid)
    a = _data(_build(client, pid, raws[0], "S10-配色甲"))["speaker_id"]
    b = _data(_build(client, pid, raws[1], "S10-配色乙"))["speaker_id"]
    ca = _data(client.get(f"/api/speakers/{a}"))["color"]
    cb = _data(client.get(f"/api/speakers/{b}"))["color"]
    assert ca and cb and ca != cb, "两个人不传颜色时必须自动分到不同的色"
    # 入库即归一（大写 #RRGGBB）：前端拿到就能直接塞进 style，不必各自再补 '#'
    assert norm_hex(ca) == ca and norm_hex(cb) == cb

    bad = _build(client, pid, raws[0], "S10-坏颜色", color="红色")
    assert bad.status_code == 400

    r = _data(client.post("/api/speakers/recolor", json={}))
    assert r["total"] >= 2 and isinstance(r["changed"], int)
    assert _data(client.post("/api/speakers/recolor", json={}))["changed"] == 0


def test_api_audit_recorded_for_tag_and_recolor(client: TestClient) -> None:
    """标签是多人共用的分类、重排会动全库颜色 —— 两者都要留审计，事后能查「谁改的、改成什么」。"""

    _data(client.post("/api/tags", json={"name": "S10-审计标签"}))
    _data(client.post("/api/speakers/recolor", json={}))
    rows = db.query("SELECT action FROM audit_log ORDER BY id DESC LIMIT 20")
    actions = {str(r["action"]) for r in rows}
    assert "tag_create" in actions
    assert "speaker_recolor" in actions


def test_api_vsproj_roundtrip_carries_attrs_and_tags(
    client: TestClient, golden_copy: dict[str, Any]
) -> None:
    """.vsproj 往返：属性与标签随包走，且**标签按名字还原**（不是 id）。

    为什么单独钉这条：导出包会发给别人，包里的 tag id 在对方库里毫无意义 ——
    存名字才能在他机器上落成「同一个名字的标签」。属性同理（性别/生日/爱好是这个人
    的自述事实，不该在换台机器后丢掉）。

    这里刻意把「库里已有的人」先归档，逼导入走**新建分支**：已有的人会被按 name 复用
    （不重复建档、也就不读属性），只有新建分支才真正检验字段有没有随包传下去。
    """

    from src.storage import repo_speakers

    pid = golden_copy["pid"]
    raw = _enrollable_raws(client, pid)[0]
    sid = _data(_build(client, pid, raw, "S10-往返甲", gender="male",
                       birthday="1985-03-12", hobbies="钓鱼"))["speaker_id"]
    tid = _data(client.post("/api/tags", json={"name": "S10-往返标签"}))["tag"]["id"]
    _data(client.patch(f"/api/speakers/{sid}", json={"tags": [tid]}))

    blob = client.post(f"/api/projects/{pid}/export").content
    speakers = [json.loads(x) for x in
                zipfile.ZipFile(io.BytesIO(blob)).read("speakers.jsonl").decode().splitlines()
                if x.strip()]
    mine = next(s for s in speakers if s["name"] == "S10-往返甲")
    assert (mine["gender"], mine["birthday"], mine["hobbies"]) == ("male", "1985-03-12", "钓鱼")
    assert mine["tags"] == ["S10-往返标签"], "标签要按名字进包（id 换台机器就指错人）"

    # 归档原档案 → 导入时同名档案在活跃库里已不存在 → 走新建分支，字段才有机会被读
    repo_speakers.archive_speaker(sid)
    d = _data(client.post("/api/projects/import",
                          files={"file": ("S10.vsproj", blob, "application/zip")}))
    assert d["imported_speakers"] >= 1
    restored = repo_speakers.get_speaker_by_name("S10-往返甲")
    assert restored is not None and restored.id != sid
    assert (restored.gender, restored.birthday, restored.hobbies) == ("male", "1985-03-12", "钓鱼")
    assert [t.name for t in repo_speakers.tags_of_speaker(restored.id)] == ["S10-往返标签"]
