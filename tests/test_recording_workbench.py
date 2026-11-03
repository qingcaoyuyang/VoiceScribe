from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_record_trim_node_suite() -> None:
    """听剪边界必须有真实算法测试，不能只做源码字符串断言。"""

    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node")
    result = subprocess.run(
        [
            node,
            "--test",
            "tests/js/record_trim.test.mjs",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
