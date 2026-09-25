/**
 * record.js —— 麦克风实时转写（S8b / 《06》T-179+T-180）。
 *
 * 数据链路：getUserMedia → AudioWorklet（每 200ms 一块 Float32）→ 主线程转 16k/16bit/单声道
 * 裸 PCM → 同源 WebSocket /ws/realtime 上行 → 云端逐帧回文字 → 这里上屏。
 *
 * 三条产品约定（与库里其它页面一致的口径）：
 *   1) **实时只出字、不出说话人名** —— 认名要等保存成工程后的声纹比对；文案里说清楚，
 *      免得用户以为「它认得我」；
 *   2) **本地始终留一份 WAV**：云端断了、鉴权没过、用户中途暂停，录到的音频都不丢，
 *      随时能「保存为工程」补走 8 阶段流水线；
 *   3) 费用按**说出的话**算（暂停不计），1.0 元/小时；T-190 起默认收起（设置页可打开），
 *      不再让金额一直占着屏幕。
 *
 * 为什么不用 MediaRecorder：它输出的是压缩容器（webm/ogg），而流式识别要的是裸 PCM，
 * 转码反而多一道失真；AudioWorklet 直接拿原始采样，最干净。
 */
"use strict";

import { VS, costVisible, toast, toastError, fmtClock, initChrome, qs } from "/js/api.js";

const TARGET_RATE = 16000;               // 流式识别只认 16k/16bit/单声道
const FRAME_MS = 200;                    // 与后端 realtime_client.FRAME_MS 同口径
const PRICE_YUAN_PER_HOUR = 1.0;
const TAIL_MAX_MS = 12000;               // 收尾等待上限（超过就按已收到的结果走）

const byId = (id) => document.getElementById(id);

const S = {
  phase: "idle",        // idle | starting | recording | paused | stopping | stopped | saving
  pid: qs("id") || "",  // 带 ?id= 进来 = 存进那个空工程；空 = 保存时新建工程
  ws: null,
  ctx: null,
  node: null,
  stream: null,
  workletUrl: "",
  chunks: [],           // Int16Array 片段（本地 WAV 用，只增不减）
  captured: 0,          // 已采集样本数（16k 口径，计时与费用都用它）
  sentMs: 0,            // 服务端回话里的上行时长（收尾后以它为准）
  metered: false,       // 本次是否真的把音频送上了云端（决定「费用」那一行怎么显示）
  baseText: "",         // 暂停/断线前的文字（新会话的文本接在它后面）
  text: "",             // 本会话的整段文字
  definite: "",         // 本会话已定型部分
  level: 0,             // 麦克风电平（0~1，指数衰减）
  err: "",
  panelShown: false,
  timer: null,
  tailGuard: null,
};

// ---------------- 视图 ----------------

const HINT = {
  idle: "点「开始录制」，浏览器会请求麦克风权限。录音只在你说话时上行，本地同时留一份，随时可中止。",
  starting: "正在连接语音服务…",
  recording: "正在录制：说慢一点、离麦克风近一点。灰色文字是还没定型的部分。",
  paused: "已暂停（这期间不产生费用）。点「继续」接着录，前后文字会自动接上。",
  stopping: "正在收尾：等云端把最后一句定型，最多等 12 秒。",
  stopped: "录制已结束。下面选「保存为工程」或「丢弃」。",
  saving: "正在保存成工程…",
};

function setPhase(phase) {
  S.phase = phase;
  const rec = phase === "recording";
  const paused = phase === "paused";
  byId("btn-start").disabled = phase !== "idle";
  byId("btn-pause").disabled = !(rec || paused);
  byId("btn-pause").textContent = paused ? "▶ 继续" : "⏸ 暂停";
  byId("btn-stop").disabled = !(rec || paused);
  byId("btn-discard").disabled = !(rec || paused);
  const busy = phase === "saving";
  byId("btn-save").disabled = busy;
  byId("btn-cancel-save").disabled = busy;
  byId("rec-status").textContent = S.err ? S.err : HINT[phase] || "";
  byId("rec-status").style.color = S.err ? "var(--bad)" : "";
  render();
}

