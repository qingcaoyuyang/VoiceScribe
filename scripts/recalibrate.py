#!/usr/bin/env python3
"""阈值复校薄包装（DR4/TC-066）。

用法：uv run python scripts/recalibrate.py <project_id>
等价于 uv run python -m src.cli recalibrate <project_id>，存在意义：
  * 给运维一个不用记 CLI 子命令的入口；
  * README 排障章节直接引用此脚本。
离线零付费：只用工程已归档的 embedding 重算最优阈值。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 2 if len(sys.argv) < 2 else 0
    r = subprocess.run(
        ["uv", "run", "python", "-m", "src.cli", "recalibrate", *sys.argv[1:]],
        cwd=REPO,
    )
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())
