# 录制工作台、可选实时转写与结束听剪 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把录制页建成设备可选、默认只录音、实时转写可随时开关且故障不停止录音的单页工作台，并在录音结束后通过弹窗完成原音试听、首尾及多段裁剪、WAV/MP3 格式选择后才创建工程。

**Architecture:** 录音采集与 IndexedDB 分块继续由 `record.js` 负责；实时 WebSocket 改成受 `liveIntent` 控制的独立旁路。听剪拆成纯数据模块 `record-trim.js` 和 UI 模块 `record-editor.js`。后端复用空工程导入接口，在同一工程目录内完成 MP3 转码与原子替换，不新增队列或处理服务。

**Tech Stack:** 原生 ES Modules、AudioWorklet、IndexedDB、仓库内 Wavesurfer、FastAPI、SQLite、ffmpeg、pytest、Node `node:test`。

## Global Constraints

- 解释器一律使用 `.venv/bin/python`。
- 不新增第三方依赖、CDN、前端构建链、常驻服务、第二任务队列或云端处理链路。
- 实时转写的任何网络、鉴权、超时或服务端错误都不能停止麦克风采集；只有用户主动暂停或结束可停止。
- 新录音默认 `liveIntent=false`，不连接 `/ws/realtime`。
- 录音结束前不展示波形、裁剪按钮或格式选择。
- 用户确认听剪前不得创建工程、不得发起文件转写、不得删除 IndexedDB 草稿。
- 工程音频默认 WAV；MP3 只允许 `32 / 64 / 96 / 128 kbps`，默认 64，由后端白名单再次校验。
- MP3 使用本地 ffmpeg 转码，不产生云端转码费用。
- 所有测试离线，不调用真实 ASR、TOS 或 LLM。
- 编辑文件使用 `apply_patch`；一个 patch 不对同一文件做两处 operation。
- shell 变量插值一律写 `${VAR}`。
- 不读取或打印 `.env`；不修改 `data/voicescribe.db.bak`。
- 完成后运行全量门禁，使用 `./release.sh minor "录制页新增设备选择、可选实时转写，结束确认听剪后才创建 WAV/MP3 工程"` 发版，不手改版本号。
- 发版后运行 `./stop.sh && ./preview.sh`，验证 `/api/health.version` 和真实浏览器桌面/394px 布局。

---

## File Structure

**Create**

- `web/js/record-trim.js`：纯区间归一、保留区间、PCM 切片、WAV Blob 与体积估算。
- `web/js/record-editor.js`：结束听剪弹窗、Wavesurfer、手柄、撤销/重做、格式选择。
- `tests/js/record_trim.test.mjs`：Node 内置测试运行器验证纯听剪算法。
- `tests/test_recording_workbench.py`：调用 Node 测试并验证录制页静态契约。

**Modify**

- `src/constants.py`：MP3 码率白名单。
- `src/config.py`：`mp3_bitrate_kbps` 设置、环境变量、校验和安全摘要。
- `src/util/ffmpeg.py`：可指定码率的 MP3 转码函数。
- `src/api/routes_projects.py`：`import-audio` 的 WAV/MP3 原子落盘与回滚。
- `web/js/settings.js`：设置页 MP3 码率选项。
- `.env.example`：记录 `VS_MP3_BITRATE_KBPS=64`。
- `web/record.html`：录制设备、实时转写开关、工作台布局、Wavesurfer 资源。
- `web/js/record.js`：设备选择、`liveIntent` 状态机、结束听剪入口、保存编排。
- `web/js/api.js`：仅在新参数需要时调整 `importAudio` 类型注释，不新增端点。
- `web/css/style.css`：录制工作台、设备选择、听剪弹窗与窄屏样式。
- `tests/test_frontend_flow.py`：把新 JS 纳入语法检查，更新旧录制契约。
- `tests/test_api_smoke.py`：MP3 导入、非法参数和设置白名单回归。
- `README.md`、`COMMANDS.md`、`docs/09-AI接管手册.md`：用户和接管文档。

---

### Task 1: 纯听剪数据模型与 WAV 切片

**Files:**

- Create: `web/js/record-trim.js`
- Create: `tests/js/record_trim.test.mjs`
- Create: `tests/test_recording_workbench.py`
- Modify: `tests/test_frontend_flow.py:27-35`

**Interfaces:**

- Produces: `normalizeCutModel(model, durationMs) -> {headCutMs, tailCutMs, middleCuts}`
- Produces: `deletionRanges(model, durationMs) -> Array<{startMs, endMs}>`
- Produces: `retainedRanges(model, durationMs) -> Array<{startMs, endMs}>`
- Produces: `sliceChunksByRanges(chunks, ranges, sampleRate=16000) -> Int16Array[]`
- Produces: `buildWavBlob(chunks) -> Blob`
- Produces: `estimateEncodedBytes(durationMs, format, bitrateKbps=64) -> number`

- [ ] **Step 1: Write the failing Node tests**

Create `tests/js/record_trim.test.mjs`:

```js
import test from "node:test";
import assert from "node:assert/strict";

import {
  buildWavBlob,
  deletionRanges,
  estimateEncodedBytes,
  normalizeCutModel,
  retainedRanges,
  sliceChunksByRanges,
} from "../../web/js/record-trim.js";

test("head, middle and tail cuts become one non-overlapping deletion union", () => {
  const model = normalizeCutModel({
    headCutMs: 100,
    tailCutMs: 900,
    middleCuts: [
      { id: "b", startMs: 500, endMs: 700 },
      { id: "a", startMs: 300, endMs: 550 },
      { id: "z", startMs: 700, endMs: 700 },
    ],
  }, 1000);
  assert.deepEqual(deletionRanges(model, 1000), [
    { startMs: 0, endMs: 100 },
    { startMs: 300, endMs: 700 },
    { startMs: 900, endMs: 1000 },
  ]);
  assert.deepEqual(retainedRanges(model, 1000), [
    { startMs: 100, endMs: 300 },
    { startMs: 700, endMs: 900 },
  ]);
});

test("normalization clamps cut boundaries without letting them cross", () => {
  const model = normalizeCutModel({
    headCutMs: 800,
    tailCutMs: 200,
    middleCuts: [
      { id: "x", startMs: -50, endMs: 1500 },
    ],
  }, 1000);
  assert.equal(model.headCutMs, 800);
  assert.equal(model.tailCutMs, 800);
  assert.deepEqual(model.middleCuts, []);
});

test("touching middle cuts merge while an untouched zero-length marker survives", () => {
  const model = normalizeCutModel({
    headCutMs: 0,
    tailCutMs: 1000,
    middleCuts: [
      { id: "a", startMs: 200, endMs: 400 },
      { id: "b", startMs: 400, endMs: 600 },
      { id: "marker", startMs: 700, endMs: 700 },
    ],
  }, 1000);
  assert.deepEqual(model.middleCuts, [
    { id: "a", startMs: 200, endMs: 600 },
    { id: "marker", startMs: 700, endMs: 700 },
  ]);
});

test("sliceChunksByRanges preserves only selected samples across chunk boundaries", () => {
  const chunks = [
    Int16Array.from([1, 2, 3, 4, 5]),
    Int16Array.from([6, 7, 8, 9, 10]),
  ];
  const kept = sliceChunksByRanges(chunks, [
    { startMs: 1, endMs: 3 },
    { startMs: 7, endMs: 9 },
  ], 1000);
  assert.deepEqual(kept.map((part) => Array.from(part)), [[2, 3], [8, 9]]);
});

test("buildWavBlob writes a valid 16k mono s16 WAV header", async () => {
  const blob = buildWavBlob([Int16Array.from([1, 2, 3])]);
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const view = new DataView(bytes.buffer);
  assert.equal(new TextDecoder().decode(bytes.slice(0, 4)), "RIFF");
  assert.equal(new TextDecoder().decode(bytes.slice(8, 12)), "WAVE");
  assert.equal(view.getUint16(22, true), 1);
  assert.equal(view.getUint32(24, true), 16000);
  assert.equal(view.getUint16(34, true), 16);
  assert.equal(view.getUint32(40, true), 6);
  assert.equal(bytes.length, 50);
});

test("size estimates reflect WAV and MP3 bitrate", () => {
  assert.equal(estimateEncodedBytes(3600000, "wav"), 115200044);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 32), 14400000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 64), 28800000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 96), 43200000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 128), 57600000);
});
```

Create `tests/test_recording_workbench.py`:

```python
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
```

- [ ] **Step 2: Run tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest tests/test_recording_workbench.py -q
```

Expected: FAIL because `web/js/record-trim.js` does not exist.

- [ ] **Step 3: Implement the pure module**

Create `web/js/record-trim.js`:

```js
"use strict";

export const RECORD_SAMPLE_RATE = 16000;
export const MIN_KEEP_MS = 1000;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const wholeMs = (value) => Math.round(Number(value) || 0);

function mergeMsRanges(ranges) {
  const sorted = ranges
    .map((r) => ({ startMs: wholeMs(r.startMs), endMs: wholeMs(r.endMs) }))
    .filter((r) => r.endMs > r.startMs)
    .sort((a, b) => a.startMs - b.startMs || a.endMs - b.endMs);
  const out = [];
  for (const current of sorted) {
    const last = out[out.length - 1];
    if (last && current.startMs <= last.endMs) last.endMs = Math.max(last.endMs, current.endMs);
    else out.push(current);
  }
  return out;
}

export function normalizeCutModel(input, durationMs) {
  const duration = Math.max(0, wholeMs(durationMs));
  const headCutMs = clamp(wholeMs(input && input.headCutMs), 0, duration);
  const tailCutMs = Math.max(
    headCutMs,
    clamp(wholeMs(input && input.tailCutMs), 0, duration),
  );
  const rawMiddles = Array.isArray(input && input.middleCuts) ? input.middleCuts : [];
  const ordered = rawMiddles
    .map((cut, index) => {
      const startMs = clamp(wholeMs(cut.startMs), headCutMs, tailCutMs);
      const endMs = clamp(wholeMs(cut.endMs), startMs, tailCutMs);
      return { id: String(cut.id || "cut-" + index), startMs, endMs };
    })
    // 中间零长度项是“刚点下切割”的双手柄标记；边界上的零长度项没有意义。
    .filter((cut) => cut.endMs > cut.startMs
      || (cut.startMs > headCutMs && cut.startMs < tailCutMs))
    .sort((a, b) => a.startMs - b.startMs || a.endMs - b.endMs);

  let previousEnd = headCutMs;
  const merged = [];
  for (const cut of ordered) {
    const startMs = Math.max(previousEnd, cut.startMs);
    const endMs = Math.max(startMs, cut.endMs);
    if (startMs <= headCutMs || startMs >= tailCutMs) continue;
    const current = { ...cut, startMs, endMs };
    const last = merged[merged.length - 1];
    if (endMs > startMs && last && last.endMs > last.startMs
        && startMs <= last.endMs) {
      last.endMs = Math.max(last.endMs, endMs);
    } else {
      merged.push(current);
    }
    previousEnd = Math.max(previousEnd, endMs);
  }
  const deleted = merged.filter((cut) => cut.endMs > cut.startMs);
  const middleCuts = merged.filter((cut) => cut.endMs > cut.startMs
    || !deleted.some((range) => cut.startMs >= range.startMs
      && cut.startMs <= range.endMs));
  return { headCutMs, tailCutMs, middleCuts };
}

