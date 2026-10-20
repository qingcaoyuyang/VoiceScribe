"""版本号一致性门禁（R-1 发版纪律）。

用户诉求原话：「同步更新系统右上方的版本号，要与代码版本号对应起来」。

界面上那个版本号不是另写一份，而是 /api/health 把 src/__init__.py 的 __version__ 直接吐给
前端（web/js/api.js 渲染成「运行中 vX.Y.Z · <短sha>」）。所以「界面 = 代码」这件事只在一种
情况下会坏：有人只改了 pyproject.toml 或只改了 __init__.py。这里把那条路钉死。

另有两条与发版流程本身有关：release.sh 必须可执行（用户会照着敲），且它引用的仓库名必须
与 README / COMMANDS 里给用户的地址一致 —— 文档漂移比没有文档更糟。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read_version() -> str:
    sys.path.insert(0, str(REPO_ROOT))
    from src import __version__

    return str(__version__)


def test_version_is_semver() -> None:
    """版本号必须是 x.y.z —— tag 名（vX.Y.Z）、Release 标题都建立在它之上。"""

    v = _read_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", v), f"版本号不是 x.y.z：{v!r}"


def test_init_and_pyproject_agree() -> None:
    """三处版本号必须一致（跑 scripts/version.py check 的同一件事）。

    src/__init__.py（事实源）、pyproject.toml（打包元数据）、uv.lock（uv 锁文件）——
    漏掉 uv.lock 时用户会在克隆里看到一个陈旧的 0.1.0，这种痕不该留。
    """

    r = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "version.py"), "check"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"版本号漂移：{r.stdout}{r.stderr}"


def test_uv_lock_records_current_version() -> None:
    """uv.lock 里 voicescribe 包的 version 必须等于当前版本号。

    这条单独写，是因为它最容易在「改完没跑 uv sync」时悄悄过期（v0.3.3 前就写着 0.1.0）。
    """

    lock = REPO_ROOT / "uv.lock"
    if not lock.exists():
        return
    body = lock.read_text(encoding="utf-8")
    m = re.search(r'\[\[package\]\]\nname = "voicescribe"\nversion = "([^"]+)"', body)
    assert m, "uv.lock 里找不到 voicescribe 包条目"
    assert m.group(1) == _read_version(), (
        f"uv.lock 里本项目版本={m.group(1)}，代码版本={_read_version()}；"
        f"跑 python scripts/version.py set {_read_version()} 对齐"
    )


def test_health_version_matches_source() -> None:
    """界面右上角读的就是 /api/health.version —— 它必须等于 src 里的 __version__。

    这条是「界面版本号与代码版本号对应」的直接断言，不依赖人去点开页面看。
    """

    from src.api.app import VS_VERSION

    assert _read_version() == VS_VERSION


def test_frontend_shows_version_and_git_rev() -> None:
    """前端确实把 version 与 git_rev 都渲染出来（少了 sha 就对不上 GitHub 上那一版）。"""

    api_js = (REPO_ROOT / "web" / "js" / "api.js").read_text(encoding="utf-8")
    assert "h.version" in api_js, "顶栏版本号渲染被改掉了？"
    assert "h.git_rev" in api_js, "顶栏没有显示提交短 sha，无法与 GitHub 上那一版对齐"


def test_release_script_is_runnable_and_wired() -> None:
    """release.sh：可执行 + 校验脚本齐全 + 仓库地址与文档口径一致。"""

    rel = REPO_ROOT / "release.sh"
    assert rel.is_file(), "缺少 release.sh（用户要「每次编辑都发一个版本」的落点）"
    assert rel.stat().st_mode & 0o111, "release.sh 没有可执行权限"
    body = rel.read_text(encoding="utf-8")
    for needle in ("scripts/version.py", "check_no_secrets.py", "mypy", "ruff", "pytest",
                   "gh release create", "CHANGELOG.md"):
        assert needle in body, f"release.sh 少了一步：{needle}"
    first = body.splitlines()[0]
    assert first.startswith("#!") and "bash" in first, f"release.sh shebang 异常：{first!r}"


def test_changelog_exists_and_is_newest_first() -> None:
    """CHANGELOG.md 是本项目的版本说明台账 —— 最新版本必须在文件最上方。"""

    ch = REPO_ROOT / "CHANGELOG.md"
    assert ch.is_file(), "缺少 CHANGELOG.md（版本更新说明的存档处）"
    body = ch.read_text(encoding="utf-8")
    versions = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", body, re.MULTILINE)
    assert versions, "CHANGELOG.md 里没有任何版本条目"
    # 语义化：文本中出现顺序必须与版本号降序一致（最新在最上）
    parsed = [tuple(int(x) for x in v.split(".")) for v in versions]
    assert parsed == sorted(parsed, reverse=True), f"CHANGELOG 版本不是最新在最上：{versions}"
    assert _read_version() in versions, "当前版本号在 CHANGELOG 里没有对应条目"


def test_agents_md_keeps_release_discipline() -> None:
    """AGENTS.md 是「每次改代码都发版」这条硬约定的载体，不能被悄悄删掉。

    用户诉求是长期约定而不是一次性动作：以后（包括别的会话、别的人）在本仓库干活时，
    都要能从仓库里读到「改完要 ./release.sh」。
    """

    agents = REPO_ROOT / "AGENTS.md"
    assert agents.is_file(), "缺少 AGENTS.md（发版纪律与协作约定的载体）"
    body = agents.read_text(encoding="utf-8")
    for needle in ("./release.sh", "src/__init__.py", "右上角"):
        assert needle in body, f"AGENTS.md 少了关键约定：{needle}"


def test_stale_page_banner_is_wired() -> None:
    """T-240：后端重启后，仍开着的标签页要能自己发现「我跑的是旧版」。

    用户反复遇到「打开还是原来的网页 / 是不是要重启服务」——根因是他的标签页没重新加载。
    这里钉住兜底：首探记住服务端版本，之后版本变了就在页面上弹一条可点击刷新的横幅。
    """

    api_js = (REPO_ROOT / "web" / "js" / "api.js").read_text(encoding="utf-8")
    assert "stale-bar" in api_js, "顶栏没有「服务已更新」横幅的兜底逻辑"
    assert "bootVer" in api_js and "flashStale" in api_js, "版本变化检测被删了？"
    assert "location.reload()" in api_js, "横幅上要有「立即刷新」"
    css = (REPO_ROOT / "web" / "css" / "style.css").read_text(encoding="utf-8")
    assert ".stale-bar" in css, "横幅没有样式（未走主题变量会破坏浅色版）"
