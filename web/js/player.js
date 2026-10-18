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

import { VS, cssColor, fmtClock, toast } from "./api.js";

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
    // 波形配色跟着主题走（浅色下硬编码的深灰会糊成一条）：取值见 style.css 的 --wave 等
    waveColor: cssColor("--wave", "#3a4557"),
    progressColor: cssColor("--wave-progress", "#3b82f6"),
    cursorColor: cssColor("--cursor", "#f8fafc"),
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

  ws.on("play", startLoop);
  ws.on("pause", () => { stopLoop(); emit(ws.getCurrentTime()); });
  ws.on("finish", () => { stopLoop(); emit(ws.getCurrentTime()); });
  ws.on("seeking", () => emit(ws.getCurrentTime()));
  ws.on("timeupdate", (t) => emit(t));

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
      const meta = regionMap.get(region.id);
      // T-204：不再 stopPropagation —— 点击要穿透到 wavesurfer 本体，让它按点击
      // 的**精确位置** seek（用户原话：「无法点击波形图从某一句的中间开始播放」）。
      // 之前一拦，整个波形上点哪都跳回色块开头，长句只能从头听。
      // regionClickCb 现在只做「辅助定位」（滚动/高亮对应句子），不再改播放位置。
      if (meta && regionClickCb) regionClickCb(meta, e);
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
    // 必须走插件 API：region 元素在 wavesurfer 的 shadow root 内，container.querySelectorAll 看不到
    for (const r of regionsPlugin.getRegions()) {
      if (r.element) r.element.style.display = v ? "" : "none";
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
    if (btnFwd) btnFwd.addEventListener("click", () => nudge(5));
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

  /**
   * 换主题后重绘波形（v0.9.0）：waveColor 之类是画在 canvas 上的具体色值，不认 CSS 变量，
   * 主题切了必须重新读一遍再重画，否则「深色波形留在浅色页面上」。
   * wavesurfer 的 setOptions 会触发 reRender，这里只改颜色，不动其他渲染参数。
   */
  function setThemeColors() {
    if (typeof ws.setOptions !== "function") return;
    try {
      ws.setOptions({
        waveColor: cssColor("--wave", "#3a4557"),
        progressColor: cssColor("--wave-progress", "#3b82f6"),
        cursorColor: cssColor("--cursor", "#f8fafc"),
      });
    } catch { /* 插件版本差异：重绘失败不影响播放 */ }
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
    getTime: () => ws.getCurrentTime(),
    isPlaying: () => ws.isPlaying(),
    play: () => ws.play(),
    pause: () => ws.pause(),
    seekTo,
    seekMs: (ms, opt) => seekTo(ms / 1000, opt),
    nudge,
    setRate,
    setThemeColors,
    renderRegions,
    setRegionsVisible,
    onRegionClick,
    wireToolbar,
    onTime: (cb) => { timeCbs.add(cb); return () => timeCbs.delete(cb); },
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