export function deletionRanges(input, durationMs) {
  const duration = wholeMs(durationMs);
  const model = normalizeCutModel(input, duration);
  return mergeMsRanges([
    { startMs: 0, endMs: model.headCutMs },
    ...model.middleCuts,
    { startMs: model.tailCutMs, endMs: duration },
  ]);
}

export function retainedRanges(input, durationMs) {
  const duration = wholeMs(durationMs);
  const removed = deletionRanges(input, duration);
  const kept = [];
  let cursor = 0;
  for (const cut of removed) {
    if (cut.startMs > cursor) kept.push({ startMs: cursor, endMs: cut.startMs });
    cursor = Math.max(cursor, cut.endMs);
  }
  if (cursor < duration) kept.push({ startMs: cursor, endMs: duration });
  return kept.filter((r) => r.endMs > r.startMs);
}

export function sliceChunksByRanges(chunks, ranges, sampleRate = RECORD_SAMPLE_RATE) {
  const out = [];
  let chunkOffset = 0;
  const starts = chunks.map((chunk) => {
    const start = chunkOffset;
    chunkOffset += chunk.length;
    return start;
  });
  for (const range of ranges) {
    const wantStart = Math.floor(range.startMs * sampleRate / 1000);
    const wantEnd = Math.ceil(range.endMs * sampleRate / 1000);
    for (let i = 0; i < chunks.length; i += 1) {
      const chunk = chunks[i];
      const chunkStart = starts[i];
      const chunkEnd = chunkStart + chunk.length;
      const takeStart = Math.max(wantStart, chunkStart);
      const takeEnd = Math.min(wantEnd, chunkEnd);
      if (takeEnd > takeStart) {
        out.push(chunk.subarray(takeStart - chunkStart, takeEnd - chunkStart));
      }
      if (chunkStart >= wantEnd) break;
    }
  }
  return out;
}

export function buildWavBlob(chunks, sampleRate = RECORD_SAMPLE_RATE) {
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const header = new ArrayBuffer(44);
  const view = new DataView(header);
  const ascii = (offset, text) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  ascii(0, "RIFF");
  view.setUint32(4, 36 + total * 2, true);
  ascii(8, "WAVE");
  ascii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ascii(36, "data");
  view.setUint32(40, total * 2, true);
  return new Blob([header, ...chunks], { type: "audio/wav" });
}

export function estimateEncodedBytes(durationMs, format, bitrateKbps = 64) {
  const seconds = Math.max(0, Number(durationMs) || 0) / 1000;
  if (format === "wav") return 44 + Math.round(seconds * RECORD_SAMPLE_RATE * 2);
  return Math.round(seconds * Number(bitrateKbps) * 1000 / 8);
}
```

- [ ] **Step 4: Register new files in the frontend inventory**

Change the `JS_FILES` list in `tests/test_frontend_flow.py` to include:

```python
JS_FILES = ["api.js", "theme.js", "list.js", "project.js", "settings.js", "speakers.js",
            "player.js", "progress.js", "transcript.js", "annotate.js",
            "undo.js", "glossary.js", "record.js", "record-trim.js", "record-editor.js",
            "match_ui.js", "promptedit.js",
            "taskdock.js", "knowledge.js", "commandpalette.js", "graph.js"]
```

Create an empty `web/js/record-editor.js` placeholder only in this task so the inventory can pass:

```js
"use strict";
```

- [ ] **Step 5: Run focused tests**

Run:

```bash
.venv/bin/python -m pytest tests/test_recording_workbench.py tests/test_frontend_flow.py::test_web_files_exist tests/test_frontend_flow.py::test_js_syntax_with_node -q
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add web/js/record-trim.js web/js/record-editor.js tests/js/record_trim.test.mjs tests/test_recording_workbench.py tests/test_frontend_flow.py
git commit -m "feat: add recording trim model"
```

---

### Task 2: MP3 转码、导入参数与全局码率设置

**Files:**

- Modify: `src/constants.py`
- Modify: `src/config.py`
- Modify: `src/util/ffmpeg.py`
- Modify: `src/api/routes_projects.py`
- Modify: `.env.example`
- Test: `tests/test_api_smoke.py`

**Interfaces:**

- Produces: `MP3_BITRATES_KBPS = frozenset({32, 64, 96, 128})`
- Produces: `Settings.mp3_bitrate_kbps: int`
- Produces: `ffmpeg.transcode_to_mp3(src, dst, *, bitrate_kbps, on_progress=None, total_ms=None) -> AudioInfo`
- Extends: `POST /api/projects/{pid}/import-audio` with `storage_format=wav|mp3` and `mp3_bitrate_kbps=32|64|96|128`

- [ ] **Step 1: Write failing backend tests**

Add to `tests/test_api_smoke.py` near the existing empty-project import tests:

```python
@pytest.mark.parametrize("bitrate", [32, 64, 96, 128])
def test_empty_project_import_audio_can_store_mp3(
    client: TestClient,
    env: dict[str, Any],
    bitrate: int,
) -> None:
    from src.util import ffmpeg

    created = _data(client.post("/api/projects/empty", json={"name": f"MP3-{bitrate}"}))
    pid2 = created["project"]["id"]
    st = client.app.state.vs
    real_enqueue = st.orchestrator.enqueue
    calls: list[str] = []

    async def _stub_enqueue(project_id: str, **kw: Any) -> str:
        calls.append(project_id)
        return "stub-task-id"

    st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
    try:
        d = _data(client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": str(bitrate)},
            files={"file": ("recorded.wav", _silent_wav(1.0), "audio/wav")},
        ))
        assert d["task_id"] == "stub-task-id" and calls == [pid2]
        assert d["project"]["source_kind"] == "audio"
        assert d["project"]["source_ext"] == "mp3"
        row = repo_projects.get_project(pid2)
        assert row is not None and row.source_path == f"{pid2}/source.mp3"
        pdir = Path(env["data_dir"]) / "projects" / pid2
        target = pdir / "source.mp3"
        assert target.exists() and not (pdir / "source.wav").exists()
        info = asyncio.run(ffmpeg.probe(target))
        assert info.sample_rate == 16000 and info.channels == 1
        assert info.codec == "mp3"
        assert info.size_bytes == target.stat().st_size
    finally:
        st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]
        client.delete(f"/api/projects/{pid2}")


def test_empty_project_import_audio_rejects_bad_storage_options(
    client: TestClient,
) -> None:
    created = _data(client.post("/api/projects/empty", json={"name": "非法格式"}))
    pid2 = created["project"]["id"]
    try:
        bad_format = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "ogg"},
            files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
        )
        assert bad_format.status_code == 400
        assert _err(bad_format)["error_code"] == "INVALID_REQUEST"

        bad_rate = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": "48"},
            files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
        )
        assert bad_rate.status_code == 400
        assert _err(bad_rate)["error_code"] == "INVALID_REQUEST"
    finally:
        client.delete(f"/api/projects/{pid2}")


def test_empty_project_mp3_transcode_failure_keeps_empty_project_retryable(
    client: TestClient,
) -> None:
    created = _data(client.post("/api/projects/empty", json={"name": "MP3 失败回滚"}))
    pid2 = created["project"]["id"]
    pdir = client.app.state.vs.settings.projects_dir / pid2
    try:
        bad = client.post(
            f"/api/projects/{pid2}/import-audio",
            data={"storage_format": "mp3", "mp3_bitrate_kbps": "64"},
            files={"file": ("broken.wav", b"not a wave file", "audio/wav")},
        )
        assert bad.status_code == 400
        assert _err(bad)["error_code"] == "AUDIO_UNSUPPORTED"
        after = _data(client.get(f"/api/projects/{pid2}"))
        assert after["status"] == "empty" and after["source_kind"] == "empty"
        assert not list(pdir.glob("source.*"))
        assert not list(pdir.glob("transcode.*"))
        assert not list(pdir.glob("upload.*"))

        st = client.app.state.vs
        real_enqueue = st.orchestrator.enqueue

        async def _stub_enqueue(project_id: str, **kw: Any) -> str:
            assert project_id == pid2
            return "retry-task-id"

        st.orchestrator.enqueue = _stub_enqueue  # type: ignore[method-assign]
        try:
            retry = _data(client.post(
                f"/api/projects/{pid2}/import-audio",
                data={"storage_format": "mp3", "mp3_bitrate_kbps": "64"},
                files={"file": ("recorded.wav", _silent_wav(0.3), "audio/wav")},
            ))
            assert retry["project"]["id"] == pid2
            assert retry["project"]["source_ext"] == "mp3"
            assert (pdir / "source.mp3").exists()
        finally:
            st.orchestrator.enqueue = real_enqueue  # type: ignore[method-assign]
    finally:
        client.delete(f"/api/projects/{pid2}")


def test_mp3_bitrate_setting_roundtrip_and_validation(client: TestClient) -> None:
    try:
        initial = _data(client.get("/api/settings"))
        assert initial["defaults"]["mp3_bitrate_kbps"] == 64
        assert initial["tunable"]["mp3_bitrate_kbps"] in {32, 64, 96, 128}
        d = _data(client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 96}}))
        assert d["tunable"]["mp3_bitrate_kbps"] == 96
        bad = client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 48}})
        assert bad.status_code == 400
        assert _err(bad)["error_code"] == "INVALID_REQUEST"
    finally:
        _data(client.put("/api/settings", json={"values": {"mp3_bitrate_kbps": 64}}))
```

Add `import asyncio` at the top of `tests/test_api_smoke.py`.

- [ ] **Step 2: Run tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_api_smoke.py::test_empty_project_import_audio_can_store_mp3 \
  tests/test_api_smoke.py::test_empty_project_import_audio_rejects_bad_storage_options \
  tests/test_api_smoke.py::test_mp3_bitrate_setting_roundtrip_and_validation -q
```

Expected: FAIL because the form fields and setting do not exist.

- [ ] **Step 3: Add the allowlist and setting**

In `src/constants.py` add:

```python
MP3_BITRATES_KBPS: Final[frozenset[int]] = frozenset({32, 64, 96, 128})
```

In `src/config.py`, add `MP3_BITRATES_KBPS` to the existing import:

```python
from src.constants import ErrorCode, MP3_BITRATES_KBPS
```

Append this key to the existing `TUNABLE_KEYS` tuple:

```python
"mp3_bitrate_kbps",
```

Add this field immediately after `translation_display_mode` in `Settings`:

```python
    mp3_bitrate_kbps: int = 64
```

Add this entry immediately after the `translation_display_mode` entry in
`Settings.safe_summary()`:

```python
            "mp3_bitrate_kbps": self.mp3_bitrate_kbps,
```

Add validation:

```python
if s.mp3_bitrate_kbps not in MP3_BITRATES_KBPS:
    raise ConfigError(
        "VS_MP3_BITRATE_KBPS 只能是 32、64、96 或 128"
        f"（当前 {s.mp3_bitrate_kbps}）"
    )
```

Add environment loading at the existing `Settings(...)` construction:

```python
mp3_bitrate_kbps=_as_int(_env("VS_MP3_BITRATE_KBPS", "64"), 64),
```

Add to `.env.example`:

```dotenv
# 录制工程选择 MP3 时的码率：32 / 64 / 96 / 128 kbps
VS_MP3_BITRATE_KBPS=64
```

- [ ] **Step 4: Add a bitrate-aware ffmpeg helper**

In `src/util/ffmpeg.py`, add:

```python
async def transcode_to_mp3(
    src: Path,
    dst: Path,
    *,
    bitrate_kbps: int,
    on_progress: ProgressCb = None,
    total_ms: int | None = None,
) -> AudioInfo:
    """把任意音轨转成 16k/mono MP3；码率由调用方经白名单校验。"""

    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-y", "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k", "-f", "mp3",
        "-progress", "pipe:1",
        str(dst),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdout is not None and proc.stderr is not None
    info_known = total_ms or 0
    last_ratio = 0.0
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("out_time_ms=") and info_known > 0 and on_progress is not None:
            try:
                us = int(text.split("=", 1)[1])
            except ValueError:
                continue
            ratio = min(1.0, max(last_ratio, us / 1000.0 / info_known))
            last_ratio = ratio
            result = on_progress(ratio)
            if asyncio.iscoroutine(result):
                await result
    err = (await proc.stderr.read()).decode("utf-8", "replace")
    rc = await proc.wait()
    if rc != 0 or not dst.exists() or dst.stat().st_size < 1024:
        dst.unlink(missing_ok=True)
        raise AudioUnsupported(f"音频转码失败（ffmpeg rc={rc}）：{err.strip()[:200] or '无输出'}")
    if on_progress is not None and last_ratio < 1.0:
        result = on_progress(1.0)
        if asyncio.iscoroutine(result):
            await result
    return await probe(dst)
```

Replace the body of `to_playback` after its docstring with:

```python
return await transcode_to_mp3(
    src,
    dst,
    bitrate_kbps=64,
    on_progress=on_progress,
    total_ms=total_ms,
)
```

Remove the now-unused `DERIVE_BITRATE` module constant.

- [ ] **Step 5: Make `import-audio` transcode atomically**

In `src/api/routes_projects.py`, add `MP3_BITRATES_KBPS` to the existing `src.constants`
import and replace the existing `_write_upload()` implementation with these two functions:

```python
from src.constants import MP3_BITRATES_KBPS

async def _write_upload_path(dst: Path, file: UploadFile) -> int:
    written = 0
    with dst.open("wb") as out:
        while True:
            chunk = await file.read(CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise _too_large(written)
            out.write(chunk)
    if written == 0:
        raise AudioUnsupported("上传文件为空")
    return written


async def _write_upload(pf: files_mod.ProjectFiles, file: UploadFile, ext: str) -> int:
    return await _write_upload_path(pf.source_path(ext), file)
```

Change the import handler signature:

```python
@router.post("/api/projects/{pid}/import-audio")
async def import_audio(
    request: Request,
    pid: str,
    file: UploadFile = File(...),
    storage_format: str = Form("wav"),
    mp3_bitrate_kbps: int | None = Form(None),
) -> dict[str, Any]:
```

Before writing, validate:

```python
if storage_format not in {"wav", "mp3"}:
    raise InvalidRequest("storage_format 只能是 wav 或 mp3")
rate = mp3_bitrate_kbps if mp3_bitrate_kbps is not None else st.settings.mp3_bitrate_kbps
if rate not in MP3_BITRATES_KBPS:
    raise InvalidRequest("MP3 码率只能是 32、64、96 或 128 kbps")
```

Use a temporary upload and final target:

```python
upload_path = pf.dir / f"upload.{ext}"
final_ext = "mp3" if storage_format == "mp3" else ext
transcode_tmp = pf.dir / "transcode.tmp.mp3"
try:
    written = await _write_upload_path(upload_path, file)
    if storage_format == "mp3":
        info = await ffmpeg.transcode_to_mp3(
            upload_path, transcode_tmp, bitrate_kbps=rate
        )
        transcode_tmp.replace(pf.source_path("mp3"))
        written = info.size_bytes
        upload_path.unlink(missing_ok=True)
    else:
        upload_path.replace(pf.source_path(ext))

    repo_projects.update_project(
        pid,
        source_path=f"{pid}/source.{final_ext}",
        source_kind="audio",
        source_ext=final_ext,
        size_bytes=written,
    )
    repo_projects.set_status(pid, "created", error=None)
    tid = await st.orchestrator.enqueue(pid)
except Exception:
    upload_path.unlink(missing_ok=True)
    transcode_tmp.unlink(missing_ok=True)
    for partial in pf.dir.glob("source.*"):
        partial.unlink(missing_ok=True)
    with contextlib.suppress(Exception):
        repo_projects.update_project(
            pid, source_path=f"{pid}/pending", source_kind="empty",
            source_ext="", size_bytes=0,
        )
        repo_projects.set_status(pid, "empty", clear_error=True)
    raise
```

- [ ] **Step 6: Run backend tests**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_api_smoke.py::test_empty_project_import_audio_can_store_mp3 \
  tests/test_api_smoke.py::test_empty_project_import_audio_rejects_bad_storage_options \
  tests/test_api_smoke.py::test_mp3_bitrate_setting_roundtrip_and_validation \
  tests/test_api_smoke.py::test_empty_project_import_audio_keeps_project_on_failure \
  tests/test_api_smoke.py::test_empty_project_import_audio_enqueue_failure_restores_empty -q
```

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/constants.py src/config.py src/util/ffmpeg.py src/api/routes_projects.py .env.example tests/test_api_smoke.py
git commit -m "feat: support WAV and MP3 recording storage"
```

---

### Task 3: 设置页 MP3 码率选项

**Files:**

- Modify: `web/js/settings.js`
- Test: `tests/test_frontend_flow.py`

**Interfaces:**

- Consumes: `PUT/GET /api/settings` field `mp3_bitrate_kbps`.
- Produces: settings UI with exact values `32`, `64`, `96`, `128`.

- [ ] **Step 1: Write the failing settings UI contract**

Add to `tests/test_frontend_flow.py`:

```python
def test_settings_exposes_recording_mp3_bitrate() -> None:
    source = (WEB / "js" / "settings.js").read_text(encoding="utf-8")
    assert 'key: "mp3_bitrate_kbps"' in source
    assert '"32"' in source and '"64"' in source and '"96"' in source and '"128"' in source
    assert "默认 64" in source
    assert 'keys: ["mp3_bitrate_kbps"]' in source
```

- [ ] **Step 2: Run it and verify it fails**

Run:

```bash
.venv/bin/python -m pytest tests/test_frontend_flow.py::test_settings_exposes_recording_mp3_bitrate -q
```

Expected: FAIL.

- [ ] **Step 3: Add the field and storage group**

In `web/js/settings.js` add to `FIELDS`:

```javascript
  { key: "mp3_bitrate_kbps", label: "录音 MP3 码率", type: "select",
    options: [["32", "32 kbps（体积最小，复杂语音质量下降明显）"],
      ["64", "64 kbps（默认）"],
      ["96", "96 kbps（更稳妥）"],
      ["128", "128 kbps（体积更大）"]],
    hint: "只在录制结束后选择 MP3 时使用；默认 64 kbps。只影响之后生成的新工程，已有工程不会重新编码。",
    effect: "next_task" },
```

Change the storage group:

```javascript
  { form: "form-storage", group: "storage", blocks: [
    { title: "录音与音频", keys: ["mp3_bitrate_kbps"] },
    { keys: ["keep_minimal_slices", "disk_warn_gb"] },
  ] },
```

- [ ] **Step 4: Run focused tests**

Run:

```bash
.venv/bin/python -m pytest tests/test_frontend_flow.py::test_settings_exposes_recording_mp3_bitrate tests/test_frontend_flow.py::test_js_syntax_with_node -q
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add web/js/settings.js tests/test_frontend_flow.py
git commit -m "feat: expose recording MP3 bitrate setting"
```

---

### Task 4: 录制设备选择与工作台外观

**Files:**

- Modify: `web/record.html`
- Modify: `web/js/record.js`
- Modify: `web/css/style.css`
- Test: `tests/test_recording_workbench.py`

**Interfaces:**

- Produces DOM: `#record-device`, `#btn-detect-device`, `#device-hint`, `#btn-live`, `#live-state`.
- Produces: `refreshDeviceOptions({promptPermission=false})`
- Produces: `selectedDeviceId()`
- `startCapture()` passes `{deviceId: {exact: selectedId}}` when a specific device is selected.

- [ ] **Step 1: Write failing static tests**

Append to `tests/test_recording_workbench.py`:

```python
WEB = REPO_ROOT / "web"


def test_record_page_has_device_picker_and_live_toggle() -> None:
    html = (WEB / "record.html").read_text(encoding="utf-8")
    for node_id in (
        "record-device", "btn-detect-device", "device-hint",
        "btn-live", "live-state", "btn-review", "btn-discard-recording",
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
    assert "name === \"NotAllowedError\"" in js
    assert "name === \"OverconstrainedError\"" in js
```

- [ ] **Step 2: Run tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_record_page_has_device_picker_and_live_toggle \
  tests/test_recording_workbench.py::test_record_device_enumeration_and_exact_constraint -q
```

Expected: FAIL.

- [ ] **Step 3: Rewrite the recording control card**

In `web/record.html`, replace the current toolbar/header area with this structure while keeping the topbar and page shell:

```html
<div class="page-head">
  <div>
    <h1>新建会议录音</h1>
    <p class="sub">默认只录音；实时转写可按需开启，但转写故障不会停止录音。</p>
  </div>
  <span class="spacer"></span>
  <a class="btn ghost" href="/">返回工程列表</a>
</div>

<section class="card record-workbench" aria-labelledby="record-workbench-title">
  <div class="record-workbench-head">
    <div>
      <h2 id="record-workbench-title">录音工作台</h2>
      <p>结束并完成听剪后，才会创建工程并进入文件转写。</p>
    </div>
    <div class="record-state-pill" id="rec-state-pill">待录制</div>
  </div>

  <div class="record-setup-row">
    <label class="record-field" for="record-device">
      <span>录音设备</span>
      <span class="record-select-wrap">
        <select id="record-device" aria-describedby="device-hint">
          <option value="">系统默认麦克风</option>
        </select>
      </span>
    </label>
    <button class="btn ghost sm" id="btn-detect-device" type="button">检测设备</button>
    <div class="record-live-control">
      <span>实时转写</span>
      <button class="record-switch" id="btn-live" type="button"
              aria-pressed="false" aria-describedby="live-state">关</button>
      <span class="small muted" id="live-state">默认关闭 · 不计流式费用</span>
    </div>
  </div>
  <div class="small muted" id="device-hint">首次使用请点“检测设备”授权并显示麦克风名称。</div>

  <div class="record-stage">
    <button class="record-primary" id="btn-start" type="button">
      <span class="record-primary-icon">●</span>
      <b>开始录制</b>
    </button>
    <div class="record-time" id="rec-timer">00:00</div>
    <div class="record-level-row">
      <span>麦克风电平</span>
      <div class="progress"><i id="rec-level"></i></div>
    </div>
    <div class="record-actions">
      <button class="btn ghost" id="btn-pause" disabled>⏸ 暂停</button>
      <button class="btn bad" id="btn-stop" disabled>⏹ 结束</button>
      <button class="btn ghost" id="btn-retry" hidden>↻ 重试实时转写</button>
    </div>
  </div>

  <div class="record-message" id="rec-status"></div>
  <div class="small muted" id="rec-target"></div>
  <div class="small muted" id="rec-cost"></div>