function render() {
  byId("rec-timer").textContent = fmtClock(Math.round(S.captured / TARGET_RATE * 1000));
  // 没连上云端（纯本地录制）时不能显示费用：那会儿一个字节都没上行，显示钱会吓人也不实。
  const costEl = byId("rec-cost");
  if (!costVisible()) {
    // T-190：默认不显示金额（用户反馈总是显示意义不大）；录制中干脆留白，避免误以为在计费
    costEl.textContent = S.phase === "idle" ? "费用显示已关闭（设置页可打开）" : "";
  } else if (!S.metered) {
    costEl.textContent = S.phase === "idle"
      ? "实时转写按 " + PRICE_YUAN_PER_HOUR.toFixed(1) + " 元/小时计（暂停不计费）"
      : "本次未上行云端，无实时转写费用";
  } else {
    const min = S.captured / TARGET_RATE / 60;
    const yuan = S.sentMs ? S.sentMs / 3600000 * PRICE_YUAN_PER_HOUR
                          : min / 60 * PRICE_YUAN_PER_HOUR;
    costEl.textContent = "已产生费用 " + yuan.toFixed(3) + " 元";
  }
  byId("rec-level").style.width = Math.round(Math.min(1, S.level) * 100) + "%";

  const full = (S.baseText + S.text).trim();
  const fixed = (S.baseText + S.definite).trim();
  const live = byId("live-text");
  if (!full) {
    live.replaceChildren(elSpan("（还没有文字）", "muted"));
    return;
  }
  const nodes = [elSpan(fixed, "")];
  if (full.length > fixed.length) nodes.push(elSpan(full.slice(fixed.length), "muted"));
  live.replaceChildren(...nodes);
}

function elSpan(text, cls) {
  const s = document.createElement("span");
  s.textContent = text;
  if (cls) s.className = cls;
  return s;
}

// ---------------- 上行链路 ----------------

function wsUrl() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const tail = S.pid ? "?project_id=" + encodeURIComponent(S.pid) : "";
  return proto + "//" + location.host + "/ws/realtime" + tail;
}

/** 建连并等 ready 帧。失败一律 reject(Error)，由调用方决定是否降级成「只录不上行」。 */
function openWs() {
  return new Promise((resolve, reject) => {
    let ws;
    try {
      ws = new WebSocket(wsUrl());
    } catch (e) {
      reject(new Error("无法建立实时连接：" + String(e && e.message || e)));
      return;
    }
    ws.binaryType = "arraybuffer";
    let settled = false;
    const guard = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { ws.close(); } catch (e) { /* 已断开 */ }
      reject(new Error("连接语音服务超时（检查网络，或先看看设置页的凭据状态）"));
    }, TAIL_MAX_MS);

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (!settled) {
        if (msg.type === "ready") {
          settled = true;
          clearTimeout(guard);
          S.ws = ws;
          resolve(msg);
          return;
        }
        if (msg.type === "error") {
          settled = true;
          clearTimeout(guard);
          try { ws.close(); } catch (e) { /* 已断开 */ }
          reject(new Error(msg.message || "实时转写不可用"));
          return;
        }
        return;
      }
      onFrame(msg);
    };
    ws.onerror = () => { /* 具体原因由 onclose/错误帧给出，这里不重复报 */ };
    ws.onclose = () => {
      if (!settled) {
        settled = true;
        clearTimeout(guard);
        reject(new Error("实时连接被拒绝（多半是这把 API Key 没开通流式识别）"));
        return;
      }
      S.ws = null;
      onWsClosed();
    };
  });
}

function onFrame(msg) {
  if (msg.type === "partial" || msg.type === "final") {
    S.text = msg.text || "";
    S.definite = msg.definite_text || "";
    render();
    return;
  }
  if (msg.type === "error") {
    S.err = (msg.message || "实时转写中断") + "（已录到的音频还在本地，可以保存成工程）";
    return;
  }
  if (msg.type === "closed") {
    if (typeof msg.sent_ms === "number") S.sentMs = msg.sent_ms;
    if (S.phase === "stopping") showSavePanel();
  }
}

