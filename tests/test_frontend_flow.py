"""前端静态契约测试（《03》§5 T-070~T-073 的离线部分）。

不跑浏览器（MVP 无 Playwright 依赖，H2：不引入额外服务），改为三层静态验证：
  1. 文件齐全 + ES module 语法过关（有 node 才跑，没有则跳过语法层）；
  2. JS 里引用的 DOM id 必须真实存在于对应 HTML（wireToolbar 的映射也算引用）；
  3. 全部前端资源同源：不允许出现任何外部 http(s)/CDN 引用（离线可用，H7）。
再用 TestClient 验证 FastAPI 静态挂载真的把 6 个页面 + /js + /css /vendor 挂上了。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"

PAGES = [
    "index.html", "project.html", "record.html", "settings.html", "speakers.html",
    "knowledge.html",
]
JS_FILES = ["api.js", "theme.js", "list.js", "project.js", "settings.js", "speakers.js",
            "player.js", "progress.js", "transcript.js", "annotate.js",
            "undo.js", "glossary.js", "record.js", "record-trim.js", "record-editor.js",
            "match_ui.js", "promptedit.js",
            "taskdock.js", "knowledge.js", "commandpalette.js", "graph.js"]


def test_web_files_exist() -> None:
    """6 个页面 + 全部自研 JS + CSS + vendor 全部在位（交付完整性）。"""

    for page in PAGES:
        p = WEB / page
        assert p.is_file(), f"缺少页面 {page}"
        assert p.stat().st_size > 500, f"{page} 内容可疑地小"
    for js in JS_FILES:
        p = WEB / "js" / js
        assert p.is_file(), f"缺少脚本 js/{js}"
    assert (WEB / "css" / "style.css").is_file()
    assert (WEB / "vendor" / "wavesurfer.min.js").is_file()
    assert (WEB / "vendor" / "wavesurfer-regions.min.js").is_file()


def test_js_syntax_with_node() -> None:
    """自研 JS（见 JS_FILES）必须能以 **ES module** 解析通过。

    这里刻意走 stdin + ``--input-type=module``，而不是 ``node --check 文件.js``：
    后者对 ``.js`` 一律按 CommonJS script 解析，遇到 ES module 的 ``import`` 会直接放弃，
    于是**括号不配对这类真正的语法错误根本不会被报出来**。v0.11.0 的事故就是这么漏的 ——
    ``settings.js`` 里多了一个 ``)``，``node --check`` 报 exit 0，浏览器却整页 SyntaxError，
    设置页所有动态渲染（导航/表单/搜索）全死。用 module 模式解析才是浏览器真实的判定口径。
    """

    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node，跳过语法检查")
    failures: list[str] = []
    for js in JS_FILES:
        p = WEB / "js" / js
        src = p.read_text(encoding="utf-8")
        r = subprocess.run(
            [node, "--check", "--input-type=module"],
            input=src, capture_output=True, text=True,
        )
        if r.returncode != 0:
            failures.append(f"{js}：\n{r.stderr[:400]}")
    assert not failures, "以下脚本无法按 ES module 解析（浏览器里会整页白屏）：\n" + "\n".join(failures)


def test_gate_scripts_check_js_as_es_module() -> None:
    """门禁本身不许退回归：release.sh 与 CI 必须以 ES module 口径查前端语法。

    v0.11.0 的事故根因在门禁，而不只在那一行代码：三处门禁都写的是
    「node --check 文件.js」，对 .js 一律按 CommonJS 解析，遇到 import 直接放弃，
    于是多出来的一个右括号被静默吞掉 —— 发版全绿，浏览器却整页 SyntaxError。
    这里把「门禁必须用 module 模式」钉死，防止哪天有人图省事再改回去。
    """

    for rel in ["release.sh", ".github/workflows/ci.yml"]:
        body = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "node --check --input-type=module" in body, (
            f"{rel} 的前端语法检查退回了 script 模式，会再次漏掉 ES module 语法错误"
        )


def test_no_external_urls_in_frontend() -> None:
    """H7/离线可用：前端不允许任何 http(s):// 或 CDN 引用（同源相对路径 only）。"""

    bad: list[str] = []
    files = [WEB / p for p in PAGES]
    files += list((WEB / "js").glob("*.js"))
    files += [WEB / "css" / "style.css"]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            if re.search(r"https?://|//cdn\.|cdn\.jsdelivr|unpkg\.com", line):
                # 注释里说明性提到域名不算引用（如 "详见 docs.volcengine.com"）
                stripped = line.strip()
                if stripped.startswith(("//", "/*", "*", "<!--")):
                    continue
                bad.append(f"{f.name}:{i} {stripped[:80]}")
    assert bad == [], f"前端出现外部引用：{bad}"


def test_vlist_indexat_never_zero_height() -> None:
    """T-208：虚拟列表二分查找不能用「未测量=0」的高度。

    回归场景：切到「待确认」这类小结果集时 heights 还是空的，若 indexAt 把
    未测量行高度当 0，首帧 indexAt(0) 会误判成 1 —— 第一行永远不挂载、永远
    量不到高度，列表永久少一行（用户看到「标 3 条只显示 2 条」）。
    """

    text = (WEB / "js" / "transcript.js").read_text(encoding="utf-8")
    assert "heights.get(view[mid].id) || estHeight(view[mid])" in text, (
        "indexAt 必须对未测量行回落到估算高度，否则首帧会漏渲染第一行"
    )
    assert "heights.get(view[mid].id) || 0" not in text, (
        "indexAt 不允许把未测量高度当 0（会破坏 tops 单调性）"
    )