</section>

<section class="card hidden record-live-panel" id="live-panel">
  <div class="row">
    <b>实时文字</b>
    <span class="small muted">仅录制预览，不会写入正式工程</span>
  </div>
  <div id="live-text"></div>
</section>

<section class="card hidden" id="save-panel">
  <div class="row">
    <div>
      <b>录音已结束，等待听剪确认</b>
      <div class="small muted" id="save-hint"></div>
    </div>
    <span class="spacer"></span>
    <button class="btn primary" id="btn-review">继续听剪</button>
    <button class="btn ghost" id="btn-discard-recording">丢弃录音</button>
  </div>
  <!-- Task 7 removes these three legacy controls after the trim-save path is wired. -->
  <button id="btn-save" hidden type="button">保存为工程并开始处理</button>
  <button id="btn-cancel-save" hidden type="button">丢弃这段录音</button>
  <button id="btn-discard" hidden type="button">放弃</button>
</section>
```

Keep the AudioWorklet script and add the local Wavesurfer script before the module:

```html
<script src="/vendor/wavesurfer.min.js"></script>
<script type="module" src="/js/record.js"></script>
```

- [ ] **Step 4: Add the visual system**

Add to `web/css/style.css`:

```css
/* ---------- 录制工作台（v0.23.0） ---------- */
.record-workbench {
  padding: 22px;
  background:
    radial-gradient(circle at 92% 8%, var(--wash-accent), transparent 32%),
    var(--panel);
}
.record-workbench-head,
.record-setup-row,
.record-actions,
.record-level-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.record-workbench-head { justify-content: space-between; margin-bottom: 18px; }
.record-workbench-head h2 { margin: 0; }
.record-workbench-head p { margin: 3px 0 0; color: var(--muted); font-size: 12px; }
.record-state-pill {
  padding: 5px 10px; border-radius: 999px; font-size: 12px;
  color: var(--accent); background: var(--wash-accent); border: 1px solid var(--wash-accent-line);
}
.record-setup-row { flex-wrap: wrap; }
.record-field { display: flex; align-items: center; gap: 8px; min-width: 260px; flex: 1; }
.record-field > span:first-child { color: var(--muted); font-size: 12px; white-space: nowrap; }
.record-select-wrap { flex: 1; min-width: 0; }
.record-select-wrap select { width: 100%; }
.record-live-control {
  display: flex; align-items: center; gap: 7px; margin-left: auto;
  padding: 7px 10px; border: 1px solid var(--line); border-radius: 9px;
}
.record-switch {
  width: 42px; height: 23px; border-radius: 999px; border: 0;
  background: var(--panel-2); color: var(--muted); cursor: pointer;
}
.record-switch[aria-pressed="true"] { background: var(--accent); color: var(--on-accent); }
.record-stage {
  display: grid; grid-template-columns: minmax(180px, .8fr) minmax(220px, 1.2fr);
  gap: 20px; align-items: center; margin: 22px auto 8px; max-width: 860px;
}
.record-primary {
  min-height: 150px; border: 1px solid var(--wash-accent-line); border-radius: 22px;
  background: linear-gradient(145deg, var(--wash-accent), var(--panel-2));
  color: var(--text); cursor: pointer; box-shadow: var(--shadow);
}
.record-primary.recording {
  border-color: rgba(239, 68, 68, .55);
  background: linear-gradient(145deg, rgba(239,68,68,.20), var(--panel-2));
}
.record-primary-icon { display: block; color: var(--bad); font-size: 44px; line-height: 1; }
.record-primary b { display: block; margin-top: 10px; font-size: 17px; }
.record-time {
  font-size: clamp(42px, 7vw, 76px); font-weight: 760;
  font-variant-numeric: tabular-nums; letter-spacing: .02em; text-align: center;
}
.record-level-row { grid-column: 1 / -1; }
.record-level-row .progress { flex: 1; }
.record-actions { grid-column: 1 / -1; justify-content: center; }
.record-message {
  margin-top: 16px; padding: 10px 12px; border-radius: 9px;
  background: var(--wash-accent-soft); color: var(--text);
}
.record-live-panel #live-text {
  margin-top: 12px; min-height: 100px; white-space: pre-wrap; line-height: 1.9;
}
@media (max-width: 720px) {
  .record-workbench { padding: 15px; }
  .record-workbench-head, .record-setup-row { align-items: flex-start; flex-direction: column; }
  .record-live-control { margin-left: 0; width: 100%; justify-content: space-between; }
  .record-field { width: 100%; }
  .record-stage { grid-template-columns: 1fr; gap: 12px; }
  .record-primary { min-height: 110px; }
  .record-time { grid-row: 1; }
  .record-actions .btn, .record-setup-row .btn { min-height: 40px; }
  .record-switch { width: 52px; min-height: 36px; }
}
```

The CSS must be reviewed in both themes and at 394px; no fixed width may cause page-level
horizontal overflow.

- [ ] **Step 5: Implement device enumeration**

In `web/js/record.js`, add constants and helpers near `const S`:

```javascript
const DEVICE_KEY = "vs_record_device_id";

function selectedDeviceId() {
  return byId("record-device") ? byId("record-device").value : "";
}

function rememberDevice(deviceId) {
  try {
    if (deviceId) localStorage.setItem(DEVICE_KEY, deviceId);
    else localStorage.removeItem(DEVICE_KEY);
  } catch (e) {
    /* localStorage 不可用不影响录音 */
  }
}

function rememberedDevice() {
  try { return localStorage.getItem(DEVICE_KEY) || ""; }
  catch (e) { return ""; }
}

async function refreshDeviceOptions({ promptPermission = false } = {}) {
  const select = byId("record-device");
  if (!select) return [];
  if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {
    byId("device-hint").textContent = "这个浏览器不支持麦克风设备选择，将使用系统默认设备。";
    return [];
  }
  if (promptPermission) {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((track) => track.stop());
  }
  const devices = (await navigator.mediaDevices.enumerateDevices())
    .filter((device) => device.kind === "audioinput");
  const preferred = select.value || rememberedDevice();
  const staleChoice = Boolean(preferred) &&
    !devices.some((device) => device.deviceId === preferred);
  select.replaceChildren();
  const auto = document.createElement("option");
  auto.value = "";
  auto.textContent = "系统默认麦克风";
  select.appendChild(auto);
  devices.forEach((device, index) => {
    const option = document.createElement("option");
    option.value = device.deviceId;
    option.textContent = device.label || "麦克风 " + (index + 1);
    select.appendChild(option);
  });
  const canRestore = devices.some((device) => device.deviceId === preferred);
  select.value = canRestore ? preferred : "";
  if (staleChoice) rememberDevice("");
  byId("device-hint").textContent = devices.some((device) => !!device.label)
    ? "已检测到 " + devices.length + " 个输入设备；USB 与已配对蓝牙麦克风都可选择。"
    : "已找到输入设备，但浏览器尚未授予名称权限；点“检测设备”后可显示名称。";
  if (staleChoice) {
    byId("device-hint").textContent =
      "上次选择的麦克风已不可用，已切回系统默认；请重新选择输入设备。";
  }
  return devices;
}
```

Change `startCapture()`:

```javascript
async function startCapture() {
  const selectedId = selectedDeviceId();
  S.stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      deviceId: selectedId ? { exact: selectedId } : undefined,
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });
  const track = S.stream.getAudioTracks()[0];
  if (track) {
    track.addEventListener("ended", () => {
      if (S.phase !== "recording") return;
      S.err = "录音设备已断开，已保留断开前的声音。";
      void finishAfterHardwareStop();
    }, { once: true });
  }
  S.ctx = new AudioContext({ sampleRate: TARGET_RATE });
  const srcText = byId("worklet-src").textContent;
  S.workletUrl = URL.createObjectURL(
    new Blob([srcText], { type: "application/javascript" }),
  );
  await S.ctx.audioWorklet.addModule(S.workletUrl);
  const node = new AudioWorkletNode(S.ctx, "vs-recorder", {
    numberOfInputs: 1,
    numberOfOutputs: 0,
    processorOptions: { frameMs: FRAME_MS },
  });
  node.port.onmessage = (ev) => onAudio(ev.data.pcm, ev.data.peak);
  S.node = node;
  const source = S.ctx.createMediaStreamSource(S.stream);
  source.connect(node);
  if (S.ctx.state === "suspended") await S.ctx.resume();
}
```

Add an error mapper and use it in `begin()` instead of the old generic permission message:

```javascript
function captureErrorMessage(err) {
  const name = String((err && err.name) || "");
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "麦克风权限被拒绝。请允许麦克风权限；页面必须从 localhost 或 https 打开。";
  }
  if (name === "NotFoundError") {
    return "所选麦克风已不可用。请点“检测设备”后重新选择，系统不会悄悄改用其他设备。";
  }
  if (name === "OverconstrainedError") {
    return "所选麦克风不满足当前采集参数。请重新检测并选择另一台输入设备。";
  }
  if (name === "NotReadableError") {
    return "麦克风正被其他应用占用，或系统暂时无法读取。请关闭占用程序后重试。";
  }
  return "无法开始录音：" + String((err && err.message) || err);
}

// begin() 的 startCapture 失败分支改为：
  } catch (e) {
    await stopCapture();
    S.err = captureErrorMessage(e);
    setPhase("idle");
    toastError(new Error(S.err));
    return;
  }
```

Add:

```javascript
async function finishAfterHardwareStop() {
  stopReconnect();
  S.liveIntent = false;
  finishCaptureOnServer();
  await stopCapture();
  setPhase("stopped");
  void showSavePanel();
}
```

In `begin()`, after successful capture permission, call:

```javascript
rememberDevice(selectedDeviceId());
void refreshDeviceOptions();
```

In `wire()` add:

```javascript
byId("btn-detect-device").addEventListener("click", () => {
  void refreshDeviceOptions({ promptPermission: true }).catch((err) => {
    toastError(new Error("无法检测录音设备：" + String((err && err.message) || err)));
  });
});
if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
  navigator.mediaDevices.addEventListener("devicechange", () => {
    if (S.phase === "idle" || S.phase === "stopped") void refreshDeviceOptions();
  });
}
byId("record-device").addEventListener("change", () => {
  rememberDevice(selectedDeviceId());
  byId("device-hint").textContent = selectedDeviceId()
    ? "本次录制将使用所选麦克风；录制中不能切换设备。"
    : "本次录制将使用系统默认麦克风。";
});
```

At module startup, enumerate already-authorized devices without prompting:

```javascript
void refreshDeviceOptions();
```

In `setPhase()`, lock the device controls while a take is active:

```javascript
const deviceLocked = ["starting", "recording", "paused", "stopping", "saving"].includes(phase);
byId("record-device").disabled = deviceLocked;
byId("btn-detect-device").disabled = deviceLocked;
byId("btn-live").disabled = ["starting", "stopping", "saving"].includes(phase);
const stateLabel = {
  idle: "待录制",
  starting: "正在准备",
  recording: "正在录音",
  paused: "已暂停",
  stopping: "正在结束",
  stopped: "等待听剪",
  saving: "正在保存",
}[phase] || "待录制";
byId("rec-state-pill").textContent = stateLabel;
byId("rec-state-pill").dataset.phase = phase;
byId("btn-start").classList.toggle("recording", phase === "recording" || phase === "paused");
byId("btn-start").querySelector("b").textContent =
  phase === "recording" ? "录音中" : phase === "paused" ? "已暂停" : "开始录制";
