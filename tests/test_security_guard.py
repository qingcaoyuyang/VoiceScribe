"""入口守卫与导入闸门（T-216 / T-217 / T-218）。

这一组用例都在守同一件事：**这台服务只服务本机**。

  * DNS rebinding -> Host 白名单（纯函数 + 中间件行为）
  * 本机 CSRF     -> 写操作的 Origin 白名单（无 body 的简单请求浏览器不预检就发）
  * zip bomb      -> 导入包的体积 / 成员数 / 解压总量三重闸门
  * 路径事故      -> 工程 id 白名单（ProjectFiles 构造即拒绝）

中间件用最小 Starlette app 单测：真实 app 要 golden 夹具（几十秒），而这里要验的
只是「谁被放行、谁被拒、拒的时候回什么」，与业务无关。
"""

from __future__ import annotations

import ast
import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.api.security import (
    LocalOnlyGuard,
    allowed_hosts_for,
    host_allowed,
    origin_allowed,
    strip_port,
)
from src.storage.files import ProjectFiles, UnsafeProjectId, is_safe_pid


def _guarded_app() -> FastAPI:
    """最小 app：一个只读 GET + 一个写 POST，外面套入口守卫。"""

    app = FastAPI()

    @app.get("/read")
    async def read(request: Request) -> dict[str, Any]:
        return {"ok": True, "data": {"host": request.headers.get("host")}}

    @app.post("/write")
    async def write() -> dict[str, Any]:
        return {"ok": True, "data": {"done": True}}

    app.add_middleware(
        LocalOnlyGuard, allowed_hosts=allowed_hosts_for(), allow_ip_literals=False
    )
    return app


@pytest.fixture
def guarded() -> TestClient:
    return TestClient(_guarded_app())


# ---------------- 一、纯函数 ----------------


def test_strip_port_handles_ipv6_and_domain() -> None:
    """127.0.0.1:8787 -> 127.0.0.1；[::1]:8787 -> ::1；大小写归一。"""

    assert strip_port("127.0.0.1:8787") == "127.0.0.1"
    assert strip_port("LocalHost:80") == "localhost"
    assert strip_port("[::1]:8787") == "::1"
    assert strip_port("") == ""


def test_host_allowed_only_builtins_by_default() -> None:
    """默认只认本机名：任意域名/IP 字面量都进不来（rebind 的 Host 是攻击者域名）。"""

    allowed = allowed_hosts_for()
    for ok_host in ("127.0.0.1", "localhost", "::1", "testserver"):
        assert host_allowed(ok_host, allowed, allow_ip_literals=False) is True
    for bad in ("evil.com", "192.168.1.9", "127.0.0.1.evil.com", ""):
        assert host_allowed(bad, allowed, allow_ip_literals=False) is False


def test_host_allowed_ip_literals_when_declared() -> None:
    """`.env` 里额外声明的域名与（对外暴露时的）IP 字面量才放行。"""

    allowed = allowed_hosts_for(["192.168.1.9", "vs.example.com:8787"])
    assert host_allowed("vs.example.com", allowed, allow_ip_literals=False) is True
    assert host_allowed("192.168.1.9", allowed, allow_ip_literals=False) is True
    assert host_allowed("192.168.1.10", allowed, allow_ip_literals=False) is False
    # 对外暴露时连 IP 字面量都放行（同事直接敲 IP 就能用）；域名攻击面不受影响
    assert host_allowed("10.0.0.7", allowed, allow_ip_literals=True) is True
    assert host_allowed("still.evil.com", allowed, allow_ip_literals=True) is False


def test_origin_allowed_rejects_null_and_non_http() -> None:
    """null（沙箱 iframe / file://）与 data: 一律拒 —— 它们正是最该防的那一类。"""

    allowed = allowed_hosts_for()
    assert origin_allowed("http://127.0.0.1:8787", allowed, allow_ip_literals=False) is True
    assert origin_allowed("http://localhost:8787", allowed, allow_ip_literals=False) is True
    for bad in (
        "null",
        "file:///tmp/x.html",
        "data:text/html,<b>",
        "https://evil.com",
        "http://127.0.0.1.evil.com",
    ):
        assert origin_allowed(bad, allowed, allow_ip_literals=False) is False, bad


# ---------------- 二、中间件行为 ----------------


def test_guard_rejects_foreign_host(guarded: TestClient) -> None:
    """DNS rebinding：Host 是 evil.com -> 400 BAD_HOST，文案要告诉用户怎么放行。"""

    r = guarded.get("/read", headers={"Host": "evil.com"})
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["error_code"] == "BAD_HOST" and body["ok"] is False
    assert "VS_ALLOWED_HOSTS" in body["message"], "报错要说清怎么改，不能只甩错误码"


def test_guard_rejects_cross_site_write(guarded: TestClient) -> None:
    """本机 CSRF：Host 合法但 Origin 是公网页面 -> 403 FORBIDDEN_ORIGIN。"""

    r = guarded.post("/write", headers={"Origin": "https://evil.com"})
    assert r.status_code == 403, r.text
    assert r.json()["error_code"] == "FORBIDDEN_ORIGIN"


