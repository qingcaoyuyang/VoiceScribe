from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"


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


def test_record_page_has_device_picker_and_live_toggle() -> None:
    html = (WEB / "record.html").read_text(encoding="utf-8")
    for node_id in (
        "record-device",
        "btn-detect-device",
        "device-hint",
        "btn-live",
        "live-state",
        "btn-review",
        "btn-discard-recording",
    ):
        assert f'id="{node_id}"' in html
    assert 'id="editor-wave"' not in html, "听剪波形必须由结束后的弹窗动态创建"


def test_record_device_enumeration_and_exact_constraint() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert 'const DEVICE_KEY = "vs_record_device_id";' in js
    assert "navigator.mediaDevices.enumerateDevices()" in js
    assert 'addEventListener("devicechange"' in js
    assert "deviceId: selectedId ? { exact: selectedId } : undefined" in js
    assert "function refreshDeviceOptions(" in js
    assert 'localStorage.setItem(DEVICE_KEY, deviceId)' in js
    assert "const staleChoice = Boolean(preferred)" in js
    assert "上次选择的麦克风已不可用" in js
    assert 'name === "NotAllowedError"' in js
    assert 'name === "OverconstrainedError"' in js
