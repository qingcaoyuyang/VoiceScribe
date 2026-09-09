/**
 * player.js —— wavesurfer 波形播放 + 说话人色块 + 稿↔音双向定位（T-028/T-029/T-033）
 *
 * 设计要点：
 * 1) 用 peaks + duration 直接渲染，不整段解码 —— 2h 录音也能秒开波形（TC-037）。
 *    播放走 MediaElement 后端 + /audio 的 HTTP Range，拖动只拉需要的字节（TC-033）。
 * 2) 跟随用 rAF 自驱（媒体 timeupdate 只有 ~4Hz，卡拉OK 会一跳一跳）。
 * 3) 说话人色块按「同人连续发言」合并成 region，避免上千个 region 拖垮渲染。
 * 4) 库文件本地化 vendor，不走 CDN（H7：断网也能用）。
 */
"use strict";

import { VS, el, fmtClock, toast } from "./api.js";

const REGION_GAP_SEC = 2.0;    // 同一说话人相邻发言间隔小于此值 → 合并成一个色块
const MIN_REGION_SEC = 0.35;   // 短于此的色块也画出来（否则短发言看不见）
const MAX_REGIONS = 900;       // 上限保护：超长录音时按重要性截断

/**
 * @param {object} o
 * @param {string} o.pid          工程 id
 * @param {HTMLElement} o.container 波形容器
 * @param {number} o.durationMs   工程时长（ms）
 * @param {number[]} [o.peaks]    预生成峰值（可选，未传则内部拉取）
 */
