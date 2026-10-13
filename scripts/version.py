#!/usr/bin/env python3
"""版本号单一事实源读写（发版纪律的落点）。

版本号只写在这两处，且必须永远一致：

  * ``src/__init__.py`` 的 ``__version__``  ← **唯一事实源**。``/api/health`` 从这里读，
    界面右上角显示的「运行中 v0.3.0 · 397059b」就是它；命令行 ``selftest`` 也用它。
  * ``pyproject.toml`` 的 ``version``       ← 打包元数据（uv / pip / 工具链会读）。
  * ``uv.lock`` 里 ``voicescribe`` 包的 ``version`` ← uv 的锁文件同样记了本项目版本，
    漏掉它就会出现「锁文件还写着 0.1.0」这种对不上的痕（不要手改，交给这里）。

本来只有一处就够，但打包元数据绕不开 pyproject。于是这里把「改两处」收成一个命令，
并且提供 ``check`` 给 CI 与测试用 —— 「界面显示一版、代码是另一版」这类事故，
根因就是两处各改各的。

用法：
    python scripts/version.py get            # 打印当前版本号
    python scripts/version.py check          # 两处不一致 → exit 1（CI / 回归用）
    python scripts/version.py set 0.3.1      # 两处一起改写（写同一个值，幂等）
    python scripts/version.py bump patch     # 只打印下一版号，不动文件
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INIT_PY = REPO / "src" / "__init__.py"
PYPROJECT = REPO / "pyproject.toml"
UV_LOCK = REPO / "uv.lock"

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
INIT_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
PROJ_RE = re.compile(r'^version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
# uv.lock 里只认 [[package]] name = "voicescribe" 那一段的 version，
# 别把某个第三方包的版本号顺手改了。
LOCK_RE = re.compile(
    r'\[\[package\]\]\nname = "voicescribe"\nversion = "([^"]+)"', re.MULTILINE
)


def read_init() -> str:
    m = INIT_RE.search(INIT_PY.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit(f"{INIT_PY.name} 里找不到 __version__ 声明")
    return m.group(1)


def read_pyproject() -> str:
    m = PROJ_RE.search(PYPROJECT.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit(f"{PYPROJECT.name} 里找不到 version 声明")
    return m.group(1)


def read_lock() -> str | None:
    """uv.lock 里本项目的版本；锁文件不存在（如未用 uv 的克隆）则返回 None。"""

    if not UV_LOCK.exists():
        return None
    m = LOCK_RE.search(UV_LOCK.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def write_version(version: str) -> None:
    """三处同时改写。用 re.subn 精确替换，不做整文件重写（保住注释与排版）。"""

    if not SEMVER.match(version):
        raise SystemExit(f"版本号必须形如 1.2.3，实得 {version!r}")
    for path, pattern in ((INIT_PY, INIT_RE), (PYPROJECT, PROJ_RE)):
        text = path.read_text(encoding="utf-8")
        new_text, n = pattern.subn(
            lambda m, v=version: m.group(0).replace(m.group(1), v), text, count=1
        )
        if n != 1:
            raise SystemExit(f"{path.name} 的版本号未能唯一匹配，拒绝改写")
        if new_text != text:
            path.write_text(new_text, encoding="utf-8")
    _write_lock(version)


def _write_lock(version: str) -> None:
    """uv.lock 存在时同步本项目版本；不重启 uv 解析，只做一次精确文本替换。"""

    if not UV_LOCK.exists():
        return
    text = UV_LOCK.read_text(encoding="utf-8")
    new_text, n = LOCK_RE.subn(
        lambda m, v=version: m.group(0).replace(m.group(1), v), text, count=1
    )
    if n == 1 and new_text != text:
        UV_LOCK.write_text(new_text, encoding="utf-8")


def bump(current: str, part: str) -> str:
    if not SEMVER.match(current):
        raise SystemExit(f"当前版本号不是 x.y.z：{current!r}")
    major, minor, patch = (int(x) for x in current.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="VoiceScribe 版本号读写")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("get", help="打印当前版本号")
    sub.add_parser("check", help="两处不一致则 exit 1")
    s = sub.add_parser("set", help="两处一起改写")
    s.add_argument("version")
    b = sub.add_parser("bump", help="打印下一版号（不改文件）")
    b.add_argument("part", choices=["major", "minor", "patch"])
    args = p.parse_args(argv)

    if args.cmd == "get":
        print(read_init())
        return 0
    if args.cmd == "check":
        a, b_ = read_init(), read_pyproject()
        if a != b_:
            print(
                f"版本号两处不一致：src/__init__.py={a} / pyproject.toml={b_}。"
                f"请运行 python scripts/version.py set {a} 对齐（不要手改）。",
                file=sys.stderr,
            )
            return 1
        lock = read_lock()
        if lock is not None and lock != a:
            print(
                f"版本号不一致：src/__init__.py={a} / uv.lock={lock}。"
                f"请运行 python scripts/version.py set {a} 对齐（不要手改）。",
                file=sys.stderr,
            )
            return 1
        print(f"版本号一致：{a}")
        return 0
    if args.cmd == "set":
        write_version(args.version)
        print(f"版本号已写为 {args.version}（src/__init__.py + pyproject.toml）")
        return 0
    if args.cmd == "bump":
        print(bump(read_init(), args.part))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