function onWsClosed() {
  // 正常收尾（我们自己发了 stop）走 showSavePanel；其余都是异常中断 —— 音频不丢，照样能存。
  if (S.phase === "stopping" || S.phase === "stopped" || S.phase === "saving") return;
  // 「暂停」也是我们主动关的连接：不当异常，否则一点暂停就跳保存面板还报「连接已断开」。
  if (S.phase === "paused") return;
  if (S.phase === "idle") return;
  if (!S.err) S.err = "实时连接已断开（已录到的音频还在本地，可以保存成工程）";
  S.baseText = S.baseText + S.text;
  S.text = "";
  S.definite = "";
  stopCapture();
  showSavePanel();
}

function sendPcm(int16) {
  const ws = S.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  try {
    ws.send(int16.buffer);
  } catch (e) {
    /* 发送失败由 onclose 统一处理 */
  }
}

// ---------------- 采集 ----------------

async function startCapture() {
  S.stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  // 直接向浏览器要 16k：由浏览器做重采样（自带抗混叠滤波），比 JS 里朴素抽取干净得多
  S.ctx = new AudioContext({ sampleRate: TARGET_RATE });
  const srcText = byId("worklet-src").textContent;
  S.workletUrl = URL.createObjectURL(new Blob([srcText], { type: "application/javascript" }));
  await S.ctx.audioWorklet.addModule(S.workletUrl);
  const node = new AudioWorkletNode(S.ctx, "vs-recorder", {
    numberOfInputs: 1, numberOfOutputs: 0,
    processorOptions: { frameMs: FRAME_MS },
  });
  node.port.onmessage = (ev) => onAudio(ev.data.pcm, ev.data.peak);
  S.node = node;
  const source = S.ctx.createMediaStreamSource(S.stream);
  source.connect(node);
  if (S.ctx.state === "suspended") await S.ctx.resume();
}

function onAudio(f32, peak) {
  if (S.phase !== "recording") return;
  const rate = S.ctx ? S.ctx.sampleRate : TARGET_RATE;
  const pcm = toInt16(rate === TARGET_RATE ? f32 : resample(f32, rate));
  if (!pcm.length) return;
  S.chunks.push(pcm);
  S.captured += pcm.length;
  S.level = Math.max(peak || 0, S.level * 0.8);
  sendPcm(pcm);
  render();
}

/** 线性重采样（仅在浏览器没听 `sampleRate: 16000` 时兜底；正常路径用不到）。 */
function resample(input, srcRate) {
  const ratio = srcRate / TARGET_RATE;
  const outLen = Math.floor(input.length / ratio);
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const i0 = Math.floor(pos);
    const i1 = Math.min(i0 + 1, input.length - 1);
    const frac = pos - i0;
    out[i] = input[i0] * (1 - frac) + input[i1] * frac;
  }
  return out;
}

function toInt16(f32) {
  const out = new Int16Array(f32.length);
  for (let i = 0; i < f32.length; i++) {
    const v = Math.max(-1, Math.min(1, f32[i]));
    out[i] = Math.round(v < 0 ? v * 0x8000 : v * 0x7fff);
  }
  return out;
}

function stopCapture() {
  if (S.timer) { clearInterval(S.timer); S.timer = null; }
  if (S.node) { try { S.node.port.onmessage = null; S.node.disconnect(); } catch (e) { /* 已断开 */ } S.node = null; }
  if (S.ctx) { try { S.ctx.close(); } catch (e) { /* 已关闭 */ } S.ctx = null; }
  if (S.stream) { S.stream.getTracks().forEach((t) => t.stop()); S.stream = null; }
  if (S.workletUrl) { URL.revokeObjectURL(S.workletUrl); S.workletUrl = ""; }
}

