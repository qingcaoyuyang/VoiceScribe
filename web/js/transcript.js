/**
 * transcript.js —— 逐字稿虚拟滚动 + 稿↔音双向跟随 + 词级卡拉OK（T-028~T-033）
 *
 * 为什么要自己做虚拟滚动：2h 会议能出 1760+ 句（《03》TC-030），
 * 全量渲染 DOM 会掉到个位数 fps。这里只渲染视口内 ±300px 的行。
 *
 * 三个易错点，实现时都做了处理：
 * 1) 行高不定 → 先按文本长度估算，渲染后量真实高度回填缓存并重排（不闪跳）。
 * 2) 跟随不能打断用户手动滚动 → 记录最后一次「用户主动滚动」时间，3s 内不抢（TC-035）。
 * 3) 词级高亮走 rAF，但单句词数 >200 时自动降级为整句高亮（长句 DOM 太多会卡）。
 */
"use strict";

import { el, fmtClock } from "./api.js";

const OVERSCAN = 300;        // 视口上下各多渲染的像素
const ROW_BASE_H = 44;       // 单行基础高度（head + padding）
const LINE_H = 21;           // 每行文本高度
const FLAGS_H = 22;          // 有标记时的高度
const MAX_KARAOKE_WORDS = 200;
const USER_SCROLL_LOCK_MS = 3000;   // 用户手动滚动后的跟随静默期

/** 估算一行文本占几个显示行：CJK 记 1 个字宽，ASCII 记 0.55。 */
function textUnits(s) {
  let n = 0;
  for (const ch of String(s || "")) n += /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]/.test(ch) ? 1 : 0.55;
  return n;
}

/**
 * @param {object} o
 * @param {HTMLElement} o.scroller  #scroller
 * @param {HTMLElement} o.vpad      #vpad（高度由本模块撑开）
 * @param {(u:object, ev:MouseEvent)=>void} [o.onRowClick]
 * @param {(u:object)=>void} [o.onRowDblClick]
 * @param {(u:object)=>void} [o.onRowEdit]  提供时行内出现 ✎ 校准按钮（优化点1）
 */
