/**
 * record.js —— 新建会议录音工作台（设备选择 / 可选实时转写 / 结束听剪）。
 *
 * 数据链路：getUserMedia → AudioWorklet（每 200ms 一块 Float32）→ 主线程转 16k/16bit/单声道
 * 裸 PCM → IndexedDB 分块持久化；只有用户开启实时转写时，同一份 PCM 才旁路上行到
 * 同源 WebSocket /ws/realtime。录音结束并完成听剪确认后，才生成工程。
 *
 * 四条产品约定（与库里其它页面一致的口径）：
 *   1) **实时只出字、不出说话人名** —— 认名要等保存成工程后的声纹比对；文案里说清楚，
 *      免得用户以为「它认得我」；
 *   2) **本地始终保留录音草稿**：云端断了、鉴权没过、用户中途暂停，录到的音频都不丢；
 *      关闭听剪弹窗也不会创建或删除工程；
 *   3) 实时转写默认关闭；开启后按实际上行时长计费 1.0 元/小时（暂停不计），普通录音不上传；
 *   4) **T-214 录制韧性**：流式转写只是「顺带出字」的加速器，不是录音的前提。上行断了
 *      （等包超时 45000081、网络抖动、服务端繁忙）自动指数退避重连，**采集一秒都不停**；
 *      重连不成也不打断录音 —— 用户可以点「↻ 重试转写」，或直接结束，确认后由文件转写补齐。
 *
 * 为什么不用 MediaRecorder：它输出的是压缩容器（webm/ogg），而流式识别要的是裸 PCM，
 * 转码反而多一道失真；AudioWorklet 直接拿原始采样，最干净。
 */
"use strict";

import { VS, costVisible, toast, toastError, fmtClock, fmtSize, initChrome, qs } from "/js/api.js";
import { openRecordingEditor } from "/js/record-editor.js";
import {
  buildWavBlob,
  retainedRanges,
  sliceChunksByRanges,
} from "/js/record-trim.js";

const TARGET_RATE = 16000;               // 流式识别只认 16k/16bit/单声道
const FRAME_MS = 200;                    // 与后端 realtime_client.FRAME_MS 同口径
const PRICE_YUAN_PER_HOUR = 1.0;
const TAIL_MAX_MS = 12000;               // 收尾等待上限（超过就按已收到的结果走）
const DEVICE_KEY = "vs_record_device_id";

const byId = (id) => document.getElementById(id);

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
  try {
    return localStorage.getItem(DEVICE_KEY) || "";
  } catch (e) {
    return "";
  }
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

const S = {
  phase: "idle",        // idle | starting | recording | paused | stopping | stopped | saving
  pid: qs("id") || "",  // 带 ?id= 进来 = 存进那个空工程；空 = 保存时新建工程
  ws: null,
  ctx: null,
  node: null,
  stream: null,
  workletUrl: "",
  chunks: [],           // IndexedDB 不可用时的内存降级；正常情况下完整录音在 IndexedDB
  pending: [],          // 尚未确认写入 IndexedDB 的片段
  db: null,             // IndexedDB 句柄
  sessionId: "",        // 本次录音的持久化键（刷新/崩溃后可恢复）
  chunkSeq: 0,          // 下一个分块序号（每条分块独立存储）
  persistError: "",     // IndexedDB 不可用时的降级原因
  savePid: "",          // 已创建但尚未成功导入音频的工程 id（BUG-13）
  captured: 0,          // 已采集样本数（16k 口径，计时与费用都用它）
  sentMs: 0,            // 服务端回话里的上行时长（收尾后以它为准）
  metered: false,       // 本次是否真的把音频送上了云端（决定「费用」那一行怎么显示）
  baseText: "",         // 暂停/断线前的文字（新会话的文本接在它后面）
  text: "",             // 本会话的整段文字
  definite: "",         // 本会话已定型部分
  liveIntent: false,    // 用户是否希望实时转写；默认纯录音
  liveStatus: "off",    // off | connecting | active | reconnecting | failed
  level: 0,             // 麦克风电平（0~1，指数衰减）
  err: "",
  editor: null,
  editorChunks: [],
  mp3BitrateKbps: 64,
  timer: null,
  tailGuard: null,
};

const REC_DB = "voicescribe-recordings";
const REC_STORE = "sessions";
const CHUNK_STORE = "chunks";
const CHUNK_MEMORY_WARN = 32 * 1024 * 1024;   // 约 16 分钟；仅 IndexedDB 降级时提示