```

- [ ] **Step 6: Run focused checks**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_record_page_has_device_picker_and_live_toggle \
  tests/test_recording_workbench.py::test_record_device_enumeration_and_exact_constraint \
  tests/test_frontend_flow.py::test_js_dom_ids_exist_in_html -q
node --check --input-type=module < web/js/record.js
```

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add web/record.html web/js/record.js web/css/style.css tests/test_recording_workbench.py
git commit -m "feat: add recording device picker and workbench layout"
```

---

### Task 5: 可选实时转写与故障隔离

**Files:**

- Modify: `web/js/record.js`
- Modify: `web/record.html`
- Test: `tests/test_recording_workbench.py`
- Modify: `tests/test_frontend_flow.py:307-334`

**Interfaces:**

- Produces: `S.liveIntent: boolean`, `S.liveStatus: off|connecting|active|reconnecting|failed`
- Produces: `setLiveIntent(enabled)`, `connectLive()`, `disconnectLive()`, `renderLiveState()`
- `sendPcm()` sends only when `liveIntent && liveStatus===active && ws OPEN`.

- [ ] **Step 1: Write the failing live-state tests**

Append to `tests/test_recording_workbench.py`:

```python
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
    assert "if (!S.liveIntent || S.phase !== \"recording\") return;" in js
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
```

Update older assertions in `tests/test_frontend_flow.py` that still assume retry is always visible:

```python
    assert 'id="btn-retry"' in html
    assert 'byId("btn-retry").hidden = !canRetryLive();' in text
```

- [ ] **Step 2: Run and verify failure**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_recording_starts_without_realtime_websocket \
  tests/test_recording_workbench.py::test_realtime_errors_are_isolated_from_recording \
  tests/test_frontend_flow.py::test_record_resilience_never_stops_on_stream_error -q
```

Expected: FAIL.

- [ ] **Step 3: Add explicit live intent/status**

Add to `S`:

```javascript
  liveIntent: false,
  liveStatus: "off",
```

Add the renderer:

```javascript
const LIVE_LABEL = {
  off: "实时转写已关闭 · 不计流式费用",
  connecting: "正在连接实时转写…录音不受影响",
  active: "实时转写已开启 · 仅预览",
  reconnecting: "实时转写中断，正在重连；录音仍在继续",
  failed: "实时转写暂不可用；录音仍在继续",
};

function renderLiveState() {
  const btn = byId("btn-live");
  const state = byId("live-state");
  const panel = byId("live-panel");
  btn.setAttribute("aria-pressed", String(S.liveIntent));
  btn.textContent = S.liveIntent ? "开" : "关";
  state.textContent = S.liveIntent && S.phase === "paused"
    ? "已开启 · 暂停中；继续录音后会重新连接"
    : S.liveIntent && S.liveStatus === "off"
      ? "已开启 · 开始录制后连接，当前尚未计费"
      : (LIVE_LABEL[S.liveStatus] || LIVE_LABEL.off);
  panel.classList.toggle("hidden", !S.liveIntent && S.liveStatus === "off");
  const retry = byId("btn-retry");
  retry.hidden = !canRetryLive();
  updateRetryButton();
}
```

Call `renderLiveState()` from `setPhase()` and `render()`.

- [ ] **Step 4: Split connection lifecycle from user intent**

Add:

```javascript
async function connectLive() {
  if (!S.liveIntent || S.phase !== "recording") return;
  S.liveStatus = "connecting";
  renderLiveState();
  try {
    await openWs();
    if (!S.liveIntent) {
      finishCaptureOnServer();
      S.liveStatus = "off";
      renderLiveState();
      return;
    }
    S.metered = true;
    S.err = "";
    S.liveStatus = "active";
  } catch (err) {
    if (!S.liveIntent || S.phase !== "recording") return;
    S.liveStatus = "failed";
    S.err = String((err && err.message) || err) +
      "（录音没有停，本地音频一直在存；可稍后重试实时转写）";
    reconnectWs();
  }
  renderLiveState();
  render();
}

function disconnectLive() {
  stopReconnect();
  finishCaptureOnServer();
  S.ws = null;
  S.liveStatus = "off";
  renderLiveState();
}

function setLiveIntent(enabled) {
  S.liveIntent = !!enabled;
  S.err = "";
  if (!enabled) {
    disconnectLive();
    toast("实时转写已关闭；录音继续进行", "info", 1800);
    return;
  }
  if (S.phase === "recording") void connectLive();
  else {
    S.liveStatus = "off";
    renderLiveState();
    toast("已开启实时转写，将于开始录制后连接", "info", 2000);
  }
}
```

In `begin()`, remove unconditional `openWs()` and replace the connection block with:

```javascript
  S.phase = "recording";
  setPhase("recording");
  if (S.liveIntent) await connectLive();
  else {
    S.liveStatus = "off";
    S.metered = false;
    renderLiveState();
  }
```

Delete the later `if (!S.ws) reconnectWs();` from `begin()`. Auto-reconnect is requested only
from `connectLive()` and `onWsClosed()`, both of which first honor `liveIntent`.

In `pauseOrResume()`:

```javascript
  if (S.phase === "recording") {
    disconnectLive();
    resumeSession();
    setPhase("paused");
    await stopCapture();
    return;
  }
  if (S.phase === "paused") {
    setPhase("starting");
    await startCapture();
    setPhase("recording");
    if (S.liveIntent) await connectLive();
  }
```

In `stopRecording()`:

```javascript
  stopReconnect();
  S.liveIntent = false;
  disconnectLive();
  await stopCapture();
  setPhase("stopped");
  await showSavePanel();
```

Do not wait for `TAIL_MAX_MS` or a server `closed` frame before showing the post-record UI.
Keep `TAIL_MAX_MS` only as the WebSocket readiness timeout.

Update `finishCaptureOnServer()` so it also closes a connection that is still handshaking:

```javascript
function finishCaptureOnServer() {
  const ws = S.ws || wsConn;
  S.ws = null;
  wsConn = null;
  if (!ws) return;
  try {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
    ws.close();
  } catch (e) {
    /* 已断开 */
  }
}
```

Modify `canRetryLive()`:

```javascript
function canRetryLive() {
  return S.phase === "recording" && S.liveIntent && !S.ws && !RW.running;
}
```

Modify `sendPcm()`:

```javascript
function sendPcm(int16) {
  if (!S.liveIntent || S.liveStatus !== "active") return;
  const ws = S.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  try { ws.send(int16.buffer); } catch (e) { /* onclose 统一处理 */ }
}
```

Modify `reconnectWs()` first guard:

```javascript
  if (!S.liveIntent || S.phase !== "recording" || S.ws || RW.running) return;
```

In `reconnectWs()`, set `S.liveStatus = "reconnecting"` and call `renderLiveState()` immediately
after incrementing `RW.tries` at the start of each attempt. In `openWs().then`, set
`S.liveStatus = "active"` and call `renderLiveState()` before continuing with the existing
`resumeSession()`, `S.metered = true`, `S.err = ""`, and `setPhase("recording")` lines. In the
catch branch, keep the existing bounded retry scheduling; when `RW.tries >=
RECONNECT_MAX_TRIES`, set `S.liveStatus = "failed"` and call `renderLiveState()` before
returning. `sendPcm()` must resume as soon as the handshake succeeds, so `active` is set in
`openWs().then`, not deferred until the first text frame.

`onWsClosed()` must only:

```javascript
function onWsClosed() {
  if (!S.liveIntent || S.phase !== "recording") return;
  resumeSession();
  S.liveStatus = "reconnecting";
  S.err = "实时转写中断，正在重连；录音没有停，本地音频一直在存。";
  renderLiveState();
  reconnectWs();
}
```

`onFrame()` keeps handling partial/final/error text but never calls capture or save functions.
Its partial/final branch starts with `S.liveStatus = "active"`. Its error branch sets
`S.liveStatus = msg.retryable === false ? "failed" : "reconnecting"` before updating the
message and calling `renderLiveState()`.

- [ ] **Step 5: Wire the switch and retry affordance**

In `wire()`:

```javascript
byId("btn-live").addEventListener("click", () => {
  setLiveIntent(!S.liveIntent);
});
```

Update `updateRetryButton()` so it sets `btn.disabled`, text, and `btn.hidden = !canRetryLive()`.

- [ ] **Step 6: Run regression checks**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py \
  tests/test_frontend_flow.py::test_record_resilience_never_stops_on_stream_error \
  tests/test_frontend_flow.py::test_record_retry_button_wired_and_auto_recovers_first_connect -q
node --check --input-type=module < web/js/record.js
```

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add web/js/record.js web/record.html tests/test_recording_workbench.py tests/test_frontend_flow.py
git commit -m "feat: make realtime transcription optional and failure-isolated"
```

---

### Task 6: 结束后的听剪弹窗与波形编辑

**Files:**

- Modify: `web/js/record-editor.js`
- Modify: `web/css/style.css`
- Test: `tests/test_recording_workbench.py`

**Interfaces:**

- Consumes: `cssColor`, `dialog`, `el`, `fmtClock`, `fmtSize` from `api.js`.
- Consumes: trim functions from `record-trim.js`.
- Produces: `openRecordingEditor({ name, durationMs, sourceBlob, mp3BitrateKbps, onConfirm, onDiscard, onClose }) -> { open, close, dispose, setBusy, setError }`
- `onConfirm` receives `{ model, format, mp3BitrateKbps }`.

- [ ] **Step 1: Write static editor contracts**

Append to `tests/test_recording_workbench.py`:

```python
def test_editor_has_required_controls_and_original_audio_only() -> None:
    js = (WEB / "js" / "record-editor.js").read_text(encoding="utf-8")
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
    ):
        assert marker in js
    assert "原音试听" in js
    assert "成品试听" not in js
    assert "MIN_KEEP_MS" in js


def test_editor_never_creates_project_by_itself() -> None:
    js = (WEB / "js" / "record-editor.js").read_text(encoding="utf-8")
    assert "createEmptyProject" not in js
    assert "importAudio" not in js
    assert "onConfirm" in js
```

- [ ] **Step 2: Run and verify failure**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_editor_has_required_controls_and_original_audio_only \
  tests/test_recording_workbench.py::test_editor_never_creates_project_by_itself -q
```

Expected: FAIL because the placeholder editor is empty.

- [ ] **Step 3: Implement editor construction**

Replace `web/js/record-editor.js` with the following complete module. The two code blocks
below are contiguous: write the first block, then append the second before adding the final
return statement. No helper from the second block is optional.

```javascript
"use strict";

import { cssColor, dialog, el, fmtClock, fmtSize } from "./api.js";
import {
  MIN_KEEP_MS,
  deletionRanges,
  estimateEncodedBytes,
  normalizeCutModel,
  retainedRanges,
} from "./record-trim.js";

let cutSeq = 0;

function initialModel(durationMs) {
  return { headCutMs: 0, tailCutMs: durationMs, middleCuts: [] };
}