// ---------------- 交互 ----------------

async function begin() {
  if (!window.isSecureContext) {
    // 注意：本句不能出现带协议头的地址，否则前端「零外部引用」门禁会拦（同源口径见 api.js）
    toast("浏览器只在 localhost 或 https 页面下放行麦克风；请从本机 localhost 打开，别用 IP 直连", "error", 6000);
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("这个浏览器不支持麦克风采集，请换 Chrome / Edge / Safari", "error", 6000);
    return;
  }
  S.err = "";
  S.panelShown = false;
  byId("save-panel").classList.add("hidden");
  setPhase("starting");
  try {
    await startCapture();
  } catch (e) {
    stopCapture();
    S.err = "拿不到麦克风权限：" + String((e && e.message) || e);
    setPhase("idle");
    toastError(new Error(S.err));
    return;
  }
  try {
    await openWs();
    S.metered = true;
  } catch (e) {
    // 上行走不通也要能录：本地照收，保存成工程后由流水线转写（走 0.8 元/小时的文件转写）
    toast(String((e && e.message) || e) + "；已切换为「只本地录制」，保存后由流水线转写", "error", 8000);
    S.err = String((e && e.message) || e) + "（已改为纯本地录制，保存成工程后照样出逐字稿）";
  }
  S.phase = "recording";
  setPhase("recording");
  S.timer = setInterval(() => { S.level *= 0.55; render(); }, 250);
  toast(S.ws ? "开始录制" : "本地录制中（无实时文字）", "ok", 2200);
}

async function pauseOrResume() {
  if (S.phase === "recording") {
    // 暂停 = 停云端会话 + 停采集：暂停期间既不产生费用，也不会触发服务端「等包超时」
    S.baseText = S.baseText + S.text;
    S.text = "";
    S.definite = "";
    S.pid = S.pid; // 保留：继续录制仍写回同一个工程
    finishWs();
    stopCapture();
    setPhase("paused");
    render();
    return;
  }
  if (S.phase === "paused") {
    setPhase("starting");
    try {
      await startCapture();
      await openWs();
      S.metered = true;
    } catch (e) {
      toast(String((e && e.message) || e), "error", 6000);
      S.err = String((e && e.message) || e) + "（已录到的音频还在本地，可以保存成工程）";
      stopCapture();
      showSavePanel();
      return;
    }
    setPhase("recording");
    toast("继续录制", "ok", 1800);
  }
}

function finishWs() {
  const ws = S.ws;
  S.ws = null;
  if (!ws) return;
  try {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
    ws.close();
  } catch (e) {
    /* 已断开 */
  }
}

/** 用户点「结束」：停采集 → 让云端把最后一句定型 → 弹保存面板。 */
function stopRecording() {
  if (S.phase !== "recording" && S.phase !== "paused") return;
  const wasLive = !!S.ws;
  stopCapture();
  finishCaptureOnServer();
  setPhase("stopping");
  if (!wasLive) {
    showSavePanel();
    return;
  }
  S.tailGuard = setTimeout(() => {
    if (S.phase === "stopping") showSavePanel();
  }, TAIL_MAX_MS);
}

function finishCaptureOnServer() {
  const ws = S.ws;
  S.ws = null;
  if (!ws) return;
  try {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
    ws.close();
  } catch (e) {
    /* 已断开 */
  }
}

function showSavePanel() {
  if (S.panelShown) return;
  S.panelShown = true;
  if (S.tailGuard) { clearTimeout(S.tailGuard); S.tailGuard = null; }
  S.baseText = S.baseText + S.text;
  S.text = "";
  S.definite = "";
  setPhase("stopped");
  const sec = Math.round(S.captured / TARGET_RATE);
  const name = defaultName();
  byId("save-hint").textContent =
    "录到 " + fmtClock(sec * 1000) + " 声音，保存后自动排队：转写（0.8 元/小时）→ 声纹认名 → 复核。" +
    (S.err ? "　上行中断：" + S.err : "");
  byId("btn-save").disabled = sec < 1;
  if (sec < 1) byId("save-hint").textContent = "这段没录到声音（不到 1 秒），不值得建工程。";
  byId("save-panel").classList.remove("hidden");
  byId("rec-target").textContent = S.pid ? "保存目标：当前工程" : "保存为「" + name + "」";
}