function recordingDbNeedsRepair(db) {
  if (!db.objectStoreNames.contains(REC_STORE) || !db.objectStoreNames.contains(CHUNK_STORE)) {
    return true;
  }
  try {
    const tx = db.transaction(CHUNK_STORE, "readonly");
    return !tx.objectStore(CHUNK_STORE).indexNames.contains("sessionId");
  } catch (e) {
    return true;
  }
}

function ensureRecordingStores(db, tx) {
  if (!db.objectStoreNames.contains(REC_STORE)) {
    db.createObjectStore(REC_STORE, { keyPath: "sessionId" });
  }
  let chunkStore;
  if (!db.objectStoreNames.contains(CHUNK_STORE)) {
    chunkStore = db.createObjectStore(CHUNK_STORE, { keyPath: "key" });
  } else {
    chunkStore = tx.objectStore(CHUNK_STORE);
  }
  if (!chunkStore.indexNames.contains("sessionId")) {
    chunkStore.createIndex("sessionId", "sessionId", { unique: false });
  }
  // v1 把全部分块塞在一个数组里；升级时拆成独立记录，避免旧会话继续触发 O(n²) 重写。
  const sessions = tx.objectStore(REC_STORE);
  sessions.openCursor().onsuccess = (ev) => {
    const cursor = ev.target.result;
    if (!cursor) return;
    const session = cursor.value;
    if (Array.isArray(session.chunks) && session.chunks.length) {
      session.chunks.forEach((pcm, seq) => {
        chunkStore.put({
          key: session.sessionId + ":" + String(seq).padStart(10, "0"),
          sessionId: session.sessionId,
          seq,
          pcm,
        });
      });
      session.chunkCount = session.chunks.length;
    }
    delete session.chunks;
    cursor.update(session);
    cursor.continue();
  };
}

function recordingDbErrorMessage(err) {
  const raw = String((err && err.message) || err || "未知错误");
  if (/object store was not found|NotFoundError/i.test(raw)) {
    return "浏览器暂时无法恢复本机录音缓存";
  }
  if (/blocked|占用|version/i.test(raw)) {
    return "本机录音缓存正被其他 VoiceScribe 页面占用";
  }
  return raw;
}

function closeRecordingDb() {
  if (!S.db) return;
  try { S.db.close(); } catch (e) { /* 已关闭 */ }
  S.db = null;
}

function showPersistenceFallback(err) {
  const host = byId("rec-persistence");
  if (!host) return;
  S.persistError = recordingDbErrorMessage(err);
  const title = document.createElement("b");
  title.textContent = "本次录音使用临时内存缓存。";
  const detail = document.createElement("span");
  detail.textContent = " " + S.persistError + "；录音不会中断，但完成前请不要刷新或关闭本页。";
  host.replaceChildren(title, detail);
  host.classList.remove("hidden");
}

function hidePersistenceFallback() {
  const host = byId("rec-persistence");
  if (!host) return;
  host.classList.add("hidden");
  host.replaceChildren();
}

function openRecordingDb() {
  return new Promise((resolve, reject) => {
    if (!window.indexedDB) {
      reject(new Error("浏览器不支持 IndexedDB"));
      return;
    }
    let settled = false;
    let repairAttempts = 0;
    const succeed = (db) => {
      if (settled) {
        db.close();
        return;
      }
      settled = true;
      resolve(db);
    };
    const fail = (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    };
    const open = (version) => {
      const req = version ? indexedDB.open(REC_DB, version) : indexedDB.open(REC_DB);
      req.onupgradeneeded = () => ensureRecordingStores(req.result, req.transaction);
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => db.close();
        if (!recordingDbNeedsRepair(db)) {
          succeed(db);
          return;
        }
        // 某些浏览器会留下“版本号已经是 2，但升级事务没完成”的半成品库。
        // 仅按固定版本打开会永远跳过 onupgradeneeded，于是每次录音都在这里降级到内存。
        const nextVersion = db.version + 1;
        db.close();
        if (repairAttempts >= 3) {
          fail(new Error("录音缓存库结构修复失败，请关闭其他 VoiceScribe 标签页后刷新"));
          return;
        }
        repairAttempts += 1;
        setTimeout(() => open(nextVersion), 0);
      };
      req.onerror = () => fail(req.error || new Error("IndexedDB 打开失败"));
      req.onblocked = () => {
        setTimeout(() => {
          fail(new Error("录音缓存库正在被其他标签页占用，请关闭其他 VoiceScribe 页面后重试"));
        }, 4000);
      };
    };
    open(0);
  });
}