function snapshot(model) {
  return JSON.parse(JSON.stringify(model));
}

export function openRecordingEditor({
  name,
  durationMs,
  sourceBlob,
  mp3BitrateKbps,
  onConfirm,
  onDiscard,
  onClose,
}) {
  let dialogHandle = null;
  let disposed = false;
  let suppressClose = false;
  let dragState = null;
  let model = initialModel(durationMs);
  let undoStack = [];
  let redoStack = [];
  let format = "wav";
  let busy = false;
  let error = "";

  if (!globalThis.WaveSurfer?.create) throw new Error("wavesurfer 未加载");
  const objectUrl = URL.createObjectURL(sourceBlob);
  const waveHost = el("div", { class: "record-editor-wave", id: "editor-wave" });
  const overlay = el("div", { class: "record-editor-overlay" });
  const zoom = el("input", {
    id: "editor-zoom", type: "range", min: "1", max: "20", value: "1",
    "aria-label": "波形缩放", disabled: true,
  });
  const playBtn = el("button", { class: "btn ghost", id: "editor-play", type: "button", text: "▶ 原音试听" });
  const cutBtn = el("button", { class: "btn ghost", id: "editor-cut", type: "button", text: "✂ 从此处切割" });
  const undoBtn = el("button", { class: "btn ghost sm", id: "editor-undo", type: "button", text: "↶ 撤销" });
  const redoBtn = el("button", { class: "btn ghost sm", id: "editor-redo", type: "button", text: "↷ 重做" });
  const resetBtn = el("button", { class: "btn ghost sm", id: "editor-reset", type: "button", text: "全部重置" });
  const confirmBtn = el("button", { class: "btn primary", id: "editor-confirm", type: "button", text: "确认并生成工程" });
  const discardBtn = el("button", { class: "btn ghost tint-bad", id: "editor-discard", type: "button", text: "丢弃录音" });
  const errorNode = el("div", { class: "small record-editor-error", id: "editor-error" });
  const statsNode = el("div", { class: "record-editor-stats", id: "editor-stats" });
  const cutsNode = el("div", { class: "record-editor-cuts", id: "editor-cuts" });
  const formatWav = el("button", {
    class: "record-format-option on", id: "editor-format-wav", type: "button",
    text: "WAV · 默认 · 无损",
  });
  const formatMp3 = el("button", {
    class: "record-format-option", id: "editor-format-mp3", type: "button",
    text: "MP3 · " + mp3BitrateKbps + " kbps",
  });
  const waveCanvas = el("div", { class: "record-editor-canvas" }, [waveHost, overlay]);
  const body = el("div", { class: "record-editor" }, [
    el("p", { class: "small muted" }, [
      "点击波形任意位置试听原始录音；红色区仍可试听。确认前不会创建工程。",
    ]),
    el("div", { class: "record-editor-wave-shell" }, [waveCanvas]),
    el("div", { class: "record-editor-toolbar" }, [
      playBtn, cutBtn, undoBtn, redoBtn, resetBtn,
      el("label", { class: "record-zoom-label" }, ["缩放", zoom]),
    ]),
    statsNode,
    el("div", { class: "record-editor-columns" }, [
      el("section", {}, [el("b", { text: "标记删除的片段" }), cutsNode]),
      el("section", {}, [
        el("b", { text: "工程音频格式" }), formatWav, formatMp3,
        el("div", { class: "small muted", text: "MP3 码率在设置页统一配置；此设置只影响新工程。" }),
      ]),
    ]),
    errorNode,
  ]);
  const footer = [
    el("span", { class: "small muted", text: "关闭弹窗不会创建工程，也不会删除本地录音草稿。" }),
    el("span", { style: { flex: "1" } }),
    discardBtn,
    confirmBtn,
  ];

  const wavesurfer = globalThis.WaveSurfer.create({
    container: waveHost,
    url: objectUrl,
    height: 150,
    normalize: true,
    waveColor: cssColor("--accent", "#2563eb"),
    progressColor: cssColor("--muted", "#64748b"),
    cursorColor: cssColor("--cursor", "#1b2029"),
  });
  const pct = (ms) => Math.max(0, Math.min(100, ms / durationMs * 100));

  function stat(label, value) {
    return el("div", { class: "record-editor-stat" }, [
      el("span", { text: label }),
      el("b", { text: value }),
    ]);
  }

  function handleButton(kind, index, value, offset = 0) {
    const edgeOffset = kind === "head" && value <= 0
      ? 6
      : kind === "tail" && value >= durationMs ? -6 : offset;
    return el("button", {
      class: "record-cut-handle",
      type: "button",
      "data-handle": kind,
      "data-index": String(index),
      "aria-label": kind === "head" ? "起始裁剪位置" :
        kind === "tail" ? "结束裁剪位置" :
        kind === "middle-start" ? "删除区左边界" : "删除区右边界",
      style: { left: "calc(" + pct(value) + "% + " + edgeOffset + "px)" },
    });
  }

  function paintCutOverlay(removed) {
    overlay.replaceChildren();
    for (const range of removed) {
      overlay.appendChild(el("div", {
        class: "record-cut-zone",
        style: {
          left: pct(range.startMs) + "%",
          width: pct(range.endMs - range.startMs) + "%",
        },
      }));
    }
    overlay.appendChild(handleButton("head", -1, model.headCutMs));
    model.middleCuts.forEach((cut, index) => {
      const same = cut.startMs === cut.endMs;
      overlay.appendChild(handleButton("middle-start", index, cut.startMs, same ? -5 : 0));
      overlay.appendChild(handleButton("middle-end", index, cut.endMs, same ? 5 : 0));
    });
    overlay.appendChild(handleButton("tail", -1, model.tailCutMs));
  }

  function restoreCut(kind, index) {
    pushHistory();
    if (kind === "head") model = { ...model, headCutMs: 0 };
    else if (kind === "tail") model = { ...model, tailCutMs: durationMs };
    else {
      model = {
        ...model,
        middleCuts: model.middleCuts.filter((_, i) => i !== index),
      };
    }
    model = normalizeCutModel(model, durationMs);
    paint();
  }

  function paintCutList() {
    cutsNode.replaceChildren();
    const rows = [];
    if (model.headCutMs > 0) {
      rows.push(["head", -1, "开头", 0, model.headCutMs]);
    }
    model.middleCuts.forEach((cut, index) => {
      if (cut.endMs > cut.startMs) {
        rows.push(["middle", index, "中间片段", cut.startMs, cut.endMs]);
      }
    });
    if (model.tailCutMs < durationMs) {
      rows.push(["tail", -1, "结尾", model.tailCutMs, durationMs]);
    }
    if (!rows.length) {
      cutsNode.appendChild(el("div", { class: "small muted", text: "还没有标记删除的片段。" }));
      return;
    }
    for (const [kind, index, label, startMs, endMs] of rows) {
      const restore = el("button", {
        class: "btn ghost sm", type: "button", text: "恢复",
        onclick: () => restoreCut(kind, index),
      });
      cutsNode.appendChild(el("div", { class: "record-editor-cut-row" }, [
        el("span", { class: "record-cut-swatch" }),
        el("span", {}, [el("b", { text: label }), el("br"), document.createTextNode(
          fmtClock(startMs) + " – " + fmtClock(endMs),
        )]),
        el("span", { style: { flex: "1" } }),
        restore,
      ]));
    }
  }

  function applyHandleMove(ms) {
    if (!dragState) return;
    const { kind, index } = dragState;
    if (index >= 0 && !model.middleCuts[index]) {
      dragState = null;
      return;
    }
    const bounds = handleBounds(kind, index);
    const value = Math.max(bounds.min, Math.min(bounds.max, ms));
    const next = snapshot(model);
    if (kind === "head") next.headCutMs = value;
    else if (kind === "tail") next.tailCutMs = value;
    else if (kind === "middle-start") next.middleCuts[index].startMs = value;
    else next.middleCuts[index].endMs = value;
    setModel(next);
  }

  overlay.addEventListener("pointerdown", (event) => {
    const button = event.target.closest(".record-cut-handle");
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    dragState = {
      kind: button.dataset.handle,
      index: Number(button.dataset.index),
      before: snapshot(model),
      pointerId: event.pointerId,
    };
    button.setPointerCapture(event.pointerId);
  });
  overlay.addEventListener("pointermove", (event) => {
    if (!dragState || event.pointerId !== dragState.pointerId) return;
    applyHandleMove(timeFromPointer(event));
  });
  overlay.addEventListener("pointerup", (event) => {
    if (!dragState || event.pointerId !== dragState.pointerId) return;
    if (JSON.stringify(dragState.before) !== JSON.stringify(model)) {
      undoStack.push(dragState.before);
      redoStack = [];
    }
    dragState = null;
    paint();
  });
  overlay.addEventListener("pointercancel", () => {
    dragState = null;
    paint();
  });
  overlay.addEventListener("click", (event) => {
    if (!event.target.closest(".record-cut-handle")) return;
    event.preventDefault();
    event.stopPropagation();
  });

  playBtn.addEventListener("click", () => {
    if (wavesurfer.isPlaying()) wavesurfer.pause();
    else void wavesurfer.play();
  });
  wavesurfer.on("play", () => { playBtn.textContent = "⏸ 暂停试听"; });
  wavesurfer.on("pause", () => { playBtn.textContent = "▶ 原音试听"; });

  undoBtn.addEventListener("click", () => {
    if (!undoStack.length) return;
    redoStack.push(snapshot(model));
    model = undoStack.pop();
    paint();
  });
  redoBtn.addEventListener("click", () => {
    if (!redoStack.length) return;
    undoStack.push(snapshot(model));
    model = redoStack.pop();
    paint();
  });
  resetBtn.addEventListener("click", () => {
    pushHistory();
    model = initialModel(durationMs);
    paint();
  });

  function setFormat(next) {
    if (busy) return;
    format = next;
    formatWav.classList.toggle("on", format === "wav");
    formatMp3.classList.toggle("on", format === "mp3");
    paint();
  }
  formatWav.addEventListener("click", () => setFormat("wav"));
  formatMp3.addEventListener("click", () => setFormat("mp3"));

  zoom.addEventListener("input", () => {
    const pxPerSec = (waveHost.parentElement.clientWidth / (durationMs / 1000)) * Number(zoom.value);
    const position = wavesurfer.getCurrentTime() / (durationMs / 1000);
    try {
      wavesurfer.zoom(pxPerSec);
      requestAnimationFrame(() => wavesurfer.scrollIntoView(position));
    } catch (err) {
      setError("波形缩放失败：" + String((err && err.message) || err));
    }
  });

  discardBtn.addEventListener("click", async () => {
    if (busy || !window.confirm("丢弃这段录音？本地录音草稿会被删除。")) return;
    busy = true;
    paint();
    try {
      await onDiscard();
    } catch (err) {
      setError("丢弃失败，录音草稿仍保留：" + String((err && err.message) || err));
    } finally {
      if (!disposed) {
        busy = false;
        paint();
      }
    }
  });

  wavesurfer.on("ready", () => {
    const wrapper = wavesurfer.getWrapper();
    wrapper.style.position = "relative";
    wrapper.appendChild(overlay);
    zoom.disabled = false;
    paint();
  });

  function open() {
    if (disposed) return;
    if (!dialogHandle) {
      dialogHandle = dialog(name + " · 试听与裁剪", body, {
        wide: true,
        footer,
        dismissable: true,
        onClose: () => {
          dialogHandle = null;
          if (!suppressClose) onClose?.();
        },
      });
      dialogHandle.root.classList.add("record-editor-mask");
      dialogHandle.box.classList.add("record-editor-modal");
    }
    paint();
  }

  function close() {
    dialogHandle?.close();
  }

  function setBusy(value) {
    busy = Boolean(value);
    paint();
  }

  function setError(message) {
    error = String(message || "");
    errorNode.textContent = error;
  }

  function dispose() {
    if (disposed) return;
    suppressClose = true;
    disposed = true;
    dialogHandle?.close();
    dialogHandle = null;
    try {
      wavesurfer.destroy();
    } catch (err) {
      console.warn("释放波形编辑器失败", err);
    }
    URL.revokeObjectURL(objectUrl);
    undoStack = [];
    redoStack = [];
  }

  // The remaining declarations are appended below; the returned public API is declared
  // after all of them so every helper is inside this closure.
```

Continue the same module with these exact behaviors:

```javascript
  function pushHistory() {
    undoStack.push(snapshot(model));
    if (undoStack.length > 100) undoStack.shift();
    redoStack = [];
  }

  function setModel(next, { record = false } = {}) {
    if (record) pushHistory();
    model = normalizeCutModel(next, durationMs);
    paint();
  }

  function paint() {
    const removed = deletionRanges(model, durationMs);
    const kept = retainedRanges(model, durationMs);
    const deletedMs = removed.reduce((sum, range) => sum + range.endMs - range.startMs, 0);
    const keepMs = kept.reduce((sum, range) => sum + range.endMs - range.startMs, 0);
    statsNode.replaceChildren(
      stat("原始时长", fmtClock(durationMs)),
      stat("待删除时长", fmtClock(deletedMs)),
      stat("裁剪后时长", fmtClock(keepMs)),
    );
    playBtn.disabled = busy;
    cutBtn.disabled = busy;
    undoBtn.disabled = busy || !undoStack.length;
    redoBtn.disabled = busy || !redoStack.length;
    resetBtn.disabled = busy;
    discardBtn.disabled = busy;
    zoom.disabled = busy;
    formatWav.disabled = busy;
    formatMp3.disabled = busy;
    confirmBtn.disabled = busy || keepMs < MIN_KEEP_MS;
    confirmBtn.textContent = busy ? "正在生成…" : "确认并生成工程";
    const estimated = estimateEncodedBytes(
      keepMs, format, mp3BitrateKbps,
    );
    formatWav.textContent = "WAV · 默认 · 无损 · 约 " + fmtSize(
      estimateEncodedBytes(keepMs, "wav"),
    );
    formatMp3.textContent = "MP3 · " + mp3BitrateKbps + " kbps · 约 " + fmtSize(estimated);
    formatWav.setAttribute("aria-pressed", String(format === "wav"));
    formatMp3.setAttribute("aria-pressed", String(format === "mp3"));
    paintCutOverlay(removed);
    paintCutList();
    errorNode.textContent = error;
  }
```

Append the remaining closure body exactly:

```javascript
  function handleBounds(kind, index) {
    const previous = index > 0 ? model.middleCuts[index - 1].endMs : model.headCutMs;
    const next = index < model.middleCuts.length - 1
      ? model.middleCuts[index + 1].startMs
      : model.tailCutMs;
    if (kind === "head") {
      return { min: 0, max: model.middleCuts[0]?.startMs ?? model.tailCutMs };
    }
    if (kind === "tail") {
      return {
        min: model.middleCuts[model.middleCuts.length - 1]?.endMs ?? model.headCutMs,
        max: durationMs,
      };
    }
    if (kind === "middle-start") return { min: previous, max: model.middleCuts[index].endMs };
    return { min: model.middleCuts[index].startMs, max: next };
  }

  function timeFromPointer(event) {
    const box = overlay.getBoundingClientRect();
    if (!box.width) return 0;
    const x = Math.max(0, Math.min(box.width, event.clientX - box.left));
    return Math.round(x / box.width * durationMs);
  }

  wavesurfer.on("click", () => {
    // wavesurfer 已经按点击位置完成 seek；这里只补“点击即试听”。
    void wavesurfer.play();
  });
  wavesurfer.on("finish", () => {
    playBtn.textContent = "▶ 原音试听";
  });
  wavesurfer.on("error", (err) => {
    setError("波形加载失败，录音草稿仍保留：" + String((err && err.message) || err));
  });

  cutBtn.addEventListener("click", () => {
    const at = Math.round((wavesurfer.getCurrentTime() || 0) * 1000);
    if (at <= model.headCutMs || at >= model.tailCutMs) {
      setError("请先把播放位置放到尚未删除的中间区域，再点“从此处切割”。");
      return;
    }
    setError("");
    const id = "cut-" + (++cutSeq);
    setModel({
      ...model,
      middleCuts: [...model.middleCuts, { id, startMs: at, endMs: at }],
    }, { record: true });
  });

  confirmBtn.addEventListener("click", async () => {
    const kept = retainedRanges(model, durationMs);
    const keepMs = kept.reduce((sum, range) => sum + range.endMs - range.startMs, 0);
    if (keepMs < MIN_KEEP_MS || busy) return;
    busy = true;
    error = "";
    paint();
    try {
      await onConfirm({
        model: snapshot(model),
        format,
        mp3BitrateKbps,
      });
    } catch (err) {
      error = String((err && err.message) || err);
      setError("生成失败，录音草稿仍保留：" + error);
    } finally {
      if (!disposed) {
        busy = false;
        paint();
      }
    }
  });

  return { open, close, dispose, setBusy, setError };
}
```

- [ ] **Step 4: Add editor CSS**

Add to `web/css/style.css`:

```css
.record-editor { display: flex; flex-direction: column; gap: 12px; }
.record-editor-wave-shell {
  overflow-x: auto; border: 1px solid var(--wash-accent-line); border-radius: 10px;
  background: rgba(37, 99, 235, .13);
}
.record-editor-canvas { min-width: 100%; }
.record-editor-wave {
  position: relative; min-width: 100%;
  background: linear-gradient(180deg, rgba(37, 99, 235, .16), rgba(37, 99, 235, .08));
}
.record-editor-overlay {
  position: absolute; inset: 0; pointer-events: none; z-index: 5;
}
.record-cut-zone {
  position: absolute; top: 0; bottom: 0; background: rgba(220, 38, 38, .34);
  border-inline: 2px solid var(--bad); pointer-events: none;
}
.record-cut-handle {
  position: absolute; top: 50%; width: 12px; height: 34px; transform: translate(-50%, -50%);
  border: 1px solid rgba(0,0,0,.25); border-radius: 4px; background: var(--bad);
  pointer-events: auto; touch-action: none; cursor: ew-resize; z-index: 6;
}
.record-editor-toolbar,
.record-editor-columns,
.record-editor-stats,
.record-editor-cut-row {
  display: flex; align-items: center; gap: 8px;
}
.record-editor-toolbar { flex-wrap: wrap; }
.record-zoom-label { margin-left: auto; display: flex; align-items: center; gap: 8px; }
.record-editor-stats > * { flex: 1; }
.record-editor-columns { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(220px, .8fr); }
.record-format-option {
  display: block; width: 100%; margin-top: 7px; padding: 10px; text-align: left;
  border: 1px solid var(--line); border-radius: 8px; background: var(--panel-2); color: var(--text);
}
.record-format-option.on { border-color: var(--accent); background: var(--wash-accent); }
.record-editor-error { color: var(--bad); min-height: 20px; }
.record-editor-cuts { margin-top: 8px; }
@media (max-width: 720px) {
  .record-editor-columns { grid-template-columns: 1fr; }
  .record-editor-stats { flex-direction: column; align-items: stretch; }
  .record-zoom-label { margin-left: 0; width: 100%; }
  .record-editor-mask { padding: 0; }
  .record-editor-modal {
    width: 100%; height: 100dvh; max-height: none; border-radius: 0;
    padding: 14px; display: flex; flex-direction: column; overflow: hidden;
  }
  .record-editor-modal > .record-editor {
    flex: 1; min-height: 0; overflow-y: auto; overscroll-behavior: contain;
  }
  .record-editor-modal > .modal-footer {
    position: sticky; bottom: -14px; margin: 12px -14px -14px;
    padding: 12px 14px calc(12px + env(safe-area-inset-bottom));
    background: var(--panel); border-top: 1px solid var(--line);
  }
}
```

- [ ] **Step 5: Run syntax and contract tests**

Run:

```bash
node --check --input-type=module < web/js/record-editor.js
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_editor_has_required_controls_and_original_audio_only \
  tests/test_recording_workbench.py::test_editor_never_creates_project_by_itself \
  tests/test_frontend_flow.py::test_js_syntax_with_node -q
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add web/js/record-editor.js web/css/style.css tests/test_recording_workbench.py
git commit -m "feat: add post-recording trim editor"
```

---

### Task 7: 接入草稿恢复、裁剪保存与格式上传

**Files:**

- Modify: `web/js/record.js`
- Modify: `web/record.html`
- Modify: `tests/test_recording_workbench.py`
- Modify: `tests/test_frontend_flow.py:307-334,562-606`

**Interfaces:**

- Consumes: `openRecordingEditor({name, durationMs, sourceBlob, mp3BitrateKbps,
  onConfirm, onDiscard, onClose})`.
- Consumes: `buildWavBlob`, `sliceChunksByRanges`, `retainedRanges`.
- Produces: `showSavePanel()` opens or reopens the trim editor without creating a project.
- Produces: `save(result)` where `result` contains `model`, `format`, `mp3BitrateKbps`.

- [ ] **Step 1: Write failing integration contracts**

Append to `tests/test_recording_workbench.py`:

```python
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
```

- [ ] **Step 2: Run and verify failure**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py::test_record_flow_uses_trim_editor_before_creating_project \
  tests/test_recording_workbench.py::test_save_sends_selected_format_and_keeps_draft_on_failure \
  tests/test_recording_workbench.py::test_recovery_enters_trim_editor_before_save -q
```

