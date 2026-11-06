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


def test_record_page_uses_a_recording_console_instead_of_a_red_dot() -> None:
    """录音主按钮是带波形与监视器的控制台，不再使用实心红圆点。"""

    html = (WEB / "record.html").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")

    assert 'class="record-console"' in html
    assert 'class="record-signal"' in html and html.count("<i></i>") >= 5
    assert 'id="rec-persistence"' in html
    assert "record-primary-icon" not in html
    assert ".record-primary-display" in css and ".record-signal i" in css
    assert "record-signal 0.92s" in css
    assert "@media (prefers-reduced-motion: reduce)" in css


def test_recording_db_fallback_is_inline_and_does_not_reuse_an_open_connection() -> None:
    """持久化降级只在页内说明；再次开录前先释放旧连接，避免自愈升级被自己阻塞。"""

    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    begin = js.split("async function begin()", 1)[1].split(
        "async function pauseOrResume()", 1
    )[0]

    assert begin.index("closeRecordingDb();") < begin.index("openRecordingDb();")
    assert "await clearSession();" not in begin
    assert "showPersistenceFallback(err);" in begin
    assert 'toast("本机录音持久化不可用' not in js
    assert "repairAttempts >= 3" in js
    assert "db.onversionchange = () => db.close();" in js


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


def test_recording_starts_without_realtime_websocket() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    begin = js.split("async function begin()", 1)[1].split("async function pauseOrResume()", 1)[0]
    assert "await startCapture();" in begin
    assert "if (S.liveIntent) await connectLive();" in begin
    assert "await openWs();\n    S.metered = true;" not in begin
    pause = js.split("async function pauseOrResume()", 1)[1].split(
        "async function stopRecording()", 1
    )[0]
    assert "if (S.liveIntent) await connectLive();" in pause


def test_realtime_errors_are_isolated_from_recording() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert "function setLiveIntent(enabled)" in js
    assert "function connectLive()" in js
    assert "function disconnectLive()" in js
    assert "S.liveIntent = false;" in js
    assert 'if (!S.liveIntent || S.phase !== "recording") return;' in js
    for fn_name in ("onFrame", "onWsClosed"):
        segment = js.split(f"function {fn_name}(", 1)[1].split("\nfunction ", 1)[0]
        assert "stopCapture(" not in segment, f"{fn_name} 不得停止录音"
        assert "showSavePanel(" not in segment, f"{fn_name} 不得打开结束听剪"
    connect = js.split("async function connectLive()", 1)[1].split(
        "\nfunction disconnectLive()", 1
    )[0]
    assert "if (!S.liveIntent) {" in connect, "迟到的连接结果不能复活已关闭的会话"
    send = js.split("function sendPcm(int16)", 1)[1].split("\nfunction ", 1)[0]
    assert "S.liveIntent" in send and "S.liveStatus" in send
    stop = js.split("async function stopRecording()", 1)[1].split(
        "function finishCaptureOnServer()", 1
    )[0]
    assert "S.liveIntent = false;" in stop
    assert "await showSavePanel();" in stop
    assert "TAIL_MAX_MS" not in stop


def test_editor_has_required_controls_and_original_audio_only() -> None:
    js = (WEB / "js" / "record-editor.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    for marker in (
        'id: "editor-play"',
        'id: "editor-cut"',
        'id: "editor-undo"',
        'id: "editor-redo"',
        'id: "editor-reset"',
        'id: "editor-confirm"',
        'id: "editor-format-wav"',
        'id: "editor-format-mp3"',
        "WaveSurfer.create",
        "record-cut-zone",
        "record-cut-handle",
        "record-editor-modal",
        "wrapper.appendChild(overlay)",
        "shadowRoot instanceof ShadowRoot",
    ):
        assert marker in js
    assert ".record-editor-wave-shell {\n  flex: 0 0 auto;" in css
    assert "原音试听" in js
    assert "成品试听" not in js
    assert "MIN_KEEP_MS" in js


def test_editor_never_creates_project_by_itself() -> None:
    js = (WEB / "js" / "record-editor.js").read_text(encoding="utf-8")
    assert "createEmptyProject" not in js
    assert "importAudio" not in js
    assert "onConfirm" in js


def test_record_flow_uses_trim_editor_before_creating_project() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    assert 'from "/js/record-editor.js"' in js
    assert 'from "/js/record-trim.js"' in js
    assert "openRecordingEditor({" in js
    show = js.split("async function showSavePanel()", 1)[1].split(
        "function defaultName()", 1
    )[0]
    assert "loadChunks(" in show
    assert "buildWavBlob(" in show
    assert "createEmptyProject(" not in show
    assert "importAudio(" not in show


def test_save_sends_selected_format_and_keeps_draft_on_failure() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    save = js.split("async function save(result)", 1)[1].split("async function reset()", 1)[0]
    assert 'fd.append("storage_format", result.format);' in save
    assert 'fd.append("mp3_bitrate_kbps", String(result.mp3BitrateKbps));' in save
    assert "sliceChunksByRanges(" in save
    assert "buildWavBlob(" in save
    assert "await clearSession().catch(() => {});" in save
    assert "S.editor?.setError(" in save


def test_recovery_enters_trim_editor_before_save() -> None:
    js = (WEB / "js" / "record.js").read_text(encoding="utf-8")
    restore = js.split("async function restorePendingSession()", 1)[1].split(
        "wire();", 1
    )[0]
    assert "void showSavePanel();" in restore
    assert "createEmptyProject(" not in restore
    assert "importAudio(" not in restore
