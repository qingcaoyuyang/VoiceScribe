"""设置页重构 + 浅色主题 的静态与接口契约（v0.9.0）。

锁死四件事（都是用户当场提出、后来退回过的点）：
  1. /api/settings 必须返回**出厂默认值**（defaults），否则「恢复默认」等于没恢复；
  2. 改设置必须进操作审计（谁在什么时候动了哪几项）；
  3. 设置页按用途分组，前端按钮与后端分组一一对应；
  4. 主题开关：theme.js 是 <head> 里的同步脚本（避免首帧闪白）、5 个页面各一颗按钮、
     浅色变量落在 style.css，且**顶栏按钮只绑一次**（曾出现点一下跳两档）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import TUNABLE_KEYS

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"

PAGES = [
    "index.html", "project.html", "record.html", "speakers.html", "settings.html",
    "knowledge.html",
]
GROUPS = ["overview", "appearance", "speakers", "glossary", "knowledge", "llm",
          "profile", "cost", "storage", "privacy"]


@pytest.fixture
def client(test_settings):
    from src.api.app import create_app

    with TestClient(create_app(test_settings)) as c:
        yield c


def _data(resp):
    body = resp.json()
    assert body.get("ok") is True, body
    return body["data"]


def test_settings_expose_factory_defaults(client) -> None:
    """「恢复默认」要有依据：defaults 必须覆盖全部 26 项可调键。"""

    data = _data(client.get("/api/settings"))
    defaults = data.get("defaults")
    assert isinstance(defaults, dict), "GET /api/settings 必须返回 defaults"
    assert set(defaults) == set(TUNABLE_KEYS), (
        f"defaults 键集与 TUNABLE_KEYS 不一致：缺 {sorted(set(TUNABLE_KEYS) - set(defaults))} / "
        f"多 {sorted(set(defaults) - set(TUNABLE_KEYS))}"
    )
    assert set(data.get("tunable", {})) == set(TUNABLE_KEYS)


def test_settings_defaults_ignore_db_and_env(client) -> None:
    """出厂默认必须是 dataclass 默认，不能被写库的覆盖污染 —— 否则「恢复默认」等于没恢复。"""

    _data(client.put("/api/settings", json={"values": {"threshold_high": 0.71}}))
    data = _data(client.get("/api/settings"))
    assert data["tunable"]["threshold_high"] == 0.71
    assert data["defaults"]["threshold_high"] == 0.80, "defaults 被库里覆盖带偏了"
    assert data["overrides"]["threshold_high"] == "0.71"


def test_put_settings_writes_audit(client) -> None:
    """改设置要留痕：PUT 之后审计日志里有一条 settings_update。"""

    _data(client.put("/api/settings", json={"values": {"threshold_low": 0.60}}))
    items = _data(client.get("/api/audit-log?limit=50"))["items"]
    hits = [it for it in items if it.get("action") == "settings_update"]
    assert hits, "PUT /api/settings 之后应有一条 settings_update 审计"
    blob = (hits[0].get("target") or "") + (hits[0].get("detail") or "")
    assert "threshold_low" in blob


def test_put_settings_rejects_out_of_range(client) -> None:
    """写库前必须校验：语义非法（high < low）拒收，且不落库。"""

    r = client.put("/api/settings", json={"values": {"threshold_high": 0.50}})
    assert r.status_code == 400, r.text
    assert r.json()["error_code"] == "INVALID_REQUEST"
    assert _data(client.get("/api/settings"))["tunable"]["threshold_high"] == 0.80


def test_put_settings_rejects_credentials(client) -> None:
    """凭据不在白名单：想从设置页改 API Key 一律拒收（H6）。"""

    r = client.put("/api/settings", json={"values": {"speech_api_key": "x"}})
    assert r.status_code == 400


def test_settings_page_has_grouped_panes() -> None:
    """设置页结构：data-group 分组块 + 每个 form 容器都在。

    v0.16.0 起多一个 `glossary`（术语表/热词）—— 它从工程页搬到了设置页，因为那张表
    **全系统共用一份**（见 src/storage/repo_glossary.py）。它没有可调参数，所以不在 GROUPS
    表单声明里，只在「左侧导航 + 分组块」这一层出现（顺序与 GROUPS 常量一致）。
    v0.18.0 的知识库连接同理，是独立凭据与连接测试区块。
    """

    text = (WEB / "settings.html").read_text(encoding="utf-8")
    found = re.findall(r'class="card settings-pane"[^>]*data-group="([^"]+)"', text)
    assert found, "settings.html 里没有 settings-pane 分组块"
    assert found == GROUPS, f"分组顺序/名称不对：{found}"
    for form in ["form-interface", "form-speakers", "form-llm", "form-profile",
                 "form-cost", "form-storage"]:
        assert f'id="{form}"' in text, f"缺少表单容器 #{form}"
    assert 'id="settings-nav"' in text and 'id="settings-body"' in text
    assert 'id="btn-glossary-edit"' in text, "术语表要在设置页有编辑入口"
    for field in ["kc-api-key", "kc-collection", "btn-kc-test", "btn-kc-load"]:
        assert f'id="{field}"' in text, f"知识库连接缺少 #{field}"
    assert "js/settings.js?v=8" in text, "改过设置页要抬版本号，否则用户 Chrome 拿到旧脚本"


def test_settings_nav_direct_dom_nodes() -> None:
    """v0.6.0 的事故教训：页签点击回调里必须直接拿 DOM 节点，不能包成 {button}/{node}。"""

    text = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "function renderNav()" in text
    assert "settings-nav-btn" in text
    nav = text.split("function renderNav()", 1)[1].split("\nfunction ", 1)[0]
    # 直接存 DOM 节点（Speakers 页 v0.6.0 的教训）；包装对象一律不允许。
    assert "items.push({ btn: btn" in nav.replace(" ", " "), "应当直接存节点字段"
    for bad in ["{ button }", "{button}", "{ node }", "{node}"]:
        assert bad not in nav, f"renderNav 里出现了包装对象 {bad}"
    assert "addEventListener" in nav
    assert "it.pane.hidden" in nav, "页签切换要直接改 DOM 节点的 hidden"


def test_settings_groups_cover_every_field() -> None:
    """不能有「孤儿」参数：26 项可调键每一项都要出现在某个分组里。"""

    text = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "const GROUPS = [" in text
    body = text.split("const GROUPS = [", 1)[1].split("\n];", 1)[0]
    for k in TUNABLE_KEYS:
        assert f'"{k}"' in body, f"分组里漏了参数 {k}"


def test_theme_script_is_head_sync_script() -> None:
    """首帧不能闪白：theme.js 必须是 <head> 里的普通脚本，不是 defer/module。"""

    theme = WEB / "js" / "theme.js"
    assert theme.is_file(), "缺少 web/js/theme.js"
    src = theme.read_text(encoding="utf-8")
    assert "vs_theme" in src and "data-theme" in src
    assert "prefers-color-scheme" in src, "跟随系统需要监听系统配色变化"
    assert "window.VSTheme" in src

    for page in PAGES:
        text = (WEB / page).read_text(encoding="utf-8")
        head = text.split("</head>", 1)[0]
        assert 'src="/js/theme.js"' in head, f"{page} 的 <head> 没引 theme.js"
        tag = re.search(r"<script[^>]*theme\.js[^>]*></script>", head)
        assert tag, f"{page} 的 theme.js 标签写法不对"
        assert "defer" not in tag.group(0) and "module" not in tag.group(0), (
            f"{page} 的 theme.js 不能 defer/module，否则首帧会闪白"
        )


def test_theme_button_once_per_page_and_bound_once() -> None:
    """顶栏一颗主题按钮；且只能有一处绑 click（曾绑两次 → 点一下跳两档）。"""

    for page in PAGES:
        text = (WEB / page).read_text(encoding="utf-8")
        assert text.count('id="theme-btn"') == 1, f"{page} 应有且仅有一颗 #theme-btn"
        assert 'id="theme-icon"' in text and 'id="theme-label"' in text

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert 'getElementById("theme-btn")' in api, "api.js 的 initTheme 应统一接管顶栏按钮"
    # 真正的检查是「谁绑了 click」，注释里提到按钮名不算（避免为了过测试去删注释）
    assert 'byId("theme-btn")' not in settings, (
        "settings.js 不该再绑一次顶栏主题按钮，否则点一下会 cycle 两档"
    )
    assert 'getElementById("theme-btn")' not in settings
    assert "initTheme()" in api


def test_light_theme_css_present() -> None:
    """浅色不是拍脑袋反色：要有整套 [data-theme=light] 语义变量与设置页骨架样式。"""

    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert '[data-theme="light"]' in css, "缺少浅色主题变量块"
    assert "--wave-progress" in css and "--grid-hot" in css
    for cls in [".settings-layout", ".settings-nav", ".settings-nav-btn", ".settings-pane",
                ".field-default", ".theme-toggle", ".subsection"]:
        assert cls in css, f"缺少设置页样式 {cls}"
    assert re.search(r"\.xs\s*\{", css), "全站提示小字用的 .xs 必须有字号定义"


def test_theme_aware_canvas_colors() -> None:
    """画布上的颜色（波形/矩阵/雷达）不能写死：换主题要重新取色。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert "export function cssColor(" in api, "缺 cssColor 取色工具"
    player = (WEB / "js" / "player.js").read_text(encoding="utf-8")
    assert "cssColor(" in player and "setThemeColors" in player
    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    # 深色值只允许作为 cssColor 的兜底参数出现，不能直接喂给 canvas
    assert 'cssColor("--grid-line"' in proj and 'cssColor("--grid-hot"' in proj, (
        "project.js 的矩阵色应走 cssColor 取主题变量"
    )
    assert "color: \"#4b5563\"" not in proj and "strokeStyle = \"#4b5563\"" not in proj
    speakers = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    assert "cssColor(" in speakers


def test_theme_js_in_syntax_gate() -> None:
    """theme.js 也要进前端语法门禁名单，否则它坏了没人拦。"""

    flow = (REPO_ROOT / "tests" / "test_frontend_flow.py").read_text(encoding="utf-8")
    assert '"theme.js"' in flow, "把 theme.js 加进 test_frontend_flow 的 JS_FILES"

