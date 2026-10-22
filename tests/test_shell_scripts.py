"""启停脚本门禁（N6 + 交付前回归）：start/stop/status.sh 必须在本机 bash 上真能跑。

背景（真实事故，非假想）：macOS 自带 bash 3.2.57 在 UTF-8 locale 下解析「变量名紧跟
全角标点」的插值（例如 PID 变量后直接接全角右括号）时，会把多字节标点的首字节并进
变量名，得到一个并不存在的变量；stop.sh 开了 set -u，于是报 unbound variable 直接退出。
后果是服务停不掉、8787 端口留下残留监听 —— 正好踩中用户「不要遗留一堆服务、
不知道如何快速关闭和重启」的红线。修复方式：把变量名用花括号包起来再插值。

本文件锁死四层：
  1. 静态：三个脚本齐备、可执行、有 bash shebang、bash -n 语法通过；
  2. 静态：PORT 口径一致（三脚本同值且等于默认端口，呼应单端口约束）；
  3. 静态：任何变量插值后都不得紧跟非 ASCII 字符（根因防回归，注释行也算）；
  4. 动态：在隔离目录里真实执行 stop.sh / status.sh 的「什么都没跑」路径，必须 exit 0
     —— 这正是当年崩掉的那条路径；且刻意不清洗 locale，才能真正复现 bash 3.2 的条件。

S5 T-153/T-154 追加三个运维脚本（backup / restore / diagnose），同样纳入 1、3 两层；
另加两条动态用例：备份包不得含 .env（TC-176）、诊断包不得含明文凭据（TC-177）。

口径说明：只有「会跟服务打交道」的脚本才要求 PORT 一致。backup.sh / restore.sh 全程不碰
端口，给它们塞一个用不上的 PORT 常量反而是假信号，所以排除在 PORT_SCRIPTS 之外。
"""

from __future__ import annotations

import http.server
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_SCRIPTS = ("start.sh", "preview.sh", "stop.sh", "status.sh")
OPS_SCRIPTS = ("backup.sh", "restore.sh", "diagnose.sh")
SCRIPTS = SERVICE_SCRIPTS + OPS_SCRIPTS
# 声明并真实使用 PORT 的脚本（diagnose.sh 用它抓 /api/health 健康快照）
PORT_SCRIPTS = ("start.sh", "preview.sh", "stop.sh", "status.sh", "diagnose.sh")
DEFAULT_PORT = 8787
SKIP_PARTS = {".git", ".venv", "venv", "node_modules", "__pycache__"}

# 根因模式：美元符 + 变量名 紧跟非 ASCII 可打印字符之外的东西（全角括号、省略号、
# 全角逗号、全角空格…）。用 [$] 与 [^ -~] 写法避免反斜杠转义，语义等价于 \$ 与 \x00-\x7F 取反。
# 排除 ASCII 可打印区间（空格 0x20 ～ ~ 0x7E）与所有空白：剩下的就是会把首字节
# 并进变量名的非 ASCII 标点，而 tab/换行 这类本来就能正确终止变量名，不该误报。
BAD_INTERP = re.compile(r"[$]([A-Za-z_][A-Za-z0-9_]*)([^ -~\s])")
PORT_DECL = re.compile(r'^PORT="\$\{VS_PORT:-(\d+)\}"$', re.MULTILINE)

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="本机无 bash")
needs_lsof = pytest.mark.skipif(shutil.which("lsof") is None, reason="本机无 lsof")


def _bash() -> str:
    found = shutil.which("bash")
    assert found, "本机没有 bash，无法验证启停脚本"
    return found