export async function createPlayer(o) {
  const WS = globalThis.WaveSurfer;
  if (!WS || !WS.create) throw new Error("wavesurfer 未加载");

  const durationSec = (o.durationMs || 0) / 1000;
  let peaks = o.peaks || null;
  if (!peaks) {
    try {
      const p = await VS.peaks(o.pid, 4000);
      peaks = p.peaks;
    } catch {
      peaks = null;   // 没有 peaks 也能用：wavesurfer 自己解码
    }
  }

  const regionsPlugin = WS.Regions ? WS.Regions.create() : null;
  const ws = WS.create({
    container: o.container,
    url: VS.audioUrl(o.pid),
    ...(peaks && peaks.length ? { peaks: [peaks], duration: durationSec } : {}),
    height: 92,
    waveColor: "#3a4557",
    progressColor: "#3b82f6",
    cursorColor: "#f8fafc",
    cursorWidth: 1,
    barWidth: 2,
    barGap: 1,
    barRadius: 2,
    minPxPerSec: 22,
    autoScroll: true,
    autoCenter: true,
    hideScrollbar: true,
    dragToSeek: { debounceTime: 120 },
    interact: true,
    normalize: true,
  });
  if (regionsPlugin) ws.registerPlugin(regionsPlugin);

  // ---------------- 时间广播（rAF 自驱） ----------------
  const timeCbs = new Set();
  let rafId = 0;
  let lastT = -1;
  const emit = (t) => {
    if (Math.abs(t - lastT) < 0.008 && lastT >= 0) return;
    lastT = t;
    for (const cb of timeCbs) {
      try { cb(t); } catch { /* 单个订阅者出错不影响播放 */ }
    }
  };
  function loop() {
    rafId = 0;
    emit(ws.getCurrentTime());
    if (ws.isPlaying()) rafId = requestAnimationFrame(loop);
  }
  function startLoop() {
    if (!rafId) rafId = requestAnimationFrame(loop);
  }
  function stopLoop() {
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
  }

  const media = ws.getMediaElement ? ws.getMediaElement() : null;
  ws.on("play", startLoop);
  ws.on("pause", () => { stopLoop(); emit(ws.getCurrentTime()); });
  ws.on("finish", () => { stopLoop(); emit(ws.getCurrentTime()); });
  ws.on("seeking", () => emit(ws.getCurrentTime()));
  ws.on("timeupdate", (t) => emit(t));
  if (media) media.addEventListener("ratechange", () => {});

  let ready = false;
  await new Promise((resolve) => {
    ws.once("ready", () => { ready = true; resolve(); });
    ws.once("error", () => resolve());   // 出错也要放行，别让页面卡死在 await
    setTimeout(resolve, 12000);          // 兜底：12s 内没 ready 也继续
  });

  // ---------------- 说话人色块 ----------------
  const regionMap = new Map();   // region.id -> {startMs, speakerRaw, name}
  let regionClickCb = null;
  if (regionsPlugin) {
    regionsPlugin.on("region-clicked", (region, e) => {
      if (e && e.stopPropagation) e.stopPropagation();
      const meta = regionMap.get(region.id);
      if (meta && regionClickCb) regionClickCb(meta);
    });
  }

  /**
   * 按「同人连续发言」聚合出色块。
   * @param {Array<{start_ms:number,end_ms:number,speaker_raw:number,color:string,name:string}>} utts
   */
  function renderRegions(utts, { visible = true } = {}) {
    if (!regionsPlugin) return;
    regionsPlugin.clearRegions();
    regionMap.clear();
    if (!visible || !Array.isArray(utts) || utts.length === 0) return;

    const groups = [];
    let cur = null;
    for (const u of utts) {
      const s = u.start_ms / 1000;
      const e = Math.max(u.end_ms / 1000, s + MIN_REGION_SEC);
      if (cur && cur.raw === u.speaker_raw && s - cur.end <= REGION_GAP_SEC) {
        cur.end = e;
      } else {
        cur = { raw: u.speaker_raw, start: s, end: e, color: u.color, name: u.name };
        groups.push(cur);
      }
    }
    // 超长录音（>MAX_REGIONS 块）时按发言时长保留最长的，避免 DOM 爆炸
    const list = groups.length > MAX_REGIONS
      ? groups.slice().sort((a, b) => (b.end - b.start) - (a.end - a.start)).slice(0, MAX_REGIONS)
      : groups;
    for (const g of list) {
      const id = "r" + Math.round(g.start * 100);
      const region = regionsPlugin.addRegion({
        id,
        start: g.start,
        end: g.end,
        color: hexToRgba(g.color || "#3b82f6", 0.24),
        drag: false,
        resize: false,
      });
      regionMap.set(region ? region.id || id : id, {
        startMs: Math.round(g.start * 1000),
        speakerRaw: g.raw,
        name: g.name,
      });
    }
  }

  function setRegionsVisible(v) {
    if (!regionsPlugin) return;
    for (const [, node] of regionMap) { void node; }
    const parts = o.container.querySelectorAll("[data-id^='r']");
    for (const n of parts) n.style.display = v ? "" : "none";
    // wavesurfer 把 region 渲染成 part 元素；兜底再遍历一次子节点
    if (parts.length === 0) {
      const all = o.container.querySelectorAll(".wavesurfer-region, [part*='region']");
      for (const n of all) n.style.display = v ? "" : "none";
    }
  }

  function onRegionClick(cb) { regionClickCb = cb; }

  // ---------------- 工具栏 ----------------
  function wireToolbar(ids = {}) {
    const byId = (k) => (ids[k] ? document.getElementById(ids[k]) : null);
    const btnPlay = byId("play");
    const btnBack = byId("back5");
    const btnFwd = byId("fwd5");
    const tCur = byId("tCur");
    const tDur = byId("tDur");
    const selRate = byId("rate");

    const durSec = ws.getDuration() || durationSec || 0;
    if (tDur) tDur.textContent = fmtClock(durSec * 1000);
    const paintClock = () => { if (tCur) tCur.textContent = fmtClock(ws.getCurrentTime() * 1000); };
    paintClock();
    timeCbs.add(() => paintClock());

    if (btnPlay) {
      const paintBtn = () => {
        btnPlay.textContent = ws.isPlaying() ? "⏸ 暂停" : "▶ 播放";
      };
      ws.on("play", paintBtn);
      ws.on("pause", paintBtn);
      ws.on("finish", paintBtn);
      btnPlay.addEventListener("click", () => { ws.playPause(); });
      paintBtn();
    }
    if (btnBack) btnBack.addEventListener("click", () => nudge(-5));
    if (btnFwd) btnBackNudge(btnFwd);
    function btnBackNudge(node) {
      node.addEventListener("click", () => nudge(5));
    }
    if (selRate) {
      selRate.addEventListener("change", () => setRate(parseFloat(selRate.value) || 1));
      setRate(parseFloat(selRate.value) || 1);
    }
    // 空格键播放/暂停（输入框里不抢焦点）
    document.addEventListener("keydown", (e) => {
      if (e.code !== "Space") return;
      const t = e.target;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      if (document.querySelector(".modal-mask")) return;
      e.preventDefault();
      ws.playPause();
    });
  }

  function nudge(sec) {
    const t = Math.max(0, Math.min((ws.getDuration() || durationSec || 1e9), ws.getCurrentTime() + sec));
    seekTo(t);
  }

  function seekTo(sec, { play = false } = {}) {
    if (!ready) return false;
    try {
      ws.setTime(Math.max(0, sec));
    } catch {
      const m = ws.getMediaElement && ws.getMediaElement();
      if (m) m.currentTime = Math.max(0, sec);
    }
    emit(ws.getCurrentTime());
    if (play) ws.play().catch(() => toast("浏览器拒绝了自动播放，请手动点一次播放", "info"));
    return true;
  }

  function setRate(rate) {
    try { ws.setPlaybackRate(rate, true); } catch { /* 老版本没有第二参数 */ }
  }

  function hexToRgba(hex, a) {
    const h = String(hex || "#3b82f6").replace("#", "");
    const full = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
    const n = parseInt(full.slice(0, 6), 16);
    if (Number.isNaN(n)) return "rgba(59,130,246," + a + ")";
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }

  return {
    ws,
    regions: regionsPlugin,
    get isReady() { return ready; },
    get durationSec() { return ws.getDuration() || durationSec || 0; },
    getTime: () => ws.getCurrentTime(),
    isPlaying: () => ws.isPlaying(),
    play: () => ws.play(),
    pause: () => ws.pause(),
    toggle: () => ws.playPause(),
    seekTo,
    seekMs: (ms, opt) => seekTo(ms / 1000, opt),
    nudge,
    setRate,
    renderRegions,
    setRegionsVisible,
    onRegionClick,
    wireToolbar,
    onTime: (cb) => { timeCbs.add(cb); return () => timeCbs.delete(cb); },
    hexToRgba,
    destroy() {
      stopLoop();
      timeCbs.clear();
      try { ws.destroy(); } catch { /* 已销毁 */ }
    },
  };
}

