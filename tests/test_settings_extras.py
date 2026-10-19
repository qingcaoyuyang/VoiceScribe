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


# ---------------- F8：改完设置必须对**任务执行**立即生效 ----------------
#
# 事故形态（用户报的「改了纪要提示词，生成出来还是旧的那份」）：编排器是 AppState 上的
# 惰性单例，早期版本在构造时把 Settings **快照**成实例属性，于是 settings 表的在线覆盖
# 对 HTTP 路由即时生效、对任务执行却永远停在服务启动那一刻。用户能看见设置页显示的是
# 新值，生成出来的却还是内置默认 —— 没有报错、没有日志，最难查的一类。
#
# 因此这里钉两件事：编排器取到的是**最新** Settings；而且**任务链路**（ctx.settings）也
# 拿到新值，而不只是属性看起来变了。


def test_orchestrator_settings_follows_reload(client) -> None:
    """PUT /api/settings 之后，编排器取到的 Settings 必须是新的那一份（不是启动快照）。"""

    st = client.app.state.vs
    orch = st.orchestrator          # 惰性单例：这一次构造之后就该一直跟着 AppState 走
    assert orch.settings is st.settings, "编排器应当实时取 AppState.settings，而不是存快照"

    before = orch.settings.notes_prompt_template
    new_prompt = "你是极简纪要助手，只写结论 [序号]。"
    _data(client.put("/api/settings", json={"values": {"notes_prompt_template": new_prompt}}))

    assert st.settings.notes_prompt_template == new_prompt
    assert orch.settings.notes_prompt_template == new_prompt, (
        "改了设置但编排器还拿着旧快照 —— 纪要就会用过期提示词生成"
    )
    assert orch.settings is st.settings
    # 还原，别把这份设置带进同模块后面的用例
    _data(client.put("/api/settings", json={"values": {"notes_prompt_template": before}}))


def test_task_context_carries_the_reloaded_settings(tmp_path: Path) -> None:
    """任务链路拿到的必须是**新**设置 —— 属性对了还不够，ctx.settings 才是执行时读的那份。

    这里不跑真的纪要（那要 Provider 与逐字稿），只把作业入口截下来看 ctx：_execute 里
    `settings=self.settings` 那一行，正是当年把过期模板交到 notes/runner 手上的地方。
    """

    import asyncio

    from src.config import Settings
    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator
    from src.state import AppState
    from src.storage import db, repo_projects

    root = tmp_path / "data"
    root.mkdir()
    s = Settings(data_dir=root)
    db.close_thread_connection()
    db.init_db(s.db_path)
    try:
        state = AppState(settings=s)
        state.reload_settings()
        orch = TaskOrchestrator(s, EventBus(), state)   # 构造在「改设置」之前 —— 关键顺序
        pid = "ctxfresh0001"
        repo_projects.create_project(pid=pid, name="改设置之后跑的任务",
                                     source_path="", source_kind="upload", source_ext="wav")

        mine = "【后改的模板】逐字稿 → 纪要，[序号] 引用。"
        db.execute("INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES(?,?,0)",
                   ("notes_prompt_template", mine))
        state.reload_settings()

        seen: dict[str, str] = {}

        async def _capture(ctx, task_id: str, kind: str) -> None:
            seen["prompt"] = ctx.settings.notes_prompt_template

        orch._run_job = _capture  # type: ignore[method-assign]
        tid = asyncio.run(orch.enqueue(pid, kind="notes", ref_id="n1"))
        asyncio.run(orch.run_one(tid))

        assert seen.get("prompt") == mine, (
            "任务上下文里带的是旧提示词 —— 用户改完设置，下一次生成仍会用过期模板"
        )
    finally:
        db.close_thread_connection()


def test_orchestrator_falls_back_when_no_app_state() -> None:
    """CLI / 裸单测传 app_state=None：没有 AppState 可问，就回落构造时那份（行为不变）。"""

    from src.config import Settings
    from src.pipeline.events import EventBus
    from src.pipeline.orchestrator import TaskOrchestrator

    s = Settings(data_dir=Path("/tmp/vs-no-app-state"))
    orch = TaskOrchestrator(s, EventBus(), None)
    assert orch.settings is s, "没有 AppState 时必须回落，不能 AttributeError"


# ---------------- F9：内置提示词对照 + 弹层编辑器 ----------------
def test_prompt_defaults_endpoint_is_readonly_fact_source(client) -> None:
    """内置纪要提示词要给前端**原文**（不是摘要），且这条路只读、不新增写口。

    为什么必须有这个接口：设置页的 Prompt 留空即回落内置默认，用户看不到那份默认
    等于蒙着眼改 —— 他改的是「相对一个看不见的基线」的差异。这里把事实源（
    src/llm/prompts.py）原样交出去做对照，值本身不允许从这里写回。
    """

    from src.llm import prompts as llm_prompts

    data = _data(client.get("/api/settings/prompt-defaults"))
    p = data["prompts"]
    assert set(p) == {"notes_prompt_template", "notes_brief_prompt_template"}
    assert p["notes_prompt_template"]["system"] == llm_prompts.MD_SYSTEM_PROMPT
    assert p["notes_brief_prompt_template"]["system"] == llm_prompts.MD_BRIEF_SYSTEM_PROMPT
    # reduce 话术：逐字稿超长走 map-reduce 时会**额外追加**，自定义模板也照加 ——
    # 用户对照时必须看得见它，否则「我明明写了完整结构」会被误解。
    assert p["notes_prompt_template"]["reduce_appendix"] == llm_prompts.MD_REDUCE_PROMPT
    assert p["notes_brief_prompt_template"]["reduce_appendix"] == llm_prompts.MD_BRIEF_REDUCE_PROMPT
    assert "纪要" in p["notes_prompt_template"]["system"]

    # 只读：这个键不在 TUNABLE_KEYS 里，想从设置页写它一律被拒（不新增写库路径）。
    r = client.put("/api/settings", json={"values": {"prompt_defaults": "x"}})
    assert r.status_code == 400


def test_prompt_editor_is_a_dialog_not_inline() -> None:
    """3000+ 字的提示词不许塞进两栏 grid 就地编辑：就地只留摘要，编辑走弹层。"""

    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    edit = (WEB / "js" / "promptedit.js").read_text(encoding="utf-8")

    for key in ["notes_prompt_template", "notes_brief_prompt_template"]:
        assert f'key: "{key}"' in settings
    # 两个提示词字段都要标 editor: true，否则会继续渲染成 6 行小文本框
    assert settings.count("editor: true") >= 2, "两个提示词字段都要走弹层编辑器"
    assert 'readonly: "readonly"' in settings, "就地控件应当是只读摘要"
    assert "openPromptEditor(" in settings

    # 弹层必须落到 dialog 上（Esc / 点遮罩可关），而不是自己造一个浮层
    assert 'from "./api.js"' in edit and "dialog(" in edit
    assert "VS.promptDefaults()" in edit, "内置默认要从后端拉，不能在前端复制一份常量"
    # 草稿语义：改到一半关掉弹层不该偷偷改设置，所以弹层里的 textarea 是草稿，
    # 只有点「保存并生效」才回调 onSave。
    assert "onSave" in edit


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