function txDone(tx) {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error || new Error("IndexedDB 写入失败"));
    tx.onabort = () => reject(tx.error || new Error("IndexedDB 写入被中止"));
  });
}

/** 会话只存元信息；PCM 分块在 CHUNK_STORE 中逐条写入。 */
async function loadSession(sessionId) {
  if (!S.db || !sessionId) return null;
  return new Promise((resolve, reject) => {
    const tx = S.db.transaction(REC_STORE, "readonly");
    const req = tx.objectStore(REC_STORE).get(sessionId);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error || new Error("录音会话读取失败"));
  });
}

async function saveSession(meta) {
  if (!S.db || !S.sessionId) return;
  const old = (await loadSession(S.sessionId)) || {};
  const tx = S.db.transaction(REC_STORE, "readwrite");
  tx.objectStore(REC_STORE).put({
    ...old,
    ...meta,
    sessionId: S.sessionId,
    updatedAt: Date.now(),
  });
  await txDone(tx);
}

async function appendChunks(chunks) {
  if (!chunks.length) return;
  if (!S.db || !S.sessionId) {
    S.chunks.push(...chunks);
    return;
  }
  const tx = S.db.transaction(CHUNK_STORE, "readwrite");
  const store = tx.objectStore(CHUNK_STORE);
  for (const pcm of chunks) {
    const seq = S.chunkSeq++;
    store.put({
      key: S.sessionId + ":" + String(seq).padStart(10, "0"),
      sessionId: S.sessionId,
      seq,
      pcm,
    });
  }
  await txDone(tx);
  // 元信息只是恢复提示的加速缓存；这里失败不能把已落盘分块退回内存重写。
  await saveSession({ chunkCount: S.chunkSeq, captured: S.captured }).catch(() => {});
}

async function loadChunks(sessionId) {
  if (!S.db || !sessionId) return [];
  return new Promise((resolve, reject) => {
    const tx = S.db.transaction(CHUNK_STORE, "readonly");
    const req = tx.objectStore(CHUNK_STORE).index("sessionId").getAll(IDBKeyRange.only(sessionId));
    req.onsuccess = () => {
      const rows = (req.result || []).sort((a, b) => Number(a.seq) - Number(b.seq));
      resolve(rows.map((r) => r.pcm));
    };
    req.onerror = () => reject(req.error || new Error("录音分块读取失败"));
  });
}

let flushPromise = null;
async function flushPending() {
  if (!S.pending.length) return;
  if (flushPromise) return flushPromise;
  flushPromise = (async () => {
    while (S.pending.length) {
      const batch = S.pending.splice(0);
      try {
        await appendChunks(batch);
      } catch (err) {
        // 落盘失败不能阻断录音：退回内存，保存时仍能拿到这段声音。
        S.pending.unshift(...batch);
        showPersistenceFallback(err);
        const bytes = S.chunks.reduce((n, c) => n + c.length * 2, 0);
        if (bytes > CHUNK_MEMORY_WARN) {
          S.persistError += "；内存缓冲已超过 32MB，请尽快结束并保存";
        }
        break;
      }
    }
  })();
  try {
    await flushPromise;
  } finally {
    flushPromise = null;
  }
}

async function clearSession(sessionId = S.sessionId) {
  if (!S.db || !sessionId) return;
  const tx = S.db.transaction(REC_STORE, "readwrite");
  tx.objectStore(REC_STORE).delete(sessionId);
  const index = tx.objectStore(CHUNK_STORE).index("sessionId");
  index.openKeyCursor(IDBKeyRange.only(sessionId)).onsuccess = (ev) => {
    const cursor = ev.target.result;
    if (!cursor) return;
    tx.objectStore(CHUNK_STORE).delete(cursor.primaryKey);
    cursor.continue();
  };
  await txDone(tx);
}

// ---------------- T-214 重连状态机 ----------------
// 只影响「出字」，不影响「采集」：上行断了照样录，本地草稿一秒不停。
const RW = { running: false, wake: null, tries: 0, awaitingText: false };
const RECONNECT_MAX_TRIES = 6;   // 1+2+4+8+8+8 ≈ 31 秒连续尝试，足够跨过大多数网络抖动
const RECONNECT_BASE_MS = 1000;
let wsConn = null;               // 当前那条 /ws/realtime 连接（断线时由 onclose 清空）

