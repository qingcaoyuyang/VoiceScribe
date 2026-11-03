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
const MAX_KARAOKE_WORDS = 200;
const USER_SCROLL_LOCK_MS = 3000;   // 用户手动滚动后的跟随静默期
const DBLCLICK_MS = 230;     // 单击/双击判别窗口（T-211）：等这么久没第二击才算「单击」

/** 估算一行文本占几个显示行：CJK 记 1 个字宽，ASCII 记 0.55。 */
function textUnits(s) {
  let n = 0;
  for (const ch of String(s || "")) n += /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]/.test(ch) ? 1 : 0.55;
  return n;
}

/**
 * T-203 标点回贴：ASR 的词级结果（words）里没有标点，而整句 text 里有 ——
 * 词级渲染每个词一个 span 时标点就丢了，用户看到「阅读态缺标点、双击编辑又都在」，
 * 而且改过一句（后端清空 words）后全篇标点突然「长出来」，前后不一致。
 * 这里把 text 按词序列切开，让每个 span 显示「该词 + 紧随其后的标点」，
 * 阅读态与编辑态完全一致，卡拉OK高亮仍按词逐个点亮（dataset.s/e 不变）。
 * @returns {string[]|null} 每个词对应的展示片段；对齐失败返回 null（调用方回退整句文本）。
 */
function alignPunct(text, words) {
  const t = String(text || "");
  if (!t || !words.length) return null;
  // 逐词在 text 里顺序定位（indexOf 从上一个词的末尾继续，容忍重复字/词）
  const starts = [];
  let cur = 0;
  for (const w of words) {
    const s = String((w && w.w) || "");
    if (!s) return null;
    const idx = t.indexOf(s, cur);
    if (idx < 0) return null;   // 文本被改过但词还在：宁可不猜，回退整句
    starts.push(idx);
    cur = idx + s.length;
  }
  const segs = [];
  for (let k = 0; k < starts.length; k += 1) {
    const from = k === 0 ? 0 : starts[k];                       // 首个 span 带上句首标点
    const to = k + 1 < starts.length ? starts[k + 1] : t.length; // 词间/句尾标点归前一个词
    segs.push(t.slice(from, to));
  }
  return segs;
}

