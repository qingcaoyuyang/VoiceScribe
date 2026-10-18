"""设置页的三项增强（F1 导入配置 / F4 设置项搜索 / F7 磁盘按工程）。

锁死的是「用户当场提过的痒点」，以及**不新增端点的约束**：
  1. 导入配置必须复用 PUT /api/settings —— 白名单、语义校验、凭据拒收、写审计都在那条路上；
  2. 搜索框要跨分组匹配，且命中项所在分组能亮起来（不能只藏字段不亮分组）；
  3. 磁盘看板要能回答「哪个工程占的」，且名字由接口层补（files 层不碰数据库）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"


@pytest.fixture
def client(test_settings):
    from src.api.app import create_app

    with TestClient(create_app(test_settings)) as c:
        yield c


def _data(resp):
    body = resp.json()
    assert body.get("ok") is True, body
    return body["data"]


# ---------------- F1：导入配置 ----------------


def test_import_reuses_put_settings_contract(client) -> None:
    """导入走的就是 PUT：一次提交多项、越界项被拒、审计留痕 —— 不另开端点。"""

    payload = {"values": {"threshold_low": 0.58, "monthly_budget_yuan": 66.0}}
    data = _data(client.put("/api/settings", json=payload))
    assert data["tunable"]["threshold_low"] == 0.58
    assert data["tunable"]["monthly_budget_yuan"] == 66.0
    assert data["rejected"] == []

    items = _data(client.get("/api/audit-log?limit=20"))["items"]
    assert any(it.get("action") == "settings_update" for it in items)


def test_import_rejects_unknown_and_credential_keys(client) -> None:
    """导入文件里混进凭据/野键：必须被拒且不落库（照抄导出文件也不能塞凭据进来）。"""

    data = _data(client.put("/api/settings", json={"values": {
        "threshold_low": 0.61, "speech_api_key": "leaked", "whatever_key": 1,
    }}))
    assert data["tunable"]["threshold_low"] == 0.61
    assert "speech_api_key" in data["rejected"] and "whatever_key" in data["rejected"]


def test_import_frontend_hides_input_and_pickers() -> None:
    """前端：按钮 + 隐藏文件选择器；只挑可调键；复用 VS.putSettings。"""

    html = (WEB / "settings.html").read_text(encoding="utf-8")
    assert 'id="btn-import-config"' in html, "缺少「导入配置」按钮"
    assert 'id="btn-export-config"' in html, "导出按钮不能被顶掉"

    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "function wireImport()" in js and "function pickTunableFromFile(" in js
    assert 'accept: "application/json' in js, "文件选择器要限制 JSON"
    assert "FIELDS_BY_KEY.has(k)" in js, "只允许导入可调参数键"
    assert "VS.putSettings(keep)" in js, "导入必须复用既有的写设置接口"


# ---------------- F4：设置项搜索 ----------------


def test_settings_search_box_and_cross_group_filter() -> None:
    """搜索框在页面上，匹配面覆盖 key/label/hint，命中要亮对应分组。"""

    html = (WEB / "settings.html").read_text(encoding="utf-8")
    assert 'id="settings-search"' in html
    assert 'type="search"' in html
    assert 'id="settings-search-hint"' in html

    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "function wireSearch()" in js and "function applySearch()" in js
    assert "data-search" in js, "每个字段要带上可匹配的文本"
    assert "FIELDS_BY_KEY" in js
    assert "item.node.tagName === \"DETAILS\"" in js, "命中折叠块时要自动摊开"
    assert "markHits" in js, "命中后左侧导航要亮起来，而不是只藏字段"
    assert "wireSearch()" in js.split("async function main()", 1)[1], "main() 里要接上搜索"


def test_settings_search_matches_every_group_form() -> None:
    """每个可搜索块都要登记分组，否则搜索态下整个分组会被判成「无命中」而消失。"""

    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    groups = js.split("const GROUPS = [", 1)[1].split("\n];", 1)[0]
    forms = re.findall(r'\{ form: "([^"]+)"', groups)
    withgroup = re.findall(r'\{ form: "[^"]+", group: "([^"]+)"', groups)
    assert set(forms) <= {"form-interface", "form-speakers", "form-llm",
                          "form-profile", "form-cost", "form-storage"}
    assert len(withgroup) == len(forms), f"有分组没声明 group 字段：{forms} vs {withgroup}"
    assert set(withgroup) <= {"appearance", "speakers", "llm", "profile", "cost", "storage"}


def test_settings_search_escape_clears() -> None:
    """Esc 清空搜索：不能让用户为了退出搜索态去手动删字符。"""

    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    body = js.split("function wireSearch()", 1)[1].split("\nfunction ", 1)[0]
    assert 'e.key !== "Escape"' in body
    assert "box.blur()" in body, "Esc 之后要收手，别继续占着输入焦点"


def test_hidden_styles_declared_for_search() -> None:
    """.field-block 自带 display:block，会盖过 UA 的 [hidden] —— 必须显式补一条，
    否则「搜不到的东西照样占着屏幕」。"""

    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.field-block\[hidden\][^{]*\{\s*display:\s*none", css), (
        "缺少 .field-block[hidden] { display: none }"
    )
    assert ".settings-search-row" in css, "搜索框要有一行像样的样式"
    assert "th.sortable" in css, "磁盘表头要能点（可排序）"


# ---------------- F7：磁盘按工程 ----------------


def test_disk_projects_have_names_from_api(client) -> None:
    """接口层补齐工程名；查不到名字的目录回落成 id（并保留在清单里）。"""

    from src.storage import repo_projects

    pid = "diskname0001"
    repo_projects.create_project(pid=pid, name="季度会",
                                 source_path="", source_kind="upload", source_ext="wav")
    pdir = client.app.state.vs.settings.projects_dir / pid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "source.wav").write_bytes(b"s" * 2048)
    disk = _data(client.get("/api/settings/disk"))
    rows = disk["projects"]
    assert rows, "磁盘看板应当分工程列明细"
    assert all("name" in r and "bytes" in r for r in rows)
    hit = [r for r in rows if r["id"] == pid]
    assert hit, "新建的工程目录应当出现在明细里"
    assert hit[0]["name"] == "季度会"
    assert hit[0]["bytes"] >= 2048


def test_disk_projects_sorted_and_rendered() -> None:
    """前端按降序渲染成两列表，点行跳工程；名字缺失给「无主目录」标签。"""

    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "function renderProjectDisk(" in js
    assert "renderProjectDisk(host, d.projects)" in js
    assert "b.bytes - a.bytes" in js, "默认按占用降序"
    assert "/project.html?id=" in js, "点一行要去得了那个工程"
    assert "无主目录" in js, "名字查不到要显式标出来，不能静默隐藏"

