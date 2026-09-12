"""单端口 / 单进程门禁（H7/N6，用户原话：「不要遗留一堆服务，滥用端口」）。

VoiceScribe 只允许一个监听端口（默认 8787）：
  * API + 静态前端 + SSE 全挂在同一 uvicorn 上；
  * 源码里不得出现第二个端口号、不得 socket.bind / 起额外 server；
  * start.sh / stop.sh 只管理一个 PID 文件，stop 能干净关停。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
DEFAULT_PORT = 8787

# 允许出现的「端口样数字」白名单：默认端口、范围上限（1~65535 校验）
ALLOWED_NUMBERS = {DEFAULT_PORT, 65535, 1}


def _iter_py() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def test_default_port_is_8787() -> None:
    """Settings.port 默认 8787；.env.example 也写 8787（口径一致）。"""

    text = (SRC / "config.py").read_text(encoding="utf-8")
    m = re.search(r"port:\s*int\s*=\s*(\d+)", text)
    assert m and int(m.group(1)) == DEFAULT_PORT, "默认端口应为 8787"
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"VS_PORT={DEFAULT_PORT}" in example


def test_source_binds_single_port_only() -> None:
    """源码只在一个地方起服务（uvicorn.run），没有 socket.bind / 第二端口。"""

    bind_hits: list[str] = []
    port_literals: list[str] = []
    uvicorn_runs: list[str] = []
    for p in _iter_py():
        text = p.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {"bind", "listen"}:
                # socket.bind / server.listen 之类：单进程 asyncio 架构里不该出现
                bind_hits.append(f"{p.name}:{node.lineno} .{node.attr}()")
            if isinstance(node, ast.Call):
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "run"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "uvicorn"
                ):
                    uvicorn_runs.append(f"{p.name}:{node.lineno}")
        # 只在「明确是端口语义」的行上找硬编码端口号，避免误伤毫秒/字节等数字
        for lineno, line in enumerate(text.splitlines(), 1):
            if not re.search(r"\bport\b|\bPORT\b", line, re.IGNORECASE):
                continue
            for m in re.finditer(r"\b(\d{4,5})\b", line):
                n = int(m.group(1))
                if 1024 <= n <= 65535 and n not in ALLOWED_NUMBERS:
                    port_literals.append(f"{p.name}:{lineno} → {n}")
    assert bind_hits == [], f"源码出现 socket 绑定：{bind_hits}"
    # 合法入口只有两个，且都从 Settings.port 取端口（8787）：
    #   main.py（start.sh 用）与 cli.py serve（CLI 用）。多出任何一处都要人工复核。
    assert sorted(r.split(":")[0] for r in uvicorn_runs) == ["cli.py", "main.py"], \
        f"uvicorn.run 入口应只有 cli.py serve 与 main.py，实得 {uvicorn_runs}"
    assert port_literals == [], f"发现第二个端口样字面量：{port_literals}"


def test_start_stop_scripts_single_pid() -> None:
    """start.sh/stop.sh/status.sh 齐备且只操作一个 PID 文件、一个端口。"""

    for name in ("start.sh", "stop.sh", "status.sh"):
        p = REPO_ROOT / name
        assert p.is_file(), f"缺少 {name}（用户要求可快速启停）"
        text = p.read_text(encoding="utf-8")
        assert "voicescribe.pid" in text or ".pid" in text, f"{name} 未用 PID 文件管理"
    # stop.sh 必须按 PID 精确关停，不得 pkill 全家（避免误杀用户其它进程）
    stop = (REPO_ROOT / "stop.sh").read_text(encoding="utf-8")
    assert "kill" in stop
    assert "pkill -f" not in stop or "voicescribe" in stop


def test_no_extra_server_processes() -> None:
    """架构约束复核：没有 subprocess 起常驻服务（ffmpeg 切片是短命令，允许）。"""

    # 白名单都是「一次性短命令」，不是常驻服务：
    #   ffmpeg/ffprobe 音频切片与探测（ffmpeg.py 用 FFMPEG 常量，窗口内有字面量）；
    #   git 版本信息；
#   "open" macOS 唤起 Finder 显示工程目录（优化点5，["open","-R",path]，不等待、不占端口）；
#   "security" macOS 钥匙串读写主密钥（S6 T-161，["security","find-generic-password",...]，
#     一次性短命令，不驻留、不监听端口；找不到钥匙串时回退 data/.keyfile）。
    # ⚠️ open 必须按「带引号的命令字面量」匹配：裸子串 "open" 会被 open( / folder_open
    # 之类误命中，那会让门禁形同虚设。ffmpeg/ffprobe 维持原裸匹配（其调用点注释含字面量）。
    allowed_substr = {"ffmpeg", "ffprobe"}
    allowed_literals = {'"open"', '"security"'}
    for p in _iter_py():
        text = p.read_text(encoding="utf-8")
        for m in re.finditer(
            r"subprocess\.(run|Popen|check_output|check_call)\(|create_subprocess_exec\(",
            text,
        ):
            # 调用前后 400 字符内应出现白名单命令名（cmd 列表通常构造在调用之前）
            window = text[max(0, m.start() - 400):m.start() + 400].lower()
            assert (
                any(c in window for c in allowed_substr)
                or any(lit in window for lit in allowed_literals)
                or "git" in window
            ), \
                f"{p.name} 有非白名单子进程调用，请人工复核是否起了常驻服务"