Expected: FAIL.

- [ ] **Step 3: Import modules and keep editor state**

At the top of `web/js/record.js`:

```javascript
import { openRecordingEditor } from "/js/record-editor.js";
import {
  buildWavBlob,
  retainedRanges,
  sliceChunksByRanges,
} from "/js/record-trim.js";
```

Add to `S`:

```javascript
  editor: null,
  editorChunks: [],
  mp3BitrateKbps: 64,
```

- [ ] **Step 4: Replace the save panel with editor loading**

Replace the existing `showSavePanel()` with:

```javascript
async function showSavePanel() {
  if (S.tailGuard) { clearTimeout(S.tailGuard); S.tailGuard = null; }
  stopReconnect();
  await flushPending();
  setPhase("stopped");
  if (!S.editorChunks.length) {
    S.editorChunks = [
      ...await loadChunks(S.sessionId),
      ...S.pending,
      ...S.chunks,
    ];
  }
  if (!S.editorChunks.length) {
    S.err = "录音分块读取失败：没有可保存的音频";
    setPhase("stopped");
    return;
  }
  S.captured = S.editorChunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const durationMs = Math.round(S.captured / TARGET_RATE * 1000);
  if (durationMs < 1000) {
    S.err = "这段录音不到 1 秒，无法创建工程。";
    setPhase("stopped");
    return;
  }
  try {
    const settings = await VS.settings();
    const value = Number(settings.tunable?.mp3_bitrate_kbps || 64);
    S.mp3BitrateKbps = [32, 64, 96, 128].includes(value) ? value : 64;
  } catch (e) {
    S.mp3BitrateKbps = 64;
  }
  try {
    if (!S.editor) {
      const sourceBlob = buildWavBlob(S.editorChunks);
      S.editor = openRecordingEditor({
        name: defaultName(),
        durationMs,
        sourceBlob,
        mp3BitrateKbps: S.mp3BitrateKbps,
        onConfirm: save,
        onDiscard: async () => {
          await reset();
          toast("已丢弃这段录音", "info");
        },
        onClose: () => {
          byId("save-panel").classList.remove("hidden");
          byId("save-hint").textContent =
            "录音草稿仍在浏览器中。继续听剪不会重复创建工程。";
        },
      });
    }
    S.editor.open();
  } catch (e) {
    S.editor = null;
    S.err = "听剪编辑器加载失败，录音草稿仍在浏览器里：" +
      String((e && e.message) || e);
    setPhase("stopped");
    byId("save-panel").classList.remove("hidden");
    byId("save-hint").textContent = "可点“继续听剪”重试；草稿不会被删除。";
    toastError(new Error(S.err));
    return;
  }
  byId("live-panel").classList.add("hidden");
  byId("rec-status").textContent =
    "录音已结束。请试听、裁剪并确认格式；确认前不会创建工程。";
}
```