function defaultName() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return "实时录制 " + d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
    " " + p(d.getHours()) + ":" + p(d.getMinutes());
}

/** 16k/16bit/单声道 WAV（44 字节头 + 数据）。Int16Array 视图按本机字节序写，都是小端。 */
function buildWav() {
  let total = 0;
  for (const c of S.chunks) total += c.length;
  const buf = new ArrayBuffer(44 + total * 2);
  const v = new DataView(buf);
  const ascii = (off, s) => { for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i)); };
  ascii(0, "RIFF"); v.setUint32(4, 36 + total * 2, true); ascii(8, "WAVE");
  ascii(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, TARGET_RATE, true); v.setUint32(28, TARGET_RATE * 2, true);
  v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  ascii(36, "data"); v.setUint32(40, total * 2, true);
  const pcm = new Int16Array(buf, 44);
  let off = 0;
  for (const c of S.chunks) { pcm.set(c, off); off += c.length; }
  return new Blob([buf], { type: "audio/wav" });
}

async function save() {
  if (!S.chunks.length) { toast("没有录到音频", "error"); return; }
  setPhase("saving");
  const name = defaultName();
  try {
    let pid = S.pid;
    if (!pid) {
      const r = await VS.createEmptyProject({ name });
      pid = r.project.id;
    }
    const fd = new FormData();
    fd.append("file", new File([buildWav()], name + ".wav", { type: "audio/wav" }));
    await VS.importAudio(pid, fd);
    toast("已保存，正在排队处理", "ok");
    location.href = "/project.html?id=" + encodeURIComponent(pid);
  } catch (e) {
    toastError(e);
    setPhase("stopped");
  }
}

function reset() {
  stopCapture();
  finishWs();
  S.chunks = [];
  S.captured = 0;
  S.sentMs = 0;
  S.metered = false;
  S.baseText = "";
  S.text = "";
  S.definite = "";
  S.level = 0;
  S.err = "";
  S.panelShown = false;
  byId("save-panel").classList.add("hidden");
  setPhase("idle");
}

function wire() {
  byId("btn-start").addEventListener("click", () => { void begin(); });
  byId("btn-pause").addEventListener("click", () => { void pauseOrResume(); });
  byId("btn-stop").addEventListener("click", stopRecording);
  byId("btn-discard").addEventListener("click", () => {
    if (!window.confirm("放弃这段录音？已经录到的内容会丢掉（云端已产生的费用不退）。")) return;
    reset();
    toast("已放弃这段录音", "info");
  });
  byId("btn-cancel-save").addEventListener("click", () => {
    if (!window.confirm("丢弃这段录音？已经录到的内容会丢掉。")) return;
    reset();
  });
  byId("btn-save").addEventListener("click", () => { void save(); });
  // 录到一半关页面 = 白录，拦一下（浏览器只允许弹自己的确认框）
  window.addEventListener("beforeunload", (e) => {
    if (S.phase === "recording" || S.phase === "paused" || S.phase === "stopping") {
      e.preventDefault();
      e.returnValue = "";
    }
  });
}

async function loadTarget() {
  if (!S.pid) return;
  try {
    const p = await VS.getProject(S.pid);
    if (p.project && p.project.source_kind === "empty") {
      byId("rec-target").textContent = "保存目标：空工程「" + p.project.name + "」";
    } else {
      byId("rec-target").textContent = "该工程已经有录音了，本次录制会另存为一个新工程。";
      S.pid = "";
    }
  } catch (e) {
    byId("rec-target").textContent = "工程不存在，本次录制会另存为一个新工程。";
    S.pid = "";
  }
}

wire();
setPhase("idle");
void initChrome();
void loadTarget();