// ---------------- 视图 ----------------

const HINT = {
  idle: "点「开始录制」，浏览器会请求麦克风权限。默认只在本机录音；开启实时转写后才会上传音频。",
  starting: "正在准备麦克风…",
  recording: "正在录制：说慢一点、离麦克风近一点。灰色文字是还没定型的部分。",
  paused: "已暂停。点「继续」接着录；开启实时转写时，前后文字会自动接上。",
  stopping: "正在收尾：等云端把最后一句定型，最多等 12 秒。",
  stopped: "录制已结束。请试听并完成裁剪，确认后才会生成工程。",
  saving: "正在保存确认后的录音…",
};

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

function setPhase(phase) {
  S.phase = phase;
  const rec = phase === "recording";
  const paused = phase === "paused";
  byId("btn-start").disabled = phase !== "idle";
  byId("btn-start").classList.toggle("recording", rec);
  byId("btn-start").classList.toggle("paused-mode", paused);
  const primaryLabel = byId("btn-start").querySelector("b");
  if (primaryLabel) primaryLabel.textContent = rec ? "正在录制" : paused ? "已暂停" : "开始录制";
  const primaryHint = byId("btn-start").querySelector("small");
  if (primaryHint) {
    primaryHint.textContent = rec
      ? "正在采集，可暂停或结束"
      : paused ? "采集已暂停，继续后接着录" : "默认仅保存在本机";
  }
  const pill = byId("rec-state-pill");
  if (pill) {
    pill.textContent = {
      idle: "待录制", starting: "准备中", recording: "录制中",
      paused: "已暂停", stopping: "收尾中", stopped: "待听剪", saving: "保存中",
    }[phase] || phase;
    pill.classList.toggle("live", rec || paused);
  }
  byId("btn-pause").disabled = !(rec || paused);
  byId("btn-pause").textContent = paused ? "继续录制" : "暂停";
  byId("btn-stop").disabled = !(rec || paused);
  byId("record-device").disabled = !(phase === "idle" || phase === "stopped");
  byId("btn-detect-device").disabled = !(phase === "idle" || phase === "stopped");
  byId("btn-live").disabled = ["starting", "stopping", "saving"].includes(phase);
  const stopped = phase === "stopped";
  byId("btn-review").disabled = !stopped;
  byId("btn-discard-recording").disabled = !stopped;
  byId("rec-status").textContent = S.err ? S.err : HINT[phase] || "";
  byId("rec-status").style.color = S.err ? "var(--bad)" : "";
  renderLiveState();
  updateRetryButton();
  render();
}

/**
 * 「↻ 重试转写」只在「录着、上行没连上、且自动重连已停手」时可点。
 *
 * 自动重连正在跑的时候按钮是灰的：那时点它只会再开一条并行连接，两条连接抢着写 S.ws
 * 反而更容易乱（赢的那条一关，又触发一轮重连）。所以人工重试只在自动重试放弃后才放开 ——
 * 语义也清楚：**它一次都没接上，你可以再推它一把**。
 */