export function createTranscript(o) {
  const scroller = o.scroller;
  const vpad = o.vpad;

  let rows = [];            // 全量（已带 color/name 等展示字段）
  let view = [];            // 筛选后可见
  let heights = new Map();  // id -> 实测/估算高度
  let tops = [];            // view 前缀和（与 view 同长）
  let totalH = 0;
  let mounted = new Map();  // id -> {node, words}
  let activeId = null;
  let karaoke = true;
  let follow = true;
  let userScrolledAt = 0;
  let litNodes = [];        // 当前点亮的 .w 节点
  let charsPerLine = 60;
  let pendingMeasure = false;
  let rafId = 0;

  function measureWidth() {
    const w = vpad.clientWidth || scroller.clientWidth || 800;
    charsPerLine = Math.max(18, Math.floor((w - 34) / 14));
  }

  function estHeight(u) {
    const cached = heights.get(u.id);
    if (cached) return cached;
    const lines = Math.max(1, Math.ceil(textUnits(u.text) / charsPerLine));
    const flags = u.hasFlags ? FLAGS_H : 0;
    return ROW_BASE_H + lines * LINE_H + flags;
  }

  function relayout() {
    tops = new Array(view.length);
    let acc = 0;
    for (let i = 0; i < view.length; i += 1) {
      tops[i] = acc;
      acc += estHeight(view[i]);
    }
    totalH = acc;
    vpad.style.height = totalH + "px";
  }

  /** 二分：给定滚动位置，找第一个「底部超过 top」的行索引。 */
  function indexAt(px) {
    let lo = 0;
    let hi = view.length - 1;
    if (hi < 0) return -1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const bottom = tops[mid] + (heights.get(view[mid].id) || 0);
      if (bottom <= px) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  /** 二分：给定播放时刻（ms），找覆盖它的行索引；间隙里取前一行。 */
  function indexAtTime(ms) {
    if (!view.length) return -1;
    let lo = 0;
    let hi = view.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (view[mid].start_ms <= ms) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  }

  function clearLit() {
    for (const n of litNodes) n.classList.remove("lit");
    litNodes = [];
  }

  function buildRow(u) {
    const head = el("div", { class: "utt-head" });
    head.appendChild(el("span", { class: "utt-time", text: fmtClock(u.start_ms) }));
    const who = el("span", { class: "utt-who" });
    who.appendChild(el("i", { class: "swatch", style: { background: u.color || "#3b82f6" } }));
    who.appendChild(document.createTextNode(u.name || "说话人" + u.speaker_raw));
    head.appendChild(who);
    if (u.stateTag) head.appendChild(el("span", { class: "tag " + u.match_state, text: u.stateTag }));
    if (u.pctText) head.appendChild(el("span", { class: "utt-pct", text: u.pctText }));
    if (u.durationText) head.appendChild(el("span", { class: "utt-pct", text: u.durationText }));
    if (o.onRowEdit) {
      // ✎ 校准入口（优化点1）：STT 会认错字，短句（"是""好的"）也容易被判成别人，
      // 这里只改这一句的文字 / 说话人，不影响同组其他句子。
      const btnEdit = el("button", {
        class: "utt-edit", type: "button", text: "✎",
        title: "校准这一句（改文字 / 改说话人）",
      });
      btnEdit.addEventListener("click", (ev) => {
        ev.stopPropagation();   // 不触发整行的「点了就播」
        o.onRowEdit(u);
      });
      head.appendChild(btnEdit);
    }

    const textNode = el("div", { class: "utt-text" });
    let wordNodes = [];
    const words = Array.isArray(u.words) ? u.words : [];
    if (words.length && words.length <= MAX_KARAOKE_WORDS) {
      // 词级：每个词一个 span，中文词之间不加空格（按原样拼接）
      for (const w of words) {
        const span = el("span", { class: "w", text: w.w });
        span.dataset.s = String(w.s);
        span.dataset.e = String(w.e);
        textNode.appendChild(span);
        wordNodes.push(span);
      }
    } else if (words.length) {
      // 长句降级：只保留整句高亮，避免 DOM 过多（性能门禁）
      textNode.textContent = u.text;
      wordNodes = [];
    } else {
      textNode.textContent = u.text;
    }

    const node = el("div", {
      class: "utt",
      "data-id": u.id,
      style: { borderLeftColor: u.color || "transparent" },
    });
    node.appendChild(head);
    node.appendChild(textNode);
    if (u.flags && u.flags.length) {
      const f = el("div", { class: "utt-flags" });
      for (const flag of u.flags) f.appendChild(el("span", { class: "tag " + (flag.cls || ""), text: flag.text }));
      node.appendChild(f);
    }
    node.addEventListener("click", (ev) => {
      if (o.onRowClick) o.onRowClick(u, ev);
    });
    node.addEventListener("dblclick", () => {
      if (o.onRowDblClick) o.onRowDblClick(u);
    });
    return { node, wordNodes };
  }

  /** 只渲染视口范围内的行；已挂载的行只改 top。 */
  function render() {
    rafId = 0;
    if (!view.length) {
      for (const [, m] of mounted) m.node.remove();
      mounted.clear();
      vpad.style.height = "0px";
      return;
    }
    const scrollTop = scroller.scrollTop;
    const vh = scroller.clientHeight || 600;
    const from = Math.max(0, indexAt(Math.max(0, scrollTop - OVERSCAN)));
    const to = Math.min(view.length - 1, indexAt(scrollTop + vh + OVERSCAN));

    const keep = new Set();
    for (let i = from; i <= to; i += 1) {
      const u = view[i];
      keep.add(u.id);
      let m = mounted.get(u.id);
      if (!m) {
        m = buildRow(u);
        mounted.set(u.id, m);
        vpad.appendChild(m.node);
      }
      const top = tops[i];
      m.node.style.top = top + "px";
      // 量真实高度回填（只在估算值可疑时量，避免每帧强制布局）
      const est = heights.get(u.id);
      if (est === undefined) {
        heights.set(u.id, estHeight(u));
        pendingMeasure = true;
      } else if (!u._measured) {
        const real = m.node.offsetHeight;
        u._measured = true;
        if (Math.abs(real - est) > 1) {
          heights.set(u.id, real);
          pendingMeasure = true;
        }
      }
      if (u.id === activeId) m.node.classList.add("active");
    }
    for (const [id, m] of mounted) {
      if (!keep.has(id)) {
        m.node.remove();
        mounted.delete(id);
      }
    }
    if (pendingMeasure) {
      pendingMeasure = false;
      relayout();
      // 重排后再补一次位置（高度变了 top 会漂）
      for (let i = from; i <= to; i += 1) {
        const m = mounted.get(view[i].id);
        if (m) m.node.style.top = tops[i] + "px";
      }
    }
  }

  function scheduleRender() {
    if (!rafId) rafId = requestAnimationFrame(render);
  }

  scroller.addEventListener("scroll", () => {
    scheduleRender();
  }, { passive: true });

  /** 用户主动滚动（滚轮/拖动/触摸/键盘）→ 暂停自动跟随 3s（TC-035）。 */
  for (const evName of ["wheel", "touchstart", "keydown"]) {
    scroller.addEventListener(evName, () => { userScrolledAt = Date.now(); }, { passive: true });
  }
  // 拖动滚动条也算用户操作：scrollTop 变化但我们没请求滚动时
  let programmatic = false;
  scroller.addEventListener("scroll", () => {
    if (!programmatic) userScrolledAt = Date.now();
  }, { passive: true });

  function scrollToPx(px, { center = true, force = false } = {}) {
    if (!force && Date.now() - userScrolledAt < USER_SCROLL_LOCK_MS) return false;
    const vh = scroller.clientHeight || 600;
    const target = Math.max(0, center ? px - vh / 2 : px - 20);
    programmatic = true;
    scroller.scrollTop = target;
    scheduleRender();
    requestAnimationFrame(() => { programmatic = false; });
    return true;
  }

  // ---------------- 对外 API ----------------

  /**
   * 设置全量行。每行需含：id,start_ms,end_ms,text,words,speaker_raw,
   * color,name,match_state,stateTag,pctText,flags,hasFlags,durationText
   */
  function setRows(next) {
    rows = next || [];
    heights = new Map();
    for (const u of rows) delete u._measured;   // 换数据集后必须重新量高
    for (const [, m] of mounted) m.node.remove();
    mounted.clear();
    activeId = null;
    clearLit();
    measureWidth();
    applyFilter();
  }

  let filterFn = null;
  let query = "";

  function applyFilter() {
    const q = query.trim().toLowerCase();
    view = rows.filter((u) => {
      if (filterFn && !filterFn(u)) return false;
      if (q && !String(u.text || "").toLowerCase().includes(q)) return false;
      return true;
    });
    for (const u of view) delete u._measured;
    relayout();
    scroller.scrollTop = 0;
    render();
  }

  function setFilter(fn) { filterFn = fn || null; applyFilter(); }
  function setQuery(s) { query = s || ""; applyFilter(); }

  function markFlags() {
    // hasFlags 影响估算高度，筛选/标注变化后需要重算
    for (const u of rows) u.hasFlags = !!(u.flags && u.flags.length);
  }

  /** 播放时刻回调（秒）：高亮 + 跟随 + 卡拉OK。由 player.onTime 驱动。 */
  function onTime(sec) {
    if (!view.length) return;
    const ms = sec * 1000;
    let i = indexAtTime(ms);
    // 落在间隙里：若已越过该行 end_ms 且下一行还没开始，取消高亮
    const u = view[i];
    if (!u) return;
    const inGap = ms > u.end_ms + 400 && (i + 1 >= view.length || ms < view[i + 1].start_ms);
    const id = inGap ? null : u.id;

    if (id !== activeId) {
      if (activeId) {
        const prev = mounted.get(activeId);
        if (prev) prev.node.classList.remove("active");
      }
      clearLit();
      activeId = id;
      if (activeId) {
        const m = mounted.get(activeId);
        if (m) m.node.classList.add("active");
        if (follow) {
          const idx = view.findIndex((x) => x.id === activeId);
          if (idx >= 0) scrollToPx(tops[idx], { center: true });
        }
      }
    }
    if (!activeId) return;
    const m = mounted.get(activeId);
    if (!m || !m.wordNodes.length || !karaoke) return;
    // 词级点亮：words 有序，线性扫描即可（单句词数已限 200）
    const list = m.wordNodes;
    let litTo = -1;
    for (let k = 0; k < list.length; k += 1) {
      const e = Number(list[k].dataset.e);
      if (e <= ms) litTo = k;
      else break;
    }
    // 增量更新：只改差异，避免每帧全量遍历 classList
    if (litNodes.length && litNodes[0].parentNode === list[0].parentNode) {
      const curLast = litNodes.length - 1;
      if (litTo > curLast) {
        for (let k = curLast + 1; k <= litTo; k += 1) { list[k].classList.add("lit"); litNodes.push(list[k]); }
      } else if (litTo < curLast) {
        for (let k = curLast; k > litTo; k -= 1) { const n = litNodes.pop(); n.classList.remove("lit"); }
      }
    } else {
      clearLit();
      for (let k = 0; k <= litTo; k += 1) { list[k].classList.add("lit"); litNodes.push(list[k]); }
    }
  }

  function scrollToUtt(id, { play = false } = {}) {
    const idx = view.findIndex((x) => x.id === id);
    if (idx < 0) return false;
    userScrolledAt = 0;   // 主动定位属于程序行为，解除静默
    scrollToPx(tops[idx], { center: true, force: true });
    if (play && o.onRowClick) {
      const m = mounted.get(id);
      if (m) m.node.click();
    }
    return true;
  }

  function setKaraoke(v) { karaoke = !!v; if (!karaoke) clearLit(); }
  function setFollow(v) { follow = !!v; }
  function getStats() {
    return { total: rows.length, visible: view.length, mounted: mounted.size, height: totalH };
  }
  function resize() {
    measureWidth();
    heights = new Map();
    for (const u of rows) delete u._measured;
    relayout();
    render();
  }

  markFlags();

  return {
    setRows,
    setFilter,
    setQuery,
    markFlags,
    onTime,
    scrollToUtt,
    setKaraoke,
    setFollow,
    getStats,
    resize,
    get view() { return view; },
    get rows() { return rows; },
    get activeId() { return activeId; },
    destroy() {
      if (rafId) cancelAnimationFrame(rafId);
      for (const [, m] of mounted) m.node.remove();
      mounted.clear();
    },
  };
}