/** 试听一小段（标注弹窗用）：返回 {play, stop, isPlaying}，走 /segment 即时切片。 */
export function createSegmentPlayer(pid) {
  const audio = new Audio();
  audio.preload = "auto";
  let onStopCb = null;
  audio.addEventListener("ended", () => { if (onStopCb) onStopCb(); });
  audio.addEventListener("error", () => { if (onStopCb) onStopCb(); });

  return {
    el: audio,
    load(startMs, endMs) {
      audio.src = VS.segmentUrl(pid, startMs, endMs);
      audio.load();
    },
    play(startMs, endMs) {
      if (endMs !== undefined) this.load(startMs, endMs);
      return audio.play();
    },
    stop() {
      try { audio.pause(); audio.currentTime = 0; } catch { /* ignore */ }
    },
    set onEnded(cb) { onStopCb = cb; },
    get isPlaying() { return !audio.paused && !audio.ended; },
    destroy() { this.stop(); audio.src = ""; },
  };
}

/**
 * 「试听对比」播放序列（T-044）：先播当前片段 → 停 300ms → 播候选样本。
 * 顺序必须在 UI 上明示，用户才知道自己在听什么（《01》§7.3）。
 */
export async function playCompare(pid, current, candidateUrl, { onStep } = {}) {
  const a = new Audio();
  const playOnce = (src) => new Promise((resolve) => {
    a.src = src;
    a.onended = () => resolve();
    a.onerror = () => resolve();
    a.play().catch(() => resolve());
  });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  if (onStep) onStep("current");
  await playOnce(VS.segmentUrl(pid, current.start_ms, current.end_ms));
  await sleep(300);
  if (onStep) onStep("candidate");
  await playOnce(candidateUrl);
  if (onStep) onStep("done");
  try { a.src = ""; } catch { /* ignore */ }
}

/** 波形容器高度自适应的小工具（页面缩放时 wavesurfer 需要 redraw）。 */
export function observeResize(node, fn) {
  if (!node || typeof ResizeObserver === "undefined") return () => {};
  const ro = new ResizeObserver(() => fn());
  ro.observe(node);
  return () => ro.disconnect();
}

/** 占位：确保 el/fmtClock 被引用（tree-shaking 无关，但避免未使用告警）。 */
void el;
