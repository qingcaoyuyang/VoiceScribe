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

  function onPointerDown(event) {
    const button = event.target.closest(".record-cut-handle");
    if (!button || busy) return;
    event.preventDefault();
    event.stopPropagation();
    dragState = {
      kind: button.dataset.handle,
      index: Number(button.dataset.index),
      before: snapshot(model),
      pointerId: event.pointerId,
    };
  }
  function onPointerMove(event) {
    if (!dragState || event.pointerId !== dragState.pointerId) return;
    event.preventDefault();
    applyHandleMove(timeFromPointer(event));
  }
  function onPointerUp(event) {
    if (!dragState || event.pointerId !== dragState.pointerId) return;
    if (JSON.stringify(dragState.before) !== JSON.stringify(model)) {
      undoStack.push(dragState.before);
      if (undoStack.length > 100) undoStack.shift();
      redoStack = [];
    }
    dragState = null;
    paint();
  }
  function onPointerCancel() {
    if (!dragState) return;
    dragState = null;
    paint();
  }
  overlay.addEventListener("pointerdown", onPointerDown);
  window.addEventListener("pointermove", onPointerMove);
  window.addEventListener("pointerup", onPointerUp);
  window.addEventListener("pointercancel", onPointerCancel);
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
    const shadowRoot = wrapper.getRootNode();
    wrapper.style.position = "relative";
    // 图层跟随 wavesurfer 的 wrapper，缩放和滚动后才能与波形共用坐标系。
    // wrapper 位于 Shadow DOM，因此交互样式必须一并注入。
    if (shadowRoot instanceof ShadowRoot) {
      shadowRoot.appendChild(el("style", {
        text: `
          .record-editor-overlay {
            position: absolute;
            inset: 0;
            z-index: 7;
            pointer-events: none;
          }
          .record-cut-zone {
            position: absolute;
            top: 0;
            bottom: 0;
            background: rgba(220, 38, 38, .34);
            border-inline: 2px solid #dc2626;
            pointer-events: none;
          }
          .record-cut-handle {
            position: absolute;
            top: 50%;
            z-index: 8;
            width: 14px;
            height: 34px;
            transform: translate(-50%, -50%);
            border: 1px solid rgba(0, 0, 0, .25);
            border-radius: 4px;
            background: #dc2626;
            pointer-events: auto;
            touch-action: none;
            cursor: ew-resize;
          }
        `,
      }));
    }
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
    overlay.removeEventListener("pointerdown", onPointerDown);
    window.removeEventListener("pointermove", onPointerMove);
    window.removeEventListener("pointerup", onPointerUp);
    window.removeEventListener("pointercancel", onPointerCancel);
    try {
      wavesurfer.destroy();
    } catch (err) {
      console.warn("释放波形编辑器失败", err);
    }
    URL.revokeObjectURL(objectUrl);
    undoStack = [];
    redoStack = [];
  }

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
    formatWav.textContent = "WAV · 默认 · 无损 · 约 " + fmtSize(
      estimateEncodedBytes(keepMs, "wav"),
    );
    formatMp3.textContent = "MP3 · " + mp3BitrateKbps + " kbps · 约 " + fmtSize(
      estimateEncodedBytes(keepMs, "mp3", mp3BitrateKbps),
    );
    formatWav.setAttribute("aria-pressed", String(format === "wav"));
    formatMp3.setAttribute("aria-pressed", String(format === "mp3"));
    paintCutOverlay(removed);
    paintCutList();
    errorNode.textContent = error;
  }

  wavesurfer.on("click", () => {
    // wavesurfer 已按点击位置完成 seek；这里只补“点击即试听”。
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
    const insideDeleted = deletionRanges(model, durationMs)
      .some((range) => at >= range.startMs && at <= range.endMs);
    if (at <= model.headCutMs || at >= model.tailCutMs || insideDeleted) {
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