Wire the continuous-edit and discard buttons in `wire()`:

```javascript
byId("btn-review").addEventListener("click", () => {
  if (S.editor) S.editor.open();
  else void showSavePanel();
});
byId("btn-discard-recording").addEventListener("click", () => {
  if (!window.confirm("丢弃这段录音？本地录音草稿会被删除。")) return;
  void reset().then(() => toast("已丢弃这段录音", "info"));
});
```

Delete the three old direct handlers for `btn-discard`, `btn-cancel-save`, and `btn-save`,
then remove the corresponding hidden legacy controls from `web/record.html`. Use
`btn-discard-recording` consistently.

In `setPhase()`, replace the old save/discard button references with:

```javascript
  const stopped = phase === "stopped";
  byId("btn-review").disabled = !stopped;
  byId("btn-discard-recording").disabled = !stopped;
```

Remove the now-unused `S.panelShown` field, `liveIncomplete()` helper, and old `buildWav()`
helper after the new `showSavePanel()` and `save(result)` paths are in place.

- [ ] **Step 5: Implement trimmed save**

Replace `async function save()` with:

```javascript
async function save(result) {
  if (!S.captured) throw new Error("没有录到音频");
  const keep = retainedRanges(result.model, Math.round(S.captured / TARGET_RATE * 1000));
  const chunks = sliceChunksByRanges(S.editorChunks, keep, TARGET_RATE);
  if (!chunks.length) throw new Error("裁剪后没有可保存的音频");
  const keptMs = keep.reduce((sum, range) => sum + range.endMs - range.startMs, 0);
  if (keptMs < 1000) throw new Error("裁剪后不足 1 秒，无法创建工程");

  setPhase("saving");
  const name = defaultName();
  try {
    await flushPending();
    let pid = S.savePid || S.pid;
    if (!pid) {
      const r = await VS.createEmptyProject({ name });
      pid = r.project.id;
      S.savePid = pid;
      await saveSession({ savePid: pid, pid }).catch(() => {});
    }

    const wav = buildWavBlob(chunks);
    const fd = new FormData();
    fd.append("file", new File([wav], name + ".wav", { type: "audio/wav" }));
    fd.append("storage_format", result.format);
    fd.append("mp3_bitrate_kbps", String(result.mp3BitrateKbps));

    const note = byId("save-hint");
    note.textContent = "正在把确认后的录音上传到本机工程… 0%";
    await VS.importAudio(pid, fd, {
      timeoutMs: Math.max(
        120_000,
        Math.ceil(wav.size / (256 * 1024)) * 1000,
      ),
      onProgress: ({ ratio, loaded, total }) => {
        note.textContent = "正在把确认后的录音上传到本机工程… " +
          (ratio === null ? fmtSize(loaded)
            : Math.round(ratio * 100) + "%（" + fmtSize(loaded) + " / " + fmtSize(total) + "）");
      },
    });
    await clearSession().catch(() => {});
    S.editor?.dispose();
    S.editor = null;
    toast("已保存，正在排队处理", "ok");
    location.href = "/project.html?id=" + encodeURIComponent(pid);
  } catch (e) {
    S.editor?.setError(
      S.savePid
        ? "保存未完成，工程已创建；录音草稿仍在浏览器里。可原地重试，不会重复建工程。"
        : "保存未完成；录音草稿仍在浏览器里，可原地重试。",
    );
    setPhase("stopped");
    throw e;
  }
}
```

The `setPhase("saving")` label must say “正在保存确认后的录音…”, not “正在保存成工程…”
before the empty project exists.

```javascript
HINT.saving = "正在保存确认后的录音…";
```

- [ ] **Step 6: Update recovery and reset**

In `restorePendingSession()` after loading chunks and setting `S.captured`:

```javascript
    S.editorChunks = chunks;
    S.editor = null;
    S.phase = "stopped";
    setPhase("stopped");
    byId("save-panel").classList.remove("hidden");
    byId("save-hint").textContent =
      "检测到一段未保存录音。先听剪确认，之后才会创建工程。";
    void showSavePanel();
```

Delete the remaining old `const when = ...`, `btn-save.disabled`, `save-hint`, and
`rec-target` assignments in that function. `showSavePanel()` now owns the post-recovery copy
and opens the editor without creating a project.

In `reset()` add cleanup:

```javascript
  S.editor?.dispose();
  S.editor = null;
  S.editorChunks = [];
  S.liveIntent = false;
  S.liveStatus = "off";
```

Update `beforeunload` so `stopped` and `saving` are protected whenever `S.captured > 0`:

```javascript
  if (S.captured > 0 && (
    S.phase === "recording" || S.phase === "paused" || S.phase === "stopping"
    || S.phase === "stopped" || S.phase === "saving"
  )) {
    e.preventDefault();
    e.returnValue = "";
  }
```

- [ ] **Step 7: Update old static tests**

In `tests/test_frontend_flow.py`, replace assertions that expect the old `btn-save` direct flow:

```python
    assert 'byId("btn-review").addEventListener("click"' in record
    assert 'byId("btn-discard-recording").addEventListener("click"' in record
    assert "S.editor = openRecordingEditor({" in record
```

In `test_record_target_chunk_recovery_and_save_retry_contract`, change the two body
extractions and preserve the `savePid` reuse assertions:

```python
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
```

- [ ] **Step 8: Run focused frontend tests**

Run:

```bash
.venv/bin/python -m pytest \
  tests/test_recording_workbench.py \
  tests/test_frontend_flow.py \
  tests/test_api_smoke.py::test_empty_project_import_audio_can_store_mp3 -q
for f in web/js/record.js web/js/record-trim.js web/js/record-editor.js; do
  node --check --input-type=module < "${f}"
done
```

Expected: PASS.

- [ ] **Step 9: Commit**

```bash
git add web/js/record.js web/record.html tests/test_recording_workbench.py tests/test_frontend_flow.py
git commit -m "feat: require trim confirmation before project creation"
```

---

### Task 8: 文档、全量门禁、发版与运行验收

**Files:**

- Modify: `README.md`
- Modify: `COMMANDS.md`
- Modify: `docs/09-AI接管手册.md`
- Modify through release only: `src/__init__.py`, `pyproject.toml`, `uv.lock`, `CHANGELOG.md`

**Interfaces:**

- User-facing docs explain default recording-only mode, realtime switch, device selection,
  post-record trim, WAV/MP3 and bitrate setting.

- [ ] **Step 1: Update user and takeover docs**

`README.md` must state:

```markdown
- 录制页默认只录音，不连接实时转写；需要预览文字时可手动开启。
- 实时转写断线、鉴权失败或服务异常不会停止录音。
- 点击“结束”后先进入原音试听与裁剪；确认后才创建工程并执行文件转写。
- 工程音频默认 WAV，也可选择 MP3；MP3 码率在设置页选择 32/64/96/128 kbps。
```

`COMMANDS.md` must add the focused checks:

```bash
.venv/bin/python -m pytest tests/test_recording_workbench.py -q
node --test tests/js/record_trim.test.mjs
```

`docs/09-AI接管手册.md` must add `record-trim.js` and `record-editor.js` to the frontend
module map and document that `record.js` owns capture/persistence while the editor owns
waveform interaction only.

- [ ] **Step 2: Run the full local gate**

Run:

```bash
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m mypy src
for f in web/js/*.js; do node --check --input-type=module < "${f}"; done
.venv/bin/python scripts/check_no_secrets.py
.venv/bin/python -m pytest -q
```

Expected: all commands exit 0; pytest has no failures.

- [ ] **Step 3: Inspect the final diff**

Run:

```bash
git status --short
git diff --check
git diff --stat HEAD
```

Expected: only planned files changed, no credential material, no whitespace errors.

- [ ] **Step 4: Release**

Run:

```bash
./release.sh minor "录制页新增设备选择、可选实时转写，结束确认听剪后才创建 WAV/MP3 工程"
```

Expected: gate passes, version increments from `0.22.x` to a new minor version,
`CHANGELOG.md` is appended, commit/tag are pushed, GitHub Release exists.

- [ ] **Step 5: Restart and verify**

Run:

```bash
./stop.sh && ./preview.sh
curl -sS http://127.0.0.1:8787/api/health
```

Expected: service healthy and `version` equals `src/__init__.py`.

- [ ] **Step 6: Browser acceptance**

Verify all of the following in a real browser:

1. First visit shows “系统默认麦克风”; “检测设备” requests permission and fills device names.
2. A selected USB microphone is used; control is locked during recording.
3. Default recording creates no `/ws/realtime` request and shows no streaming cost.
4. Turning live transcription on starts a connection; turning it off stops it without stopping recording.
5. Simulated WebSocket failure shows a warning while timer and level continue.
6. Clicking “结束” opens the trim dialog; no waveform exists before that action.
7. Original audio can be auditioned inside red zones.
8. Start/end handles and multiple middle cuts cannot cross; durations update immediately.
9. WAV and all four MP3 rates produce the correct extension, size and playable project audio.
10. Closing/reopening the dialog preserves the draft; refresh recovery also reopens the dialog.
11. Desktop, 394px, light and dark themes have no page-level horizontal overflow.
12. Upload/transcode failure keeps draft and reuses the same empty project on retry.

- [ ] **Step 7: Commit any acceptance-only documentation correction**

If browser acceptance reveals stale docs or copy, fix only those files and commit:

```bash
git add README.md COMMANDS.md docs/09-AI接管手册.md
git commit -m "docs: clarify recording workbench acceptance"
```

Do not start another release for a documentation-only correction unless user-facing runtime
behavior changed.