def test_cost_display_is_opt_in() -> None:
    """T-190：金额默认收起。开关只在 api.js 定义一次，各页面按它渲染，预警不受影响。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert "export function costVisible()" in api
    assert "export function setCostVisible(" in api
    assert 'const COST_KEY = "vs_cost_visible";' in api
    assert 'localStorage.getItem(COST_KEY) === "1"' in api, "默认必须是隐藏（只有显式存 1 才显示）"

    # 各处例行金额必须挂开关；漏一处就会「有的页面藏、有的页面露」
    for js, needle in [
        ("list.js", "costVisible() && p.cost_yuan"),
        ("project.js", "costVisible() && p.cost_yuan"),
        ("project.js", "...(costVisible() ? [[\"本工程费用\""),
        ("record.js", "if (!costVisible())"),
    ]:
        text = (WEB / "js" / js).read_text(encoding="utf-8")
        assert needle in text, f"{js} 未按 T-190 挂费用开关：{needle}"

    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "setCostVisible(!costVisible())" in settings, "设置页要有开关按钮"
    assert 'el("details"' in settings, "明细要收进可展开的折叠块"
    # 超预算预警是信号不是例行数字：开关关掉也得看得见，所以外层的 over_budget 判断必须留着
    assert settings.count("over_budget") >= 2


def test_js_dom_ids_exist_in_html() -> None:
    """JS byId("x") 引用的 id 必须在对应页面 HTML 里真实存在（含 wireToolbar 映射值）。"""

    # 页面 ↔ 脚本的挂载关系（HTML <script src>）
    html_ids: dict[str, set[str]] = {}
    for page in PAGES:
        text = (WEB / page).read_text(encoding="utf-8")
        html_ids[page] = set(re.findall(r'id="([^"]+)"', text))
    page_scripts: dict[str, list[str]] = {}
    for page in PAGES:
        text = (WEB / page).read_text(encoding="utf-8")
        page_scripts[page] = re.findall(r'src="/js/([^"]+)"', text)

    # project.js 会 import player/progress/transcript/annotate/match_ui → 一并纳入工程页
    extra = {
        "project.html": ["player.js", "progress.js", "transcript.js", "annotate.js", "match_ui.js"],
        "index.html": ["api.js"],
    }

    # wireToolbar 的「键」是映射名不是 DOM id（player.js: byId("play") → ids.play），
    # 先全局收集这些键名，从直接引用里剔除；映射的「值」才是真实 id，单独断言。
    toolbar_keys: set[str] = set()
    for js in JS_FILES:
        text = (WEB / "js" / js).read_text(encoding="utf-8")
        for m in re.finditer(r"wireToolbar\(\{([^}]*)\}", text):
            toolbar_keys |= set(re.findall(r"(\w+)\s*:", m.group(1)))

    missing: list[str] = []
    for page, scripts in page_scripts.items():
        scripts = scripts + extra.get(page, [])
        for js in scripts:
            js = js.split("?", 1)[0]
            text = (WEB / "js" / js).read_text(encoding="utf-8")
            # 直接引用：byId("id") / getElementById("id")
            refs = re.findall(r'(?:byId|getElementById)\("([^"]+)"\)', text)
            refs = [x for x in refs if x not in toolbar_keys]
            # wireToolbar 映射值：{play: "btn-play", ...} 里的字符串
            for m in re.finditer(r"wireToolbar\(\{([^}]*)\}", text):
                refs += re.findall(r':\s*"([^"]+)"', m.group(1))
            for rid in refs:
                if rid not in html_ids[page]:
                    # 允许 api.js 之类共享脚本里的通用 id（health/health-text 每页都有）
                    missing.append(f"{page} ← js/{js} 引用了不存在的 #{rid}")
    assert missing == [], "\n".join(missing)


def test_static_mount_serves_pages(tmp_path: Path) -> None:
    """FastAPI 把 web/ 挂在 /：5 个页面 + JS/CSS/vendor 都能同源取到。"""

    from src.api.app import create_app

    settings = Settings(
        data_dir=tmp_path,
        model_path=REPO_ROOT / "data/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
        speech_api_key="1111aaaa-2222-bbbb-3333-cccc4444dddd",
        tos_ak="AKLTaaaa1111bbbb2222cccc3333dddd4444eeee",
        tos_sk="fake-secret-access-key-value-000000",
        tos_bucket="test-bucket",
    )
    with TestClient(create_app(settings)) as c:
        for page in PAGES:
            r = c.get("/" + page)
            assert r.status_code == 200, f"{page} 应可访问：{r.status_code}"
            assert "text/html" in r.headers["content-type"]
        r = c.get("/js/api.js")
        assert r.status_code == 200 and "javascript" in r.headers["content-type"]
        r = c.get("/css/style.css")
        assert r.status_code == 200
        r = c.get("/vendor/wavesurfer.min.js")
        assert r.status_code == 200
        # 目录默认页：/ → index.html
        r = c.get("/")
        assert r.status_code == 200 and "VoiceScribe" in r.text
        # API 路由优先于静态挂载，不被吞掉
        assert c.get("/api/health").status_code == 200


def test_row_click_no_scroll() -> None:
    """T-209：单击一句只播放，不把行拽到屏幕固定位置（用户原话「单击的时候很怪异」）。

    回归风险：以后有人觉得「点了就该看到它」又把 scrollToUtt 加回 onRowClick ——
    钉死：onRowClick 到下一个函数之间不许出现 scrollToUtt，且必须留 T-209 注释。
    """

    text = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    start = text.index("function onRowClick")
    end = text.index("async function reload", start)
    fn = text[start:end]
    assert "scrollToUtt" not in fn, "onRowClick 不得再滚动列表（T-209）"
    assert "T-209" in fn, "保留 T-209 注释，防止后人『顺手修复』"


def test_flags_inline_in_head() -> None:
    """T-210：「不可建库」等标记并入姓名行（省一行高度），不再单独占一行。"""

    text = (WEB / "js" / "transcript.js").read_text(encoding="utf-8")
    assert "utt-flags" not in text, "独立的标记行已删除（T-210）"
    assert "for (const flag of u.flags) head.appendChild" in text, "标记应追加进 .utt-head"


def test_dblclick_never_plays() -> None:
    """T-211：双击进编辑，不得先触发「整句从头播」。

    浏览器的 dblclick 前必先冒一个 click —— 用 DBLCLICK_MS 挂起窗口 + cancelClick
    吞掉第一击。回归风险：有人嫌单击延迟把判别删了。三个针脚都钉住。
    """

    text = (WEB / "js" / "transcript.js").read_text(encoding="utf-8")
    assert "DBLCLICK_MS" in text and "scheduleClick" in text and "cancelClick" in text
    dbl = text.split('node.addEventListener("dblclick"', 1)[1].split("});", 1)[0]
    assert "cancelClick()" in dbl, "dblclick 处理里必须吞掉挂起的单击"


def test_merge_ui_wiring() -> None:
    """T-212：合并工程按钮、弹窗、API 封装三处齐全（缺一处功能就断链）。"""

    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-merge"' in html
    list_js = (WEB / "js" / "list.js").read_text(encoding="utf-8")
    assert "openMergeDialog" in list_js and "VS.mergeProjects(picked)" in list_js
    assert 'byId("btn-merge")' in list_js
    api_js = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert 'api.post("/api/projects/merge"' in api_js


def test_profile_tabs_operate_on_dom_nodes() -> None:
    """T-213：画像页签的点击处理必须直接操作 DOM 节点，不能操作 {button}/{node} 包装对象。

    回归场景（v0.6.0 线上真实故障）：tabButtons 里 push 的是 {button}、tabPanes 里是
    {node}，点击回调却写 item.classList / item.hidden —— 每次点击都抛 TypeError，
    面板永远不切换，用户看到「标签页点不了」。这里钉死「直接存节点」的写法。
    """

    text = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    assert "tabButtons.push(button)" in text, "tabButtons 必须直接存 button 节点"
    assert "tabPanes.push(paneNode)" in text, "tabPanes 必须直接存 section 节点"
    assert "tabButtons.push({ button })" not in text, "不允许再包装成 {button}"
    assert "tabPanes.push({ node" not in text, "不允许再包装成 {node}"
    assert "item.classList" not in text, "点击回调不得对包装对象取 classList"
    assert "item.hidden" not in text, "点击回调不得对包装对象取 hidden"


# ---------------- T-214 录制韧性 ----------------


def test_record_resilience_never_stops_on_stream_error() -> None:
    """T-214：上行断了**不许停录音、不许弹保存面板**，要自动重连并留着人工重试口。

    用户原话：「录音不全的损失较大」。回归风险：以后有人觉得「断了就进保存面板更简单」
    又把 showSavePanel/stopCapture 加回 onWsClosed 的中断分支 —— 那就等于一断流就停录。
    """

    text = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    # 重连状态机与手动重试入口都要在
    assert "function reconnectWs()" in text and "function stopReconnect()" in text
    assert "function retryTranscribe()" in text
    # 中断处理必须只归档 + 重连，不得停采集或进入听剪
    seg = text.split("function onWsClosed()", 1)[1].split("\nfunction ", 1)[0]
    assert "reconnectWs()" in seg
    assert "stopCapture" not in seg, "上行断了绝不能停采集（T-214）"
    assert "showSavePanel" not in seg, "上行断了不该弹保存面板（录音还在继续）"
    # 事件流的错误帧也不许结束录制（注意要取 onFrame 里那处，不是握手失败那处）
    onframe = text.split("function onFrame(msg) {", 1)[1].split("function onWsClosed()", 1)[0]
    err = onframe.split('if (msg.type === "error") {', 1)[1].split("return;", 1)[0]
    assert "reconnectWs()" in err or "retryable" in err, "错误帧要走重连，不许结束录制"
    assert "stopCapture" not in err


def test_record_retry_button_wired_and_auto_recovers_first_connect() -> None:
    """T-214：按钮要接线；首连失败也要能自愈（否则用户只能手动点重试）。"""

    html = (WEB / "record.html").read_text(encoding="utf-8")
    assert 'id="btn-retry"' in html
    text = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert 'byId("btn-retry").addEventListener("click", retryTranscribe)' in text
    assert 'byId("btn-retry").hidden = !canRetryLive();' in text
    # 计数只在「真的出字」时清零，否则 accept-then-drop 的服务端会让重试上限失效
    assert "RW.tries = 0;" in text
    frame = text.split('if (msg.type === "partial" || msg.type === "final") {', 1)[1][:220]
    assert "RW.tries = 0" in frame, "恢复出字那一刻才清零连续失败计数（T-214）"


def test_topbar_height_is_measured_not_hardcoded() -> None:
    """窄屏顶栏会换行：sticky 偏移必须读实际高度，不能再写死 56/104px。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert "getBoundingClientRect().height" in api
    assert 'setProperty("--topbar-h"' in api
    assert "ResizeObserver" in api
    assert ":root { --topbar-h: 104px; }" not in css


# ---------------- T-215 同名判定（前后端同一把尺子）----------------