function updateRetryButton() {
  const btn = byId("btn-retry");
  if (!btn) return;
  btn.disabled = !(canRetryLive() && !RW.running);
  btn.textContent = RW.running ? "正在重连实时转写…" : "重试实时转写";
  byId("btn-retry").hidden = !canRetryLive();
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
  renderLiveState();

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

/**
 * 建连并等 ready 帧。**可重入**：失败一律 reject(Error)，由调用方决定是否降级成「只录不上行」。
 *
 * T-214 起这条连接被当成「随时会断的加速器」：断了由 reconnectWs() 负责续，openWs 本身
 * 只管「这一次能不能握上手」，不做任何降级决策 —— 这样重连路径与首连路径共用一套逻辑，
 * 不会出现「首连能用、重连就漏配置」的双份实现。
 */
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
    wsConn = ws;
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
      if (wsConn === ws) wsConn = null;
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
    if (S.phase !== "recording") {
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

// ---------------- 断线续传（T-214）----------------

/** 本次会话已定型的文字归档进 baseText，新会话的文本接在它后面（否则重连后整段重复）。 */
function resumeSession() {
  S.baseText = S.baseText + S.text;
  S.text = "";
  S.definite = "";
  render();
}

/** 上行能不能补救：录着、没在收尾，也没连上（连上了就不必再连）。 */
function canRetryLive() {
  return S.phase === "recording" && S.liveIntent && !S.ws && !RW.running;
}

/**
 * 上行断了就到这里：**录音不停**，等一会儿自动重连；重连成功后新会话的文字接在旧文字后面。
 *
 * 「等包超时（45000081）」这条错误来自服务端：它等下一包等超时了。根因是上行断流，
 * 不是麦克风或录音本身有问题 —— 所以正确的反应是把上行接回去，而不是结束这次录音。
 */
function reconnectWs() {
  if (!S.liveIntent || S.phase !== "recording" || S.ws || RW.running) return;
  // 已经放弃过就别再自动起一轮（人工重试会把 tries 清零后再进来）。
  // 计数**不在入口清零**：清零只发生在「真的恢复出字」那一刻（见 onFrame）或用户手点重试，
  // 否则「连上就被踢、连上就被踢」的服务端会让第 6 次上限永远到不了，退避列表空转。
  if (RW.tries >= RECONNECT_MAX_TRIES) return;
  RW.running = true;
  const attempt = () => {
    if (!S.liveIntent || S.phase !== "recording" || S.ws) {
      RW.running = false;
      RW.wake = null;
      return;
    }
    RW.tries += 1;
    S.liveStatus = "reconnecting";
    S.err = "实时转写中断，正在重连（第 " + RW.tries + " 次）…录音没有停，本地音频一直在存。";
    renderLiveState();
    setPhase("recording");
    openWs().then(() => {
      // 握上手：换口气，把旧文字收进 baseText，新会话从空白开始接。
      // 注意这里**不清零 tries** —— 「握手成功」不等于「转写恢复」：服务端完全可能一握手完
      // 就回错误帧再断（繁忙/上游抖），此时清零会让重连无限循环、toast 反复闪。
      RW.running = false;
      RW.wake = null;
      S.liveStatus = "active";
      renderLiveState();
      resumeSession();
      S.metered = true;
      S.err = "";
      setPhase("recording");
      // 先不报「已恢复」：握手成功不等于转写成功，等服务端真的回出文字再报（见 onFrame）。
      RW.awaitingText = true;
    }).catch((e) => {
      if (!S.liveIntent || S.phase !== "recording") {
        RW.running = false;
        RW.wake = null;
        return;
      }
      if (RW.tries >= RECONNECT_MAX_TRIES) {
        // 放弃自动重连：录音继续，用户还能点「↻ 重试转写」手动再来
        RW.running = false;
        RW.wake = null;
        S.liveStatus = "failed";
        S.err = "实时转写暂时接不上（" + String((e && e.message) || e) +
          "）—— 录音仍在继续，结束后由文件转写补齐逐字稿。也可以点「↻ 重试转写」。";
        renderLiveState();
        setPhase("recording");
        return;
      }
      const delay = Math.min(8000, RECONNECT_BASE_MS * Math.pow(2, RW.tries - 1));
      RW.wake = setTimeout(attempt, delay);
    });
  };
  attempt();
}

/** 用户点「↻ 重试转写」：把计数清零重来一轮（不受连续失败上限影响）。 */
function retryTranscribe() {
  if (!canRetryLive()) {
    toast(S.ws ? "实时转写是通的，不用重试" : "现在没有在录制", "info");
    return;
  }
  if (RW.wake) { clearTimeout(RW.wake); RW.wake = null; }
  RW.running = false;
  RW.tries = 0;
  reconnectWs();
}

/** 主动收工：停掉重连定时器（否则用户都点结束了还在后台建连）。 */
function stopReconnect() {
  if (RW.wake) { clearTimeout(RW.wake); RW.wake = null; }
  RW.running = false;
  RW.tries = 0;
  RW.awaitingText = false;
}

function onFrame(msg) {
  if (msg.type === "partial" || msg.type === "final") {
    // 真正收到文字 = 这次重连确实活了：把连续失败计数清零（下一次再断又能重试整轮）。
    RW.tries = 0;
    S.liveStatus = "active";
    if (RW.awaitingText) { RW.awaitingText = false; toast("实时转写已恢复，接着出字", "ok", 2600); }
    S.text = msg.text || "";
    S.definite = msg.definite_text || "";
    renderLiveState();
    render();
    return;
  }
  if (msg.type === "error") {
    // T-214：错误帧不结束录制。retryable 时交给重连状态机（它自己会节流，重复调用无害）；
    // 不可重试的（比如凭据没开通）也说清「录音没停」，避免用户以为这段白录了。
    S.liveStatus = msg.retryable === false ? "failed" : "reconnecting";
    S.err = (msg.message || "实时转写中断") + "（录音没有停，本地音频一直在存）";
    renderLiveState();
    if (msg.retryable !== false) reconnectWs();
    return;
  }
  if (msg.type === "closed") {
    if (typeof msg.sent_ms === "number") S.sentMs = msg.sent_ms;
  }
}

function onWsClosed() {
  if (!S.liveIntent || S.phase !== "recording") return;
  resumeSession();
  S.liveStatus = "reconnecting";
  S.err = "实时转写中断，正在重连；录音没有停，本地音频一直在存。";
  renderLiveState();
  reconnectWs();
}

function sendPcm(int16) {
  if (!S.liveIntent || S.liveStatus !== "active") return;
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
  S.pending.push(pcm);
  if (S.pending.length >= 8) void flushPending();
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

async function stopCapture() {
  await flushPending();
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
  byId("save-panel").classList.add("hidden");
  setPhase("starting");
  closeRecordingDb();
  S.sessionId = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
  S.chunkSeq = 0;
  try {
    S.db = await openRecordingDb();
    await saveSession({ startedAt: Date.now(), captured: 0, chunkCount: 0, pid: S.pid });
    hidePersistenceFallback();
  } catch (err) {
    closeRecordingDb();
    showPersistenceFallback(err);
  }
  try {
    await startCapture();
  } catch (e) {
    await stopCapture();
    S.err = captureErrorMessage(e);
    setPhase("idle");
    toastError(new Error(S.err));
    return;
  }
  rememberDevice(selectedDeviceId());
  void refreshDeviceOptions();
  S.phase = "recording";
  setPhase("recording");
  S.timer = setInterval(() => {
    S.level *= 0.55;
    void flushPending();
    render();
  }, 250);
  if (S.liveIntent) await connectLive();
  else {
    S.liveStatus = "off";
    S.metered = false;
    renderLiveState();
  }
  toast(S.liveStatus === "active" ? "开始录制：实时转写已连接" : "开始录制：仅录音，不连接实时转写", "ok", 2200);
}

async function pauseOrResume() {
  if (S.phase === "recording") {
    // 暂停 = 停云端会话 + 停采集：暂停期间既不产生费用，也不会触发服务端「等包超时」
    resumeSession();
    setPhase("paused");
    disconnectLive();
    await stopCapture();
    render();
    return;
  }
  if (S.phase === "paused") {
    setPhase("starting");
    try {
      await startCapture();
    } catch (e) {
      S.err = captureErrorMessage(e);
      setPhase("paused");
      toastError(new Error(S.err));
      return;
    }
    setPhase("recording");
    if (S.liveIntent) await connectLive();
    else {
      S.liveStatus = "off";
      renderLiveState();
    }
    toast("继续录制", "ok", 1800);
  }
}

/** 用户点「结束」：立即停采集，进入听剪确认，不再等待云端末帧。 */
async function stopRecording() {
  if (S.phase !== "recording" && S.phase !== "paused") return;
  stopReconnect();
  S.liveIntent = false;
  disconnectLive();
  setPhase("stopping");
  await stopCapture();
  setPhase("stopped");
  await showSavePanel();
}

async function finishAfterHardwareStop() {
  if (S.phase !== "recording" && S.phase !== "paused") return;
  setPhase("stopping");
  stopReconnect();
  S.liveIntent = false;
  disconnectLive();
  await stopCapture();
  setPhase("stopped");
  await showSavePanel();
}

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

function defaultName() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return "实时录制 " + d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
    " " + p(d.getHours()) + ":" + p(d.getMinutes());
}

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
      // 工程一创建就记住：后续上传失败时重试复用这个 id，不再建第二个空壳（BUG-13）。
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
      timeoutMs: Math.max(120_000, Math.ceil(wav.size / (256 * 1024)) * 1000),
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

async function reset() {
  stopReconnect();
  await stopCapture();
  finishCaptureOnServer();
  await clearSession().catch(() => {});
  S.sessionId = "";
  S.savePid = "";
  S.pending = [];
  S.chunks = [];
  S.captured = 0;
  S.sentMs = 0;
  S.metered = false;
  S.baseText = "";
  S.text = "";
  S.definite = "";
  S.liveIntent = false;
  S.liveStatus = "off";
  S.level = 0;
  S.err = "";
  S.persistError = "";
  hidePersistenceFallback();
  S.editor?.dispose();
  S.editor = null;
  S.editorChunks = [];
  byId("save-panel").classList.add("hidden");
  setPhase("idle");
}

function wire() {
  byId("record-device").addEventListener("change", () => {
    rememberDevice(selectedDeviceId());
    byId("device-hint").textContent = selectedDeviceId()
      ? "本次录制将使用所选麦克风；录制中不能切换设备。"
      : "本次录制将使用系统默认麦克风。";
  });
  byId("btn-detect-device").addEventListener("click", () => {
    void refreshDeviceOptions({ promptPermission: true }).catch((err) => {
      byId("device-hint").textContent = captureErrorMessage(err);
      toastError(err);
    });
  });
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", () => {
      if (S.phase === "idle" || S.phase === "stopped") {
        void refreshDeviceOptions().catch(() => {});
      }
    });
  }
  byId("btn-start").addEventListener("click", () => { void begin(); });
  byId("btn-pause").addEventListener("click", () => { void pauseOrResume(); });
  byId("btn-stop").addEventListener("click", () => { void stopRecording(); });
  byId("btn-retry").addEventListener("click", retryTranscribe);
  byId("btn-live").addEventListener("click", () => {
    setLiveIntent(!S.liveIntent);
  });
  byId("btn-review").addEventListener("click", () => {
    if (S.editor) S.editor.open();
    else void showSavePanel();
  });
  byId("btn-discard-recording").addEventListener("click", () => {
    if (!window.confirm("丢弃这段录音？本地录音草稿会被删除。")) return;
    void reset().then(() => toast("已丢弃这段录音", "info"));
  });
  // 录到一半关页面 = 白录，拦一下（浏览器只允许弹自己的确认框）
  window.addEventListener("beforeunload", (e) => {
    if (S.captured > 0 && (
      S.phase === "recording" || S.phase === "paused" || S.phase === "stopping"
      || S.phase === "stopped" || S.phase === "saving"
    )) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
}

async function loadTarget() {
  if (!S.pid) return;
  try {
    const p = await VS.getProject(S.pid);
    const proj = p.project || p;
    if (proj && proj.source_kind === "empty") {
      byId("rec-target").textContent = "保存目标：空工程「" + proj.name + "」";
    } else {
      byId("rec-target").textContent = "该工程已经有录音了，本次录制会另存为一个新工程。";
      S.pid = "";
    }
  } catch (e) {
    byId("rec-target").textContent = "工程不存在，本次录制会另存为一个新工程。";
    S.pid = "";
  }
}

/** 页面刷新/崩溃后恢复最近一次未保存录音：分块在 IndexedDB，不依赖内存。 */
async function restorePendingSession() {
  try {
    closeRecordingDb();
    S.db = await openRecordingDb();
    hidePersistenceFallback();
    const sessions = await new Promise((resolve, reject) => {
      const tx = S.db.transaction(REC_STORE, "readonly");
      const req = tx.objectStore(REC_STORE).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error || new Error("录音会话读取失败"));
    });
    const pending = sessions
      .filter((s) => !s.savedAt)
      .sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0))[0];
    if (!pending) return;
    const chunks = Array.isArray(pending.chunks)
      ? pending.chunks
      : await loadChunks(pending.sessionId);
    if (!chunks.length) return;
    S.sessionId = pending.sessionId;
    S.chunkSeq = chunks.length;
    S.savePid = pending.savePid || "";
    S.pid = pending.pid || S.pid;
    S.captured = chunks.reduce((n, c) => n + c.length, 0);
    S.chunks = [];
    S.pending = [];
    S.editorChunks = chunks;
    S.editor = null;
    S.phase = "stopped";
    setPhase("stopped");
    byId("save-panel").classList.remove("hidden");
    byId("save-hint").textContent =
      "检测到一段未保存录音。先听剪确认，之后才会创建工程。";
    void showSavePanel();
  } catch {
    /* IndexedDB 不可用：按正常空闲页启动，不挡住录音 */
  }
}

wire();
setPhase("idle");
void initChrome();
void refreshDeviceOptions().catch(() => {});
renderLiveState();
void loadTarget().then(restorePendingSession);