def test_guard_rejects_null_origin_write(guarded: TestClient) -> None:
    """Origin: null（沙箱 iframe）—— 最典型的绕过姿势，必须拒。"""

    r = guarded.post("/write", headers={"Origin": "null"})
    assert r.status_code == 403 and r.json()["error_code"] == "FORBIDDEN_ORIGIN"


def test_guard_allows_same_origin_and_originless_clients(guarded: TestClient) -> None:
    """本机 Origin 的写操作照常通过；不带 Origin/Referer 的（curl/脚本）放行。"""

    assert guarded.post("/write", headers={"Origin": "http://127.0.0.1:8787"}).status_code == 200
    ref = {"Referer": "http://localhost:8787/index.html"}
    assert guarded.post("/write", headers=ref).status_code == 200
    assert guarded.post("/write").status_code == 200, "非浏览器客户端不该被拦"


def test_guard_skips_origin_check_on_reads(guarded: TestClient) -> None:
    """GET 不改状态，不做 Origin 校验（否则跨站 <img>/<link> 都会被拒）。"""

    assert guarded.get("/read", headers={"Origin": "https://evil.com"}).status_code == 200
    # 但 Host 校验对 GET 同样生效 —— rebind 的入口是 Host，与读写无关
    assert guarded.get("/read", headers={"Host": "evil.com"}).status_code == 400


# ---------------- 三、导入闸门 ----------------


def test_import_limits_are_an_order_above_real_packages() -> None:
    """常量本身要有意义：正常工程包（音频 + 几个 JSONL）远小于闸门值。"""

    from src.constants import (
        MAX_IMPORT_ENTRIES,
        MAX_IMPORT_UNCOMPRESSED_BYTES,
        MAX_UPLOAD_BYTES,
    )

    assert MAX_IMPORT_UNCOMPRESSED_BYTES >= MAX_UPLOAD_BYTES, "解压后上限不该小于压缩包上限"
    assert MAX_IMPORT_ENTRIES >= 16, "上限太紧会误伤正常包（音频 + 6 个附带文件）"


def test_import_too_large_branches_have_distinct_messages() -> None:
    """三种超限分支各有各的文案，且都带自己的 detail（前端据此提示）。"""

    from src.constants import MAX_IMPORT_ENTRIES, MAX_UPLOAD_BYTES
    from src.pipeline.errors import ImportTooLarge

    big = ImportTooLarge(size_bytes=MAX_UPLOAD_BYTES + 1)
    assert str(big.error_code) == "IMPORT_TOO_LARGE" and big.status_code == 400
    assert "体积" in big.message
    assert big.detail["size_bytes"] == MAX_UPLOAD_BYTES + 1

    many = ImportTooLarge(entries=MAX_IMPORT_ENTRIES + 1)
    assert "文件数" in many.message

    bomb = ImportTooLarge(uncompressed_bytes=99 * 1024**3)
    assert "解压后" in bomb.message