def test_speaker_name_key_js_matches_backend() -> None:
    """T-215：前端 speakerNameKey 与后端 repo_speakers.name_key 必须逐例同值。

    回归场景：后端把「张 总」折成「张总」，前端若只 trim 就会「前端放行、后端 409」——
    用户填完一整张表单才被退回来。这里在真实 node 里跑前端函数，与后端逐个比对。
    """

    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node，跳过前后端同名尺子一致性检查")

    cases = [" 张总 ", "张 总", "Ｔｏｍ", "tom", "TOM", "张\t总", "", "  ", "李\n工"]
    js = (
        "import('file://' + process.argv[1]).then(m => "
        "process.stdout.write(JSON.stringify(process.argv[2] ? "
        "JSON.parse(process.argv[2]).map(s => m.speakerNameKey(s)) : [])));"
    )
    r = subprocess.run(
        [node, "-e", js, str(WEB / "js" / "annotate.js"), json.dumps(cases, ensure_ascii=False)],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, f"前端 speakerNameKey 跑不起来：{r.stderr[:400]}"
    front = json.loads(r.stdout)

    from src.storage import repo_speakers

    back = [repo_speakers.name_key(c) for c in cases]
    assert front == back, f"前后端同名口径不一致：前端 {front} ≠ 后端 {back}"


def test_dup_name_precheck_wired_in_both_speaker_entrypoints() -> None:
    """T-215：两个「新建人员」入口都要做重名预检，且共用同一套判重与文案。"""

    ann = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    spk = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    assert "export function findDupSpeaker(" in ann and "export function dupSpeakerHint(" in ann
    # 整组建名弹窗 + 单句建档弹窗
    assert ann.count("findDupSpeaker(") >= 2, "整组建名与单句建档都要预检"
    # 声纹库改名弹窗（排除自己）
    assert "findDupSpeaker(nameInput.value, S.items, { excludeId: s.id })" in spk
    # 后端 409 也要被翻成人话（清单可能已被别处改动）
    assert "DUPLICATE_SPEAKER_NAME" in ann and "DUPLICATE_SPEAKER_NAME" in spk


def test_palette_js_matches_backend() -> None:
    """T-221：前端配色引擎与 src/util/color.py 必须逐值同结果。

    回归场景（这条测试就是为了拦住它）：标注弹窗里给用户看的「系统将要分配的色」
    是前端算的，真正入库的色是后端算的。两边只要差一位十六进制，用户就会看到
    「预览一个色、存完另一个色」——反过来更糟：用户按预览色记住了谁是谁。
    两份实现（Python colorsys + CIE76 / JS 逐行移植）本来就是同算法的两处代码，
    这个比对是它们之间的唯一黏合剂。
    """

    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node，跳过前后端配色一致性检查")

    cases = {"palette": [0, 1, 5, 10, 25, 39], "distinct": [0, 1, 3, 10, 25, 40],
             "suggest": [[], ["#D03939"], ["#D03939", "#39D065", "#9139D0", "#3975D0"],
                         ["#3B82F6", "#3B82F6", "#3B82F6"], ["", "junk", "#GGGGGG"], None]}
    js = ("import('file://' + process.argv[1]).then(m => {"
          "  const c = JSON.parse(process.argv[2]);"
          "  process.stdout.write(JSON.stringify({"
          "    palette: c.palette.map(i => m.paletteColorAt(i)),"
          "    distinct: c.distinct.map(n => m.distinctColors(n)),"
          "    suggest: c.suggest.map(x => m.suggestColor(x)),"
          "  }));"
          "});")
    r = subprocess.run([node, "-e", js, str(WEB / "js" / "annotate.js"),
                        json.dumps(cases, ensure_ascii=False)],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"前端配色函数跑不起来：{r.stderr[:400]}"
    front = json.loads(r.stdout)

    from src.util import color as back

    assert front["palette"] == [back.palette_color_at(i) for i in cases["palette"]]
    assert front["distinct"] == [back.distinct_colors(n) for n in cases["distinct"]]
    assert front["suggest"] == [back.suggest_color(x) for x in cases["suggest"]]


def test_panel_dialogs_write_back_to_open_dialog() -> None:
    """T-222：分离质检 / 工程信息两个面板弹窗打开后，页面重渲染必须写回**弹窗容器**。

    回归场景：面板里的动作（复核错分 / 逐个听判）会触发整页 reload()，而 loadAll()
    末尾会无参调用 renderInfo() + renderSeparation()。若这两个渲染函数只认真实宿主
    id（#separation / #p-info，都在隐藏节点里），用户点完「复核错分」后弹窗里会原地
    停住一份旧数据 —— 明明刷新过了，眼前却什么都没变。

    另一处必须钉的是 kind 匹配：loadAll 连着调两个渲染函数，不区分 kind 的话后调用的
    那个会把用户手上（比如「工程信息」）的弹窗内容换成另一个面板的 HTML。
    """

    text = (WEB / "js" / "project.js").read_text(encoding="utf-8")

    assert "function activePanelHost(kind)" in text, "面板宿主必须按 kind 匹配"
    assert 'activePanelHost("separation")' in text, "renderSeparation 要写回分离质检弹窗"
    assert 'activePanelHost("info")' in text, "renderInfo 要写回工程信息弹窗"
    # 宿主引用形如 S.panelHost.el，不能再退回裸节点（否则 kind 判断无从谈起）
    assert "S.panelHost = { kind, el: body }" in text, "打开弹窗时要登记 {kind, el}"

    # 弹窗必须在 onClose 里注销宿主，否则关掉再打开会写进一个已销毁的节点
    assert "onClose" in text and "S.panelHost = null" in text

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert "opts.onClose" in api, "dialog() 要透传 onClose 收尾钩子"
    # close() 可能被 Esc / 点遮罩连着触发两次，收尾钩子只能跑一次
    close_body = api.split("function close() {", 1)[1].split("return { root, box, close }", 1)[0]
    assert "if (closed) return;" in close_body, "close() 要幂等，否则 onClose 会跑两遍"


def test_dialog_has_aria_modal_focus_trap_and_restore() -> None:
    """弹窗必须有对话框语义、Tab 焦点陷阱，并在关闭后把焦点还给触发元素。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert 'role: "dialog"' in api and '"aria-modal": "true"' in api
    assert "aria-labelledby" in api
    assert "e.key !== \"Tab\"" in api and "FOCUSABLE" in api
    assert "previousFocus" in api and "previousFocus.focus" in api


def test_clickable_chips_and_tags_use_button_semantics() -> None:
    """可点击的筛选 chip / 标签不能是 span；键盘必须能 Tab 到并按 Enter 触发。"""

    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    speakers = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    annotate = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    assert 'el("button", {\n    class: "chip"' in project
    assert 'class: "tag", type: "button"' in speakers
    assert 'const chip = el("button"' in annotate
    assert 'const sw = el("button"' in annotate


def test_settings_explain_current_default_provider() -> None:
    """设置页必须明确当前默认模型；没有默认时要说清后果。"""

    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert "当前默认模型：" in settings
    assert "当前没有可用的默认模型" in settings


def test_notes_have_preflight_cost_confirmation() -> None:
    """BUG-14 / FEAT-04：纪要必须先预检、展示结构化区间，再由用户确认。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    assert "estimateNote:" in api
    assert "/notes/estimate" in api
    assert "async function confirmNoteGeneration(" in project
    assert "VS.estimateNote(PID" in project
    assert "估算不是最终账单" in project
    assert "生成前无法精确报价" not in project
    assert "生成纪要会调用大模型并产生费用" not in project


def test_upload_failure_has_inline_retry_action() -> None:
    """BUG-24 / FEAT-01/10：上传要可观测、可取消、可超时，并在失败后直接重试。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    list_js = (WEB / "js" / "list.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert "export function uploadWithProgress(" in api
    assert "xhr.upload.onprogress" in api
    assert "signal.addEventListener(\"abort\"" in api
    assert "xhr.timeout = timeoutMs" in api
    assert 'error_code: "UPLOAD_TIMEOUT"' in api
    assert "取消剩余上传" in list_js
    assert "VS.createProjectUpload(buildForm(f), {" in list_js
    assert "export function toastAction(" in api
    assert "actionLabel" in api and "onAction" in api
    assert "重试失败项" in list_js
    assert "failedFiles" in list_js
    assert "retryFailed" in list_js
    assert ".toast-action" in css
    assert "已保存的工程不会重复创建" not in api, "没有幂等键时不能宣称重试不会重复建工程"


def test_settings_show_effective_scope_and_header_warning() -> None:
    """FEAT-09 / BUG-42：设置要说明何时生效，高级请求头入口要有风险边界。"""

    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert "const EFFECT_LABEL" in settings
    assert "立即生效" in settings
    assert "仅新任务生效" in settings
    assert "重启后生效" in settings
    assert 'key: "extra_headers"' in settings
    assert "Authorization" in settings and "Cookie" in settings
    assert ".field-effect" in css
    # 凭据摘要只应有 TOS AK 一行（重复 append 会让用户怀疑两个 AK）
    assert settings.count('add("TOS AK"') == 1


def test_dialog_stack_keeps_only_top_modal_keyboard_active() -> None:
    """FEAT-06：页面级弹窗统一有 dialog 语义，嵌套时只让最上层响应 Esc/Tab。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert "const dialogStack = [];" in api
    assert "dialogStack[dialogStack.length - 1] === entry" in api
    assert 'role: "dialog", "aria-modal": "true", "aria-labelledby": titleId' in api
    assert "previousFocus.focus()" in api
    for name in ["list.js", "project.js", "settings.js", "speakers.js", "annotate.js",
                 "glossary.js", "promptedit.js", "match_ui.js"]:
        src = (WEB / "js" / name).read_text(encoding="utf-8")
        assert "dialog(" in src, f"{name} 的页面级弹窗必须走 dialog()"
        assert 'class: "modal-mask"' not in src, f"{name} 不应另造一套弹窗遮罩"


def test_record_target_chunk_recovery_and_save_retry_contract() -> None:
    """BUG-06/12/13：目标空工程、IndexedDB 分块恢复、保存失败复用工程。"""

    record = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert 'pid: qs("id") || ""' in record

    load_target = record.split("async function loadTarget()", 1)[1].split(
        "/** 页面刷新/崩溃后恢复", 1
    )[0]
    assert 'proj.source_kind === "empty"' in load_target
    assert 'S.pid = ""' in load_target

    assert "indexedDB.open(REC_DB)" in record
    assert 'const CHUNK_STORE = "chunks"' in record
    assert "async function appendChunks(chunks)" in record
    assert "const rows = (req.result || []).sort((a, b) => Number(a.seq) - Number(b.seq))" in record
    assert "async function restorePendingSession()" in record
    assert "S.savePid = pending.savePid || \"\"" in record

    save_body = record.split("async function save(result)", 1)[1].split(
        "async function reset()", 1
    )[0]
    assert "let pid = S.savePid || S.pid;" in save_body
    assert "S.savePid = pid;" in save_body
    assert "await saveSession({ savePid: pid, pid })" in save_body

    panel_body = record.split("async function showSavePanel()", 1)[1].split(
        "function defaultName()", 1
    )[0]
    assert "openRecordingEditor({" in panel_body
    assert "resumeSession();" not in panel_body, "实时预览文字不进入正式保存链路"
    assert 'byId("btn-review").addEventListener("click"' in record
    assert 'byId("btn-discard-recording").addEventListener("click"' in record
    assert "S.editor = openRecordingEditor({" in record


def test_recording_db_self_heals_missing_object_stores() -> None:
    """旧版本/中断升级可能留下 v2 库但缺 sessions/chunks，不能每次录音都降级到内存。"""

    record = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert "function recordingDbNeedsRepair" in record
    assert "function ensureRecordingStores" in record
    assert "db.version + 1" in record
    assert "indexedDB.open(REC_DB)" in record
    assert "function recordingDbErrorMessage" in record
    assert "repairAttempts >= 3" in record
    assert "db.onversionchange = () => db.close();" in record
    assert "showPersistenceFallback(err)" in record
    assert 'toast("本机录音持久化不可用' not in record


def test_project_list_paginates_and_poll_preserves_loaded_rows() -> None:
    """BUG-08 / FEAT-02：长列表必须能加载更多，轮询不得缩回第一页。"""

    src = (WEB / "js" / "list.js").read_text(encoding="utf-8")
    assert "const PAGE_SIZE = 100;" in src
    assert "keepLoaded ? Math.max(PAGE_SIZE, S.items.length)" in src
    assert "offset: append ? S.items.length : 0" in src
    assert "refresh({ silent: true, keepLoaded: true })" in src
    assert 'text: "加载更多（还有 " + (S.total - S.items.length) + " 个）"' in src


def test_narrow_394_layout_has_overflow_guards() -> None:
    """BUG-23 / FEAT-07：394px 级窄屏必须有单列页头、可滚动筛选与收缩边界。"""

    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    marker = "@media (max-width: 520px) {"
    start = css.index(marker)
    depth = 0
    end = start
    for idx in range(start, len(css)):
        if css[idx] == "{":
            depth += 1
        elif css[idx] == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    narrow = css[start:end]
    assert ".page-head.ph-head { grid-template-columns: auto minmax(0, 1fr); }" in narrow
    assert ".ph-actions { flex-wrap: wrap;" in narrow
    assert ".filter-row { flex-wrap: nowrap; gap: 6px; }" in narrow
    assert ".filter-row .filters" in narrow and "min-width: 0" in narrow
    assert ".wave-toolbar { gap: 6px; }" in narrow
    assert ".wrap { padding-left: 12px; padding-right: 12px; }" in narrow


def test_project_header_is_exactly_two_lines() -> None:
    """v0.16.0 工程页头契约：严格两行、导出收进下拉、改名靠双击、删除不在本页。

    钉这一段是因为页头被反复重排过 5 次（v0.14.0/0.14.1/0.14.2/0.15.0/0.16.0），
    每次都是「按钮一多就被挤成竖排单字 / 工程名被截断 / 信息掉到第三行」。
    用户这次给的是硬要求：**一共两行**（标题一行、工程信息一行），
    按钮中文一律不许折行，低频动作必须收进下拉。
    """

    html = (WEB / "project.html").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    js = (WEB / "js" / "project.js").read_text(encoding="utf-8")

    # ① 两行结构：第 1 行标题+状态，第 2 行信息+动作，返回按钮跨两行
    for cls in ["ph-head", "ph-line-1", "ph-line-2", "ph-title", "ph-status", "ph-actions"]:
        assert cls in html, f"页头缺少 {cls} 结构"
    assert "grid-template-rows: auto auto" in css, "页头必须是 grid 两行"
    assert "grid-row: 1 / span 2" in css, "返回按钮要跨两行、与标题块等高"
    assert html.index("ph-line-1") < html.index("ph-line-2"), "第 1 行是标题，第 2 行是工程信息"
    # 第 2 行同时承载「工程信息」和「动作按钮」（用户：按钮用信息后面的空白区，不单独占行）
    line2 = html.split("ph-line-2", 1)[1].split("ph-actions", 1)[1]
    assert 'id="p-sub"' in html.split("ph-line-2", 1)[1], "第 2 行要有工程信息副标题"
    assert line2, "动作区要在第 2 行内（不是自己新起一行）"

    # ② 导出整合成一个下拉：6 种格式静态列在 #menu-export-formats，工程包并入同一面板
    assert 'id="btn-export-menu"' in html, "导出要有唯一入口按钮"
    assert 'id="menu-export-formats"' in html, "逐字稿格式要收进导出下拉"
    fmts = re.findall(r'data-fmt="([^"]+)"', html)
    assert fmts == ["txt", "md", "pdf", "docx", "srt", "vtt"], (
        f"导出下拉要恰好列这 6 种格式，实为 {fmts}"
    )
    export_panel = html.split('id="menu-export"', 1)[1].split("</div>\n          </div>", 1)[0]
    assert 'id="btn-export"' in export_panel, "工程包导出要在导出下拉面板里"
    # 旧的一排独立导出按钮（每个格式一个）不许再出现
    for dead in ["btn-export-transcript", "btn-export-pdf", "btn-export-docx"]:
        assert dead not in html, f"导出已整合进下拉，不该再有独立按钮 {dead}"

    # ③ 改名靠双击标题，不再有独立按钮；删除工程移出本页（列表页才有）
    assert 'title="双击可改工程名"' in html, "标题要提示可双击改名"
    for dead in ['id="btn-rename"', 'id="btn-delete"']:
        assert dead not in html, f"本页不该再有 {dead}（改名=双击标题，删除=回列表页操作）"
    for dead in ['byId("btn-rename")', 'byId("btn-delete")']:
        assert dead not in js, f"project.js 不该再绑定 {dead}"
    assert 'byId("p-name").addEventListener("dblclick"' in js, "双击标题要打开改名弹窗"
    assert "function openRenameDialog()" in js, "改名弹窗函数必须在位"

    # ④ 术语表移到设置页；工程页仍可操作（菜单入口），但配置主体在设置
    assert 'id="btn-glossary"' in html, "工程页要保留术语表入口（看工程时仍可管理）"
    settings = (WEB / "settings.html").read_text(encoding="utf-8")
    assert 'data-group="glossary"' in settings, "术语表配置主体要在设置页"

    # ⑤ 下拉组件：菜单被 wireMenus 接管，点外部/Esc 能关，两个菜单同时只开一个
    assert "function wireMenus()" in js and "function closeMenus(" in js, "下拉要有统一的开关逻辑"
    assert "wireMenus();" in js, "init 里要真的调用 wireMenus"
    assert ".menu-panel[hidden] { display: none; }" in css, "下拉面板默认要收起"
    for wid in ['id="menu-export"', 'id="menu-more"']:
        assert wid in html, f"缺少下拉面板 {wid}"
    assert "z-index: 60" in css, "下拉面板要盖在播放器面板之上"

    # ⑥ 筛选行：标签 / 搜索框 / 批量改派 必须一行（放不下让标签区横向滚，不折行）
    assert 'class="filter-row player-filter-row"' in html, "筛选行要用 filter-row 容器"
    range_btn = html.split('id="btn-range-assign"', 1)[1].split("</button>", 1)[0]
    assert "批量改派" in range_btn, "按钮文案要收短成「批量改派」"
    assert "按编码区间" not in range_btn, "按钮上不该再留旧长文案"
    filter_css = css.split(".filter-row .filters {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: nowrap" in filter_css, "筛选行标签区不许折行"
    assert "overflow-x: auto" in filter_css, "放不下要横向滚动而不是换行"
    chip_css = css.split(".filter-row .filters > * {", 1)[1].split("}", 1)[0]
    assert "flex: 0 0 auto" in chip_css, "chip 不许被压扁成竖排单字"
    assert "clamp(96px, 18vw, 320px)" in css, "搜索框宽度要随窗口伸缩（宽屏给足、窄屏收窄）"
    # 工具区不许参与挤压：它一缩，搜索框就只剩一条缝（v0.16.0 的实际症状是恒 76px）
    assert ".filter-tools { display: flex; align-items: center; gap: 8px; flex: 0 0 auto" in css, \
        "工具区宽度要自适应、不被挤压"

    # 窄屏（内置预览窗约 400px）**也必须一行**：用户明确说放不下就让标签区左右滚。
    # v0.16.0 曾在这里写 flex-wrap: wrap，把「批量改派」挤到第二行 —— 已回退。
    assert ".filter-row { flex-wrap: nowrap; gap: 6px; }" in css, "窄屏筛选行不许折行"
    assert ".filter-row .filters { flex: 1 1 0; min-width: 0; }" in css, \
        "窄屏标签区要吃掉剩余宽度（横向滚动）"
    assert ".filter-tools { flex: 0 0 auto; gap: 6px; }" in css, "窄屏工具区宽度自适应、不折行"
    for dead in [".filter-row .filters { flex: 1 1 100%; }", ".filter-tools { flex: 1 1 100%; }"]:
        assert dead not in css, f"这条会把批量改派挤到第二行，已废弃：{dead}"

    # ⑦ 按钮中文一律不许折行（历史高频 bug：中文被压成竖排单字）
    assert "white-space: nowrap" in css.split(".ph-actions .btn {", 1)[1].split("}", 1)[0]
    assert 'white-space: nowrap;' in css.split(".page-head .back-btn {", 1)[1].split("}", 1)[0]


def test_a2_translation_ui_and_keyboard_audit_contract() -> None:
    """A2：工程页双语入口、设置展示模式、快捷键与双语行渲染必须同时存在。"""

    html = (WEB / "project.html").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    transcript = (WEB / "js" / "transcript.js").read_text(encoding="utf-8")
    settings = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    player = (WEB / "js" / "player.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'id="btn-translate"' in html
    assert 'data-fmt="md"' in html
    assert "openTranslationDialog" in project
    assert "VS.translationEstimate(PID" in project
    assert "VS.startTranslation(PID" in project
    assert "VS.disableTranslation(PID)" in project
    assert "翻译引擎：" in project and "失败句自动回退" in project
    assert "translation_engine" in settings
    assert "已检测到语音 API Key" in settings and "volc.speech.mt" in settings
    assert "translation_display_mode" in settings
    assert "双语对照" in settings and "仅展示第二语言" in settings
    assert "translation_default_lang" in settings
    assert "stepCurrent(k === \"j\" ? 1 : -1)" in project
    assert "S.list.editCurrent()" in project
    assert "S.undo.undo()" in project
    assert "Space 已由 player.js" in project
    assert "e.code !== \"Space\"" in player
    assert "utt-translation" in transcript and "utt-translation" in css
    assert "translationMode === \"second_only\"" in transcript
    assert "u.is_filler ? \" is-filler\"" in transcript
    assert ".utt.is-filler .utt-text" in css
    assert "纯语气词" in project and "跳过模型翻译" in project


def test_background_job_progress_contract() -> None:
    """翻译/纪要/画像使用统一真实进度卡；翻译不可取消，完成后自动隐藏并刷新。"""

    project_html = (WEB / "project.html").read_text(encoding="utf-8")
    speakers_html = (WEB / "speakers.html").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    speakers = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    progress = (WEB / "js" / "progress.js").read_text(encoding="utf-8")
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'id="project-jobs"' in project_html
    assert 'id="profile-jobs"' in speakers_html
    assert "createJobStack" in project and "createJobStack" in speakers
    assert 'kinds: ["translation", "notes", "chapters"]' in project
    assert 'kinds: ["profile"]' in speakers
    assert "translation: {" in progress and "cancellable: false" in progress
    assert "function animate()" in progress and "requestAnimationFrame(animate)" in progress
    assert "job-finish" in progress and "onComplete(kind, state.task)" in progress
    assert "taskId" in progress and "VS.task(taskId)" in progress
    assert "task: (tid) => api.get(`/api/tasks/${tid}`)" in api
    assert "regenerate: forceRegenerate" in project
    assert "重新生成（覆盖现有译文）" in project
    assert "翻译过程中不刷新" in project
    assert "waitTask(r.task_id, 1800)" not in project, "翻译过程中不得轮询后反复刷新页面"
    assert "onBackgroundJobComplete" in project and '"translation"' in project
    assert ".job-card" in css and "@keyframes job-in" in css
    assert "chapters: {" in progress and "105: \"chapters\"" in progress


def test_global_task_dock_is_visible_on_every_page() -> None:
    """用户反馈「看不到任何进度」：全站顶栏必须自动挂任务坞，而不是只在所属页面。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    dock = (WEB / "js" / "taskdock.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    assert 'import("/js/taskdock.js")' in api
    # 任务坞用 null 表示“无属性”；el() 必须兼容，否则按钮插入后抽屉初始化会中断。
    assert "attrs = attrs || {}" in api
    assert "VS.activeTasks()" in dock
    assert "后台任务 · 空闲" in dock
    assert "正在执行" in dock and "最近记录" in dock
    assert "当前没有正在执行的任务" in dock
    assert "state.firstSnapshot" in dock and "noteNewFailures" in dock
    assert "if (state.failuresSeen.has(task.id)) continue" in dock
    assert "syncCards" in dock and "paintTaskView" in dock
    assert "body.replaceChildren(...items.map(taskCard))" not in dock
    assert "setInterval(refresh, POLL_MS)" in dock
    assert 'addEventListener("vs:tasks-changed", refresh)' in dock
    assert 'dispatchEvent(new Event("vs:tasks-changed"))' in api
    assert "item.status === \"failed\"" in dock or "task.status === \"failed\"" in dock
    assert "taskdock-meter" in dock
    assert ".taskdock-toggle" in css and ".taskdock-meter" in css and ".taskdock.open" in css
    assert ".taskdock-tabs" in css and ".taskdock-tab.active" in css
    assert "taskdock-card-in" not in css and "taskdock-pulse" not in css
    assert "@media (max-width: 650px)" in css


def test_b_iteration_frontend_surfaces_exist() -> None:
    """B1–B5 的产品入口必须真实存在，不是只有后端接口。"""

    knowledge_html = (WEB / "knowledge.html").read_text(encoding="utf-8")
    knowledge = (WEB / "js" / "knowledge.js").read_text(encoding="utf-8")
    project_html = (WEB / "project.html").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    speakers = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'id="knowledge-search"' in knowledge_html
    assert 'role="tablist"' in knowledge_html
    assert 'role="tab"' in knowledge_html and 'role="tabpanel"' in knowledge_html
    assert 'id="tab-search"' in knowledge_html and 'id="tab-graph"' in knowledge_html
    assert 'id="panel-search"' in knowledge_html and 'id="panel-graph"' in knowledge_html
    assert "VS.askKnowledge" in knowledge and "citation-marker" in knowledge
    assert "VS.knowledgeEntities" in knowledge and "cooccurrence" in knowledge
    assert "<title>VoiceScribe · 图谱检索</title>" in knowledge_html
    assert "knowledge-command" in knowledge_html and "graph-workbench-layout" in knowledge_html
    assert "解决什么问题" not in knowledge_html and "knowledge-hero" not in knowledge_html
    assert "].filter(Boolean)" in knowledge
    assert 'id="knowledge-ask-gate"' in knowledge_html
    assert 'href="/settings.html#knowledge"' in knowledge_html
    assert "VS.knowledgeIndexStatus" in knowledge and "configured" in knowledge
    assert "semantic-trace" in knowledge
    assert "检索与数据边界" in knowledge_html and "不会上传" in knowledge_html
    assert 'id="knowledge-index-drawer"' in knowledge_html
    assert 'id="index-confirm"' in knowledge_html and 'id="btn-index-sync"' in knowledge_html
    assert "VS.knowledgeIndexStatus" in knowledge and "VS.syncKnowledgeIndex" in knowledge
    assert "knowledge_index" in (WEB / "js" / "taskdock.js").read_text(encoding="utf-8")
    assert 'id="chapter-timeline"' in project_html
    assert 'id="rail-chapters"' in project_html and 'id="rail-speakers"' in project_html
    assert 'id="spk-search"' in project_html
    assert 'id="chapter-strip"' not in project_html
    assert "VS.generateChapters" in project and "jumpToChapter" in project
    assert "VS.chapterEstimate" in project and "S.chapterReadiness" in project
    assert "chapter-timeline" in project and "chapter-stop" in project
    assert "chapter-legacy-note" in project and "这是旧版章节" in project
    assert "points: points.value.split" in project
    assert "重新分段" not in project
    load_chapters = project.split("async function loadChapters", 1)[1]\
        .split("function libSpeakers", 1)[0]
    assert "VS.generateChapters" not in load_chapters, "打开工程不能自动生成章节并产生费用"
    assert "VS.samples" in speakers and "VS.patchSample" in speakers
    assert "排除后立即参与中心重算" in speakers
    assert ".chapter-stop-body" in css and ".chapter-timeline-list" in css
    assert ".chapter-legacy-note" in css
    assert ".rail-section-summary" in css and ".knowledge-viewbar" in css


def test_command_palette_is_global_and_accessible() -> None:
    """FEAT-05：Cmd/Ctrl+K 必须能从任何页面跳工程、找人、搜索与打开任务坞。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    palette = (WEB / "js" / "commandpalette.js").read_text(encoding="utf-8")
    dock = (WEB / "js" / "taskdock.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'import("/js/commandpalette.js")' in api
    assert "initCommandPalette" in palette
    assert "event.metaKey || event.ctrlKey" in palette
    assert 'String(event.key).toLowerCase() === "k"' in palette
    assert "VS.listProjects" in palette and "VS.speakers" in palette
    assert 'location.href = "/record.html"' in palette
    assert 'label: "图谱检索"' in palette
    assert "VS.search" not in palette, "命令面板不应在每次键入时打搜索接口"
    assert "knowledge.html?view=search&q=" in palette
    assert "knowledge.html?view=search&ask=" in palette
    assert "vs:open-taskdock" in palette and "vs:open-taskdock" in dock
    assert 'role: "combobox"' in palette and 'role: "listbox"' in palette
    assert "event.isComposing" in palette
    assert "state.active" in palette and "scrollIntoView" in palette
    assert ".cmdk-dialog" in css and ".cmdk-option.active" in css
    assert ".cmdk-trigger" in css


def test_knowledge_graph_has_evidence_backed_interactions() -> None:
    """FEAT-19 增强：图谱必须能区分关系类型、选中证据并解释连线。"""

    html = (WEB / "knowledge.html").read_text(encoding="utf-8")
    knowledge = (WEB / "js" / "knowledge.js").read_text(encoding="utf-8")
    graph = (WEB / "js" / "graph.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'id="knowledge-graph"' in html and 'id="relationship-detail"' in html
    assert 'id="graph-zoom-in"' in html and 'id="graph-reset"' in html
    assert "原句证据" in html and "章节线索" in html
    assert "VS.knowledgeGraph" in knowledge
    assert "createKnowledgeGraph" in knowledge and "onEdgeSelect" in knowledge
    assert "same_sentence" in graph and "same_chapter" in graph
    assert "relation_type" in graph and "confidence" in graph and "marker-end" in graph
    assert 'role: "group"' in graph
    assert "pointerdown" in graph and "pointermove" in graph
    assert "Enter" in graph and '" "' in graph
    assert "relation-evidence" in knowledge
    assert ".graph-edge.same_chapter" in css and ".graph-node.selected" in css
    assert ".graph-edge-label" in css and ".graph-edge-visible.directed" in css
    assert ".graph-workbench-layout" in css and "@media (max-width: 900px)" in css


def test_pending_generation_taskdock_is_confirmed_and_cost_visible() -> None:
    """纪要/画像先进入“待生成”，用户确认后才逐项调用现有付费接口。"""

    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    dock = (WEB / "js" / "taskdock.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert "pendingGeneration: () => api.get(\"/api/tasks/pending\")" in api
    assert "待生成" in dock
    assert '"pending"' in dock and "tabPending" in dock
    assert "source_projects" in dock and "来源工程" in dock
    assert "一键生成全部" in dock and "全部取消" in dock
    assert "确认生成" in dock and "cancelPendingGeneration" in api
    assert "VS.createNote" in dock and "VS.createProfile" in dock
    assert "disabled_reason" in dock and "est_cost_max_yuan" in dock
    assert "summary.priced" in dock and "费用无法估算" in dock
    assert "provider" in dock and "部分失败" in dock
    assert ".taskdock-pending" in css or ".taskdock-source-list" in css
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in css
    assert ".taskdock-pending-actions {\n  display: flex;" in css
    assert "border-top: 1px solid var(--line);" in css


def test_speaker_confirmation_is_one_searchable_ranking_workbench() -> None:
    """认名说法收敛：搜索 + 全库排行/试听 + 建档，次要动作单独收口。"""

    ann = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert "VS.speakerMatches" in ann
    assert "检索姓名" in ann
    assert "全库声纹排行" in ann
    assert "新建人员声纹档案" in ann
    assert "确认身份" in ann
    assert "次要操作" in ann
    assert "拆分手动选中的句子" in ann or "手动拆分" in ann
    assert "调整归属" in project
    assert "openMatchesDialog({" not in project, "卡片不再另开一套排行弹窗"
    assert ".speaker-workbench" in css


def test_speaker_dialog_falls_back_to_full_library_when_unrankable() -> None:
    """无可建库片段 / 比对失败时，弹窗必须兜底列出全库，而不是只剩「新建档案」。

    用户现场：库里已有「廖凯」，但「说话人1」全是短句 → 排行 items 为空 →
    搜索不到人、被迫重复建档。兜底列表 + 「未比对」标识（null 不伪装成 0 分）
    是这条链路的硬约束，三个排行入口（统一弹窗 / 排行看板 / 快速确认）都要守。
    """

    ann = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    matches = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")

    assert "const unranked = !cands.length && lib.length > 0;" in ann
    assert "score: null, pct: null" in ann
    assert "未比对" in ann
    assert "c.score !== null && c.score !== undefined" in ann
    assert "未比对" in matches
    assert "cand.score !== null && cand.score !== undefined" in matches
    assert "unscored" in matches


def test_named_speaker_card_has_scoped_quick_confirm_and_identity_filter() -> None:
    """已命名卡片可直接确认匹配；逐句/首段只筛当前 speaker_id，不串到同编号其他人。"""

    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    matches = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert "openQuickConfirmDialog" in project and "确认匹配" in project
    assert "only_speaker_id" in project and "speakerUids" in project
    assert "firstMsForSpeaker" in project and 'kind: "speaker"' in project
    assert "speakerScopeUids" in project, "逐句处理要覆盖当前人 + 同组未归属句"
    assert 'f.kind === "speaker"' in project and "u.speaker_id === f.value" in project
    assert "u.speaker_raw === f.raw && !u.speaker_id" in project, \
        "逐句处理要纳入同编号未归属句，但不能混入其他人员"
    assert "own_named_count" in project and "other_named_count" in project
    assert "openQuickConfirmDialog" in matches and "only_speaker_id" in matches
    assert "系统当前识别" in matches and "其他候选" in matches
    assert "已获得该说话人同意" in matches
    assert "speaker_id" in api and "q.set(\"speaker_id\", speakerId)" in api
    assert ".quick-confirm-list" in css and ".quick-confirm-option.selected" in css


def test_playback_return_and_manual_group_split_are_first_class_actions() -> None:
    """播放中可一键回到当前句；多选句子可一键拆成新说话人并保留撤销。"""

    html = (WEB / "project.html").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    transcript = (WEB / "js" / "transcript.js").read_text(encoding="utf-8")

    assert 'id="btn-follow-current"' in html and "回到播放" in html
    assert "scrollToCurrent" in transcript
    assert "userScrolledAt = 0" in transcript
    assert "scrollToCurrent()" in project
    assert "opt-follow" in project
    assert 'id="btn-bulk-split"' in html and "拆成新说话人" in html
    assert "splitSelectedToNewGroups" in project
    assert "groupSplit(PID, raw, ids, false)" in project
    assert "relabel = true" in (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert 'S.undo.capture("手动拆分混组"' in project


def test_knowledge_page_separates_search_and_graph_workflows() -> None:
    """图谱检索用双页签分离「检索问答」与「关系图谱」，并保留独立查询心智。"""

    html = (WEB / "knowledge.html").read_text(encoding="utf-8")
    knowledge = (WEB / "js" / "knowledge.js").read_text(encoding="utf-8")
    palette = (WEB / "js" / "commandpalette.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    # 标准页签语义：可点击、可键盘左右切换，面板不靠重载页面切换。
    assert 'role="tablist" aria-label="图谱检索视图"' in html
    assert 'role="tab"' in html and 'role="tabpanel"' in html
    assert 'aria-selected="true" aria-controls="panel-search"' in html
    assert 'aria-selected="false" aria-controls="panel-graph"' in html
    assert 'id="panel-graph"' in html and "hidden" in html.split('id="panel-graph"', 1)[1][:180]
    assert 'event.key === "ArrowRight"' in knowledge
    assert 'event.key === "ArrowLeft"' in knowledge
    assert 'event.key === "Home"' in knowledge and 'event.key === "End"' in knowledge

    # 同一输入框有两个明确动作：免费定位原话，或显式发起一次付费 AI 问答。
    assert 'id="knowledge-search"' in html
    assert 'id="ask-input"' not in html and "<textarea" not in html
    assert 'id="btn-knowledge-search"' in html and 'id="btn-ask-direct"' in html
    assert 'id="btn-ask" type="button"' in html
    assert 'id="btn-jump-ask"' in html
    assert 'byId("btn-jump-ask").addEventListener("click", showEvidenceThenAsk)' in knowledge
    assert "关键词检索只读本地索引" in html
    run_search = knowledge.split("async function runSearch()", 1)[1]\
        .split("function renderCitations", 1)[0]
    assert "VS.search" in run_search
    assert "VS.askKnowledge" not in run_search
    assert 'byId("btn-ask-direct").addEventListener("click", () => ask(false))' in knowledge
    assert "本次会调用一次大模型并产生费用" in knowledge
    assert "关键词检索仍然可用" in knowledge

    # 大结果集按工程渐进展开，不把 200 句一次铺满工作区。
    assert "const RESULT_PAGE_SIZE = 5;" in knowledge
    assert "const visible = expanded ? group.hits : group.hits.slice(0, RESULT_PAGE_SIZE);" in knowledge
    assert "展开其余 ${remaining} 句" in knowledge
    assert "state.search = data" in knowledge and "state.graphLoaded" in knowledge

    # 两个页签共享工程范围，但图谱延后加载；切换不销毁查询、证据或图谱选中状态。
    assert 'id="knowledge-project"' in html
    assert "ensureGraphData" in knowledge and "graphLoading" in knowledge
    assert "panel.hidden" not in knowledge, "切换视图不能用重建页面/面板代替状态切换"
    assert 'url.searchParams.set("view", next)' in knowledge
    assert "knowledge.html?view=search&q=" in palette
    assert "knowledge.html?view=search&ask=" in palette

    # 桌面是证据 + 回答双栏；窄屏按“查询 → 证据 → 回答”单列，不横向溢出。
    assert ".knowledge-retrieval-layout" in css
    assert "grid-template-columns: minmax(0, 1.45fr) minmax(340px, 0.72fr)" in css
    assert ".knowledge-answer-panel" in css and "position: sticky" in css
    assert "@media (max-width: 900px)" in css
    assert ".knowledge-command" in css and ".knowledge-command-meta" in css
    assert ".knowledge-drawer" in css and ".index-project-list" in css


def test_project_toolbar_is_fixed_and_transcript_height_follows_viewport() -> None:
    """筛选器跟随播放器固定；章节在右栏；逐字稿高度随窗口而不是写死 70vh。"""

    html = (WEB / "project.html").read_text(encoding="utf-8")
    project = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    player_at = html.index('id="player-panel"')
    filter_at = html.index('class="filter-row player-filter-row"')
    transcript_card_at = html.index('<section class="card" style="margin-top:14px;">')
    assert player_at < filter_at < transcript_card_at, "筛选行必须在播放器内、逐字稿卡片之前"
    assert 'id="filters"' in html[player_at:transcript_card_at]
    assert 'id="q"' in html[player_at:transcript_card_at]
    assert "player-panel { position: sticky" in css
    assert ".player-filter-row" in css
    assert "function fitTranscriptHeight()" in project
    assert "window.innerHeight - Math.max(0, topInDoc) - 28" in project
    assert "new ResizeObserver(() => fitTranscriptHeight())" in project
    assert "height: min(70vh, 900px)" not in css


def test_knowledge_ai_qa_is_gated_until_connector_is_ready() -> None:
    """关键词检索始终可用；AI 问答与语义召回必须等知识库配置和索引就绪。"""

    html = (WEB / "knowledge.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "knowledge.js").read_text(encoding="utf-8")

    assert "不会上传" in html and "音频不会上传" in html
    assert "配置知识库后启用 AI 跨会议问答" in js
    assert "先同步稳定会议，AI 才能回答" in js
    assert "关键词检索仍然可用" in js
    assert "去设置连接知识库" in js
    assert "打开索引管理" in js
    assert "configuredForQa" in js and "hasActiveIndexes" in js


def test_knowledge_connector_requires_explicit_collection_and_guides_key_type() -> None:
    """库名不是产品常量；Key 类型与两条配置路径必须在界面里说清楚。"""

    html = (WEB / "settings.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "settings.js").read_text(encoding="utf-8")

    assert 'id="kc-collection" type="text" value=""' in html
    assert "没有固定名称" in html
    assert "不是方舟推理 Key，也不是 AK/SK" in html
    assert "/api/help/viking/api-key" in html
    assert "可先只保存 AK/SK" in html
    assert 'cfg.collection_name || "voicescribe_knowledge"' not in js
    assert "syncKnowledgeLoadState" in js
    assert "正在保存 AK/SK…" in js


def test_raw_group_color_is_single_source_of_truth() -> None:
    """bug1：逐字稿行色与右侧说话人卡片色必须同源，不许再各写一份「10 色循环」。

    回归场景（用户原话）：「实时录制后形成的工程文件，逐字稿里面的说话人和侧边栏里的
    说话人颜色并不对应」。根因是两套口径：卡片色走后端 palette_color（黄金角），
    而逐字稿行色/匹配排行色走前端一份 10 色循环 —— 第 2 个人起两个数就对不上。
    录制与上传走**同一段渲染代码**，所以两种来源都同病，修一处分叉即可。

    这里钉死：两个模块都必须复用 annotate.js 的 paletteColorAt（与 Python 逐值一致，
    有 test_palette_js_matches_backend 兜底），且不许再出现 10 色数组字面量。
    """

    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    match = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")
    dead = '"#3B82F6", "#10B981"'      # 旧 10 色循环的第一个特征行

    for name, text in (("project.js", proj), ("match_ui.js", match)):
        assert "paletteColorAt" in text, f"{name} 要走统一配色引擎"
        assert dead not in text, f"{name} 里还留着旧的 10 色循环数组（两份口径会分叉）"
        assert "PALETTE[" not in text, f"{name} 不该再按下标取旧色板"
        assert "paletteColorAt((Number(raw) || 1) - 1)" in text, \
            f"{name} 的 raw 兜底色必须与后端 palette_color(raw-1) 同参数"


def test_mixed_group_has_a_way_out_in_ui() -> None:
    """bug2：A、B 被认成同一人并撤销认名后，界面必须指出「这一组是混组」并给出出口。

    用户原话：「撤销后，系统恢复这部分为『说话人2』，而之后，用户却无法在右侧的发言人里
    找到『说话人2』，也无法在工程的『重新认名』里找到这个『说话人2』」。修复分三处界面：
      * 右侧卡片：点破混组 + 「⧉ 独立成新说话人」按钮（把未认名的那批挪成新编号）；
      * 匹配分析：分组头打上「N 句未认名」；
      * 说话人弹窗：说明「确认只作用于没被撤销的句子」，并指出撤销后不会自动多出卡片。
    """

    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    match = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")
    ann = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")

    # ① 接口封装与后端路由名对齐（写错一处功能就静默断链）
    assert "detachUnnamed" in api and "detach-unnamed" in api, "api.js 要有独立成新说话人的封装"
    assert "/api/speakers/groups/" in api, "走 groups 路由，与后端挂载点一致"

    # ② 卡片按钮：只在「混组」时出现，且动作可撤销（用户改错了能 Cmd+Z 回来）
    assert "⧉ 独立成新说话人" in proj, "混组要给出「独立成新说话人」这个出口"
    assert "VS.detachUnnamed(PID, c.speaker_raw)" in proj, "按钮要真的调后端"
    assert 'S.undo.capture("独立未认名句子"' in proj, "独立动作要进撤销栈"
    assert 'c.speaker_id && unnamedCount < c.utterance_count' in proj, \
        "整组还没认名时不该出现这个按钮（那不是混组）"

    # ③ 匹配分析分组头要带未认名句数（用户找「说话人2」的第二个入口）
    assert "句未认名" in match and "g.unnamed_count" in match, "匹配分析要显示未认名句数"

    # ④ 说话人弹窗要点破混组，并说清「撤销后不会自动多出卡片」
    assert "unnamed_count" in ann and "独立成新说话人" in ann, \
        "弹窗里要给出混组警示与正确路径"


def test_rematch_has_safe_full_and_no_need_recovery_paths() -> None:
    """重新认名不能只有“补认未认名”：误操作后要能全量恢复，混组要能拆出已知人员。"""

    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    match = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")
    api = (WEB / "js" / "api.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'scope: "pending"' in match, "保留安全的补认模式"
    assert 'scope: "all"' in match, "必须提供真正的全量重新匹配"
    assert "include_no_need" in match and "restoreNoNeed" in match
    assert "并重新匹配" in match and "btnRecover" not in match, \
        "全量重认只有一个入口，避免两个语义相同的恢复按钮"
    assert "includeNoNeed: noNeedCount > 0" in match, \
        "全量重新匹配遇到无需识别句时应默认恢复并重算"
    assert "preserve_manual" in match, "全量重认要明确保护人工确认"
    assert "repair-contamination" in api and "repairContamination" in api
    assert "onRepairContamination" in match and "onRepairContamination" in proj
    assert "match-contam" in match and ".match-contam" in css


def test_confirm_ui_explains_no_need_recovery() -> None:
    """整组确认会恢复 no_need 时，界面必须提前说清楚，不能只让标签悄悄消失。"""

    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    ann = (WEB / "js" / "annotate.js").read_text(encoding="utf-8")
    match = (WEB / "js" / "match_ui.js").read_text(encoding="utf-8")

    assert "no_need_count" in proj, "说话人卡片要显示组内残留的无需识别句数"
    assert "确认并恢复" in ann, "整组确认按钮要说明会恢复无需识别句"
    assert "这些句子会一并恢复" in ann, "确认弹窗要解释作用范围"
    assert "快速确认不会恢复它们" in match, "快速确认要说明它不会处理 no_need"


def test_unnamed_card_is_not_squeezed_out_of_the_rail() -> None:
    """bug2 的最后一环：「说话人 N」卡一直都在，却**看不见**。

    用户原话（第 5 轮）：「之前的问题并没有完全解决。执行撤销认名之后，改成了说话人2，
    但在右侧的说话人窗口之中没有找到说话 2」。这轮用 Chrome 实测把病根钉死了 ——
    卡片/接口/排序全是好的，坏的是**版面**：

        .detail-rail > .card  clientH=621  scrollH=2815
        h2 栏标题              h=60
        .rail-todo 待办条       h=248   ← 说明 2 行 + 7 个按钮折成 5 行（flex-wrap:wrap）
        张丽锋 (raw2 代表卡)    top=510  visPx=241
        说话人 2 (raw2 未认名)  top=760  visPx=**17**   ← 只露出 17px

    那条 248px 的定位条就长在卡片列表里、排在第一张卡之前，把紧随其后的「说话人 2」
    挤到栏底之外。这里钉死修复后的形状：
      * 定位条从列表里**移出**（.rail-todo 整套删除），改成 h2 下、列表外的一行摘要；
      * 卡片里的按钮行一律 flex-wrap: nowrap（这一栏只有 320px，换行 = 卡变高 = 被挤出栏）；
      * 摘要条必须 display: block —— 第一版误写成 none，等于把「它存在」的唯一证据藏了。
    """

    proj = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    html = (WEB / "project.html").read_text(encoding="utf-8")

    # ① 定位条必须搬出列表：旧的 .rail-todo 整套消失，列表里只剩卡片
    assert ".rail-todo" not in css, "旧的 .rail-todo 样式会让卡片被挤出栏外，必须删掉"
    assert "railTodoBar" not in proj, "旧实现把定位条塞进卡片列表里，必须换成列表外的摘要"
    assert "renderRailSummary" in proj, "摘要要走列表外的新实现"
    assert "host.replaceChildren(...[...hot, ...cold].map((c) => speakerCard(c)))" in proj, \
        "卡片列表里只该有卡片，不该再夹一条待办条"

    # ② 摘要要有落点，且在列表之外（否则又会顶掉卡片的位置）
    assert '<div id="spk-summary"></div>' in html, "project.html 要给摘要留一个列表外的落点"
    assert html.index('id="spk-summary"') < html.index('id="spk-list"'), \
        "摘要必须在卡片列表之前、且在列表之外"

    # ③ 摘要条必须真的显示 —— 第一版误写成 display: none，卡片反而只露 45px
    summary_rule = css.split(".spk-summary {", 1)[1].split("}", 1)[0]
    assert "display: block" in summary_rule, "摘要条写成 display:none 就等于把定位入口藏了"

    # ④ 按钮改成固定三列网格，避免五个按钮横滚时最后一个不可见；
    #    徽标行仍不换行，防止窄栏把卡片继续撑高。
    acts_rule = css.split(".spk-card .acts {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in acts_rule
    assert "overflow-x" not in acts_rule
    for sel in (".spk-card .stats {", ".spk-mini {"):
        rule = css.split(sel, 1)[1].split("}", 1)[0]
        assert "nowrap" in rule, f"{sel} 必须 flex-wrap: nowrap，否则卡片变高被挤出栏"

    # ⑤ Cmd+Z 撤销认名那条路也要定位（点弹窗按钮那条路早就有了，缺的是这条）
    undo = (WEB / "js" / "undo.js").read_text(encoding="utf-8")
    assert "onStepApplied" in undo, "撤销栈要支持「撤销后把恢复出来的卡送到眼前」的回调"
    assert "raws" in undo, "撤销条目要记住这批句子涉及哪些编号，否则定位不到"
    # SIM300 口吻：常量在左、函数调用在右（本仓库门禁口径）
    assert 'entry.action === "unassign"' in proj, "Cmd+Z 撤销认名后要主动定位到那张卡"


def test_project_list_toolbar_is_one_row_with_tag_view() -> None:
    """T-233 工程清单页契约：标签/状态/视图**同一行** + 标签方角配色 + 按标签分组可折叠。

    用户这轮的四条原话锁在这里：
      ① 「标签和状态可以放在同一栏里面，甚至把视图也可以放在同一行，用竖线间隔符分开」；
      ② 「标签要自动分配颜色」；
      ③ 「卡片的视图状态下，标签应该放在状态的后面，而不是单独起一行」；
      ④ 「视图里可以增加一个按标签的分组方式，分组视图应该可以收缩相对应的分组」。
    """

    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    js = (WEB / "js" / "list.js").read_text(encoding="utf-8")

    # ① 三条筛选并进一个工具栏，三段之间是竖线；三个 id 必须保留（list.js 直接 byId）
    assert 'class="list-toolbar" id="list-toolbar"' in html, "三条筛选要有同一个工具栏容器"
    for wid in ['id="tag-bar"', 'id="status-filter"', 'id="view-bar"']:
        assert wid in html, f"工具栏里缺少 {wid}"
    toolbar = html.split('id="list-toolbar"', 1)[1].split("</div>\n    <div id=\"list\"", 1)[0]
    assert toolbar.count('class="vs-sep"') == 2, "标签|状态|视图 之间要恰有两条竖线间隔符"
    assert toolbar.index('id="tag-bar"') < toolbar.index('id="status-filter"') < toolbar.index('id="view-bar"'), \
        "顺序是 标签 | 状态 | 视图"
    tb_css = css.split(".list-toolbar {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: nowrap" in tb_css, "工具栏必须一行（宁可横向滚）"
    assert "overflow-x: auto" in tb_css, "放不下靠横向滚动，不折行占高度"
    assert ".vs-sep" in css, "竖线间隔符要有样式"
    # 三段各自保持自然宽度：被压窄后内容会画到隔壁那段上面（实测「管理标签」叠在「全部」上）
    assert "flex: 0 0 auto" in css.split(".list-toolbar .filters {", 1)[1].split("}", 1)[0], \
        "三个筛选段不许被压缩"
    # 旧注释「三条竖着排」已经不准了，别把历史描述留在代码里误导下一个人
    assert "在工程列表页是三条竖着排的" not in css, "列表页已并成一行，注释要跟着改"

    # ② 标签自动配色：前端不写死色板，色值走 --tag-c（后端 suggest_color 下发）
    assert '"--tag-c"' in js, "标签色要走 CSS 变量下发"
    assert ".proj-tag {" in css and "var(--tag-c" in css, "卡片标签要用 --tag-c 上色"

    # ③ 标签不再单独占一行：和状态徽标同在一个 .proj-head 里
    card_fn = js.split("function card(p)", 1)[1].split("node.appendChild(el(\"div\", { class: \"name\"", 1)[0]
    assert "proj-head" in card_fn and "tagStrip(p)" in card_fn, \
        "标签要跟在状态后面同一行（此前是另起一行，卡片被抬高）"
    assert card_fn.index("STATUS_LABEL") < card_fn.index("tagStrip(p)"), "标签必须在状态之后"
    assert ".proj-head { gap: 6px" in css, "同一行的间距要收窄，一行里能多放标签"

    # ④ 视觉区分：状态是长椭圆（border-radius: 999px），自定义标签是方角 + 左侧色条
    tag_css = css.split(".proj-tag {", 1)[1].split("}", 1)[0]
    assert "border-radius: 6px" in tag_css, "标签要方角，与状态长椭圆区分"
    assert "border-left: 3px solid var(--tag-c" in tag_css, "标签左侧色条即身份标识"
    assert ".chip.tag-colored" in css, "筛选条上的标签 chip 要同一视觉"

    # ⑤ 第五个视图「按标签」+ 分组可折叠（折叠状态记在 localStorage）
    assert '{ key: "tags", label: "按标签"' in js, "视图里要有「按标签」"
    assert "tags: tagGroupView" in js, "按标签要真的接到渲染函数"
    assert "function tagGroupView()" in js and "function groupSection(" in js, "标签分组 + 可折叠组头"
    assert "COLLAPSE_KEY" in js and "loadCollapsed" in js and "saveCollapsed" in js, \
        "折叠状态要持久化（用户收起「未打标签」是偏好，不是一次性动作）"
    assert 'role: "button"' in js and "tabindex" in js, "组头要能键盘操作"
    for sel in [".proj-group-head {", ".proj-group-arrow {", ".proj-group-head.folded"]:
        assert sel in css, f"分组样式缺少 {sel}"
    # .proj-grid 是 display:grid，会顶掉 UA 的 [hidden]{display:none} —— 不显式写就折叠不动
    assert ".proj-grid[hidden]" in css, "折叠后组内容必须真的隐藏"

    # ⑥ 改色入口：标签管理弹窗里能就地改色 / 恢复自动配色
    assert "tag-swatch" in js and "VS.patchProjectTag(t.id, { color }" in js, "弹窗里要能改色"
    assert "恢复自动配色" in js, "要能一键交回自动配色"
    assert 'applyColor(t, "")' in js, "「自动配色」走的是「传空色值给后端重算」这条路"
    assert "await VS.patchProjectTag(t.id, { color })" in js, "改色要真的调后端并落库"


def test_settings_exposes_recording_mp3_bitrate() -> None:
    source = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert 'key: "mp3_bitrate_kbps"' in source
    assert '"32"' in source and '"64"' in source and '"96"' in source and '"128"' in source
    assert "默认 64" in source
    assert 'keys: ["mp3_bitrate_kbps"]' in source


def test_speaker_library_is_one_card_per_person() -> None:
    """声纹库：人只以卡片形式出现一次，画像总览不再重复列一份人清单。"""

    html = (WEB / "speakers.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    # 找人的三个入口必须在页面上真实存在，且由 JS 接上
    assert 'id="lib-search"' in html and 'id="lib-sort"' in html and 'id="lib-count"' in html
    assert 'byId("lib-search")' in js and 'byId("lib-sort")' in js
    assert "function visibleItems()" in js and "function resetFilters()" in js

    # 卡片：列表用网格渲染，每张卡自带动作区 + 「更多」菜单
    assert 'class: "lib-grid"' in js and "function moreMenu(entries)" in js
    assert 'class: "lib-card"' in js and "lib-acts" in js
    for sel in [".lib-grid {", ".lib-card {", ".lib-acts {", ".lib-menu-panel {"]:
        assert sel in css, f"卡片样式缺少 {sel}"

    # 画像总览只留摘要与状态筛选：状态徽标是按钮，点一下就筛卡片
    assert "const stateChip = (key, label, count)" in js and "S.stateFilter" in js
    overview = js.split("function renderOverview()", 1)[1].split("function renderList()", 1)[0]
    assert "listen-row" not in overview, "画像总览不得再列一份人清单（人只有卡片这一处）"

    # overview 回来后必须重画卡片，否则状态徽标会「一半有一半没有」
    refresh = js.split("async function refresh(", 1)[1].split("function renderProfileJobs()", 1)[0]
    assert refresh.count("renderList()") >= 2, "画像状态回来后要重画一次卡片"


def test_hygiene_rows_carry_their_own_actions() -> None:
    """清洗弹窗：操作跟着每一行走；勾选必须真的同步到底部计数栏。"""

    js = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    row = js.split("function hygieneRow(", 1)[1].split("function openHygieneDialog(", 1)[0]
    # v0.29.0 的 bug：模块级 hygieneRow 直接调了 openHygieneDialog 内部的 syncActions()，
    # 一勾选就 ReferenceError，表现是「选中某一条，底下永远显示已选 0 条」。
    assert "syncActions()" not in row, "行内不得直接调用弹窗内部的 syncActions()"
    assert "api.sync()" in row, "勾选必须通过参数把计数同步到底部批量栏"
    assert "function hygieneRow(s, sm, idx, state, api)" in js
    assert "hygieneRow(s, sm, i, state, rowApi)" in js

    # 每行自带动作，不再要求用户跑到弹窗最底部
    assert 'class: "hygiene-acts"' in row
    for label in ["剔除", "改判给…", "确认是本人"]:
        assert label in row, f"行内缺少「{label}」按钮"
    assert ".hygiene-acts {" in css and ".hygiene-bulk {" in css

    # 批量栏保留，但只跟勾选走；目标下拉不能每次同步都重置用户的选择
    assert "if (!targetSel.options.length)" in js
    assert "没勾选 —— 可直接用每行后面的按钮" in js


def test_hygiene_confirm_state_is_persistent_and_hidden_by_default() -> None:
    """清洗弹窗：确认状态落库（confirmed_at），默认只看待确认。

    用户原话：「进去以后看到所有的条数都是已核对……应该有一个待确认和已确认」
    「我确认掉一条就少一条在我的这个清单里头」。
    """

    js = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    row = js.split("function hygieneRow(", 1)[1].split("function openHygieneDialog(", 1)[0]
    assert "sm.confirmed_at" in row, "行内必须读样本的确认状态"
    assert '"unconfirm"' in row, "已确认的行要能撤销确认"
    assert "已核对" not in row, "旧的「已核对」已被持久化确认取代"

    dlg = js.split("function openHygieneDialog(", 1)[1].split("// ---------------- 编辑", 1)[0]
    # 默认不显示已确认 —— 这就是「确认一条少一条」的实现
    assert "showConfirmed: false" in dlg
    assert "state.showConfirmed || !f.confirmed_at" in dlg
    assert "显示已确认" in dlg
    assert "hygiene-progress" in dlg and "hygiene-progress" in css
    # 确认/剔除后重刷不能把弹窗滚回顶部（用户原话「它又跳到最上面，又要重新找位置」）
    assert "d.box.scrollTop = top" in dlg
    # 批量栏贴着弹窗底边，「撤销确认」只在勾了已确认项时才出现，否则会被裁掉一半
    assert "hidden: !pickedDone" in dlg

    # 后端：keep 写 confirmed_at，unconfirm 清空
    api = (REPO_ROOT / "src" / "api" / "routes_speakers.py").read_text(encoding="utf-8")
    assert "set_sample_confirmed(wanted, True)" in api
    assert "set_sample_confirmed(wanted, False)" in api
    schema = (REPO_ROOT / "src" / "storage" / "schema.sql").read_text(encoding="utf-8")
    assert "confirmed_at" in schema


def test_confirm_gate_tells_the_user_what_was_blocked() -> None:
    """v0.32 确认闸门：拦下的句子必须让用户看见，且每个确认入口都要报。

    用户原话：「我做确认时，都是听了一部分之后才确认的……如果在后段混了其他人的声音，
    我可能没有听到，因此而都确认为同一个人」。悄悄拦下等于替用户做了判断。
    """

    js = (WEB / "js" / "project.js").read_text(encoding="utf-8")
    api = (REPO_ROOT / "src" / "api" / "routes_speakers.py").read_text(encoding="utf-8")

    assert "function reportGate(r)" in js
    assert "gate_blocked" in js, "前端必须读后端返回的拦下明细"
    # 三个确认入口（卡片弹窗 / 声纹排行 / 逐个听判）都要报，不能只改一处
    assert js.count("reportGate(r)") >= 4, "确认入口漏接 reportGate"
    # 每条被拦的句子都能直接试听
    assert "▶ 试听" in js
    # 文案写了「可以在这里逐句改判」就必须真的给按钮 —— 说了却点不到等于骗人
    assert 'text: "改判"' in js, "闸门弹窗必须带逐句改判入口"
    # 底栏 sticky：明细很长时「知道了」不能被挤出可视区
    assert "stickyFooter: true" in js
    assert "opts.stickyFooter" in (WEB / "js" / "api.js").read_text(encoding="utf-8")
    assert ".modal-footer.sticky" in (WEB / "css" / "style.css").read_text(encoding="utf-8")
    # 闸门同时管住中心增量与入库 —— 只拦入库等于白拦
    assert "确认闸门拦下 speaker=%s" in api
    assert "trusted" in api
    assert 'gate_cos=float(st.settings.outlier_cos)' in api


def test_hygiene_groups_outliers_by_source_project() -> None:
    """v0.32：离群样本按来源会议聚合，支持一次剔除整场污染。

    污染几乎总是「某一场会议把别人整段确认成了他」，逐条看 28 条离群没意义。
    """

    js = (WEB / "js" / "speakers.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    api = (REPO_ROOT / "src" / "api" / "routes_speakers.py").read_text(encoding="utf-8")

    assert "outlier_projects" in js and "outlier_projects" in api
    assert "剔除这 " in js, "聚合行必须带一键剔除按钮"
    assert ".hygiene-project-row" in css
    # 后端按「条数多、相似度低」排前面：先剔整场都是别人声音的
    assert '"outlier_projects": project_groups' in api
    assert "worst_cos" in api