/**
 * @param {object} o
 * @param {HTMLElement} o.scroller  #scroller
 * @param {HTMLElement} o.vpad      #vpad（高度由本模块撑开）
 * @param {(u:object, ev:MouseEvent)=>void} [o.onRowClick]
 * @param {(u:object)=>Promise<void>} [o.onCommitText] 行内编辑提交（T-105）；不提供则禁用双击编辑
 * @param {(u:object)=>void} [o.onRowEdit]  提供时行内出现 ✎ 校准按钮（优化点1）
 * @param {(n:number)=>void} [o.onSelectionChange] 多选数量变化（T-104）
 * @param {(u:object, ms:number)=>void} [o.onWordClick] 点某个词 → 从该词时刻播放（T-204）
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
  let selected = new Set();  // 多选（T-104）：批量只作用用户点名的那几句
  let lastPickIdx = -1;      // Shift 连选的锚点
  let editing = null;        // 行内编辑态 {u, ta, idx}
  let finishing = false;

  function measureWidth() {
    const w = vpad.clientWidth || scroller.clientWidth || 800;
    charsPerLine = Math.max(18, Math.floor((w - 34) / 14));
  }

  function estHeight(u) {
    const cached = heights.get(u.id);
    if (cached) return cached;
    const mainText = u.translationMode === "second_only" && u.translationText
      ? u.translationText : u.text;
    let lines = Math.max(1, Math.ceil(textUnits(mainText) / charsPerLine));
    if (u.translationMode === "bilingual" && u.translationText) {
      lines += Math.max(1, Math.ceil(textUnits(u.translationText) / charsPerLine));
    }
    // T-210：标记（不可建库/已改判…）已并入 head 行，不再单独占一行高度
    return ROW_BASE_H + lines * LINE_H;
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
      // T-208：未量过的行高度按 0 算会让二分查找的「底边」塌成 tops[mid]，
      // 首帧（切筛选后 heights 还是空的）indexAt(0) 会误判成 1 —— 第一行永远
      // 不挂载、也永远量不到高度，列表就永久少一行（用户看到「标 3 条只显示 2 条」）。
      // 未测量时回落到估算高度，保证 bottom > tops[mid] 的单调性。
      const bottom = tops[mid] + (heights.get(view[mid].id) || estHeight(view[mid]));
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
    // T-211 单击/双击判别：双击的第一击会先冒出一个 click。
    // 不判别的话「双击改文字」会顺带把这句从头播一遍（用户原话：双击就是双击）。
    // 代价是单击播放延迟 DBLCLICK_MS 才响应 —— 换取「双击绝不触播放」。
    let clickTimer = 0;
    const scheduleClick = (fn) => {
      if (clickTimer) clearTimeout(clickTimer);
      clickTimer = setTimeout(() => { clickTimer = 0; fn(); }, DBLCLICK_MS);
    };
    const cancelClick = () => { if (clickTimer) { clearTimeout(clickTimer); clickTimer = 0; } };
    // 多选（T-104）：勾选不能触发「点了就播」，所以自己管状态 + 阻止冒泡。
    const pick = el("input", { type: "checkbox", class: "utt-pick",
      title: "选中这一句（按住 Shift 可连选一段）" });
    pick.checked = selected.has(u.id);
    pick.addEventListener("click", (ev) => {
      ev.stopPropagation();
      ev.preventDefault();
      const i = view.findIndex((x) => x.id === u.id);
      const turnOn = !selected.has(u.id);
      if (ev.shiftKey && lastPickIdx >= 0 && i >= 0) pickRange(lastPickIdx, i, turnOn);
      else if (turnOn) selected.add(u.id);
      else selected.delete(u.id);
      lastPickIdx = i;
      syncPicks();
    });
    head.appendChild(pick);
    // T-201 行编码：用户原话「每一行的讲话需要有一个编码」，好让他能口述「第 12 到第 40 句
    // 都改成某人」。编码 = 全工程顺序号（1-based），不随筛选/搜索变化，按它取数永远可预期。
    if (u.no) {
      head.appendChild(el("span", {
        class: "utt-no",
        text: "#" + u.no,
        title: "第 " + u.no + " 句（全工程顺序号）· 可用「批量改派」按编码区间批量改",
      }));
    }
    head.appendChild(el("span", { class: "utt-time", text: fmtClock(u.start_ms) }));
    const who = el("span", { class: "utt-who" });
    who.appendChild(el("i", { class: "swatch", style: { background: u.color || "#3b82f6" } }));
    who.appendChild(document.createTextNode(u.name || "说话人" + u.speaker_raw));
    head.appendChild(who);
    if (u.stateTag) head.appendChild(el("span", { class: "tag " + u.match_state, text: u.stateTag }));
    if (u.pctText) head.appendChild(el("span", { class: "utt-pct", text: u.pctText }));
    if (u.durationText) head.appendChild(el("span", { class: "utt-pct", text: u.durationText }));
    // T-210：标记（不可建库/已改判/疑似错分…）排在姓名同一行，不再单独占一行省空间
    if (u.flags && u.flags.length) {
      for (const flag of u.flags) head.appendChild(el("span", { class: "tag " + (flag.cls || ""), text: flag.text }));
    }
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

    const secondOnly = u.translationMode === "second_only" && Boolean(u.translationText);
    const textNode = el("div", { class: "utt-text" });
    let wordNodes = [];
    const words = Array.isArray(u.words) ? u.words : [];
    // T-203：词级渲染时把 text 里的标点回贴到词 span（阅读态不再缺标点）
    const segs = words.length && words.length <= MAX_KARAOKE_WORDS
      ? alignPunct(u.text, words) : null;
    if (segs && !secondOnly) {
      // 词级：每个词一个 span，中文词之间不加空格（按原样拼接）
      for (let k = 0; k < words.length; k += 1) {
        const w = words[k];
        const span = el("span", { class: "w", text: segs[k] });
        span.dataset.s = String(w.s);
        span.dataset.e = String(w.e);
        if (o.onWordClick) {
          // T-204：长句不必从头听 —— 点哪个词就从哪个词播（stopPropagation 避免又触发行点击）
          span.addEventListener("click", (ev) => {
            ev.stopPropagation();
            o.onWordClick(u, Number(w.s));
          });
          span.style.cursor = "pointer";
          span.title = "从这个词开始播放";
        }
        textNode.appendChild(span);
        wordNodes.push(span);
      }
    } else {
      // 无词级时间戳 / 长句降级 / second_only → 整句文本（整句高亮）。
      // second_only 没有第二语言的词级时间轴，因此诚实地降级为整句高亮。
      textNode.textContent = secondOnly ? u.translationText : u.text;
      wordNodes = [];
    }
    let translationNode = null;
    if (u.translationMode === "bilingual" && u.translationText) {
      translationNode = el("div", {
        class: "utt-translation",
        lang: u.translation?.lang || undefined,
        text: u.translationText,
      });
    }

    const node = el("div", {
      class: "utt" + (u.is_filler ? " is-filler" : ""),
      "data-id": u.id,
      style: { borderLeftColor: u.color || "transparent" },
    });
    if (u.is_filler) node.title = "纯语气词：已弱化显示，原句与时间轴仍完整保留";
    node.appendChild(head);
    node.appendChild(textNode);
    if (translationNode) node.appendChild(translationNode);
    node.addEventListener("click", (ev) => {
      // T-211：先挂起 DBLCLICK_MS —— 双击的第二击到来时会 cancelClick，播放不会被触发；
      // T-209：这里不再调 scrollToUtt（行点击只管播放，列表停在用户当前的滚动位置）
      if (o.onRowClick) scheduleClick(() => o.onRowClick(u, ev));
    });
    // T-105：双击直接进行内编辑（改文字是最高频动作，不该再弹窗里点一次）
    node.addEventListener("dblclick", (ev) => {
      ev.preventDefault();
      cancelClick();      // T-211：吞掉第一击挂起的「整句从头播」
      openEditor(u);
    });
    return { node, wordNodes, pick, textNode, translationNode };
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
      m.node.classList.toggle("selected", selected.has(u.id));
      if (m.pick) m.pick.checked = selected.has(u.id);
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
      // 正在编辑的行不回收：用户还在敲字，行被移出 DOM 就白敲了
      if (!keep.has(id) && (!editing || editing.u.id !== id)) {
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

  // ---------------- 多选（T-104） ----------------

  function pickRange(a, b, on) {
    for (let i = Math.min(a, b); i <= Math.max(a, b); i += 1) {
      const u = view[i];
      if (!u) continue;
      if (on) selected.add(u.id);
      else selected.delete(u.id);
    }
  }

  function syncPicks() {
    for (const u of view) {
      const m = mounted.get(u.id);
      if (!m) continue;
      if (m.pick) m.pick.checked = selected.has(u.id);
      m.node.classList.toggle("selected", selected.has(u.id));
    }
    if (o.onSelectionChange) o.onSelectionChange(selected.size);
  }

  function clearSelection() {
    if (!selected.size) return;
    selected = new Set();
    syncPicks();
  }

  // ---------------- 行内编辑（T-105） ----------------

  function openEditor(u) {
    if (!o.onCommitText || u.locked) return;
    if (editing) finishEdit(true, 0);
    const m = mounted.get(u.id);
    if (!m || !m.textNode) return;
    const ta = el("textarea", { class: "utt-inline", rows: "1", spellcheck: "false" });
    ta.value = u.text || "";
    m.textNode.replaceWith(ta);
    editing = { u, ta, idx: view.findIndex((x) => x.id === u.id) };
    const grow = () => {
      ta.style.height = "auto";
      ta.style.height = Math.max(24, ta.scrollHeight) + "px";
    };
    grow();
    ta.addEventListener("input", grow);
    // Enter 提交并跳到下一句、Tab 同理、Esc 放弃；Shift+Enter 才是换行
    ta.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") { ev.preventDefault(); finishEdit(false, 0); }
      else if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); finishEdit(true, 1); }
      else if (ev.key === "Tab") { ev.preventDefault(); finishEdit(true, ev.shiftKey ? -1 : 1); }
    });
    ta.addEventListener("click", (ev) => ev.stopPropagation());
    ta.addEventListener("dblclick", (ev) => ev.stopPropagation());
    ta.addEventListener("blur", () => { if (editing && editing.ta === ta) finishEdit(true, 0); });
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }

  function startEditAt(idx) {
    if (idx < 0 || idx >= view.length) return;
    scrollToPx(tops[idx], { center: true, force: true });
    render();
    openEditor(view[idx]);
  }

  async function finishEdit(commit, moveDir) {
    if (!editing || finishing) return;
    const { u, ta, idx } = editing;
    editing = null;
    finishing = true;
    const text = ta.value.trim();
    const m = mounted.get(u.id);
    if (m) { mounted.delete(u.id); m.node.remove(); }
    try {
      if (commit && text && text !== u.text) {
        u.text = text;                    // 乐观更新：reload 会以库为准覆盖
        await o.onCommitText(u, text);    // project.js 负责 PATCH + 重拉
      }
    } catch { /* onCommitText 自己 toast 错误 */ }
    finishing = false;
    if (moveDir) startEditAt(idx + moveDir);
    else scheduleRender();
  }

  /**
   * 设置全量行。每行需含：id,start_ms,end_ms,text,words,speaker_raw,
   * color,name,match_state,stateTag,pctText,flags,durationText
   */
  function setRows(next) {
    rows = next || [];
    // 选中集跟着新数据走：被合并/删除的句子自动掉队，其余保留
    const ids = new Set(rows.map((u) => u.id));
    selected = new Set([...selected].filter((x) => ids.has(x)));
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
    // 筛选一变，被隐藏句子的「选中」就看不见了 → 宁可清空，也不要误改看不见的句子
    clearSelection();
    const q = query.trim().toLowerCase();
    view = rows.filter((u) => {
      if (filterFn && !filterFn(u)) return false;
      if (q) {
        const original = String(u.text || "").toLowerCase();
        const translated = String(u.translationText || "").toLowerCase();
        if (!original.includes(q) && !translated.includes(q)) return false;
      }
      return true;
    });
    for (const u of view) delete u._measured;
    relayout();
    scroller.scrollTop = 0;
    render();
  }

  function setFilter(fn) { filterFn = fn || null; applyFilter(); }
  function setQuery(s) { query = s || ""; applyFilter(); }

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

  /** 「回到播放」：强制定位当前高亮句，并恢复自动滚动。 */
  function scrollToCurrent() {
    if (!activeId) return false;
    const idx = view.findIndex((x) => x.id === activeId);
    if (idx < 0) return false;
    follow = true;
    userScrolledAt = 0;
    return scrollToPx(tops[idx], { center: true, force: true });
  }

  function currentIndex() {
    if (activeId) {
      const hit = view.findIndex((u) => u.id === activeId);
      if (hit >= 0) return hit;
    }
    return Math.max(0, indexAt(Math.max(0, scroller.scrollTop)));
  }

  function stepCurrent(delta) {
    if (!view.length) return null;
    const base = currentIndex();
    const idx = Math.max(0, Math.min(view.length - 1, base + delta));
    const u = view[idx];
    if (!u) return null;
    if (activeId) {
      const prev = mounted.get(activeId);
      if (prev) prev.node.classList.remove("active");
    }
    activeId = u.id;
    scrollToUtt(u.id);
    scheduleRender();
    return u;
  }

  function editCurrent() {
    if (!view.length) return;
    startEditAt(currentIndex());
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

  return {
    setRows,
    setFilter,
    setQuery,
    onTime,
    scrollToUtt,
    scrollToCurrent,
    stepCurrent,
    editCurrent,
    currentId: () => activeId,
    setKaraoke,
    setFollow,
    getStats,
    resize,
    selectedIds: () => [...selected],
    selectAllVisible() { for (const u of view) selected.add(u.id); syncPicks(); },
    clearSelection,
    get view() { return view; },
    destroy() {
      if (rafId) cancelAnimationFrame(rafId);
      for (const [, m] of mounted) m.node.remove();
      mounted.clear();
    },
  };
}