def _zip_with(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries.items():
            zf.writestr(name, payload)
    return buf.getvalue()


def test_open_import_zip_rejects_entry_flood() -> None:
    """成员数超限在**任何 zf.read() 之前**就被拦下（防大量小文件拖垮解析）。"""

    from src.api.routes_projects import _open_import_zip
    from src.constants import MAX_IMPORT_ENTRIES
    from src.pipeline.errors import ImportTooLarge

    blob = _zip_with({f"junk{i}.bin": b"x" for i in range(MAX_IMPORT_ENTRIES + 1)})
    with pytest.raises(ImportTooLarge) as ei:
        _open_import_zip(blob)
    assert ei.value.detail["entries"] == MAX_IMPORT_ENTRIES + 1


def test_open_import_zip_rejects_uncompressed_bomb() -> None:
    """解压后总量超限同样在解压前拦下 —— 这是 zip bomb 的主闸门。"""

    from src.api.routes_projects import _open_import_zip
    from src.constants import MAX_IMPORT_UNCOMPRESSED_BYTES
    from src.pipeline.errors import ImportTooLarge

    # 全零高度可压缩：几 MB 的包声明出远超上限的解压体积
    zeros = b"\0" * (MAX_IMPORT_UNCOMPRESSED_BYTES // 2 + 1024)
    blob = _zip_with({"a.bin": zeros, "b.bin": zeros})
    assert len(blob) < len(zeros), "压缩包本身应当很小，否则测不到 zip bomb 分支"
    with pytest.raises(ImportTooLarge) as ei:
        _open_import_zip(blob)
    assert ei.value.detail["uncompressed_bytes"] > MAX_IMPORT_UNCOMPRESSED_BYTES


def test_open_import_zip_accepts_normal_package() -> None:
    """正常包（音频 + 附带文件）不该被闸门误伤。"""

    from src.api.routes_projects import _open_import_zip

    blob = _zip_with({"manifest.json": b"{}", "audio.wav": b"RIFF" + b"\0" * 1024})
    zf = _open_import_zip(blob)
    assert set(zf.namelist()) == {"manifest.json", "audio.wav"}


def test_copy_zip_member_limited_charges_actual_bytes_and_cleans_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨成员累计的是实际解压字节；第二个成员超限时不能留下半截文件。"""

    from src.api import routes_projects
    from src.pipeline.errors import ImportTooLarge

    blob = _zip_with({"a.wav": b"a" * 1024, "b.wav": b"b" * 768})
    zf = routes_projects._open_import_zip(blob)
    monkeypatch.setattr(routes_projects, "MAX_IMPORT_UNCOMPRESSED_BYTES", 1500)

    first = tmp_path / "a.wav"
    second = tmp_path / "b.wav"
    assert routes_projects._copy_zip_member_limited(zf, "a.wav", first, 1500) == 1024

    with pytest.raises(ImportTooLarge) as ei:
        routes_projects._copy_zip_member_limited(zf, "b.wav", second, 1500)

    assert ei.value.detail["uncompressed_bytes"] == 1792
    assert first.read_bytes() == b"a" * 1024
    assert not second.exists(), "超限后必须删除已经打开的半截目标文件"


def test_bad_zip_raises_audio_unsupported() -> None:
    """不是 zip -> AUDIO_UNSUPPORTED（沿用原有口径，前端已有对应提示）。"""

    from src.api.routes_projects import _open_import_zip
    from src.pipeline.errors import AudioUnsupported

    with pytest.raises(AudioUnsupported):
        _open_import_zip(b"not a zip at all")


# ---------------- 四、工程 id 白名单 ----------------


def test_is_safe_pid_accepts_generated_ids_only() -> None:
    """正常 id 是 uuid4 hex；`..`、分隔符、控制字符一律不算。"""

    assert is_safe_pid("61286c3930f648dcabfacbc01964d2de") is True
    assert is_safe_pid("golden0001000100010001000000000001") is True
    assert is_safe_pid("noteempty0001") is True
    for bad in ("", "..", "../etc", "a/b", "a%2Fb", ".", "x" * 65, "p\u0000"):
        assert is_safe_pid(bad) is False, bad


def test_project_files_refuses_unsafe_pid(tmp_path: Path) -> None:
    """纵深防御：即使某条路由把 URL 里的 pid 直接递进来，也构造不出越界的路径。"""

    for bad in ("..", "../outside", "a/b"):
        with pytest.raises(UnsafeProjectId):
            ProjectFiles(tmp_path, bad)
    pf = ProjectFiles(tmp_path, "abc123")
    assert pf.dir.parent == tmp_path


def test_unsafe_pid_maps_to_404_envelope() -> None:
    """非法 pid 走 404 信封 —— 与「工程不存在」对调用方不可区分，不泄漏内部判定。"""

    from src.api.app import attach_pid_guard

    app = FastAPI()
    root = Path("/tmp/vs-pid-guard")

    @app.get("/api/projects/{pid}")
    async def get_one(pid: str) -> dict[str, Any]:
        ProjectFiles(root, pid)          # 非法 id 在这里抛
        return {"ok": True, "data": {}}

    attach_pid_guard(app)
    client = TestClient(app, raise_server_exceptions=False)
    # 注意 ".." 走不到这里：httpx/starlette 在路由前就把路径里的 .. 归一掉了（连路由都没进）。
    # 下面这几个都能进路由，真正拦住它们的是 ProjectFiles 的白名单（而非 DB 层）。
    for pid in ("%2e%2e", "a..b", "a b"):
        r = client.get(f"/api/projects/{pid}")
        assert r.status_code == 404, r.text
        body = r.json()
        assert body["ok"] is False and body["error_code"] == "PROJECT_NOT_FOUND"


def test_unsafe_pid_handler_is_registered_exactly_once() -> None:
    """BUG-47：UnsafeProjectId 只注册一个 handler，避免顺序变化导致行为漂移。"""

    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "src/api/app.py").read_text(encoding="utf-8"))
    registrations = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "exception_handler" or not node.args:
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Name) and arg.id == "UnsafeProjectId":
            registrations += 1
    assert registrations == 1


def test_do_no_need_return_dict_has_no_duplicate_keys() -> None:
    """BUG-52：运行行为没坏，但重复字面量键会掩盖后续维护失误。"""

    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "src/api/routes_speakers.py").read_text(encoding="utf-8"))
    target = next(
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_do_no_need"
    )
    returns = [node for node in ast.walk(target) if isinstance(node, ast.Return)]
    assert returns, "_do_no_need 必须有返回值"
    keys: list[str] = []
    for ret in returns:
        if isinstance(ret.value, ast.Dict):
            keys.extend(
                str(k.value) for k in ret.value.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            )
    assert keys, "返回值必须是带字符串键的 dict 字面量"
    assert len(keys) == len(set(keys)), f"_do_no_need 返回 dict 有重复键：{keys}"