def _free_port() -> int:
    """取一个当前无人监听的端口，保证动态测试绝不可能碰到真实服务或真实数据。"""

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    assert port != DEFAULT_PORT
    probe = subprocess.run(
        ["lsof", "-nP", "-iTCP", f"127.0.0.1:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True, text=True,
    )
    assert not probe.stdout.strip(), f"端口 {port} 仍有监听者，请重跑本用例"
    return port


def _isolated_script(tmp_path: Path, name: str) -> Path:
    """把脚本拷进临时目录并把 PORT 改成空闲端口。

    脚本内部都会 cd 到自身所在目录，PID_FILE / logs / data 全是相对路径，
    因此在 tmp_path 下运行就是完全隔离的：不碰真实 PID 文件，不碰真实端口。
    """

    src = (REPO_ROOT / name).read_text(encoding="utf-8")
    patched = src.replace(
        f'PORT="${{VS_PORT:-{DEFAULT_PORT}}}"', f'PORT="{_free_port()}"'
    )
    assert patched != src, f"{name} 的 PORT 常量写法变了，请同步本用例"
    # 只要求「生效的端口常量」被换掉：注释里提到 8787 是文档说明，不参与 lsof，无需改写。
    assert f'PORT="${{VS_PORT:-{DEFAULT_PORT}}}"' not in patched, (
        f"{name} 的 PORT 常量未被替换"
    )
    target = tmp_path / name
    target.write_text(patched, encoding="utf-8")
    target.chmod(0o755)
    return target


def _run_script(target: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """按用户实际用法执行脚本：bash 直接跑，沿用本机 locale，不做任何环境清洗。"""

    return subprocess.run(
        [_bash(), str(target)], cwd=tmp_path, capture_output=True, text=True,
        # errors="replace"：缺陷复现时 bash 会吐出被截断的多字节字节（如 0xef），
        # 严格解码会抛 UnicodeDecodeError 把真实原因盖掉；替换后断言信息才干净可读。
        env=os.environ.copy(), timeout=60, errors="replace",
    )


def test_scripts_present_and_executable() -> None:
    """七个脚本齐备、可执行、有 shebang —— 用户要求「快速关闭和重启」。"""

    for name in SCRIPTS:
        p = REPO_ROOT / name
        assert p.is_file(), f"缺少 {name}"
        assert os.access(p, os.X_OK), f"{name} 没有可执行权限（需要 chmod +x）"
        first = p.read_text(encoding="utf-8").splitlines()[0]
        assert first.startswith("#!") and "bash" in first, f"{name} shebang 异常：{first!r}"


@needs_bash
def test_scripts_parse_under_local_bash() -> None:
    """bash -n 语法检查：七个脚本都必须能被本机 bash 解析（含 bash 3.2）。"""

    for name in SCRIPTS:
        r = subprocess.run([_bash(), "-n", str(REPO_ROOT / name)],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"{name} 语法错误：{r.stderr.strip()}"


def test_no_var_adjacent_to_non_ascii() -> None:
    """根因回归：变量插值后不得紧跟非 ASCII 字符，必须改用花括号包变量名。"""

    hits: list[str] = []
    for p in sorted(REPO_ROOT.rglob("*.sh")):
        if set(p.parts) & SKIP_PARTS:
            continue
        for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            for m in BAD_INTERP.finditer(line):
                rel = p.relative_to(REPO_ROOT)
                hits.append(f"{rel}:{lineno} 变量 {m.group(1)} 后紧跟 {m.group(2)!r}")
    assert hits == [], (
        "bash 3.2 + UTF-8 会把全角标点首字节并入变量名，set -u 下直接 unbound variable，"
        f"导致停服失败/端口残留。请改用花括号插值：{hits}"
    )


def test_all_scripts_share_one_port_constant() -> None:
    """会碰服务的脚本 PORT 必须一致且等于默认端口（防止改一个忘另一个，守住单端口）。"""

    ports: dict[str, int] = {}
    for name in PORT_SCRIPTS:
        body = (REPO_ROOT / name).read_text(encoding="utf-8")
        m = PORT_DECL.search(body)
        assert m, f"{name} 找不到 PORT 常量声明"
        ports[name] = int(m.group(1))
    assert len(set(ports.values())) == 1, f"PORT 口径不一致：{ports}"
    assert next(iter(ports.values())) == DEFAULT_PORT, f"PORT 应为 {DEFAULT_PORT}：{ports}"


@needs_bash
@needs_lsof
def test_stop_sh_succeeds_when_nothing_is_running(tmp_path: Path) -> None:
    """stop.sh 全流程（无 PID 文件 + 端口空闲）必须 exit 0 —— 当年正是这条路径崩的。"""

    target = _isolated_script(tmp_path, "stop.sh")
    r = _run_script(target, tmp_path)
    combined = r.stdout + r.stderr
    assert r.returncode == 0, f"stop.sh 退出码 {r.returncode}：{combined.strip()}"
    assert "unbound variable" not in combined, f"复现了变量名被全角标点污染的缺陷：{combined}"
    assert "已释放" in r.stdout, f"未明确回报端口已释放：{r.stdout.strip()}"
    assert not (tmp_path / "voicescribe.pid").exists(), "不该凭空留下 PID 文件"


@needs_bash
@needs_lsof
def test_status_sh_succeeds_when_nothing_is_running(tmp_path: Path) -> None:
    """status.sh 在「从未启动过」的干净目录下也必须 exit 0，并给出明确状态。"""

    target = _isolated_script(tmp_path, "status.sh")
    r = _run_script(target, tmp_path)
    assert r.returncode == 0, f"status.sh 退出码 {r.returncode}：{(r.stderr or r.stdout).strip()}"
    assert "unbound variable" not in r.stderr
    assert "未运行" in r.stdout, f"应明确告知未运行：{r.stdout.strip()}"


@needs_bash
@needs_lsof
def test_stop_sh_kills_live_process_recorded_in_pid_file(tmp_path: Path) -> None:
    """stop.sh 的「有 PID 文件」分支：必须真的把进程停掉、删掉 PID 文件、exit 0。

    这条才是当年的崩溃路径（stop.sh:25 那行带全角括号的 echo 正好在此分支里），
    「什么都没跑」的空路径不会触发它。用一个我们自己起的 sleep 当替身进程，
    不碰真实服务；端口已被换成空闲端口，lsof 兜底分支也不会误伤任何东西。
    """

    dummy = subprocess.Popen(["sleep", "300"])
    try:
        pid_file = tmp_path / "voicescribe.pid"
        pid_file.write_text(str(dummy.pid) + "\n", encoding="utf-8")
        target = _isolated_script(tmp_path, "stop.sh")
        r = _run_script(target, tmp_path)
        combined = r.stdout + r.stderr
        assert "unbound variable" not in combined, f"变量名被全角标点污染：{combined}"
        assert r.returncode == 0, f"stop.sh 退出码 {r.returncode}：{combined.strip()}"
        assert str(dummy.pid) in r.stdout, f"应回报被停止的 PID：{r.stdout.strip()}"
        assert not pid_file.exists(), "停止后必须删掉 PID 文件，否则 status.sh 会误判"
        # 关键：替身进程必须真的没了 —— 当年的缺陷会让服务停不掉、端口留残留。
        dummy.wait(timeout=15)
    finally:
        if dummy.poll() is None:
            dummy.kill()
            dummy.wait(timeout=5)


@needs_bash
def test_start_sh_preflights_required_commands() -> None:
    """start.sh 必须在自检之前先确认 uv/curl/lsof 存在，并补齐常见安装目录到 PATH。

    实测到的误导路径：uv 装在 ~/.local/bin，但从精简 PATH 的环境里跑 start.sh 时
    找不到 uv，旧版本直接打印「✗ 自检未通过」，用户会误以为是凭据或 ffmpeg 坏了。
    """

    body = (REPO_ROOT / "start.sh").read_text(encoding="utf-8")
    for cmd in ("uv", "curl", "lsof"):
        assert f"require_cmd {cmd}" in body, f"start.sh 未预检 {cmd}"
    # PATH 补齐要覆盖 uv 的默认安装目录，否则预检在精简 PATH 下仍然找不到 uv
    assert ".local/bin" in body, "start.sh 未把 ~/.local/bin 补进 PATH（uv 默认装在这里）"
    # 预检必须发生在 selftest 之前：否则报错误导（先说缺 uv，而不是笼统的自检失败）
    assert body.index("require_cmd uv") < body.index("src.cli selftest"), \
        "命令预检必须排在 selftest 之前"


@needs_bash
def test_start_sh_reports_missing_uv_with_actionable_hint(tmp_path: Path) -> None:
    """动态验证：环境里确实没有 uv 时，start.sh 要 exit 1 且给出安装指引，不启服务。

    用 bogus HOME + 不含 uv 的 PATH 复现「找不到 uv」的场景。脚本会在 require_cmd 处
    就退出，根本走不到 selftest / 启动，因此这条用例安全、快速、无副作用。
    """

    bogus_home = tmp_path / "home"
    bogus_home.mkdir()
    env = {"HOME": str(bogus_home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    r = subprocess.run([_bash(), str(REPO_ROOT / "start.sh")], cwd=tmp_path,
                       capture_output=True, text=True, env=env, timeout=60,
                       errors="replace")
    combined = r.stdout + r.stderr
    assert r.returncode == 1, f"缺 uv 时应 exit 1，实得 {r.returncode}：{combined.strip()}"
    assert "uv" in combined, f"应点名缺失的命令 uv：{combined.strip()}"
    # 关键：不许再出现笼统的「自检未通过」把用户引向错误方向
    assert "自检未通过" not in combined, f"报错仍会误导：{combined.strip()}"
    assert "astral.sh" in combined, f"应给出可执行的安装指引：{combined.strip()}"


# ---------------- S5 T-153/T-154：备份 / 恢复 / 诊断 ----------------


def _place_script(tmp_path: Path, name: str) -> Path:
    """把运维脚本拷进隔离目录（脚本内部 cd 到自身目录，data/logs 全走相对路径）。"""

    target = tmp_path / name
    shutil.copyfile(REPO_ROOT / name, target)
    target.chmod(0o755)
    return target


def _empty_db(path: Path) -> None:
    """造一个能被 sqlite3 打开的空库（备份只要文件在，不需要结构）。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(path).close()


def _tar_names(pack: Path) -> str:
    r = subprocess.run(["tar", "-tzf", str(pack)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"tar -tzf 失败：{r.stderr}"
    return r.stdout


def _tar_extract(pack: Path, member: str) -> str:
    r = subprocess.run(["tar", "-xzOf", str(pack), member],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"tar 解不出 {member}：{r.stderr}"
    return r.stdout


@needs_bash
def test_backup_sh_excludes_env_and_states_key_position(tmp_path: Path) -> None:
    """TC-176：备份包必须**不含 .env**；主密钥默认不进包，显式 --with-key 才进。

    .env 放在仓库根（真实布局），刻意造一份 data/.keyfile 与一个工程目录，
    验证「凭据永不进包；密钥默认不进包、灾备时显式选择」这条分界线真的立住了。
    """

    script = _place_script(tmp_path, "backup.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    (tmp_path / "data" / ".keyfile").write_text("ZmFrZWtleQ==\n", encoding="utf-8")
    proj = tmp_path / "data" / "projects" / "p1"
    proj.mkdir(parents=True)
    (proj / "source.wav").write_bytes(b"RIFF0000WAVE")
    (tmp_path / ".env").write_text("VS_SPEECH_API_KEY=fake-secret-value\n", encoding="utf-8")

    r = subprocess.run([_bash(), str(script), "--with-projects"], cwd=tmp_path,
                       capture_output=True, text=True, timeout=180, errors="replace")
    assert r.returncode == 0, f"备份失败：{r.stdout}{r.stderr}"

    packs = sorted((tmp_path / "backups").glob("voicescribe-*.tar.gz"))
    assert len(packs) == 1, f"应恰好产出一个备份包：{r.stdout}"
    names = _tar_names(packs[0])
    assert ".env" not in names, f"备份包内出现 .env（红线）：{names}"
    assert "data/voicescribe.db" in names
    assert "data/.keyfile" not in names, f"默认备份不应携带主密钥：{names}"
    assert "source.wav" in names, f"--with-projects 未带上工程目录：{names}"

    manifest = _tar_extract(packs[0], "./MANIFEST.txt")
    assert "主密钥" in manifest, f"清单必须交代主密钥去向：{manifest}"
    assert "--with-key" in manifest, f"清单要给出显式带密钥的选项：{manifest}"
    assert "fake-secret-value" not in manifest, f"清单里出现凭据明文：{manifest}"
    # 恢复命令要能直接照抄
    assert "restore.sh" in r.stdout

    r2 = subprocess.run(
        [_bash(), str(script), "--with-projects", "--with-key", "--yes"],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, errors="replace",
    )
    assert r2.returncode == 0, f"显式 --with-key 备份失败：{r2.stdout}{r2.stderr}"
    packs2 = sorted((tmp_path / "backups").glob("voicescribe-*.tar.gz"))
    # 同一秒内重复备份会复用同一时间戳文件名（后一份覆盖前一份），
    # 这里只验证显式 --with-key 的最终产物，不把「秒级唯一」当契约。
    assert packs2, f"第二次备份应产出一个包：{r2.stdout}"
    names2 = _tar_names(packs2[-1])
    assert ".env" not in names2
    assert "data/.keyfile" in names2, f"--with-key 应包含主密钥：{names2}"


@needs_bash
def test_backup_with_key_requires_confirmation_in_noninteractive_mode(tmp_path: Path) -> None:
    """BUG-43 A：非交互环境不能靠一条 --with-key 就把主密钥打进包。

    真实误用路径是自动化脚本/网盘任务复制了旧命令。此时没有终端可以确认，
    正确行为是 exit 2 并提示显式 --yes，而不是静默生成一个可解密声纹库的高危包。
    """

    script = _place_script(tmp_path, "backup.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    (tmp_path / "data" / ".keyfile").write_text("ZmFrZWtleQ==\n", encoding="utf-8")

    r = subprocess.run(
        [_bash(), str(script), "--with-key"],
        cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        timeout=60, errors="replace",
    )
    combined = r.stdout + r.stderr
    assert r.returncode == 2, f"非交互无 --yes 应拒绝：{combined}"
    assert "--yes" in combined, f"拒绝理由要给出可执行参数：{combined}"
    assert not (tmp_path / "backups").exists(), "拒绝后不得留下任何备份包"


@needs_bash
def test_backup_with_key_accepts_explicit_interactive_confirmation(tmp_path: Path) -> None:
    """交互式输入 yes 后才允许带密钥；模型判断不能代替用户明确同意。"""

    script = _place_script(tmp_path, "backup.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    (tmp_path / "data" / ".keyfile").write_text("ZmFrZWtleQ==\n", encoding="utf-8")

    # stdin 是管道而非 tty，因此脚本必须先接受 --yes；这里验证最终产物与 manifest 口径。
    r = subprocess.run(
        [_bash(), str(script), "--with-key", "--yes"],
        cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        timeout=180, errors="replace",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    pack = sorted((tmp_path / "backups").glob("voicescribe-*.tar.gz"))[-1]
    names = _tar_names(pack)
    assert "data/.keyfile" in names
    assert "已包含 data/.keyfile" in _tar_extract(pack, "./MANIFEST.txt")


@needs_bash
def test_backup_sh_rejects_unknown_flag(tmp_path: Path) -> None:
    """参数写错要立刻报错退出，不能默默备份出一份「少了工程」的包。"""

    script = _place_script(tmp_path, "backup.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    r = subprocess.run([_bash(), str(script), "--with-project"], cwd=tmp_path,
                       capture_output=True, text=True, timeout=60, errors="replace")
    assert r.returncode == 2, r.stdout + r.stderr
    assert not (tmp_path / "backups").exists(), "参数非法时不该产出任何包"


@needs_bash
def test_restore_sh_refuses_pack_containing_env(tmp_path: Path) -> None:
    """恢复前的安全下限：包里有 .env 就直接拒绝，且绝不碰现有数据。"""

    script = _place_script(tmp_path, "restore.sh")
    stage = tmp_path / "stage"
    _empty_db(stage / "data" / "voicescribe.db")
    (stage / ".env").write_text("VS_SPEECH_API_KEY=fake-secret-value\n", encoding="utf-8")
    bad = tmp_path / "bad.tar.gz"
    subprocess.run(["tar", "-czf", str(bad), "-C", str(stage), "."],
                   check=True, capture_output=True, timeout=60)

    _empty_db(tmp_path / "data" / "voicescribe.db")
    before = (tmp_path / "data" / "voicescribe.db").stat().st_size

    r = subprocess.run([_bash(), str(script), str(bad)], cwd=tmp_path,
                       capture_output=True, text=True, timeout=120, errors="replace")
    combined = r.stdout + r.stderr
    assert r.returncode != 0, f"含 .env 的包必须被拒绝：{combined}"
    assert ".env" in combined, f"拒绝理由要点名 .env：{combined}"
    assert (tmp_path / "data" / "voicescribe.db").stat().st_size == before


@needs_bash
def test_restore_sh_refuses_pack_without_database(tmp_path: Path) -> None:
    """包里没有 data/voicescribe.db 就不是 VoiceScribe 备份，拒绝（避免误清空数据）。"""

    script = _place_script(tmp_path, "restore.sh")
    stage = tmp_path / "stage"
    (stage / "data").mkdir(parents=True)
    (stage / "data" / "notes.txt").write_text("nothing here\n", encoding="utf-8")
    pack = tmp_path / "odd.tar.gz"
    subprocess.run(["tar", "-czf", str(pack), "-C", str(stage), "."],
                   check=True, capture_output=True, timeout=60)

    r = subprocess.run([_bash(), str(script), str(pack)], cwd=tmp_path,
                       capture_output=True, text=True, timeout=120, errors="replace")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "voicescribe.db" in (r.stdout + r.stderr)


@needs_bash
def test_restore_sh_refuses_multiple_packs(tmp_path: Path) -> None:
    """一次只认一个包：glob 展开成多个时静默取第一个 = 恢复错包（真事故，见 restore.sh 注释）。"""

    script = _place_script(tmp_path, "restore.sh")
    _empty_db(tmp_path / "data" / "voicescribe.db")
    packs = [tmp_path / f"{n}.tar.gz" for n in ("a", "b")]
    for p in packs:
        p.write_bytes(b"not-a-tar")

    r = subprocess.run([_bash(), str(script), *map(str, packs)], cwd=tmp_path,
                       capture_output=True, text=True, timeout=60, errors="replace")
    combined = r.stdout + r.stderr
    assert r.returncode == 2, combined
    assert "只接受一个" in combined, combined


@needs_bash
def test_diagnose_sh_delegates_to_redacting_python_pack() -> None:
    """诊断包的内容必须由 src.diag 生成（shell 里做不了子串级脱敏），并支持健康快照。"""

    body = (REPO_ROOT / "diagnose.sh").read_text(encoding="utf-8")
    assert "src.cli" in body and "diag" in body, "diagnose.sh 必须调用 src.cli diag"
    assert "--health" in body and "/api/health" in body, "应尽力采集运行中服务的健康快照"
    assert "curl -fsS" in body, "健康快照要能失败而不中断（起不来时也要能出包）"


# ---------------- preview.sh（一键预览）与 COMMANDS.md ----------------


class _AnyOkHandler(http.server.BaseHTTPRequestHandler):
    """任何 GET 都回 200 —— 冒充 /api/health，用于验证 preview.sh 的「已在跑」分支。"""

    def do_GET(self) -> None:
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """测试里不需要 request log，免得污染 pytest 输出。"""


@needs_bash
def test_preview_sh_is_idempotent_when_service_already_up(tmp_path: Path) -> None:
    """服务已在跑时 preview.sh 只开预览，绝不重复起第二个进程。

    真起的后果不是「多一个进程」这么轻：两个 uvicorn 抢同一个 SQLite 与同一份工程目录，
    一个报端口占用、用户看到的是「点了没反应」或数据错乱。
    """

    port = _free_port()
    srv = http.server.HTTPServer(("127.0.0.1", port), _AnyOkHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        src = (REPO_ROOT / "preview.sh").read_text(encoding="utf-8")
        patched = src.replace(
            f'PORT="${{VS_PORT:-{DEFAULT_PORT}}}"', f'PORT="{port}"'
        )
        assert patched != src, "preview.sh 的 PORT 常量写法变了，请同步本用例"
        target = tmp_path / "preview.sh"
        target.write_text(patched, encoding="utf-8")
        target.chmod(0o755)

        env = os.environ.copy()
        env["VS_NO_OPEN"] = "1"  # 测试绝不能真弹出浏览器窗口
        r = subprocess.run([_bash(), str(target)], cwd=tmp_path, capture_output=True,
                           text=True, env=env, timeout=60, errors="replace")
        combined = r.stdout + r.stderr
        assert r.returncode == 0, f"preview.sh 退出码 {r.returncode}：{combined.strip()}"
        assert "已在运行" in r.stdout, f"应识别出服务已在跑：{r.stdout.strip()}"
        assert f"http://127.0.0.1:{port}" in r.stdout, f"应打印预览地址：{r.stdout.strip()}"
        assert not (tmp_path / "voicescribe.pid").exists(), "已在跑时又拉起了第二个服务"
        assert not (tmp_path / "logs").exists(), "已在跑时不该走启动分支（连 logs 都不该建）"
    finally:
        srv.shutdown()
        srv.server_close()


def test_preview_sh_starts_detached_session() -> None:
    """preview.sh 必须让服务脱离当前会话启动（start_new_session），否则父进程一退就没了。

    这正是用户报的那个问题：脚本里给的链接打不开，因为服务已经随父会话被收走了。
    """

    body = (REPO_ROOT / "preview.sh").read_text(encoding="utf-8")
    assert "start_new_session=True" in body, "必须用独立会话启动，否则父进程退出即停服"
    assert "subprocess.DEVNULL" in body, "stdin 要断开，避免继承随时被关掉的描述符"
    assert "VS_NO_OPEN" in body, "缺少 VS_NO_OPEN 开关（自动化会误弹浏览器）"
    # 幂等分支：先探活再决定起不起
    assert "/api/health" in body, "应先探活判断是否已在运行"


def test_commands_md_lists_only_real_scripts() -> None:
    """COMMANDS.md 是给用户照抄的，里面提到的每个 ./xxx.sh 都得真实存在且可执行。

    文档漂移的代价直接落在用户体验上：照着抄一条不存在的命令，比没有文档更糟。
    """

    doc = (REPO_ROOT / "COMMANDS.md").read_text(encoding="utf-8")
    mentioned = set(re.findall(r"\./([A-Za-z0-9_.-]+\.sh)", doc))
    assert mentioned, "COMMANDS.md 里一个脚本都没提到？"
    for name in sorted(mentioned):
        p = REPO_ROOT / name
        assert p.is_file(), f"COMMANDS.md 提到 {name}，但文件不存在"
        assert os.access(p, os.X_OK), f"COMMANDS.md 提到 {name}，但它没有可执行权限"
    # 用户要的四条核心链路必须在文档里（删掉任何一条都算文档退化）
    for required in ("preview.sh", "start.sh", "stop.sh", "status.sh"):
        assert required in mentioned, f"COMMANDS.md 漏了 {required}"
    assert str(DEFAULT_PORT) in doc, f"COMMANDS.md 未写明端口 {DEFAULT_PORT}"
