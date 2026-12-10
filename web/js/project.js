/**
 * project.js —— 工程详情页装配（T-028~T-052，页面唯一入口）
 *
 * 负责把三个模块拼成一个工作台：
 *   player.js     波形 + 说话人色块 + 播放控制
 *   transcript.js 虚拟滚动逐字稿 + 双向跟随 + 卡拉OK
 *   annotate.js   标注弹窗
 * 外加：进度面板（处理中/失败可续跑）、筛选、搜索、说话人卡片、合并提示、导出/改名/删除。
 *
 * 数据只拉两次：/projects/{pid}（工程+统计）、/transcript（全量逐字稿+人员索引）、
 * /speakers（说话人卡片）。标注保存后整体重拉，保证视图与库一致（不本地打补丁）。
 */
"use strict";

import {
  STATE_LABEL, STATUS_LABEL, VS, dialog, el, fmtClock, fmtDate, fmtDur, fmtSize,
  costVisible, cssColor, initChrome, pidFromUrl, qs, toast, toastError,
} from "./api.js";
import { createPlayer } from "./player.js";
import { createJobStack, createProgressPanel } from "./progress.js";
import { createTranscript } from "./transcript.js";
import { openSpeakerDialog, openTextDialog, openUttDialog, paletteColorAt } from "./annotate.js";
import { openMatchAnalysisDialog, openQuickConfirmDialog } from "./match_ui.js";
import { createUndo } from "./undo.js";
import { openGlossaryDialog } from "./glossary.js";

const PID = pidFromUrl();
const byId = (id) => document.getElementById(id);
const TRANSLATION_LANG_LABEL = {
  en: "英语", zh: "简体中文", ja: "日语", ko: "韩语", fr: "法语",
  de: "德语", es: "西班牙语", ru: "俄语", pt: "葡萄牙语", it: "意大利语", ar: "阿拉伯语",
};

/** 说话人栏展开/收起（v0.14.0）：版面紧张时把右侧整栏让给逐字稿。
 *  偏好存 localStorage —— 这是「我怎么用这个页面」的选择，不该每次重来。 */
const RAIL_KEY = "vs_project_rail";           // "1" = 展开（默认），"0" = 收起
function railOpen() { try { return localStorage.getItem(RAIL_KEY) !== "0"; } catch { return true; } }
function setRailOpen(on) {
  const d = document.querySelector(".detail");
  if (d) d.classList.toggle("rail-hidden", !on);
  const btn = byId("btn-toggle-rail");
  if (btn) {
    btn.textContent = on ? "收起侧栏" : "展开侧栏";
    btn.title = on ? "收起右侧会议导航，把版面全留给逐字稿" : "展开右侧会议导航";
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }
  try { localStorage.setItem(RAIL_KEY, on ? "1" : "0"); } catch { /* 存不下只在本次会话生效 */ }
  // 面板宽度变了 → 虚拟列表要按新宽度重算每行占几行文字，否则行高会整体偏一格
  if (S.list) setTimeout(() => S.list.resize(), 30);
  fitTranscriptHeight();
}

/** 逐字稿不再使用固定 70vh：量它距文档顶部的实际位置，把窗口剩余高度交给列表。
 *  这样窗口变大/变小、筛选条换高或播放器展开时，内层滚动区域都会同步调整。 */
let fitTranscriptRaf = 0;
function fitTranscriptHeight() {
  if (fitTranscriptRaf) cancelAnimationFrame(fitTranscriptRaf);
  fitTranscriptRaf = requestAnimationFrame(() => {
    fitTranscriptRaf = 0;
    const scroller = byId("scroller");
    if (!scroller || !S.transcript) return;
    const rect = scroller.getBoundingClientRect();
    const topInDoc = rect.top + window.scrollY;
    const available = window.innerHeight - Math.max(0, topInDoc) - 28;
    const height = Math.max(320, Math.min(1100, available));
    scroller.style.height = height + "px";
    if (S.list) S.list.resize();
  });
}

/** 触发浏览器下载（导出逐字稿/纪要/工程包共用）。 */
function saveBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: filename });
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
}

// ---------------- 页面状态（单例，随重拉更新）----------------
const S = {
  project: null,
  transcript: null,
  spkCards: null,
  hints: [],
  library: [],          // 全库人员（标注弹窗用：/transcript 的 speaker_index 不含 archived 标记）
  confirmPct: 0.65,     // 当前自动认名相对阈值（来自 /api/settings，文案不得硬编码）
  player: null,
  list: null,
  progressPanel: null,
  jobStack: null,
  chapters: [],
  chaptersLoaded: false,
  chapterReadiness: null,
  speakerQuery: "",
  notesOpen: false,
  undo: null,            // 撤销/重做（T-103）：四类改认名/改文字动作的写库回退
  costs: null,           // 成本看板（T-143）：本月 AI 花费与预算，用于顶部超预算提示
  panelHost: null,       // 分离质检 / 工程信息弹窗开着时记 {kind, el}：面板里的动作（复核错分 /
                         // 听判）会触发整页 reload()，重渲染必须写回那个弹窗容器，否则用户
                         // 对着弹窗看到的是一份旧数据。带 kind 是因为 loadAll 会同时调两个
                         // 渲染函数，没有 kind 的话另一个面板会把手上的弹窗内容顶掉。
  filter: { kind: "all", value: null },   // kind: all | speaker | raw | state
  query: "",
};

/** 给一行 utterance 补上展示字段（颜色/姓名/百分比/标记），transcript 直接用。 */
function decorate(u, speakerIndex) {
  const sid = u.speaker_id;
  const info = sid ? speakerIndex[sid] : null;
  const raw = u.speaker_raw;
  const color = info ? info.color : rawColor(raw);
  const name = info ? info.name : null;
  const top = Array.isArray(u.candidates) && u.candidates.length ? u.candidates[0] : null;
  const flags = [];
  if (u.corrected) flags.push({ text: "已改判", cls: "manual" });
  // S2 复核（T-111）：这句的声纹更像另一个编号 → 在逐字稿里就能看见，点开关联面板可一键改派
  if (u.recheck_flag) flags.push({ text: "疑似说话人" + u.recheck_flag, cls: "candidate" });
  if (!u.enrollable && u.match_state === "short_follow") flags.push({ text: "短片段·继承上一句", cls: "short_follow" });
  else if (!u.enrollable) flags.push({ text: "不可建库", cls: "" });
  if (u.quality !== null && u.quality !== undefined && Number(u.quality) < 0.35) {
    flags.push({ text: "音质偏低", cls: "candidate" });
  }
  const translationMode = S.transcript?.project?.translation?.display_mode || "bilingual";
  const translationText = u.translation?.usable ? String(u.translation.text || "") : "";
  return {
    ...u,
    // T-201 行编码：全工程 1-based 顺序号（= 逐字稿左侧的 #N）。用户口述「第 12 到第 40 句」
    // 时按它取数；与筛选/搜索无关，所以「按编码区间改派」的结果永远可预期。
    no: (Number(u.seq) || 0) + 1,
    color,
    name: name || "说话人 " + raw,
    flags,
    stateTag: u.match_state && u.match_state !== "auto" ? (STATE_LABEL[u.match_state] || u.match_state) : "",
    // 待确认 → 显示 Top-1 候选与百分比；已认名 → 显示认名时的置信度
    pctText: u.match_state === "candidate" && top
      ? (top.pct * 100).toFixed(0) + "% → " + (top.name || "?")
      : (u.match_state === "auto" && u.confidence ? (Number(u.confidence) * 100).toFixed(0) + "%" : ""),
    durationText: u.seg_dur_ms ? (u.seg_dur_ms / 1000).toFixed(1) + "s" : "",
    translationMode,
    translationText,
    translationStatus: u.translation?.status || "missing",
  };
}

// raw 编号的稳定配色 = **后端 palette_color 的逐值同一实现**（annotate.js 的黄金角算法）。
// 这里直接复用，而不是各写一份「10 色循环」：那样逐字稿行色会和右侧卡片色对不上
// （卡片色走后端 palette_color，这里走旧的 10 色循环，第 2 个人起就分叉）。
function rawColor(raw) { return paletteColorAt((Number(raw) || 1) - 1); }

// ---------------- 数据加载 ----------------

async function loadAll({ keepScroll = false } = {}) {
  const prev = keepScroll && S.list ? byId("scroller").scrollTop : 0;
  const [proj, tr, spk, hints, lib, costs] = await Promise.all([
    VS.getProject(PID),
    VS.transcript(PID, true),
    VS.projectSpeakers(PID),
    VS.mergeHints(PID, true).catch(() => ({ hints: [] })),
    VS.speakers(false).catch(() => ({ items: [] })),
    VS.costs().catch(() => null),
  ]);
  // 工程页的卡拉OK默认值来自设置，而不是 HTML 的 checked 属性（BUG-18）。
  // 读不到设置就保留页面默认，不因为一个偏好项挡住整页。
  try {
    const cfg = await VS.settings();
    const karaoke = Boolean((cfg.tunable || {}).karaoke_enabled);
    const pct = Number((cfg.tunable || {}).auto_confirm_pct);
    if (Number.isFinite(pct) && pct > 0 && pct <= 1) S.confirmPct = pct;
    byId("opt-karaoke").checked = karaoke;
    if (S.list) S.list.setKaraoke(karaoke);
  } catch { /* 设置读取失败：使用当前页面默认值 */ }
  S.project = proj;
  S.transcript = tr;
  S.spkCards = spk;
  S.hints = hints.hints || [];
  S.library = (lib.items || []).map((s) => ({ id: s.id, name: s.name, color: s.color, archived: s.archived }));
  S.costs = costs;
  renderHeader();
  renderEmpty();
  renderFilters();
  renderRows();
  renderSpeakerPanel();
  renderInfo();
  renderSeparation();
  renderRegions();
  if (tr.degraded) {
    const hidden = Math.max(0, Number(tr.total || 0) - Number(tr.loaded || 0));
    const host = byId("transcript-degraded-host");
    const tip = el("div", {
      class: "card tight",
      style: { marginBottom: "8px", borderColor: "var(--warn)" },
      text: "逐字稿共 " + Number(tr.total || 0).toLocaleString() + " 句；为保证页面可打开，"
        + "当前只加载前 " + Number(tr.loaded || 0).toLocaleString() + " 句"
        + (hidden ? "，其余 " + hidden.toLocaleString() + " 句请用搜索/筛选或导出查看" : "") + "。",
    });
    if (host) host.replaceChildren(tip);
  } else {
    const host = byId("transcript-degraded-host");
    if (host) host.replaceChildren();
  }
  if (keepScroll && S.list) byId("scroller").scrollTop = prev;
  fitTranscriptHeight();
}

function renderRows() {
  const tr = S.transcript;
  if (!tr) return;
  const idx = tr.speaker_index || {};
  const rows = tr.utterances.map((u) => decorate(u, idx));
  if (!S.list) {
    S.list = createTranscript({
      scroller: byId("scroller"),
      vpad: byId("vpad"),
      onRowClick: (u) => onRowClick(u),
      // T-204：点句中某个词 → 从该词开始播（长句不必从头听；行点击仍是「整句从头播」）
      onWordClick: (u, ms) => {
        if (!S.player) return;
        S.player.seekMs(ms, { play: true });
      },
      // T-105：双击 = 行内直接改文字（最快路径，见 transcript.js）；Esc 放弃、Tab 下一句。
      onCommitText: (u, text) =>
        S.undo.capture("改文字", [u.id], ["text"], () => VS.patchUtterance(PID, u.id, { text })),
    // ✎ 按钮 = 完整弹窗（改文字 / 改说话人，可试听库里每个人的历史样本）。
      onRowEdit: (u) => openUttDialog(uttDialogOpts(u, "改判 / 建档")),
      onSelectionChange: onSelectionChange,
    });
  }
  S.list.setRows(rows);
  // setRows 之前 S.list 可能刚创建，内部默认 karaoke=true；这里补一次，
  // 让设置页关闭卡拉OK后首次打开工程也立即生效（BUG-18）。
  S.list.setKaraoke(Boolean(byId("opt-karaoke").checked));
  applyFilterTo();
  renderTranslationButton();
  const st = S.list.getStats();
  byId("t-foot").textContent =
    "共 " + tr.stats.utterance_count + " 句 · " + tr.stats.word_count + " 词 · " +
    tr.stats.char_count + " 字 · 当前显示 " + st.visible + " 句" +
    (tr.degraded ? "（仅已加载部分）" : "");
}

// ---------------- 章节：整篇语义时间线 ----------------

function jumpToChapter(ch) {
  setFilter({ kind: "all", value: null });
  if (S.list && ch.start_utterance_id) S.list.scrollToUtt(ch.start_utterance_id);
  if (S.player) S.player.seekMs(ch.start_ms, { play: true });
}

function editChapter(ch) {
  const title = el("input", { type: "text", value: ch.title || "" });
  const summary = el("textarea", { rows: "4", style: { width: "100%" },
    value: ch.summary || "", placeholder: "用一句话概括这一章的核心议题、目标和结论" });
  const points = el("textarea", { rows: "7", style: { width: "100%" },
    value: (ch.points || []).join("\n"), placeholder: "每行一条具体事项、决定、数字或下一步" });
  const body = el("div", {}, [
    el("label", { class: "field-label", text: "章节标题" }),
    title,
    el("label", { class: "field-label", style: { marginTop: "12px" }, text: "整章概述" }),
    summary,
    el("label", { class: "field-label", style: { marginTop: "12px" }, text: "明细事项" }),
    points,
    el("div", { class: "small muted", style: { marginTop: "8px" },
      text: "每行一条，建议 2–5 条。只改章节内容，不改逐字稿、时间轴或说话人。" }),
  ]);
  const d = dialog("编辑章节", body, {
    wide: true,
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      el("button", { class: "btn primary", text: "保存", onclick: async () => {
        try {
          await VS.patchChapter(PID, ch.id, {
            title: title.value.trim(),
            summary: summary.value.trim(),
            points: points.value.split("\n").map((s) => s.trim()).filter(Boolean),
          });
          d.close();
          await loadChapters({ auto: false });
          toast("章节已更新", "ok");
        } catch (err) { toastError(err); }
      } }),
    ],
  });
}

async function confirmGenerateChapters() {
  let estimate;
  try {
    estimate = await VS.chapterEstimate(PID);
  } catch (err) {
    toastError(err);
    return;
  }
  const cost = estimate.cost_estimate || {};
  const provider = estimate.provider || {};
  const range = cost.priced
    ? "¥" + Number(cost.min_yuan || 0).toFixed(3) + "–" + Number(cost.max_yuan || 0).toFixed(3)
    : "Provider 未配置单价，无法预估金额";
  let d;
  const start = el("button", { class: "btn primary", text: "开始整理章节",
    onclick: async () => {
      start.disabled = true;
      start.textContent = "正在入队…";
      try {
        await VS.generateChapters(PID, {
          provider_id: provider.id || undefined,
          confirm: true,
        });
        d.close();
        S.jobStack?.refresh();
        toast("章节整理已开始，可在顶部「后台任务」持续查看进度", "ok", 6000);
      } catch (err) {
        toastError(err);
        start.disabled = false;
        start.textContent = "开始整理章节";
      }
    } });
  d = dialog("按整篇语义整理章节", el("div", {}, [
    el("p", { class: "small", style: { margin: "0 0 10px" },
      text: "系统会先理解全文的分段议题，再从整场会议视角划分章节、提炼标题与明细。"
        + "生成期间旧章节保持可用；成功后一次性覆盖，失败不会破坏已有章节。" }),
    el("dl", { class: "kv" }, [
      el("dt", { text: "模型" }),
      el("dd", { text: (provider.name || "默认 Provider") + " / " + (provider.model || "—") }),
      el("dt", { text: "逐字稿" }),
      el("dd", { text: Number(cost.sentences || 0).toLocaleString() + " 句 · " +
        Number(cost.chars || 0).toLocaleString() + " 字" }),
      el("dt", { text: "预计调用" }),
      el("dd", { text: Number(cost.min_calls || 0) + "–" + Number(cost.max_calls || 0) + " 次" }),
      el("dt", { text: "预计费用" }),
      el("dd", { text: range }),
    ]),
    el("p", { class: "xs muted", style: { marginBottom: 0 }, text: cost.basis || "" }),
  ]), {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      start,
    ],
  });
}

function chapterEmpty(host) {
  const ready = Boolean(S.chapterReadiness && S.chapterReadiness.can_generate);
  const reason = (S.chapterReadiness && S.chapterReadiness.reason) || "章节尚未生成";
  const body = el("div", { class: "chapter-empty" }, [
    el("span", { class: "chapter-empty-mark", text: ready ? "章" : "锁" }),
    el("strong", { text: ready ? "还没有章节" : "暂时不能整理章节" }),
    el("p", { text: ready
      ? "会议完成后，AI 会通读整篇逐字稿，按真实议题与阶段整理章节。"
      : reason }),
  ]);
  if (ready) {
    body.appendChild(el("button", {
      class: "btn primary sm", type: "button", text: "整理章节",
      onclick: () => confirmGenerateChapters(),
    }));
  }
  host.replaceChildren(body);
}

function renderChapterTimeline() {
  const host = byId("chapter-timeline");
  if (!host) return;
  const chapters = S.chapters || [];
  const legacy = chapters.some((ch) =>
    !["llm-global-v1", "llm-map-reduce-v1"].includes(String(ch.method || "")));
  const meta = byId("chapters-meta");
  if (meta) meta.textContent = chapters.length
    ? chapters.length + " 章 · 点击定位"
    : ((S.chapterReadiness && S.chapterReadiness.can_generate) ? "可开始整理" : "完成会议后可用");
  if (!chapters.length) {
    chapterEmpty(host);
    return;
  }
  const list = el("div", { class: "chapter-timeline-list" });
  const canGenerate = Boolean(S.chapterReadiness && S.chapterReadiness.can_generate);
  const toolbar = el("div", { class: "chapter-timeline-toolbar" }, [
    el("div", {}, [
      el("strong", { text: "会议脉络" }),
      el("span", { class: "small muted", text: chapters.length + " 个阶段" }),
    ]),
    canGenerate ? el("button", {
      class: "btn xs ghost", type: "button", text: "重新整理",
      title: "重新通读整篇逐字稿并覆盖当前章节；失败时保留现有章节",
      onclick: () => confirmGenerateChapters(),
    }) : null,
  ]);
  const legacyNote = legacy ? el("div", { class: "chapter-legacy-note", role: "status" }, [
    el("strong", { text: "这是旧版章节" }),
    el("span", { text: "旧版只按停顿切分，没有逐章明细。重新整理会通读全篇，成功后一次性覆盖。" }),
  ]) : null;
  for (const ch of chapters) {
    const points = Array.isArray(ch.points) ? ch.points : [];
    const item = el("article", {
      class: "chapter-stop", role: "button", tabindex: "0",
      "data-chapter-id": ch.id,
      title: "点击从 " + fmtClock(ch.start_ms) + " 开始播放",
    }, [
      el("div", { class: "chapter-stop-axis", "aria-hidden": "true" }, [
        el("span", { class: "chapter-stop-index", text: String(ch.idx + 1).padStart(2, "0") }),
        el("i", { class: "chapter-stop-arrow", text: "↓" }),
      ]),
      el("div", { class: "chapter-stop-body" }, [
        el("div", { class: "chapter-stop-meta" }, [
          el("span", { class: "chapter-time", text: fmtClock(ch.start_ms) + " – " + fmtClock(ch.end_ms) }),
          el("span", { class: "chapter-seq", text: "#" + (Number(ch.start_seq) + 1) +
            " – #" + (Number(ch.end_seq) + 1) }),
          el("span", { style: { flex: "1" } }),
          el("button", { class: "chapter-edit", type: "button", text: "✎",
            title: "编辑标题、概述与明细",
            onclick: (e) => { e.stopPropagation(); editChapter(ch); } }),
        ]),
        el("h3", { class: "chapter-title", text: ch.title }),
        ch.summary ? el("p", { class: "chapter-summary", text: ch.summary }) : null,
        points.length ? el("ul", { class: "chapter-points" },
          points.map((point) => el("li", { text: point }))) : null,
        el("span", { class: "chapter-play-hint", text: "▶ 从此章开始播放" }),
      ]),
    ]);
    item.addEventListener("click", () => jumpToChapter(ch));
    item.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); jumpToChapter(ch); }
    });
    list.appendChild(item);
  }
  host.replaceChildren(...[toolbar, legacyNote, list].filter(Boolean));
}

async function loadChapters({ auto = false } = {}) {
  try {
    const data = await VS.chapters(PID);
    S.chapters = data.items || [];
    S.chapterReadiness = data.readiness || null;
    S.chaptersLoaded = true;
    renderChapterTimeline();
  } catch (err) {
    // 章节是增强层：失败时保留逐字稿主流程，不弹错打断用户。
    S.chapters = [];
    S.chapterReadiness = null;
    renderChapterTimeline();
    console.warn("章节加载失败", err);
  }
  fitTranscriptHeight();
}

function libSpeakers() {
  // 优先用全库（跨工程复用）；库里没人时回落到本工程涉及的人员
  if (S.library.length) return S.library;
  const tr = S.transcript;
  if (!tr) return [];
  const idx = tr.speaker_index || {};
  return Object.entries(idx).map(([id, v]) => ({ id, name: v.name, color: v.color, archived: false }));
}

function applyFilterTo() {
  if (!S.list) return;
  const f = S.filter;
  S.list.setFilter((u) => {
    if (f.kind === "raw") return u.speaker_raw === f.value;
    // 已命名卡片：当前人的句子 + 同编号下还没归属的句子。
    // 排除已认给其他人的行，避免 A、B 混组时把 B 带进 A 的逐句处理；
    // 但不能再只按 speaker_id 筛，否则 no_need/short_follow 会全部消失。
    if (f.kind === "speaker") {
      return u.speaker_id === f.value
        || (u.speaker_raw === f.raw && !u.speaker_id);
    }
    if (f.kind === "state") return u.match_state === f.value;
    // T-205：「待确认」= candidate + new（与头部标签、后端 pending_count 同口径）
    if (f.kind === "pending") return u.match_state === "candidate" || u.match_state === "new";
    // S9：只看某一组里「没认给任何人」的句子（short_follow / 未认名）。
    // 这是用户发现「组里有 30 句还挂着『说话人 2』」之后的最近去处。
    // T-202：no_need 是用户的终局判定，不再算「未认名」等着处理（与后端 unnamed_n 同口径）
    if (f.kind === "unlabeled") {
      return u.speaker_raw === f.value && !u.speaker_id && u.match_state !== "no_need";
    }
    return true;
  });
  S.list.setQuery(S.query);
  const st = S.list.getStats();
  const q = S.query.trim();
  byId("q-info").textContent = q
    ? "命中 " + st.visible + " 句（含「" + q + "」）"
    : (f.kind === "all" ? "" : "已筛选 " + st.visible + " / " + st.total + " 句");
  // T-206：页脚「当前显示 N 句」此前只在整表加载时写一次，切筛选后不联动，
  // 用户看到「待确认筛选下仍显示 191 句」会以为筛选没生效。这里随筛选同步刷新。
  const tr2 = S.transcript;
  if (tr2 && tr2.stats) {
    byId("t-foot").textContent =
      "共 " + tr2.stats.utterance_count + " 句 · " + tr2.stats.word_count + " 词 · " +
      tr2.stats.char_count + " 字 · 当前显示 " + st.visible + " 句";
  }
}

// ---------------- 撤销 / 重做 + 多选批量（S1 T-103 / T-104）----------------

/** 某说话人组（speaker_raw）的全部句子 id —— 整组重认的撤销范围。 */
function groupUids(raw) {
  return ((S.transcript && S.transcript.utterances) || [])
    .filter((u) => u.speaker_raw === raw).map((u) => u.id);
}

/** 当前编号里已经归属某个人的句子（快速确认/逐句处理/跳到首段的唯一作用域）。 */
function speakerUids(raw, speakerId) {
  return ((S.transcript && S.transcript.utterances) || [])
    .filter((u) => u.speaker_raw === raw && u.speaker_id === speakerId)
    .map((u) => u.id);
}

/** 已命名卡片的“逐句处理”范围：当前人的句子 + 同编号下尚未归属的句子。
 *  这样卡片显示 182 段、逐句处理不会只剩 2 段；同时排除已经认给其他人的句子，
 *  不把 A、B 混组的 B 发言带进 A 的视图。 */
function speakerScopeUids(raw, speakerId) {
  return ((S.transcript && S.transcript.utterances) || [])
    .filter((u) => u.speaker_raw === raw
      && (u.speaker_id === speakerId || !u.speaker_id))
    .map((u) => u.id);
}

/** 当前卡片作用域的第一句开始时间：当前人 + 同编号未归属句。
 *  不能直接用整组 first_ms（混组时可能属于其他人员）；也不能只看 speaker_id，
 *  否则 no_need/short_follow 明明在逐句处理里，点“跳到首段”却跳不到它们。 */
function firstMsForSpeaker(raw, speakerId) {
  const rows = ((S.transcript && S.transcript.utterances) || [])
    .filter((u) => u.speaker_raw === raw
      && (u.speaker_id === speakerId || !u.speaker_id));
  if (!rows.length) return 0;
  return Math.min(...rows.map((u) => Number(u.start_ms) || 0));
}

/** 某个编号里**还没归属**的句子 id（宽口径，与后端 unnamed_rows / 界面 unnamed_count 一致）。
 *  混组那张「说话人 N」卡的作用域就是它：点它的按钮不能连累同组已认名的那几百句。 */
function unnamedUids(raw) {
  return ((S.transcript && S.transcript.utterances) || [])
    .filter((u) => u.speaker_raw === raw && !u.speaker_id && u.match_state !== "no_need")
    .map((u) => u.id);
}

/** 这张卡是不是「混组里那批没认名的句子」（kind="unnamed"）。
 *  它的所有动作都只作用于这批句子（后端 only_unnamed），不是整个编号。 */
function isUnnamedCard(card) { return Boolean(card) && card.kind === "unnamed"; }

/** 卡片动作的作用域 uid 列表：unnamed 卡只取未认名的，其余卡整组。 */
function cardUids(card) {
  return isUnnamedCard(card) ? unnamedUids(card.speaker_raw) : groupUids(card.speaker_raw);
}

/** 改派会动的四列：说话人 + 认名状态 + 是否人工校准 + 原说话人编号。
 *  speaker_raw 必须进快照：撤销认名后 undo.js 要靠它把「说话人 N」卡重新送到眼前；
 *  少了这一列，卡片虽然恢复，Cmd+Z 却无法定位（BUG-16）。 */
const MATCH_FIELDS = ["speaker_id", "match_state", "corrected"];
const RAW_MATCH_FIELDS = ["speaker_raw", ...MATCH_FIELDS];

/** v0.16.8：把「说话人 N / 还没认名的卡」带到用户眼前 —— 滚进视野 + 闪两下。
 *  连续几轮反馈「撤销认名后右侧找不到说话人 2」：卡片其实一直都在（第 3 张往后），
 *  病根是说话人栏太高而 sticky 失效、逐字稿又有自己的内层滚动条 —— 栏的下半部分
 *  在物理上根本滚不到（CSS 侧已修）。这里再主动把用户送到那张卡上，不必自己翻。
 *  pick 从「没有归属的卡」里挑一张；挑不到就取下标的第 0 张。 */
function revealSpeakerCard(pick, forceFlash) {
  const cards = (S.spkCards && S.spkCards.cards) || [];
  // 「说话人 N」有两个形态：混组补出来的 kind="unnamed"，以及整组都没认名的组卡（无归属）
  const loose = cards.filter((c) => isUnnamedCard(c) || !c.speaker_id);
  if (!loose.length) return;
  const target = pick(loose) || loose[0];
  if (!railOpen()) setRailOpen(true);            // 栏收着的时候先展开，否则找到了也看不见
  // 卡片本来就在视野里（顶部那排定位条就看得见）时不再强行滚动 —— 拦腰跳一下反而让人一愣。
  // 但「点了栏顶那一排按钮」必须给反馈：条一闪，用户才确认自己跳对了卡（forceFlash）。
  const btn = document.querySelector('#spk-list .spk-card[data-raw="' + target.speaker_raw
    + '"][data-kind="' + (isUnnamedCard(target) ? "unnamed" : "group") + '"]');
  const view = document.querySelector(".detail-rail > .card");
  const alnumVisible = !!(btn && view)
    && btn.getBoundingClientRect().top >= view.getBoundingClientRect().top - 4
    && btn.getBoundingClientRect().bottom <= view.getBoundingClientRect().bottom + 4;
  setTimeout(() => {
    const box = document.querySelector(".detail-rail > .card");   // 栏自己的滚动容器
    const list = byId("spk-list");
    if (!box || !list) return;
    const node = list.querySelector('.spk-card[data-raw="' + target.speaker_raw + '"][data-owned="0"]')
      || list.querySelector('.spk-card[data-raw="' + target.speaker_raw + '"][data-kind="unnamed"]');
    if (!node) return;
    const nr = node.getBoundingClientRect();
    const br = box.getBoundingClientRect();
    if (!alnumVisible || forceFlash) {
      box.scrollTop += (nr.top - br.top) - Math.max(8, (box.clientHeight - nr.height) / 2);
    }
    node.classList.remove("spk-flash");
    void node.offsetWidth;                       // 强制重排：连点两次也要能重播动画
    node.classList.add("spk-flash");
    setTimeout(() => node.classList.remove("spk-flash"), 3400);
  }, 60);
}

/** 这批句子里**原本已认名**的编号，按句数降序（撤销认名后只有它们会多出一张「说话人 N」卡）。
 *  一次撤销可能横跨几个编号（A、B 被并成一个编号的典型现场），所以要按优先级给一串。 */
function rawsWithOwner(utts) {
  const tally = new Map();
  for (const u of utts || []) {
    if (!u || !u.speaker_id) continue;
    const raw = String(u.speaker_raw);
    tally.set(raw, (tally.get(raw) || 0) + 1);
  }
  return [...tally.entries()].sort((a, b) => b[1] - a[1]).map(([raw]) => raw);
}

/** 定位到某个编号的「说话人 N」卡；给一串编号就按优先级取第一张存在的卡；
 *  一个都没给（无从判断）才退而挑句子最多的那批 —— 那多半是用户刚动过的地方。 */
function revealUnnamedCard(rawnums) {
  const wanted = (Array.isArray(rawnums) ? rawnums : [rawnums])
    .map((r) => String(Number(r) || 0)).filter((n) => n !== "0");
  revealSpeakerCard((loose) => {
    for (const n of wanted) {
      const hit = loose.find((c) => String(c.speaker_raw) === n);
      if (hit) return hit;                              // 精确命中用户刚动过的那一组
    }
    return loose.slice().sort((a, b) => b.utterance_count - a.utterance_count)[0];
  });
}

/** 说话人组弹窗的统一入口：把「执行动作」交给撤销栈包一层（先抓旧值、后抓新值）。 */
function speakerDialogOpts(card, label) {
  const unnamed = isUnnamedCard(card);
  return {
    pid: PID, card, speakerIndex: libSpeakers(),
    // 在这个弹窗里「撤销认名」后，把这批句子所在的「说话人 N」卡滚到眼前（弹窗侧回调）。
    onUnassign: () => revealUnnamedCard(card.speaker_raw),
    onDetachUnnamed: () => S.undo.capture(
      "独立未认名句子",
      groupUids(card.speaker_raw),
      RAW_MATCH_FIELDS,
      () => VS.detachUnnamed(PID, card.speaker_raw),
    ),
    run: (body) => S.undo.capture(label, cardUids(card), MATCH_FIELDS,
      () => VS.resolveSpeaker(PID, card.speaker_raw,
        unnamed ? { ...body, only_unnamed: true } : body)).then((r) => { reportGate(r); return r; }),
  };
}

/** 按声纹排行指定归属（T-199）：写库 + 撤销栈 + 整页刷新，两个排行弹窗共用这一个入口。
 *  弹窗本身是只读的（GET /matches、GET /match-analysis），落库只发生在用户点「认给他」之后。 */
function assignByMatch(raw, body) {
  // body.only_unnamed：调用方是「说话人 N」那张卡时只改未认名的那批（排行也是按那批算的），
  // 不能连累同组已认名的句子。
  // body.only_speaker_id：快速确认只改当前归属于这个人的句子；同编号的其他人不受影响。
  const uids = body && body.only_unnamed
    ? unnamedUids(raw)
    : body && body.only_speaker_id
      ? speakerUids(raw, body.only_speaker_id)
      : groupUids(raw);
  return S.undo.capture("按声纹指定归属", uids, MATCH_FIELDS,
    () => VS.resolveSpeaker(PID, raw, body)).then(async (r) => {
      await reload();
      reportGate(r);
      return r;
    });
}

/**
 * v0.32 确认闸门：告诉用户「有 N 句不像本人，已跳过入库」。
 *
 * 用户原话：「我做确认时，都是听了一部分之后才确认的……如果在后段混了其他人的声音，
 * 我可能没有听到，因此而都确认为同一个人」。整组确认是用户无法逐句把关的路径，
 * 后端闸门会把不像本人的句子拦在声纹库外 —— 但**必须让用户看见**：
 * 悄悄拦下等于替他做了判断，他下次还会以为「整组都确认过了」。
 *
 * 只在真拦下东西时弹；每条都能直接试听、自己判断是不是本人。
 * 文案里说「可以在这里逐句改判」就真的给「改判」按钮 —— 说了却点不到等于骗人。
 */
function reportGate(r) {
  const blocked = (r && r.gate_blocked) || [];
  if (!blocked.length) return;
  const cos = Number(r.gate_cos || 0).toFixed(2);
  const rows = blocked.slice(0, 50).map((b) => {
    const btn = el("button", { class: "btn xs", type: "button", text: "▶ 试听",
      title: "从这一句开始播放" });
    btn.addEventListener("click", () => {
      if (S.player) S.player.seekMs(b.start_ms, { play: true });
      if (S.list) S.list.scrollToUtt(b.utterance_id);
    });
    const btnFix = el("button", { class: "btn xs ghost", type: "button", text: "改判",
      title: "这句其实是别人的声音 —— 打开单句改判弹窗" });
    btnFix.addEventListener("click", () => {
      const row = rowsForUids([b.utterance_id])[0];
      if (!row) { toast("这一句已不在当前列表里，请刷新后重试", "error"); return; }
      openUttDialog(uttDialogOpts(row, "闸门拦下后改判"));
    });
    return el("div", { class: "listen-row", style: { marginTop: "4px" } }, [
      el("span", { class: "mono small muted", text: fmtClock(b.start_ms) }),
      el("div", { class: "grow" }, [el("div", { class: "txt", text: b.text || "（无文本）" })]),
      el("span", { class: "small muted", title: "与本人声纹中心的余弦，低于 " + cos + " 就不入库",
        text: "相似度 " + Number(b.own_cos).toFixed(2) }),
      btn,
      btnFix,
    ]);
  });
  const d = dialog("有 " + blocked.length + " 句不像本人，已跳过入库", el("div", {}, [
    el("p", { class: "small", text:
      "这些句子已照常认给「" + (r.name || "") + "」，但没有写进声纹库 —— "
      + "它们与本人声纹的相似度低于 " + cos + "，多半是同一组里混进了别人的声音。" }),
    el("p", { class: "small muted", text:
      "听一下：确实是本人的话不用管（只是录音质量差）；是别人的声音，可以在这里逐句改判或剔除。" }),
    ...rows,
    blocked.length > 50 ? el("div", { class: "small muted", style: { marginTop: "6px" },
      text: "……还有 " + (blocked.length - 50) + " 句未列出" }) : null,
  ]), { wide: true, stickyFooter: true, footer: [
    el("button", { class: "btn primary", text: "知道了", onclick: () => d.close() }),
  ] });
}

/** 单句改判 / 单句建档弹窗的统一入口：改判只回退这一句的认名三列（建档走 audit 日志）。 */
function uttDialogOpts(u, label) {
  return {
    pid: PID, utt: u, speakerIndex: libSpeakers(),
    run: (body) => S.undo.capture(label, [u.id], MATCH_FIELDS,
      () => VS.patchUtterance(PID, u.id, body)),
    // T-207：单句「无需识别」走 resolve 接口（apply_all=false + utterance_id），
    // 同样包进撤销栈 —— 标错了 Cmd+Z 能回来。
    runNoNeed: () => S.undo.capture(label + "·无需识别", [u.id], MATCH_FIELDS,
      () => VS.resolveSpeaker(PID, u.speaker_raw,
        { action: "no_need", apply_all: false, utterance_id: u.id })),
  };
}

function onSelectionChange(n) {
  const bar = byId("bulk-bar");
  if (!bar) return;
  bar.classList.toggle("hidden", n === 0);
  byId("sel-count").textContent = "已选 " + n + " 句";
}

async function bulkReassign(action, speakerId, label) {
  const uids = S.list ? S.list.selectedIds() : [];
  if (!uids.length) { toast("先勾选要处理的句子", "error"); return; }
  try {
    // 撤销认名后只有「原本认给了人」的编号会多出一张「说话人 N」卡 —— 动作前先把编号记下来。
    const raws = action === "unassign" ? rawsWithOwner(rowsForUids(uids)) : [];
    const r = await S.undo.capture(label, uids, MATCH_FIELDS,
      () => VS.batchReassign(PID, { uids, action, speaker_id: speakerId }));
    // 撤销认名后，这批句子回到「说话人 N」—— 直接把右侧那张卡滚到眼前并闪一下，
    // 用户不必再自己到一长串卡片里翻找（连续几轮反馈的痛点）。
    if (action === "unassign" && r.changed) revealUnnamedCard(raws);
    toast(label + "：改动 " + r.changed + " 句、跳过 " + r.skipped + " 句"
      + (action === "unassign" && r.changed ? "；右侧已定位到对应的「说话人 N」卡" : ""), "ok",
      action === "unassign" && r.changed ? 6000 : 3000);
  } catch (err) { toastError(err); }
}

/**
 * 多人七嘴八舌被识别成同一个 speaker_raw 时，把用户勾选的句子按原编号分组，
 * 每组各拆出一个新的未认名编号。用户重复操作即可继续把混组拆细。
 */
function splitSelectedToNewGroups() {
  const uids = S.list ? S.list.selectedIds() : [];
  if (!uids.length) { toast("先勾选要拆分的句子", "error"); return; }
  const rows = rowsForUids(uids);
  const byRaw = new Map();
  for (const u of rows) {
    const raw = Number(u.speaker_raw);
    if (!Number.isFinite(raw)) continue;
    if (!byRaw.has(raw)) byRaw.set(raw, []);
    byRaw.get(raw).push(u.id);
  }
  if (!byRaw.size) { toast("选中的句子没有可拆分的说话人编号", "error"); return; }
  const groups = [...byRaw.entries()].sort((a, b) => a[0] - b[0]);
  const lines = groups.map(([raw, ids]) => "说话人 " + raw + "：" + ids.length + " 句");
  const btnSplit = el("button", { class: "btn primary", text: "确认拆成新说话人" });
  const body = el("div", {}, [
    el("p", { text: "把以下选中的句子从原编号拆到一个新的未认名编号：" }),
    el("div", { class: "small mono", style: { whiteSpace: "pre-line", marginBottom: "10px" },
      text: lines.join("\n") }),
    el("p", { class: "small muted", text: "拆出的新组不会自动猜人，右侧会出现「说话人 N」卡片；"
      + "你可以在统一认名弹窗里继续声纹匹配或建档。拆错可 Cmd+Z 撤销。" }),
  ]);
  const d = dialog("拆分手动选中的句子", body, {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      btnSplit,
    ],
  });
  btnSplit.addEventListener("click", async () => {
    btnSplit.disabled = true;
    try {
      const result = await S.undo.capture("手动拆分混组", uids, RAW_MATCH_FIELDS, async () => {
        const splits = [];
        for (const [raw, ids] of groups) {
          splits.push(await VS.groupSplit(PID, raw, ids, false));
        }
        return { splits };
      });
      d.close();
      const splits = (result && result.splits) || [];
      const moved = splits.reduce((sum, item) => sum + Number(item.moved || 0), 0);
      const newRaws = splits.map((item) => item.new_raw).filter((raw) => raw !== undefined);
      toast("已拆出 " + splits.length + " 个新说话人、移动 " + moved
        + " 句；右侧已定位到新卡片，可继续认名/建档", "ok", 6500);
      revealUnnamedCard(newRaws);
    } catch (err) {
      toastError(err);
    } finally {
      btnSplit.disabled = false;
    }
  });
}

/** 批量改派：选一个人，把这批句子一次认给他/她。 */
function openBulkAssignDialog() {
  const n = S.list ? S.list.selectedIds().length : 0;
  if (!n) { toast("先勾选要处理的句子", "error"); return; }
  const lib = libSpeakers();
  const body = el("div");
  if (!lib.length) {
    body.appendChild(el("div", { class: "small muted", text: "声纹库为空，请先在右侧说话人卡片里建档。" }));
  } else {
    body.appendChild(el("div", { class: "small muted", style: { marginBottom: "6px" },
      text: "把这 " + n + " 句一次认给：" }));
    const sel = el("select", { style: { width: "100%" } });
    for (const s of lib) sel.appendChild(el("option", { value: s.id, text: s.name }));
    body.appendChild(sel);
    body.appendChild(el("div", { class: "small muted", style: { marginTop: "8px" },
      text: "只改这 " + n + " 句，不动同组其他句子（短句「是」「好的」误判常用这条修正）。" }));
    const btn = el("button", { class: "btn primary", text: "改派这 " + n + " 句" });
    btn.addEventListener("click", async () => { d.close(); await bulkReassign("assign", sel.value, "批量改派"); });
    body.appendChild(el("div", { class: "row", style: { marginTop: "12px" } }, [btn]));
  }
  const d = dialog("批量改派说话人", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() })],
  });
}

/** 行编码区间 → 该区间内的句子 id（1-based 闭区间，口径与逐字稿左侧 #N 一致）。
 *  前端本地解析是为了**能先抓撤销快照**（撤销栈要先拿到 uid 列表才记得住旧值）；
 *  后端收到的是 from_seq/to_seq，会自己再解析一次 —— 两边同一套 1-based 规则，
 *  且 seq 是入库即定、永不变更的全工程顺序号，所以本地集与服务端集必然一致。 */
function uidsInRange(from, to) {
  const rows = (S.transcript && S.transcript.utterances) || [];
  return rows
    .filter((u) => {
      const n = (Number(u.seq) || 0) + 1;
      return n >= from && n <= to;
    })
    .map((u) => u.id);
}

/** uid 列表 → 逐字稿行。撤销栈是按 uid 记账的，而「这批句子原本认给了谁」只有行里才有 ——
 *  必须在动作**之前**取，reload 之后 speaker_id 已被清空。 */
function rowsForUids(uids) {
  const want = new Set(uids);
  return ((S.transcript && S.transcript.utterances) || []).filter((u) => want.has(u.id));
}

/** 按编码区间批量改派（T-201）：与多选批量同一个后端内核，只是「选中集」由编码区间给出。
 *  用户原话：「AB 两个人识别成同一个人……我可以指定从编码多少到多少，把这些都调成同一个人」。 */
async function bulkReassignRange(from, to, action, speakerId, label) {
  const uids = uidsInRange(from, to);
  if (!uids.length) { toast("这个编码区间里没有句子", "error"); return; }
  try {
    // 同上：先记下这批句子原本属于哪些编号，撤销后好精确地滚到那张「说话人 N」卡。
    const raws = action === "unassign" ? rawsWithOwner(rowsForUids(uids)) : [];
    const r = await S.undo.capture(label, uids, MATCH_FIELDS, () =>
      VS.reassignRange(PID, { from_seq: from, to_seq: to, action, speaker_id: speakerId }));
    // 撤销认名之后这批句子回到「说话人 N」，右侧卡片就是用户接下来要点的东西 ——
    // 直接滚到那张卡上并闪一下（v0.16.8：数据一直在，问题一直是「够不到」）。
    if (action === "unassign" && r.changed) revealUnnamedCard(raws);
    toast(label + " #" + from + "–#" + to + "：改动 " + r.changed +
      " 句、跳过 " + r.skipped + " 句"
      + (action === "unassign" && r.changed ? "；右侧已定位到对应的「说话人 N」卡" : ""), "ok",
      action === "unassign" && r.changed ? 6000 : 3000);
  } catch (err) { toastError(err); }
}

/** 「按编码区间改派」弹窗：填起止编码 + 选动作/目标人，并实时预览命中多少句、当前都是谁说的。
 *  说话人认错常成片（AB 被切成同一个人），逐句勾选再批量改很痛苦 —— 这个入口让用户
 *  直接用编码说话。勾选过的行会自动折算成区间默认值（勾几行 = 就是把这几行转成区间）。 */
function openRangeDialog() {
  const rows = (S.transcript && S.transcript.utterances) || [];
  const total = rows.length;
  if (!total) { toast("这个工程还没有逐字稿", "error"); return; }

  const picked = new Set(S.list ? S.list.selectedIds() : []);
  const pickedNos = rows.filter((u) => picked.has(u.id)).map((u) => (Number(u.seq) || 0) + 1);
  const from0 = pickedNos.length ? Math.min(...pickedNos) : 1;
  const to0 = pickedNos.length ? Math.max(...pickedNos) : total;

  const fromIn = el("input", { type: "number", min: "1", max: String(total),
    value: String(from0), style: { width: "90px" } });
  const toIn = el("input", { type: "number", min: "1", max: String(total),
    value: String(to0), style: { width: "90px" } });
  const preview = el("div", { class: "small muted",
    style: { marginTop: "8px", whiteSpace: "pre-line" } });

  const actSel = el("select", { style: { width: "100%" } });
  actSel.appendChild(el("option", { value: "assign", text: "改派给指定的人（把误认的句子换人）" }));
  actSel.appendChild(el("option", { value: "confirm", text: "确认机器的认名（锁死为人工确认）" }));
  actSel.appendChild(el("option", { value: "unassign", text: "撤销认名（回到「说话人N」，等重新指认）" }));
  actSel.appendChild(el("option", { value: "no_need",
    text: "标无需识别（旁听者/路人，不建档、不算待确认）" }));

  const lib = libSpeakers();
  const spkSel = el("select", { style: { width: "100%" } });
  for (const s of lib) spkSel.appendChild(el("option", { value: s.id, text: s.name }));
  const spkWrap = el("div", { style: { marginTop: "8px" } }, [
    el("div", { class: "small muted", style: { marginBottom: "4px" }, text: "改成谁：" }),
    lib.length ? spkSel : el("div", { class: "small",
      text: "声纹库还是空的：先在本页右侧给某人建档；或用「撤销认名」把区间里的句子放回空白。" }),
  ]);

  function currentRange() {
    const clamp = (v) => Math.max(1, Math.min(total, parseInt(v, 10) || 1));
    const a = clamp(fromIn.value);
    const b = clamp(toIn.value);
    return { f: Math.min(a, b), t: Math.max(a, b) };
  }

  function refresh() {
    const { f, t } = currentRange();
    const hit = rows.filter((u) => { const n = (Number(u.seq) || 0) + 1; return n >= f && n <= t; });
    const names = {};
    for (const [id, v] of Object.entries(S.transcript.speaker_index || {})) names[id] = v.name;
    const byOwner = new Map();
    for (const u of hit) {
      const key = u.speaker_id ? (names[u.speaker_id] || u.speaker_id) : ("说话人 " + u.speaker_raw);
      byOwner.set(key, (byOwner.get(key) || 0) + 1);
    }
    const ordered = [...byOwner.entries()].sort((a, b) => b[1] - a[1]);
    const parts = ordered.slice(0, 6).map(([k, v]) => k + " ×" + v).join("、");
    const more = ordered.length > 6 ? " 等 " + ordered.length + " 人" : "";
    preview.textContent = "将处理 #" + f + "–#" + t + "：共 " + hit.length + " 句" +
      "\n当前归属：" + (parts ? parts + more : "（这个区间里没有句子）");
  }

  function syncAction() { spkWrap.classList.toggle("hidden", actSel.value !== "assign"); }

  fromIn.addEventListener("input", refresh);
  toIn.addEventListener("input", refresh);
  actSel.addEventListener("change", syncAction);

  const btn = el("button", { class: "btn primary", text: "执行" });
  btn.addEventListener("click", async () => {
    const { f, t } = currentRange();
    const action = actSel.value;
    if (action === "assign" && !lib.length) { toast("声纹库为空：先给某人建档", "error"); return; }
    if (action === "assign" && !spkSel.value) { toast("先选一个人", "error"); return; }
    const label = action === "assign" ? "批量改派"
      : (action === "confirm" ? "批量确认"
        : (action === "no_need" ? "批量标无需识别" : "批量撤销认名"));
    d.close();
    await bulkReassignRange(f, t, action, action === "assign" ? spkSel.value : undefined, label);
  });

  const body = el("div");
  body.appendChild(el("div", { class: "small muted",
    text: "每行左侧的 #N 就是编码（全工程顺序号，从 1 到 " + total + "，与筛选/搜索无关）。" }));
  body.appendChild(el("div", { class: "row", style: { marginTop: "10px", gap: "8px" } }, [
    el("span", { class: "small", text: "从 #" }), fromIn,
    el("span", { class: "small", text: "到 #" }), toIn,
  ]));
  body.appendChild(el("div", { style: { marginTop: "10px" } }, [
    el("div", { class: "small muted", style: { marginBottom: "4px" }, text: "要做什么：" }),
    actSel,
  ]));
  body.appendChild(spkWrap);
  body.appendChild(preview);

  const d = dialog("批量改派", body, {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      btn,
    ],
  });
  syncAction();
  refresh();
}

function wireBulk() {
  byId("btn-sel-all").addEventListener("click", () => S.list && S.list.selectAllVisible());
  byId("btn-sel-none").addEventListener("click", () => S.list && S.list.clearSelection());
  byId("btn-bulk-confirm").addEventListener("click",
    () => bulkReassign("confirm", undefined, "批量确认认名"));
  byId("btn-bulk-split").addEventListener("click", () => splitSelectedToNewGroups());
  // T-202：勾选的句子里混着旁听者 → 一键标「无需识别」（不建档、不算待确认）
  byId("btn-bulk-noneed").addEventListener("click",
    () => bulkReassign("no_need", undefined, "批量标无需识别"));
  byId("btn-bulk-assign").addEventListener("click", () => openBulkAssignDialog());
  // T-201：按编码区间批量改派（与是否勾选无关，任何时候都能用）
  byId("btn-range-assign").addEventListener("click", () => openRangeDialog());
  byId("btn-follow-current").addEventListener("click", () => {
    if (!S.list || !S.list.scrollToCurrent()) {
      toast("还没有正在播放的句子，或当前句被筛选隐藏了", "info");
      return;
    }
    const follow = byId("opt-follow");
    if (follow) follow.checked = true;
    S.list.setFollow(true);
  });
}

function shortcutBlocked(e) {
  const t = e.target;
  const editing = t && (
    t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" ||
    t.isContentEditable
  );
  return Boolean(editing || document.querySelector(".modal-mask"));
}

/** A2 键盘审校：J/K 上下句、Space 播放暂停、U 撤销、E 编辑当前句。
 *
 * Space 已由 player.js 的唯一全局监听负责，这里刻意不重复绑定；输入框与弹窗内
 * 一律让位给原生键盘行为，避免用户打 “u” 时把页面动作撤掉。
 */
function wireShortcuts() {
  document.addEventListener("keydown", (e) => {
    const k = String(e.key).toLowerCase();
    if (e.metaKey || e.ctrlKey) {
      if (k === "f") { e.preventDefault(); byId("q").focus(); byId("q").select(); }
      else if (k === "s") {
        e.preventDefault();
        toast("每一步都已实时保存，无需手动保存", "info", 2400);
      }
      return;
    }
    if (shortcutBlocked(e)) return;
    if (k === "j" || k === "k") {
      e.preventDefault();
      if (S.list) S.list.stepCurrent(k === "j" ? 1 : -1);
    } else if (k === "e") {
      e.preventDefault();
      if (S.list) S.list.editCurrent();
    } else if (k === "u") {
      e.preventDefault();
      if (S.undo) S.undo.undo();
    }
  });
}

// ---------------- 头部 ----------------

// ---------------- 空工程（S8a T-174）----------------

/** 空工程：隐藏播放器/逐字稿，只显示「导入音频 / 开始录制」两个大按钮。 */
function renderEmpty() {
  const p = S.project;
  const isEmpty = p && p.source_kind === "empty";
  const panel = byId("empty-panel");
  const detail = document.querySelector(".detail");
  if (!isEmpty) {
    panel.classList.add("hidden");
    if (detail) detail.classList.remove("hidden");
    return;
  }
  if (detail) detail.classList.add("hidden");
  panel.classList.remove("hidden");

  const fileInput = el("input", {
    type: "file", class: "hidden",
    accept: ".mp3,.wav,.m4a,.aac,.flac,.ogg,.opus,.wma,.amr,.mp4,.mov,.mkv,.avi,.webm,.flv,.wmv",
  });
  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files[0]) importIntoEmpty(fileInput.files[0]);
    fileInput.value = "";
  });

  const btnImport = el("button", {
    class: "btn primary", style: { fontSize: "15px", padding: "10px 22px" },
    text: "📂 导入已有录音",
    onclick: () => fileInput.click(),
  });
  // S8b 实时录制：录完直接存进这个空工程（?id=），不用再选一次保存目标
  const btnRecord = el("button", {
    class: "btn ghost", style: { fontSize: "15px", padding: "10px 22px" },
    text: "🎙️ 开始录制",
    title: "对着麦克风边说边出字（1.0 元/小时），录完自动存进这个工程",
    onclick: () => { location.href = "/record.html?id=" + encodeURIComponent(PID); },
  });
  panel.replaceChildren(
    el("div", { class: "empty", style: { padding: "26px 10px" } }, [
      el("div", { class: "big", text: "🗂️" }),
      el("div", { text: "这是个空工程「" + p.name + "」，还没有音频" }),
      el("div", { class: "small muted", style: { margin: "6px 0 14px" },
        text: "导入录音后会立刻进 8 阶段处理（云端转写 0.8 元/小时）；也可以直接开麦克风实时录制（1.0 元/小时）。" }),
      el("div", { class: "row", style: { gap: "10px" } }, [btnImport, btnRecord]),
      fileInput,
    ]),
  );
}

/** 把选中的音频导入空工程 → 后端转 created 并入队 → 这里刷新出进度面板。 */
async function importIntoEmpty(file) {
  const fd = new FormData();
  fd.append("file", file);
  toast("正在上传 " + file.name + "…", "info", 2000);
  try {
    await VS.importAudio(PID, fd);
    toast("已导入，开始处理", "ok");
    await reload();
  } catch (err) { toastError(err); }
}

function renderHeader() {
  const p = S.project;
  document.title = "VoiceScribe · " + p.name;
  byId("p-name").textContent = p.name;
  const st = S.transcript ? S.transcript.stats : p.stats;
  byId("p-sub").textContent = p.source_kind === "empty"
    ? "空工程 · 还没导入音频 · 创建于 " + fmtDate(p.created_at)
    : fmtDur(p.duration_ms) + " · " + fmtSize(p.size_bytes) + " · " +
      (p.source_kind === "video" ? "视频（已抽音轨）" : "音频") + " · " +
      (st ? st.speaker_count + " 个说话人 · " + st.utterance_count + " 句" : "") +
      " · 创建于 " + fmtDate(p.created_at);
  // 头部「x 段待确认」的口径必须和「待确认」筛选、右侧面板完全一致，否则会出现
  // 用户报过的「标注 3 条、点进去只看到 2 条」——看起来像筛错了，其实是两个接口
  // 各自算了一遍。这里统一以逐字稿（同一个请求里的 match_states）为准，
  // 右侧面板的 pending_count 只用于交叉核对，不再单独驱动这个标签。
  const msAll = (S.transcript && S.transcript.match_states) || {};
  const pending = (msAll.candidate || 0) + (msAll.new || 0);
  const pendTitle = "点击筛出这 " + pending + " 句待确认的发言（候选 " +
    (msAll.candidate || 0) + " 句 · 未匹配上任何声纹的新人 " + (msAll.new || 0) + " 句）";
  // 优化点1：原生 replaceChildren(null) 会把 null 字符串化成 "null" 文本节点，
  // 所以条件项先组数组再 .filter(Boolean)，杜绝「待确认nullnull」这类幽灵字。
  // 优化点2：状态标签旁加 ❓，弹窗说明七态判定条件（文案来自后端单一事实源）。
  const btnHelp = el("button", {
    class: "btn ghost xs", type: "button", text: "❓",
    title: "工程状态是怎么判定的？", style: { marginLeft: "6px" },
    onclick: () => openStatusHelp(),
  });
  byId("p-status").replaceChildren(...[
    el("span", { class: "tag " + p.status, text: STATUS_LABEL[p.status] || p.status }),
    btnHelp,
    // T-205：待确认不再是「只许看」—— 点它直接筛出这些句子，用户一眼看到要处理哪几句
    pending ? el("button", {
      type: "button",
      class: "tag candidate", text: pending + " 段待确认",
      title: pendTitle,
      onclick: () => setFilter({ kind: "pending", value: null }),
    }) : null,
    // T-190：金额默认收起，跟着设置页的开关走（超预算预警不受影响，见下）
    costVisible() && p.cost_yuan ? el("span", { class: "tag", text: "云端费用 ¥" + Number(p.cost_yuan).toFixed(3) }) : null,
    // T-143 预算告警：只提示、不拦（正跑着的转写已经花过钱了，拦下来等于白花）
    S.costs && S.costs.over_budget ? el("span", {
      class: "tag", style: { color: "var(--warn)" },
      title: "本月 AI 已花 ¥" + Number(S.costs.month_total_yuan).toFixed(3) +
             "，预算 ¥" + Number(S.costs.monthly_budget_yuan).toFixed(2),
      text: "本月 AI 超预算 ¥" + (Number(S.costs.month_total_yuan) - Number(S.costs.monthly_budget_yuan)).toFixed(2),
    }) : null,
  ].filter(Boolean));
  // 处理中 / 失败：显示进度面板（可续跑）
  const panel = byId("progress-panel");
  const needProgress = p.status === "processing" || p.status === "created" || p.status === "failed";
  if (needProgress) {
    panel.classList.remove("hidden");
    if (!S.progressPanel) {
      S.progressPanel = createProgressPanel(panel, PID, { onTerminal: () => reload() });
      S.progressPanel.start().catch((err) => toastError(err));
    }
  } else {
    panel.classList.add("hidden");
    if (S.progressPanel) { S.progressPanel.destroy(); S.progressPanel = null; }
  }
}

async function onBackgroundJobComplete(kind) {
  if (kind === "translation") {
    toast("双语翻译已完成，逐字稿已刷新", "ok", 5000);
    await reload();
    return;
  }
  if (kind === "chapters") {
    toast("章节已按整篇语义整理完成", "ok", 5000);
    await loadChapters({ auto: true });
    return;
  }
  // 纪要弹窗自己会刷新当前版；弹窗没开时重拉工程页，让下次打开直接看到新版本。
  if (kind === "notes" && !S.notesOpen) await reload();
}

function translationInfo() {
  return {
    ...(S.project?.translation || {}),
    ...(S.transcript?.project?.translation || {}),
  };
}

function renderTranslationButton() {
  const btn = byId("btn-translate");
  if (!btn) return;
  const info = translationInfo();
  const enabled = Boolean(info.enabled);
  const lang = info.lang || "en";
  btn.classList.toggle("on", enabled);
  btn.textContent = enabled
    ? "双语 · " + (TRANSLATION_LANG_LABEL[lang] || lang)
    : "双语";
  btn.title = enabled
    ? "双语已开启（" + (TRANSLATION_LANG_LABEL[lang] || lang) +
      "）；点此查看进度、补译或关闭"
    : "开启双语逐字稿：先看费用预检，再决定是否翻译";
}

// ---------------- 筛选条 ----------------

function renderFilters() {
  const host = byId("filters");
  const cards = S.spkCards ? S.spkCards.cards : [];
  const counts = S.transcript ? S.transcript.match_states : {};
  const chips = [];

  chips.push(chip("全部", S.filter.kind === "all", () => setFilter({ kind: "all", value: null }),
    S.transcript ? S.transcript.stats.utterance_count : 0));

  // T-205：「待确认」聚合筛选 —— 头部那个「x 段待确认」标签点进来就是它。
  // 口径与后端 pending_count 一致：candidate + new（no_need / short_follow 不算待办）。
  const pendN = (counts.candidate || 0) + (counts.new || 0);
  if (pendN) {
    chips.push(chipTag("待确认", "candidate", S.filter.kind === "pending",
      () => setFilter({ kind: "pending", value: null }), pendN));
  }

  // 按说话人（raw 分组，和右侧卡片一一对应）。
  // 混组时接口会同时给「代表卡（顶着某人名字）」与「说话人 N 卡（只代表没认名的那批）」，
  // 两张卡同 raw。筛选必须分开走，否则两张 chip 文案重复、点哪张都是筛整组 —— 用户要的
  // 「只看说话人 2 那批句子」就永远点不到。
  for (const c of cards) {
    const isUnnamed = c.kind === "unnamed";
    const filter = isUnnamed
      ? { kind: "unlabeled", value: c.speaker_raw }
      : c.speaker_id
        ? { kind: "speaker", value: c.speaker_id, raw: c.speaker_raw }
        : { kind: "raw", value: c.speaker_raw };
    const on = S.filter.kind === filter.kind && S.filter.value === filter.value;
    const label = isUnnamed
      ? "说话人 " + c.speaker_raw + " · " + c.utterance_count + " 句未认名"
      : (c.name || "说话人 " + c.speaker_raw);
    const count = !isUnnamed && c.speaker_id
      ? speakerScopeUids(c.speaker_raw, c.speaker_id).length
      : c.utterance_count;
    chips.push(chipDot(label, c.color || rawColor(c.speaker_raw), on,
      () => setFilter(filter), count));
  }
  // 认名状态
  if (S.filter.kind === "unlabeled") {
    // 优先取那张「说话人 N」卡：它才是这个筛选真正在筛的东西（未认名的那批）。
    const c = cards.find((x) => x.speaker_raw === S.filter.value && x.kind === "unnamed")
      || cards.find((x) => x.speaker_raw === S.filter.value);
    chips.push(chip("仅未认名句", true, () => setFilter({ kind: "raw", value: S.filter.value })));
    if (c) {
      chips.push(el("span", { class: "xs muted", text: c.kind === "unnamed"
        ? ("说话人 " + c.speaker_raw + " · " + c.utterance_count + " 句")
        : (c.name || "说话人 " + c.speaker_raw) }));
    }
  }
  if (S.filter.kind === "speaker") {
    const c = cards.find((x) => x.kind !== "unnamed" && x.speaker_id === S.filter.value);
    if (c) {
      chips.push(el("span", {
        class: "xs muted",
        text: "仅「" + (c.name || "当前人员") + "」及同编号未归属句",
      }));
    }
  }
  for (const key of ["candidate", "new", "manual", "auto", "short_follow", "no_need"]) {
    const n = counts[key] || 0;
    if (!n) continue;
    const on = S.filter.kind === "state" && S.filter.value === key;
    chips.push(chipTag(STATE_LABEL[key] || key, key, on, () => setFilter({ kind: "state", value: key }), n));
  }
  // 优化点6：按说话人组筛选时，给「整组改判」的快速入口 ——
  // 场景A：整组都被认错人（如 N 段都标了张三，实际是李四）→ 直接开组标注弹窗，
  //        可选「改判给库里其他人」或「新建李四建档」，apply_all 一次全组生效；
  // 场景B：组里只有个别句子认错（王五）→ 逐句 ✎/双击处理即可。
  if ((["raw", "speaker", "unlabeled"].includes(S.filter.kind)) && cards.length) {
    const card = cards.find((c) => {
      if (S.filter.kind === "unlabeled") {
        return c.kind === "unnamed" && c.speaker_raw === S.filter.value;
      }
      if (S.filter.kind === "speaker") {
        return c.kind !== "unnamed" && c.speaker_id === S.filter.value;
      }
      return c.kind !== "unnamed" && c.speaker_raw === S.filter.value;
    });
    if (card) {
      chips.push(el("button", {
        class: "chip primary", type: "button",
        text: "✦ 重认这组「" + (card.name || "说话人 " + card.speaker_raw) + "」",
        title: (card.kind === "unnamed"
          ? "只改这 " + card.utterance_count + " 句未认名的：认给库里其他人，或新建人员"
          : "整组改判：认给库里其他人，或新建人员（应用到全部 " + card.utterance_count + " 段）"),
        onclick: () => openSpeakerDialog(speakerDialogOpts(card, "整组重认")),
      }));
    }
  }
  host.replaceChildren(...chips);
}

function chip(label, on, onClick, count) {
  const node = el("button", {
    class: "chip" + (on ? " on" : ""), type: "button", "aria-pressed": on ? "true" : "false",
    onclick: onClick,
  }, [
    document.createTextNode(label),
    count !== undefined && count !== null ? el("span", { class: "cnt", text: String(count) }) : null,
  ]);
  return node;
}
function chipDot(label, color, on, onClick, count) {
  return el("button", {
    class: "chip" + (on ? " on" : ""), type: "button", "aria-pressed": on ? "true" : "false",
    onclick: onClick,
  }, [
    el("i", { class: "swatch", style: { background: color } }),
    document.createTextNode(label),
    el("span", { class: "cnt", text: String(count || 0) }),
  ]);
}
function chipTag(label, cls, on, onClick, count) {
  return el("button", {
    class: "chip" + (on ? " on" : ""), type: "button", "aria-pressed": on ? "true" : "false",
    onclick: onClick,
  }, [
    el("span", { class: "tag " + cls, text: label }),
    el("span", { class: "cnt", text: String(count || 0) }),
  ]);
}
function setFilter(f) { S.filter = f; renderFilters(); applyFilterTo(); }

// ---------------- 右侧说话人卡片 ----------------

function renderSpeakerPanel() {
  const host = byId("spk-list");
  const spk = S.spkCards;
  // S9：两类「还没定论」的组分开报数 —— 「待听判」是整组没认名（有候选或干脆没候选），
  // 「组内有未认名句」是整组认了名但留了一些短句没认（old: 这批句子在界面上完全无声）。
  const pend = (spk && spk.pending_count) || 0;
  const unl = (spk && spk.unlabeled_group_count) || 0;
  const parts = [];
  if (pend) parts.push(pend + " 段待听判");
  if (unl) parts.push(unl + " 组内有未认名句");
  byId("spk-pending").textContent = parts.length ? "(" + parts.join(" · ") + ")" : "";
  const cards = (spk && spk.cards) || [];
  const needle = S.speakerQuery.trim().toLowerCase();
  const visibleCards = needle ? cards.filter((c) => {
    const label = String(c.name || ("说话人 " + c.speaker_raw)).toLowerCase();
    return label.includes(needle) || String(c.speaker_raw) === needle;
  }) : cards;
  if (!visibleCards.length) {
    host.replaceChildren(el("div", { class: "empty small",
      text: cards.length ? "没有匹配「" + S.speakerQuery.trim() + "」的说话人" : "还没有说话人数据" }));
  } else {
    // v0.16.8：还有「没认给任何人」的句子时，把这几张卡**成组提到栏顶**。
    // 反复反馈「撤销认名后右侧找不到说话人 2」的最后一环：卡片一直都在，但排在 12 张卡的
    // 第 3 位往后，而右栏只有一屏高 —— 用户得从 12 张里翻出它。现在它们就在最前面。
    // ⚠️ 上浮的是**整个编号**（代表卡 + 「说话人 N」卡按原顺序一起走）：只上浮 unnamed 卡
    // 的话，它会跟顶着这个人名字的代表卡被拆到栏两头，用户反而看不出这两张卡是同一个编号。
    const raws = new Set([...visibleCards]
      .filter((c) => Number(c.unnamed_count || 0) > 0 || isUnnamedCard(c))
      .map((c) => String(c.speaker_raw)));
    const hot = visibleCards.filter((c) => raws.has(String(c.speaker_raw)));
    const cold = visibleCards.filter((c) => !raws.has(String(c.speaker_raw)));
    host.replaceChildren(...[...hot, ...cold].map((c) => speakerCard(c)));
  }
  // v0.16.10：栏顶摘要（待确认段数 + 有未认名句子的组数）写在标题下、卡片列表**之外** ——
  // 以前这段「待处理」提示长在列表里，光它自己就吃掉 248px，把紧随其后的「说话人 2」卡
  // 挤出栏底（实测只露出 17px）。现在它只剩一行，且不属于列表，不占卡片的位置。
  renderRailSummary(cards);
  renderMergeHints();
}

/** 栏顶的一行摘要：把「还剩什么没定」摆出来，并给两个定位入口。
 *  这里是整个「A、B 被认成同一个人 → 撤销认名 → 找不到『说话人 2』」链路的第一落点：
 *  用户不必先在一屏装不下的卡片里翻，也不必等系统播种，一眼就能看出「还有人没认名」。 */
function renderRailSummary(cards) {
  const host = byId("spk-summary");
  if (!host) return;
  const all = cards || [];
  const pend = (S.spkCards && S.spkCards.pending_count) || 0;
  // 「还没认给任何人」的句子一共多少、落在多少个编号上（混组 + 未认名的组，都算）。
  const cu = (c) => (isUnnamedCard(c) ? Number(c.utterance_count || 0) : Number(c.unnamed_count || 0));
  const loose = all.filter((c) => !c.speaker_id || isUnnamedCard(c));
  const hole = loose.reduce((n, c) => n + cu(c), 0);
  if (!pend && !hole) { host.replaceChildren(); return; }
  const jump = (pool) => (ev) => {
    // 优先跳「整组都没认名」的那个编号：那才是用户要单独认给某个人的句子（比如「说话人 2」）。
    const whole = pool.filter((c) => !c.speaker_id);
    const pickPool = whole.length ? whole : pool;
    const first = pickPool.slice().sort((a, b) => b.utterance_count - a.utterance_count)[0];
    revealSpeakerCard((looseCards) => looseCards
      .find((x) => x === first
        || (String(x.speaker_raw) === String(first.speaker_raw)
          && (x.kind === "unnamed") === (first.kind === "unnamed")))
      || looseCards[0], true);
    ev.preventDefault();
  };
  const parts = [];
  if (pend) parts.push("待确认 " + pend + " 段");
  if (hole) parts.push(loose.length + " 个说话人有 " + hole + " 句还没认名");
  const btn = el("button", { class: "spk-summary", type: "button",
    text: "⚠ " + parts.join(" · ") + " —— 点这里跳到还没认名的说话人" });
  btn.addEventListener("click", jump(loose));
  host.replaceChildren(btn);
}

function speakerCard(c) {
  const color = c.color || rawColor(c.speaker_raw);
  const unnamed = isUnnamedCard(c);
  // data-* 给 revealSpeakerCard 定位用：同一编号可能有两张卡（代表卡 + 「说话人 N」卡），
  // 只能靠 kind/是否已认名把它们区分开。
  const node = el("div", { class: "spk-card" + (unnamed ? " spk-unnamed" : ""),
    "data-raw": String(c.speaker_raw), "data-kind": unnamed ? "unnamed" : "group",
    "data-owned": c.speaker_id ? "1" : "0",
    style: { borderLeftColor: color } });
  const head = el("div", { class: "head" }, [
    el("i", { class: "swatch", style: { background: color, width: "12px", height: "12px" } }),
    el("span", { class: "who", text: unnamed ? "说话人 " + c.speaker_raw : (c.name || "说话人 " + c.speaker_raw),
      title: unnamed ? "这一组里还没认给任何人的句子（含你撤销过认名的）" : null }),
    // v0.16.8：未认名卡的徽标换暖色（.tag.unnamed），与代表卡的绿/紫明显区分 ——
    // 这批「还没认给任何人」的句子是撤销认名后最该点的地方，别让它长得像普通状态。
    el("span", { class: "tag " + (unnamed ? "unnamed" : c.match_state),
      text: unnamed ? "未认名 · " + c.utterance_count + " 句"
        : (STATE_LABEL[c.match_state] || c.match_state) }),
    el("span", { class: "spacer", style: { flex: "1" } }),
    // confidence 是原始余弦相似度（0~1），与候选行里的相对可能性 pct 是两个口径，
    // 这里明示文案避免混淆（优化点4）。
    c.confidence && !unnamed ? el("span", { class: "mono small muted", title: "与声纹库中心的原始余弦相似度",
      text: "相似度 " + (Number(c.confidence) * 100).toFixed(0) + "%" }) : null,
  ]);
  node.appendChild(head);
  node.appendChild(el("div", { class: "stats" }, [
    el("span", { text: c.utterance_count + " 段" }),
    c.speaker_id && Number(c.own_named_count || 0) > 0 ? el("span", {
      title: "已归属当前人员的句子数",
      text: "已归属 " + Number(c.own_named_count),
    }) : null,
    Number(c.other_named_count || 0) > 0 ? el("span", {
      style: { color: "var(--warn-fg)" },
      title: "这些句子已认给其他人员；逐句处理不会混入",
      text: "其他人员 " + Number(c.other_named_count),
    }) : null,
    el("span", { text: fmtDur(c.duration_ms) }),
    el("span", { text: "可建库 " + c.enrollable_count }),
    el("span", { text: fmtClock(c.first_ms) + " 起" }),
    Number(c.no_need_count || 0) > 0 ? el("span", {
      style: { color: "var(--warn-fg)" },
      title: "这些句子当前标为「无需识别」；确认整组身份时会一并恢复并认名",
      text: "无需识别 " + Number(c.no_need_count),
    }) : null,
  ]));
  // S9：组内留空的句子（short_follow 策略）以前在界面上是「隐形」的 —— 卡片顶着某个
  // 名字，逐字稿里却有一堆「说话人 N」，用户在右边找不到入口。这里显式点出来并给去处。
  // 「说话人 N」卡本身就是这批句子：标注一行说明，不再重复渲染「组内 N 句未认名」那一行。
  if (unnamed) {
    // 同编号的代表卡顶着某个人的名字：点破「这两张卡是同一个编号下的两拨句子」，
    // 否则用户会以为系统凭空多出了一个说话人。
    const owner = ((S.spkCards && S.spkCards.cards) || [])
      .find((x) => x.kind !== "unnamed" && x.speaker_raw === c.speaker_raw);
    const ownerName = (owner && owner.name) || "说话人 " + c.speaker_raw;
    node.appendChild(el("div", { class: "small muted", style: { marginTop: "6px" },
      // v0.16.10：这段说明原来占 4 行 80px，把「说话人 N」卡本身的高度顶到 234px。
      // 关键信息一条不能少（这批是哪些句子、同组已认名的句子不受影响），但收成 2 行 ——
      // 卡矮了，它才更容易完整落在栏里（栏只有一屏高）。
      text: "这 " + c.utterance_count + " 句还没认给任何人（含你撤销过认名的）；"
        + "同编号下已认给「" + ownerName + "」的句子不受影响，这里的认名/建档只作用于这 "
        + c.utterance_count + " 句。" }));
  }
  const unnamedCount = Number(c.unnamed_count || 0);
  const noNeedCount = Number(c.no_need_count || 0);
  if (unnamedCount > 0 && !unnamed) {
    // v0.16.10：徽标 + 三个按钮以前要占 2 行（按钮换行），代表卡因此高到 241px。
    // 收成一行：徽标只留数字（详情进 title），按钮文案收短（全称进 title），
    // 整行 flex-wrap: nowrap —— 这一行是整个「找不到说话人 2」链条里最贵的一行。
    const unnamedRow = el("div", { class: "spk-mini", style: { marginTop: "6px" } }, [
      el("span", { class: "tag", style: { color: "var(--warn)", flex: "0 0 auto" },
        title: "这一组里有 " + unnamedCount + " 句归在本组、但没认给任何人（多是短句，"
          + "认错风险高，所以有意留空）",
        text: "⚠ 未认名 " + unnamedCount }),
      el("button", { class: "btn xs ghost", type: "button", text: "仅看未认名",
        title: "只看这一组里没认名的句子：双击行内改文字，点 ✎ 改判或就地建档",
        onclick: () => setFilter({ kind: "unlabeled", value: c.speaker_raw }) }),
    ]);
    // 混组出口：这一组「一部分认给了某人、一部分还挂着 NULL」时，把没认名的那批整体
    // 独立成一个新编号 —— 用户在收尾「AB 被认成同一个人」时正是缺这一步：撤销认名后
    // 「说话人2」看不见、也进不了重新认名。独立之后右侧立刻多出它的卡片。
    // 整组都还没认名时不显示（那不是混组，直接改标注/重新认名即可）。
    if (c.speaker_id && unnamedCount < c.utterance_count) {
      const btnDetach = el("button", { class: "btn xs ghost", type: "button",
        text: "⧉ 独立成新说话人",
        style: { flex: "0 0 auto" },
        title: "把组内这 " + unnamedCount + " 句还没认名的句子挪到一个新编号（已认名的句子不动）；"
          + "之后即可单独给它认名或建档。可 Cmd+Z 撤销" });
      btnDetach.addEventListener("click", async () => {
        try {
          const r = await S.undo.capture("独立未认名句子", groupUids(c.speaker_raw),
            RAW_MATCH_FIELDS,
            () => VS.detachUnnamed(PID, c.speaker_raw));
          const nm = ((S.spkCards && S.spkCards.cards) || [])
            .find((x) => x.speaker_raw === r.new_raw);
          toast("已把 " + (r.moved || 0) + " 句独立为「" + ((nm && nm.name) || ("说话人 " + r.new_raw))
            + "」，右侧已定位到这张卡", "ok", 6000);
          // 新的编号是刷新后才有的，滚过去必须等 reload 画完（capture 里已 await 过 reload）
          revealUnnamedCard(r.new_raw);
        } catch (err) { toastError(err); }
      });
      unnamedRow.appendChild(btnDetach);
    }
    node.appendChild(unnamedRow);
  }

  // 候选（待确认时最有用的信息）
  if (Array.isArray(c.candidates) && c.candidates.length && !c.speaker_id) {
    const box = el("div", { class: "cands" });
    for (const cand of c.candidates) {
      const bar = el("div", { class: "pctbar" });
      bar.appendChild(el("i", { style: { width: Math.max(2, Math.min(100, (cand.pct || 0) * 100)) + "%" } }));
      box.appendChild(el("div", { class: "cand-row" }, [
        el("i", { class: "swatch", style: { background: cand.color || "#3b82f6" } }),
        el("span", { text: cand.name || "（未命名）" }),
        el("span", { class: "spacer", style: { flex: "1" } }),
        bar,
        el("span", { class: "mono", text: ((cand.pct || 0) * 100).toFixed(0) + "%" }),
      ]));
    }
    node.appendChild(box);
  }

  const acts = el("div", { class: "acts" });
  if (c.speaker_id && !unnamed && c.match_state !== "manual") {
    const btnQuick = el("button", {
      class: "btn sm primary", type: "button", text: "确认匹配",
      title: "快速确认系统识别结果；弹窗会列出当前匹配百分比与其他人选",
    });
    btnQuick.addEventListener("click", () => openQuickConfirmDialog({
      pid: PID,
      card: c,
      count: speakerUids(c.speaker_raw, c.speaker_id).length,
      onApply: assignByMatch,
    }));
    acts.appendChild(btnQuick);
  }
  const btnMain = el("button", {
    class: "btn sm " + (c.speaker_id ? "ghost" : "primary"),
    text: unnamed ? "确认身份 / 建档"
      : (c.speaker_id
        ? (noNeedCount > 0 ? "恢复 " + noNeedCount + " 句" : "调整归属")
        : "确认身份 / 建档"),
    title: "统一入口：搜索姓名、查看全库声纹排行与试听，或新建人员档案；"
      + (unnamed ? "只处理这一组里还没归属的 " + c.utterance_count + " 句"
        : (noNeedCount > 0
          ? "本组有 " + noNeedCount + " 句无需识别，确认整组时会一并恢复"
          : "也可处理无需识别与撤销")),
  });
  btnMain.addEventListener("click", () => openSpeakerDialog(speakerDialogOpts(c, "整组重认")));
  acts.appendChild(btnMain);
  if (c.speaker_id && !unnamed) {
    const btnRows = el("button", {
      class: "btn sm ghost", type: "button", text: "逐句处理",
      title: "只看「" + (c.name || "当前人员") + "」及其同编号下未归属的句子；"
        + "不会混入已认给其他人的句子",
    });
    btnRows.addEventListener("click", () => setFilter({
      kind: "speaker", value: c.speaker_id, raw: c.speaker_raw,
    }));
    acts.appendChild(btnRows);
  }
  const btnJump = el("button", { class: "btn sm ghost", text: "跳到首段" });
  btnJump.addEventListener("click", () => {
    const named = Boolean(c.speaker_id) && !unnamed;
    if (S.player) {
      S.player.seekMs(named
        ? firstMsForSpeaker(c.speaker_raw, c.speaker_id)
        : c.first_ms, { play: false });
    }
    // 已命名卡只筛当前人的句子；未认名卡只筛未认名子集；其余才按整个编号筛。
    setFilter(unnamed
      ? { kind: "unlabeled", value: c.speaker_raw }
      : named
        ? { kind: "speaker", value: c.speaker_id, raw: c.speaker_raw }
        : { kind: "raw", value: c.speaker_raw });
  });
  acts.appendChild(btnJump);
  // 画像入口（S7-new2）：认过名的人才有画像可看。画像住在声纹库里（跨工程累积的，
  // 不属于单个工程），所以开新标签过去并自动弹开 —— 不打断正在核对逐字稿的上下文。
  if (c.speaker_id) {
    const btnProfile = el("button", { class: "btn sm ghost", text: "🧠 画像",
      title: "看这个人的画像：一句话画像 + 八维雷达图 + 金句（依据发言文本推断）" });
    btnProfile.addEventListener("click", () => {
      window.open("/speakers.html?profile=" + encodeURIComponent(c.speaker_id), "_blank");
    });
    acts.appendChild(btnProfile);
  }
  node.appendChild(acts);
  node.addEventListener("dblclick", () => openSpeakerDialog(speakerDialogOpts(c, "整组重认")));
  return node;
}

function renderMergeHints() {
  const host = byId("merge-hints");
  if (!S.hints.length) {
    host.replaceChildren(el("div", { class: "small muted",
      text: "未检测到「同一个人被拆成两个编号」的情况（相似度阈值 0.85）。" }));
    return;
  }
  // 只按代表卡（kind="group"）建索引：混组时会补一张同 raw 的「说话人 N」卡，
  // 它在数组里排在后面，直接建 Map 会把它盖上去 —— 色块名就变成「说话人 N」了。
  const cards = new Map((S.spkCards.cards || [])
    .filter((c) => c.kind !== "unnamed").map((c) => [c.speaker_raw, c]));
  const nodes = [el("div", { class: "small muted", style: { marginBottom: "6px" },
    text: "可能是同一个人（声纹高度相似）：" })];
  for (const h of S.hints) {
    const a = cards.get(h.speaker_raw_a);
    const b = cards.get(h.speaker_raw_b);
    const row = el("div", { class: "card tight", style: { marginBottom: "8px" } }, [
      el("div", { class: "small" }, [
        el("strong", { text: (a && a.name) || "说话人 " + h.speaker_raw_a }),
        document.createTextNode(" ≈ "),
        el("strong", { text: (b && b.name) || "说话人 " + h.speaker_raw_b }),
        el("span", { class: "mono muted", text: "  cos " + Number(h.cos).toFixed(3) }),
      ]),
      el("div", { class: "row", style: { marginTop: "6px", gap: "6px" } }, [
        el("button", { class: "btn xs", text: "合并", onclick: () => doHint(h.id, "merge") }),
        el("button", { class: "btn xs ghost", text: "忽略", onclick: () => doHint(h.id, "dismiss") }),
      ]),
    ]);
    nodes.push(row);
  }
  host.replaceChildren(...nodes);
}

async function doHint(hid, action) {
  try {
    if (action === "merge") {
      // 合并会把被并组的句子改挂到另一组（动 speaker_raw），撤销按整工程快照去重
      const all = ((S.transcript && S.transcript.utterances) || []).map((u) => u.id);
      await S.undo.capture("合并说话人", all,
        RAW_MATCH_FIELDS, () => VS.resolveMergeHint(PID, hid, action));
    } else {
      await VS.resolveMergeHint(PID, hid, action);
      await reload();
    }
    toast(action === "merge" ? "已合并两个说话人编号" : "已忽略", "ok");
  } catch (err) { toastError(err); }
}

// ---------------- 分离质检（S2：T-111 错分 / T-112 拆 / T-117 并 / T-118 矩阵）----------------

/** Top-1 相对可能性（0~100）；没有候选 → 0。 */
function topPct(c) {
  const cands = Array.isArray(c.candidates) ? c.candidates : [];
  return cands.length ? (Number(cands[0].pct) || 0) * 100 : 0;
}

/** 待听判的组：没认名，且有候选（Top-1 低于当前确认阈值）或干脆没有候选 —— 按可能性从高到低排。
 *  混组补出来的「说话人 N」卡（kind="unnamed"）也在这里：它代表的是同一编号下那批
 *  还没归属的句子，同样是「等你听一遍再定」。它虽与代表卡同 raw，却是另一个待办。 */
function pendingCards() {
  const cards = (S.spkCards && S.spkCards.cards) || [];
  return cards
    .filter((c) => !c.speaker_id && (c.match_state === "candidate" || c.match_state === "new"))
    .sort((a, b) => topPct(b) - topPct(a));
}

/** 逐个听判：开当前最可疑的一组，保存后自动跳到下一组（用户自己决定听几组）。 */
function openNextPendingCard() {
  const q = pendingCards();
  if (!q.length) { toast("没有待听判的说话人了", "ok"); return; }
  const card = q[0];
  // 作用域必须跟着卡片种类走：混组那张「说话人 N」卡只能改未认名的那批，用整组 uid
  // 会把它同编号已认给别人的几百句一起改写（撤销认名白做）。
  const unnamed = isUnnamedCard(card);
  openSpeakerDialog({
    pid: PID, card, speakerIndex: libSpeakers(),
    run: (body) => S.undo.capture(unnamed ? "重认未认名句子" : "整组重认",
      cardUids(card), MATCH_FIELDS,
      () => VS.resolveSpeaker(PID, card.speaker_raw,
        unnamed ? { ...body, only_unnamed: true } : body)).then((r) => { reportGate(r); return r; }),
    onSaved: async () => {
      await reload();
      const left = pendingCards().length;
      if (!left) { toast("待听判的组都处理完了", "ok"); return; }
      toast("还剩 " + left + " 组待听判", "info");
      openNextPendingCard();
    },
  });
}

/** 等一个纯本地作业跑到终态（复核是秒级任务，用轮询比 SSE 简单）。 */
async function waitTask(tid, tries = 75) {
  for (let i = 0; i < tries; i += 1) {
    const t = await VS.task(tid).catch(() => null);
    // 后端 TaskStatus 的终态是 succeeded / failed / cancelled（src/constants.py），
    // 写成 "done" 会让成功的复核被误判成「没跑完」。
    if (t && ["succeeded", "failed", "cancelled"].includes(t.status)) return { task: t };
    await new Promise((r) => setTimeout(r, 400));
  }
  return null;
}

/** 面板：组间相似度矩阵 + 拆分建议 + 错分清单 + 听判入口。全部只提示，动手要用户点。
 *  v0.14.2：不再占版面，改由顶部「分离质检」按钮点开的弹窗承载 —— host 传弹窗体，
 *  不传就落到页面里那个隐藏宿主（loadAll 时先渲染一份，按钮 tooltip 要用里面的结论数）。 */
async function renderSeparation(target) {
  // 弹窗开着时 S.panelHost 指向那个活着的弹窗容器：面板里的动作会触发整页 reload()，
  // 重渲染要写回弹窗，否则用户眼前的弹窗会停在旧数据上。
  const host = target || activePanelHost("separation") || byId("separation");
  if (!host) return;
  const allUids = ((S.transcript && S.transcript.utterances) || []).map((u) => u.id);

  const btnRecheck = el("button", { class: "btn xs ghost", text: "复核错分", title: "逐句比对各组中心，标出「这句更像说话人N」（纯本地，不花钱）" });
  const btnListen = el("button", { class: "btn xs", text: "逐个听判" });
  // v0.14.2：面板改成弹窗后没有 summary 承载标题了，这里补一行说明文字
  const head = el("div", { class: "row", style: { marginTop: "2px" } }, [
    el("span", { class: "small muted", text: "只提示、不动手：复核要你自己点。" }),
    el("span", { class: "spacer", style: { flex: "1" } }),
    btnRecheck,
  ]);

  const flagged = ((S.transcript && S.transcript.utterances) || []).filter((u) => u.recheck_flag);
  const q = pendingCards();
  const nodes = [head];
  // 按钮上也要能一眼看出「有没有事」：疑似错分多少句、多少组待听判
  const sepBtn = byId("btn-separation");
  if (sepBtn) {
    // v0.16.0：这个按钮已折进「更多 ⋯」下拉，内部是 mi-label + mi-desc 两个 span。
    // 直接写 textContent 会把这两个 span 一起冲掉（下拉项就退化成一行裸文字、样式全丢）。
    // 只改标签那个 span；找不到才退回整体赋值（比如将来它又被挪回平铺按钮区）。
    const sepLabel = sepBtn.querySelector(".mi-label") || sepBtn;
    sepLabel.textContent = (flagged.length || q.length) ? "分离质检 •" : "分离质检";
    sepBtn.classList.toggle("tint-warn", Boolean(flagged.length || q.length));
    sepBtn.title = (flagged.length || q.length)
      ? "疑似错分 " + flagged.length + " 句 · 待听判 " + q.length + " 组（点开看清单）"
      : "组间相似度矩阵 · 暂无异常";
  }

  // ① 听判入口：低于当前 auto_confirm_pct 就不替用户拍板（阈值只从设置读）
  const confirmPct = Number(S.confirmPct || 0.65);
  const confirmPctText = (confirmPct * 100).toFixed(0) + "%";
  nodes.push(el("div", { class: "row", style: { marginTop: "8px" } }, [
    el("span", { class: "small muted", text: q.length
      ? "待听判 " + q.length + " 组（Top-1 相对可能性 <" + confirmPctText +
        "，或还没有匹配候选）—— 建议边听边定"
      : "所有说话人都有明确结论了" }),
    q.length ? btnListen : null,
  ]));

  // ② 矩阵
  let rep = null;
  try { rep = await VS.separationReport(PID); } catch { rep = null; }
  if (!rep) {
    nodes.push(el("div", { class: "small muted", style: { marginTop: "8px" }, text: "分离质检数据暂不可用。" }));
    host.replaceChildren(...nodes);
    return;
  }
  const raws = rep.raws || [];
  const gmap = new Map((rep.groups || []).map((g) => [g.speaker_raw, g]));
  const label = (raw) => {
    const g = gmap.get(raw);
    return (g && g.speaker_name) || "说话人 " + raw;
  };
  let maxCos = 0;
  for (let i = 0; i < raws.length; i += 1) {
    for (let j = i + 1; j < raws.length; j += 1) maxCos = Math.max(maxCos, rep.matrix[i][j]);
  }
  nodes.push(el("div", { class: "small muted", style: { marginTop: "10px" },
    text: raws.length + " 个中心 · 组间最高相似度 " + maxCos.toFixed(3)
      + "（≥ " + rep.merge_hint_cos + " 提示可能同一人被拆开）" }));
  if (raws.length >= 2 && raws.length <= 12) {
    const t = el("table", { class: "mono", style: { borderCollapse: "collapse", marginTop: "8px", fontSize: "11px" } });
    const hr = el("tr", {});
    hr.appendChild(el("th", {}));
    for (const r of raws) {
      hr.appendChild(el("th", { style: { padding: "2px 6px", color: rawColor(r) }, text: "S" + r }));
    }
    t.appendChild(hr);
    raws.forEach((a, i) => {
      const tr = el("tr", {});
      tr.appendChild(el("th", { style: { padding: "2px 6px", textAlign: "right", fontWeight: "400" },
        text: label(a) }));
      raws.forEach((b, j) => {
        const v = Number(rep.matrix[i][j]) || 0;
        const hot = i !== j && v >= rep.merge_hint_cos;
        tr.appendChild(el("td", {
          style: { padding: "2px 6px", textAlign: "right",
                   color: hot ? cssColor("--grid-hot", "#f5c14e")
                              : (i === j ? cssColor("--grid-line", "#4b5563") : "inherit") },
          text: v.toFixed(2),
        }));
      });
      t.appendChild(tr);
    });
    // 说话人一多矩阵就超宽：给个横向滚动容器，别把姓名挤成竖排单字
    nodes.push(el("div", { class: "sep-matrix" }, [t]));
  }

  // ③ 拆分建议（T-112）
  for (const s of rep.splits || []) {
    const btn = el("button", { class: "btn xs", text: "按建议拆分" });
    btn.addEventListener("click", () => askSplit(s, allUids));
    nodes.push(el("div", { class: "card tight", style: { marginTop: "10px" } }, [
      el("div", { class: "small", text: "「" + label(s.speaker_raw) + "」可能是两个人：两侧中心余弦 "
        + Number(s.cos).toFixed(3) + "（阈值 " + rep.split_cos + "）· "
        + Math.round(s.m1_sec) + "s vs " + Math.round(s.m2_sec) + "s" }),
      el("div", { class: "row", style: { marginTop: "6px" } }, [btn]),
    ]));
  }

  // ④ 错分清单（T-111）：复核作业标出来的句子，一键改派
  if (flagged.length) {
    nodes.push(el("div", { class: "divider" }));
    nodes.push(el("div", { class: "small muted", text: "疑似错分 " + flagged.length + " 句（按证据强度排序，最多显示 20 句）" }));
    for (const u of flagged.slice(0, 20)) {
      const target = Number(u.recheck_flag);
      const btn = el("button", { class: "btn xs", text: "改派给 " + label(target) });
      btn.addEventListener("click", () => reassignToRaw(u, target));
      nodes.push(el("div", { class: "listen-row", style: { marginTop: "4px" } }, [
        el("span", { class: "mono small muted", text: fmtClock(u.start_ms) }),
        el("div", { class: "grow" }, [el("div", { class: "txt", text: u.text || "（无文本）" })]),
        el("span", { class: "small muted", text: "说话人" + u.speaker_raw + "→" + target
          + (u.recheck_delta ? " Δ" + Number(u.recheck_delta).toFixed(2) : "") }),
        btn,
      ]));
    }
  }

  host.replaceChildren(...nodes);

  btnListen.addEventListener("click", () => openNextPendingCard());
  btnRecheck.addEventListener("click", async () => {
    btnRecheck.disabled = true;
    btnRecheck.textContent = "复核中…";
    try {
      const r = await VS.recheck(PID);
      const snap = await waitTask(r.task_id);
      const st = snap && snap.task ? snap.task.status : null;
      if (st !== "succeeded") {
        toast("复核没有跑完（" + (st || "超时") + "），可在进度面板「从失败处续跑」", "error");
        return;
      }
      await reload();
      const n = ((S.transcript && S.transcript.utterances) || []).filter((u) => u.recheck_flag).length;
      toast(n ? "复核完成：疑似错分 " + n + " 句，已在下方列出" : "复核完成：没发现明显错分", "ok", 6000);
    } catch (err) {
      toastError(err);
    } finally {
      btnRecheck.disabled = false;
      btnRecheck.textContent = "复核错分";
    }
  });
}

/** 拆分确认（拆错要把两组手工合回来，代价不对称 → 必须先给证据再让用户点）。 */
function askSplit(s, allUids) {
  const btnSplit = el("button", { class: "btn primary", text: "确认拆分" });
  const body = el("div", {}, [
    el("p", { text: "这一组的声纹看起来像两个人：两侧中心余弦 " + Number(s.cos).toFixed(3)
      + "（低于阈值 " + s.cos + " 才算分开）。" }),
    el("p", { class: "small muted", text: "拆开后：一侧留在原编号，另一侧另起一个新编号 "
      + "（" + s.uids_b.length + " 句 → 新组），随后自动重跑认名。拆错可用 Cmd+Z 撤销。" }),
  ]);
  const d = dialog("建议拆分", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSplit],
  });
  btnSplit.addEventListener("click", async () => {
    btnSplit.disabled = true;
    try {
      const r = await S.undo.capture("拆分说话人", allUids, RAW_MATCH_FIELDS,
        () => VS.groupSplit(PID, s.speaker_raw, s.uids_b));
      toast("已拆成两个编号（" + r.moved + " 句另起）", "ok");
      d.close();
    } catch (err) {
      toastError(err);
    } finally { btnSplit.disabled = false; }
  });
}

/** 复核改派（T-111）：把这一句并进目标组，采纳那一组已有的认名结论。 */
async function reassignToRaw(u, target) {
  try {
    await S.undo.capture("复核改派", [u.id], RAW_MATCH_FIELDS,
      () => VS.patchUtterance(PID, u.id, { speaker_raw: target }));
    toast("已改派给说话人 " + target, "ok");
  } catch (err) { toastError(err); }
}

/** 工程信息（v0.14.2：改由顶部「工程信息」按钮点开的弹窗承载，传 target 即渲染进弹窗）。 */
function renderInfo(target) {
  // 同 renderSeparation：优先写回还开着的弹窗容器，其次页面里的隐藏宿主。
  const host = target || activePanelHost("info") || byId("p-info");
  const p = S.project;
  const st = S.transcript ? S.transcript.stats : p.stats;
  const ms = S.transcript ? S.transcript.match_states : {};
  const rows = [
    ["状态", STATUS_LABEL[p.status] || p.status],
    ["时长", fmtDur(p.duration_ms)],
    ["句 / 词 / 字", (st ? st.utterance_count + " / " + st.word_count + " / " + st.char_count : "—")],
    ["说话人", st ? st.speaker_count + " 个（短片段 " + st.short_seg_count + " 段）" : "—"],
    ["已认名", (ms.auto || 0) + " 段 · 手动改判 " + (ms.manual || 0) + " 段"],
    ["待确认", (ms.candidate || 0) + " 段 · 新人 " + (ms.new || 0) + " 段"],
    ["云端模型", "Doubao-录音文件识别 2.0（ssd_version=" + (p.ssd_version || "300") + "）"],
    ["云端副本", p.tos_cleaned ? "已清理（处理完即删）" : "仍在中转桶"],
    // 费用行跟随开关（T-190）；关掉时整行不占位置，信息面板更干净
    ...(costVisible() ? [["本工程费用",
      p.cost_yuan ? "¥" + Number(p.cost_yuan).toFixed(3) : "¥0（本地重算，未调用云端）"]] : []),
    ["磁盘占用", p.disk
      ? fmtSize(p.disk.total_bytes) + "（源 " + fmtSize(p.disk.source_bytes) +
        " · 播放音频 " + fmtSize(p.disk.audio_bytes) + "）"
      : "—"],
    ["热词", (p.hotwords || []).length ? (p.hotwords || []).join("、") : "无（下次处理会自动带上已建档人名）"],
  ];
  const kv = el("dl", { class: "kv" });
  for (const [k, v] of rows) {
    kv.appendChild(el("dt", { text: k }));
    kv.appendChild(el("dd", { text: String(v) }));
  }
  // v0.14.2：面板挪进弹窗后没有 summary 承载标题，副标题从弹窗标题区之外消失
  const nodes = [kv];
  // 按钮 tooltip 顺带报一句概览，不用点开也知道规模
  const infoBtn = byId("btn-info");
  if (infoBtn) {
    infoBtn.title = "时长 " + fmtDur(p.duration_ms) + " · " + (st ? st.utterance_count + " 句" : "—") +
      " · " + (st ? st.speaker_count + " 人" : "—") + " · 点开看费用 / 磁盘占用";
  }

  // 阶段耗时（T-142）：数据来自 stage_<n>.json；S4 之前的老工程没有耗时，就整块不显示
  const stages = (p.stages || []).filter((s) => s.elapsed_ms !== null && s.elapsed_ms !== undefined);
  if (stages.length) {
    const total = stages.reduce((a, s) => a + Number(s.elapsed_ms || 0), 0);
    const t = el("table", { class: "list", style: { marginTop: "10px" } });
    t.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "阶段" }), el("th", { text: "耗时" }),
    ])]));
    const tb = el("tbody");
    for (const s of stages) {
      tb.appendChild(el("tr", {}, [
        el("td", { class: "small", text: (s.ok ? "" : "✗ ") + (s.name || ("阶段" + s.stage)) }),
        el("td", { class: "num small", text: fmtClock(s.elapsed_ms) }),
      ]));
    }
    t.appendChild(tb);
    nodes.push(
      el("h2", { style: { fontSize: "14px", marginBottom: "4px" }, text: "处理耗时" }),
      t,
      el("div", { class: "xs muted", text: "已记录的阶段合计 " + fmtDur(total) +
        "（不含排队等待；老工程在 S4 之前没记耗时）" }),
    );
  }
  if (host) host.replaceChildren(...nodes);
}

// ---------------- 播放器 + 色块 ----------------

async function initPlayer() {
  const p = S.project;
  if (!p.duration_ms) return;
  let peaks = null;
  try {
    const pk = await VS.peaks(PID, 4000);
    peaks = pk.peaks;
  } catch { peaks = null; }   // 没 peaks 也让 wavesurfer 自己解码

  S.player = await createPlayer({
    pid: PID,
    container: byId("wave"),
    durationMs: p.duration_ms,
    peaks,
  });
  S.player.wireToolbar({
    play: "btn-play", back5: "btn-back5", fwd5: "btn-fwd5",
    tCur: "t-cur", tDur: "t-dur", rate: "sel-rate",
  });
  // 音 → 稿：跟随 + 卡拉OK
  S.player.onTime((sec) => { if (S.list) S.list.onTime(sec); });
  // T-204 色块点击：wavesurfer 原生会 seek 到点击的精确位置（player.js 已不再拦截），
  // 这里只做配套动作 —— 把逐字稿滚到「点中的那一刻正在说的句子」。
  // 必须放到下一个 tick：原生 seek 在事件冒泡到 wrapper 时才发生，晚于本回调。
  S.player.onRegionClick((meta) => {
    if (!S.list) return;
    setTimeout(() => {
      if (!S.player || !S.list) return;
      const t = S.player.getTime() * 1000;
      const view = S.list.view;
      const hit = view.find((u) => u.start_ms <= t && t < u.end_ms + 400) ||
        view.find((u) => u.speaker_raw === meta.speakerRaw);
      if (hit) S.list.scrollToUtt(hit.id);
    }, 0);
  });
  // 主题切换后把波形重新染一遍（颜色画在 canvas 上，CSS 变量管不到）
  if (window.VSTheme && window.VSTheme.subscribe) {
    window.VSTheme.subscribe(() => {
      if (S.player && S.player.setThemeColors) S.player.setThemeColors();
    });
  }
  renderRegions();

  byId("opt-karaoke").addEventListener("change", (e) => S.list && S.list.setKaraoke(e.target.checked));
  byId("opt-follow").addEventListener("change", (e) => S.list && S.list.setFollow(e.target.checked));
  byId("opt-regions").addEventListener("change", (e) => S.player && S.player.setRegionsVisible(e.target.checked));
}

function renderRegions() {
  if (!S.player || !S.transcript) return;
  const idx = S.transcript.speaker_index || {};
  // 同 renderMergeHints：波形色块只认代表卡，别让混组的「说话人 N」卡把名字/颜色顶掉。
  const cards = new Map(((S.spkCards && S.spkCards.cards) || [])
    .filter((c) => c.kind !== "unnamed").map((c) => [c.speaker_raw, c]));
  const utts = S.transcript.utterances.map((u) => {
    const c = cards.get(u.speaker_raw);
    const info = u.speaker_id ? idx[u.speaker_id] : null;
    return {
      start_ms: u.start_ms,
      end_ms: u.end_ms,
      speaker_raw: u.speaker_raw,
      color: (info && info.color) || (c && c.color) || rawColor(u.speaker_raw),
      name: (info && info.name) || (c && c.name) || "说话人 " + u.speaker_raw,
    };
  });
  S.player.renderRegions(utts, { visible: byId("opt-regions").checked });
}

// ---------------- 行交互：稿 → 音 ----------------

function onRowClick(u, ev) {
  if (!S.player) return;
  S.player.seekMs(u.start_ms, { play: true });
  // T-209：点一句只播放，不再把这一行拽到屏幕中间 —— 用户原话「选中句子没必要定位到
  // 底部，就在当前的位置就好了」。行高亮由 onTime 跟随逻辑负责，位置保持不动。
  if (ev && ev.altKey) {
    openUttDialog(uttDialogOpts(u, "改判这一句"));
  }
}

// ---------------- 头部按钮 ----------------

async function reload() {
  try {
    await loadAll({ keepScroll: true });
    await loadChapters({ auto: false });
  } catch (err) { toastError(err); }
}

// ---------------- 状态说明弹窗（优化点2）----------------

async function openStatusHelp() {
  const host = el("div", {}, [el("div", { class: "small muted", text: "加载中…" })]);
  const d = dialog("工程状态是怎么判定的", host, { wide: true });
  try {
    const r = await VS.statusHelp();
    const cur = S.project ? S.project.status : null;
    host.replaceChildren(...(r.items || []).map((it) => el("div", {
      class: "listen-row" + (it.key === cur ? " playing" : ""),
      style: { alignItems: "flex-start", gap: "10px" },
    }, [
      el("span", { class: "tag " + it.key, text: it.label, style: { minWidth: "64px", textAlign: "center" } }),
      el("div", { class: "grow" }, [
        el("div", { class: "txt", style: { whiteSpace: "normal" }, text: it.condition }),
      ]),
      it.key === cur ? el("span", { class: "small muted", text: "← 当前" }) : null,
    ])));
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  }
  return d;
}

// ---------------- 批量替换文本（优化点3）----------------

/** 在已加载的全量逐字稿里预算命中数，让用户确认前就知道会改多少句。 */
function previewHits(find, scopeRaw) {
  const utts = (S.transcript && S.transcript.utterances) || [];
  let n = 0, occ = 0;
  for (const u of utts) {
    if (scopeRaw !== null && u.speaker_raw !== scopeRaw) continue;
    const t = u.text || "";
    if (t.includes(find)) { n += 1; occ += t.split(find).length - 1; }
  }
  return { utterances: n, occurrences: occ };
}

function openReplaceDialog() {
  const scopeAll = el("input", { type: "radio", name: "vs-replace-scope", value: "all" });
  scopeAll.checked = true;
  const rawCard = S.filter.kind === "raw" && S.spkCards
    ? (S.spkCards.cards || []).find((c) => c.speaker_raw === S.filter.value
        && c.kind !== "unnamed") : null;
  const scopeRaw = el("input", { type: "radio", name: "vs-replace-scope", value: "raw" });
  const findIn = el("input", { type: "text", placeholder: "要找的文字，如：尹总", style: { width: "100%" } });
  const replIn = el("input", { type: "text", placeholder: "替换成，如：颖总", style: { width: "100%" } });
  const info = el("div", { class: "small muted", style: { minHeight: "20px" } });

  const currentRaw = () => (scopeRaw.checked && rawCard ? rawCard.speaker_raw : null);
  const refresh = () => {
    const f = findIn.value;
    if (!f) { info.textContent = ""; return; }
    const hit = previewHits(f, currentRaw());
    info.textContent = hit.utterances
      ? "将影响 " + hit.utterances + " 句，共 " + hit.occurrences + " 处。"
      : "当前范围内没有命中。";
  };
  findIn.addEventListener("input", refresh);
  scopeAll.addEventListener("change", refresh);
  scopeRaw.addEventListener("change", refresh);

  const scopeRow = el("div", { style: { marginTop: "10px" } }, [
    el("label", { class: "listen-row" }, [scopeAll, el("span", { text: "整个工程" })]),
    rawCard
      ? el("label", { class: "listen-row" }, [
          scopeRaw,
          el("span", { text: "只改「" + (rawCard.name || "说话人 " + rawCard.speaker_raw) + "」的发言" }),
        ])
      : el("div", { class: "small muted", style: { marginTop: "6px" },
          text: "提示：先在筛选条点某个说话人，就能只替换他/她的发言。" }),
  ]);

  const body = el("div", {}, [
    el("label", { class: "field" }, [el("span", { text: "查找" }), findIn]),
    el("label", { class: "field" }, [el("span", { text: "替换为" }), replIn]),
    el("div", { class: "small muted", text: "范围" }),
    scopeRow,
    info,
    el("div", { class: "small muted", style: { marginTop: "8px" },
      text: "按纯文字匹配（不是正则）。被改的句子会失去词级时间戳，那句的逐词跟随降级为整句高亮；说话人与认名结果不受影响。" }),
  ]);

  const btnSave = el("button", { class: "btn primary", text: "替换" });
  const d = dialog("批量替换文字", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });

  const submit = async () => {
    const f = findIn.value;
    const rep = replIn.value;
    if (!f.trim()) { toast("请填写要查找的文字", "error"); findIn.focus(); return; }
    if (f === rep) { toast("查找与替换内容相同", "error"); return; }
    const raw = currentRaw();
    // 撤销范围 = 这次改动真正命中的句子（范围与后端 replace_text 同口径）
    const uids = ((S.transcript && S.transcript.utterances) || [])
      .filter((u) => (raw === null || u.speaker_raw === raw) && String(u.text || "").includes(f))
      .map((u) => u.id);
    btnSave.disabled = true;
    try {
      const r = await S.undo.capture("批量替换「" + f + "→" + rep + "」", uids, ["text"],
        () => VS.replaceText(PID, {
          find: f, replace: rep, scope: raw === null ? "all" : "speaker_raw:" + raw,
        }));
      toast("已替换 " + r.replaced + " 处（" + r.utterances + " 句）", "ok");
      d.close();
    } catch (err) {
      toastError(err);
    } finally { btnSave.disabled = false; }
  };
  btnSave.addEventListener("click", submit);
  replIn.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
  setTimeout(() => findIn.focus(), 60);
  return d;
}
/** 当前开着的面板弹窗（kind: "separation" | "info"），没有就返回 null。
  * loadAll() 会连着调 renderInfo() 和 renderSeparation()，所以必须按 kind 匹配，
  * 否则后调用的那个会把手上的弹窗内容换成另一个面板的内容。 */
function activePanelHost(kind) {
  return S.panelHost && S.panelHost.kind === kind ? S.panelHost.el : null;
}

/** 分离质检 / 工程信息（v0.14.2）：两个按钮，各自点开一个弹窗。
 *  这两个面板不再常驻版面（用户反馈它们占掉大半屏），但仍要「点开就有内容」：
 *  打开时用当前数据重新渲染一遍（renderSeparation / renderInfo 都支持传宿主），
 *  关掉就随弹窗一起消失 —— 页面里那两个隐藏宿主只是默认落点，也供 loadAll 预热。 */
function wirePanelDialogs() {
  /** 打开面板弹窗：登记 S.panelHost（reload 时写回这里），关闭时注销。 */
  function openPanel(kind, title, body, render) {
    S.panelHost = { kind, el: body };
    dialog(title, body, { wide: true, onClose: () => { if (activePanelHost(kind)) S.panelHost = null; } });
    render(body);
  }
  const sepBtn = byId("btn-separation");
  if (sepBtn) sepBtn.addEventListener("click", () => {
    const body = el("div", {}, [el("div", { class: "small muted", text: "加载中…" })]);
    openPanel("separation", "分离质检", body,
      (shell) => renderSeparation(shell).catch((err) => {
        shell.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" },
          text: "读取失败：" + (err && err.message ? err.message : err) }));
      }));
  });

  const infoBtn = byId("btn-info");
  if (infoBtn) infoBtn.addEventListener("click", () => {
    const body = el("div", {});
    openPanel("info", "工程信息", body, renderInfo);
  });
}

/** 关掉全部下拉（except 那个除外）。菜单是「点一下、选一项」的临时层，不是常驻面板。 */
function closeMenus(except) {
  for (const wrap of document.querySelectorAll(".menu-wrap")) {
    if (wrap === except) continue;
    const panel = wrap.querySelector(".menu-panel");
    const trig = wrap.querySelector("[aria-haspopup]");
    if (panel) panel.hidden = true;
    if (trig) trig.setAttribute("aria-expanded", "false");
  }
}

/** 页头下拉（v0.16.0）：导出 ▾ / 更多 ⋯ 共用一个极简 popup。
 *
 *  为什么不用原生 <details>：它在「点面板里的按钮」时会连带收起，而我们要的是
 *  「点完一项再收」。所以自己实现：触发按钮向前 toggle，面板点击不冒泡到 document，
 *  document 上装**一份**全局监听负责「点外部 / Esc 关全部」（wireHeader 只跑一次）。
 *
 *  为什么把 5 个导出格式写在 HTML 里而不是 JS 生成：静态节点能被
 *  tests/test_frontend_flow.py 的 byId 契约扫到，也让「页面上一共有哪些导出」不必
 *  读 JS 才知道 —— JS 只负责按 data-fmt 绑动作。
 */
function wireMenus() {
  const wraps = Array.from(document.querySelectorAll(".menu-wrap"));
  for (const wrap of wraps) {
    const trig = wrap.querySelector("[aria-haspopup]");
    const panel = wrap.querySelector(".menu-panel");
    if (!trig || !panel) continue;
    trig.addEventListener("click", (e) => {
      e.stopPropagation();                  // 别让这一次点击立刻被「点外部关闭」吃掉
      const wasOpen = !panel.hidden;
      closeMenus();                         // 两个菜单同时只开一个
      if (!wasOpen) { panel.hidden = false; trig.setAttribute("aria-expanded", "true"); }
    });
    panel.addEventListener("click", (e) => {
      e.stopPropagation();
      // 点完一项就收起来 —— 但动作本身已经在上面的监听里跑完了（冒泡顺序在后）
      if (e.target.closest(".menu-item")) closeMenus();
    });
  }
  document.addEventListener("click", () => closeMenus());
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenus(); });

  // 导出逐字稿：顶部只留一个入口，展开后选格式。
  // 后端六种格式统一走 routes_transcript.py，文件名与双语展示口径由后端下发。
  for (const item of document.querySelectorAll("#menu-export-formats [data-fmt]")) {
    item.addEventListener("click", async () => {
      const fmt = item.getAttribute("data-fmt");
      const label = item.querySelector(".mi-label");
      const original = label ? label.textContent : "";
      item.disabled = true;
      if (label) label.textContent = "导出中…";
      try {
        const { blob, filename } = await VS.exportTranscript(PID, fmt);
        saveBlob(blob, filename);
        toast("已导出逐字稿 " + filename, "ok");
      } catch (err) {
        toastError(err);
      } finally {
        item.disabled = false;
        if (label) label.textContent = original;
      }
    });
  }
}

/** 改工程名（v0.16.0）：不再占一个按钮 —— **双击页头标题**即为入口。 */
function openRenameDialog() {
  const cur = (S.project && S.project.name) || "";
  const input = el("input", { type: "text", style: { width: "100%" } });
  input.value = cur;
  const body = el("div", {}, [el("label", { class: "field" }, [el("span", { text: "工程名" }), input])]);
  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const d = dialog("改工程名", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  const submit = async () => {
    const v = input.value.trim();
    if (!v) { toast("名称不能为空", "error"); return; }
    if (v === cur) { d.close(); return; }   // 没改就别白跑一趟接口
    btnSave.disabled = true;
    try {
      await VS.patchProject(PID, { name: v });
      d.close();
      toast("已改名", "ok");
      await reload();
    } catch (err) { toastError(err); } finally { btnSave.disabled = false; }
  };
  btnSave.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
  setTimeout(() => { input.focus(); input.select(); }, 60);
}

function translationStatsText(summary) {
  const s = summary || {};
  const parts = [
    "已完成 " + Number(s.ok || 0) + " 句",
    "待补 " + Number(s.missing || 0) + " 句",
  ];
  if (Number(s.skipped || 0)) parts.push("语气词免译 " + Number(s.skipped) + " 句");
  if (Number(s.stale || 0)) parts.push("原文已改 " + Number(s.stale) + " 句");
  if (Number(s.failed || 0)) parts.push("失败 " + Number(s.failed) + " 句");
  if (Number(s.pending || 0)) parts.push("处理中 " + Number(s.pending) + " 句");
  return parts.join(" · ");
}

/** 双语入口：先只读预检，用户明确点“开始翻译”后才 POST 入队。 */
async function openTranslationDialog() {
  let defaults = {};
  try {
    defaults = (await VS.settings()).tunable || {};
  } catch { /* 设置读取失败不挡住语言选择，继续用英文默认 */ }
  const info = translationInfo();
  const initialLang = info.lang || defaults.translation_default_lang || "en";
  const langSel = el("select", {
    "aria-label": "双语目标语言",
    style: { minWidth: "150px" },
  });
  for (const [code, label] of Object.entries(TRANSLATION_LANG_LABEL)) {
    langSel.appendChild(el("option", { value: code, text: label + "（" + code + "）" }));
  }
  langSel.value = initialLang;

  const status = el("div", { class: "small muted", style: { minHeight: "42px" } },
    [el("span", { text: "正在做只读预检…" })]);
  const body = el("div", {}, [
    el("p", { class: "small muted", style: { marginTop: 0 },
      text: "开启后按句翻译当前逐字稿，工程页顶部会显示真实进度；翻译过程中不刷新"
        + "逐字稿，全部完成后再一次性展示。已有成功译文不会重复计费。" }),
    el("label", { class: "field" }, [
      el("span", { text: "目标语言（默认英语）" }),
      langSel,
    ]),
    status,
    el("div", { class: "xs muted", style: { marginTop: "6px" },
      text: "展示方式（双语对照 / 仅展示第二语言）在设置 → 外观与界面中调整。" }),
  ]);
  let estimate = null;
  let forceRegenerate = false;
  let d = null;
  const btnRun = el("button", { class: "btn primary", type: "button", text: "开始翻译" });
  const btnRegen = el("button", {
    class: "btn ghost", type: "button", text: "重新生成（覆盖现有译文）",
    style: { display: "none" },
  });
  const btnCancel = el("button", { class: "btn ghost", type: "button", text: "取消",
    onclick: () => d && d.close() });
  const btnDisable = info.enabled
    ? el("button", { class: "btn ghost", type: "button", text: "关闭双语（保留译文）" })
    : null;

  async function refresh() {
    btnRun.disabled = true;
    status.replaceChildren(el("span", { class: "muted", text: "正在做只读预检…" }));
    try {
      estimate = await VS.translationEstimate(PID, langSel.value, "", forceRegenerate);
      const c = estimate.cost_estimate || {};
      const eng = estimate.engine || {};
      const n = Number(estimate.items || 0);
      const summary = estimate.summary || {};
      const completed = Number(summary.ok || 0) + Number(summary.skipped || 0);
      const cost = c.priced
        ? "预计 ¥" + Number(c.min_yuan || 0).toFixed(3) + "–" +
          Number(c.max_yuan || 0).toFixed(3) + "（约 " + Number(c.call_count || 0) + " 批调用）"
        : "费用无法完整估算：请检查引擎配置或 Provider 单价";
      const engineLine = eng.primary
        ? "翻译引擎：" + (eng.primary_label || eng.primary) +
          (eng.can_fallback && eng.fallback_provider
            ? "；失败句自动回退「" + eng.fallback_provider.name + "」"
            : "；本任务不回退，失败句会保留原文并可重试")
        : "翻译引擎：未配置";
      status.replaceChildren(...[
        forceRegenerate
          ? el("div", { class: "tag warn",
            text: "重新生成会逐句覆盖当前语言的全部已有译文" })
          : null,
        el("div", { text: translationStatsText(estimate.summary) }),
        el("div", { class: "small muted", style: { marginTop: "4px" }, text: engineLine }),
        el("div", { class: "small muted", style: { marginTop: "4px" }, text: cost }),
        el("div", { class: "xs muted", style: { marginTop: "4px" },
          text: forceRegenerate
            ? "本次将重新翻译 " + n + " 句，约 " + Number(estimate.chars || 0)
              + " 字；旧译文在新结果成功前仍保留在数据库中。"
            : n
            ? "本次需要翻译或补译 " + n + " 句，约 " + Number(estimate.chars || 0) + " 字。"
            : "当前语言没有缺口，保存后即可按设置中的展示方式查看。" }),
        Number(estimate.filler_items || 0)
          ? el("div", { class: "xs muted", style: { marginTop: "4px" },
            text: "另有 " + Number(estimate.filler_items) + " 句纯语气词，将弱化显示并跳过模型翻译。" })
          : null,
      ].filter(Boolean));
      btnRegen.style.display = info.enabled && completed > 0 && !forceRegenerate ? "" : "none";
      if (!n) {
        btnRun.textContent = info.enabled ? "当前语言已完整" : "开启双语";
        btnRun.disabled = info.enabled;
      } else {
        btnRun.textContent = forceRegenerate
          ? "确认重新生成 " + n + " 句"
          : info.enabled ? "补译 " + n + " 句" : "开启并翻译 " + n + " 句";
        btnRun.disabled = false;
      }
    } catch (err) {
      estimate = null;
      status.replaceChildren(el("span", { style: { color: "var(--bad)" },
        text: String((err && err.message) || err) }));
      btnRun.textContent = "无法开始";
      btnRun.disabled = true;
    }
  }

  langSel.addEventListener("change", () => {
    forceRegenerate = false;
    refresh();
  });
  btnRegen.addEventListener("click", async () => {
    forceRegenerate = true;
    btnRegen.style.display = "none";
    await refresh();
  });
  btnRun.addEventListener("click", async () => {
    if (!estimate) return;
    const n = Number(estimate.items || 0);
    const cost = estimate.cost_estimate || {};
    if (forceRegenerate && !window.confirm(
      "重新生成会重新调用翻译引擎，并逐句覆盖当前语言的 " + n + " 句旧译文。\n\n"
      + (cost.priced
        ? "预计 ¥" + Number(cost.min_yuan || 0).toFixed(3) + "–"
          + Number(cost.max_yuan || 0).toFixed(3)
        : "费用以实际调用记录为准")
      + "\n\n继续？",
    )) return;
    btnRun.disabled = true;
    btnRun.textContent = "提交中…";
    try {
      const r = await VS.startTranslation(PID, {
        lang: langSel.value,
        confirm: true,
        regenerate: forceRegenerate,
      });
      d.close();
      if (!r.task_id) {
        toast("双语已开启；这个语言没有需要补译的句子", "ok", 4000);
        await reload();
        return;
      }
      // 运行中不重载逐字稿：页面顶部任务卡实时显示按句进度，完成后统一刷新一次。
      const translation = { enabled: true, lang: r.lang || langSel.value,
        display_mode: translationInfo().display_mode || "bilingual" };
      if (S.project) S.project.translation = { ...(S.project.translation || {}), ...translation };
      if (S.transcript?.project) {
        S.transcript.project.translation = {
          ...(S.transcript.project.translation || {}), ...translation,
        };
      }
      renderTranslationButton();
      toast(forceRegenerate
        ? "已提交重新生成，将逐句覆盖旧译文；工程页顶部可看进度"
        : "已提交双语翻译，工程页顶部可看逐句进度", "info", 5200);
      S.jobStack?.refresh();
    } catch (err) {
      toastError(err);
    } finally {
      if (d) d.close();
    }
  });
  if (btnDisable) {
    btnDisable.addEventListener("click", async () => {
      btnDisable.disabled = true;
      try {
        await VS.disableTranslation(PID);
        d.close();
        toast("已关闭双语展示，已有译文仍保留；正在运行的翻译会继续完成", "ok", 5600);
        await reload();
      } catch (err) {
        toastError(err);
      } finally {
        btnDisable.disabled = false;
      }
    });
  }

  d = dialog("双语逐字稿", body, {
    footer: [btnCancel, btnDisable, btnRegen, btnRun].filter(Boolean),
  });
  await refresh();
  return d;
}

function wireHeader() {
  wireMenus();

  // 改工程名：v0.16.0 起不再占一个按钮 —— **双击标题**直接改（用户原话
  // 「该工程名没必要了，直接双击标题即可让用户更改，更直接」）。
  // 状态标签里的 ❓ 等元素在 #p-status 里，不在标题上，因此不会被误触。
  byId("p-name").addEventListener("dblclick", openRenameDialog);

  // 删除工程：不在这里了 —— 列表页每张卡片都有删除入口（list.js: btnDel），
  // 在工程内部点「删除自己」既容易误触，也和列表页重复。

  // 重新认名（T-199 升级）：点一下先给「全工程 vs 声纹库」的匹配分析（只读 · ¥0），
  // 每个说话人一段降序排行，用户可以直接在弹窗里按排行指定归属。弹窗底部的
  // 「仅补认未认名」/「全量重新匹配」才是 rematch 写操作。
  byId("btn-rematch").addEventListener("click", () => {
    const autoRematch = async (opts = {}) => {
      const btn = byId("btn-rematch");
      btn.disabled = true;
      // 同 btn-separation：这是「更多 ⋯」里的菜单项，只有 mi-label 该被改文案
      const label = btn.querySelector(".mi-label") || btn;
      label.textContent = "认名中…";
      try {
        const uids = ((S.transcript && S.transcript.utterances) || []).map((u) => u.id);
        const r = await S.undo.capture("重新认名", uids, MATCH_FIELDS,
          () => VS.rematch(PID, opts));
        const states = r.states || {};
        const full = r.scope === "all";
        const noNeed = Number(states.no_need || 0);
        const scopeText = full
          ? "全量重新匹配完成：重算 " + r.open_groups + " 组，自动认名 "
            + r.auto_named_groups + " 组、待确认 " + r.candidate_groups + " 组"
            + (r.included_no_need ? "（已恢复无需识别句）" : "")
          : (r.open_groups
            ? "补认完成：重认 " + r.open_groups + " 组未认领的说话人 → 自动认名 "
              + r.auto_named_groups + " 组、待你确认 " + r.candidate_groups + " 组"
            : "所有说话人都已认名，没有需要补认的组");
        toast(scopeText + "；当前仍有 " + noNeed + " 句无需识别", "ok", 6500);
        return r;
      } catch (err) {
        toastError(err);
        throw err;
      } finally {
        btn.disabled = false;
        label.textContent = "重新认名";
      }
    };
    openMatchAnalysisDialog({
      pid: PID,
      cards: (S.spkCards && S.spkCards.cards) || [],
      onApply: assignByMatch,
      onAutoRematch: autoRematch,
      onRepairContamination: (raw, hit) => S.undo.capture(
        "拆出混入人员", hit.uids, RAW_MATCH_FIELDS,
        () => VS.repairContamination(PID, raw, {
          speaker_id: hit.speaker_id,
          uids: hit.uids,
          consent: true,
        })),
    });
  });

  byId("btn-export").addEventListener("click", async () => {
    const btn = byId("btn-export");
    // 菜单项里有两个 span（标签 + 说明），textContent 会把它们一起冲掉 —— 只换标签那个
    const label = byId("export-pkg-label");
    const original = label ? label.textContent : "";
    btn.disabled = true;
    if (label) label.textContent = "打包中…";
    try {
      const { blob, filename } = await VS.exportProject(PID);
      saveBlob(blob, filename);
      toast("已导出 " + filename, "ok");
    } catch (err) {
      toastError(err);
    } finally {
      btn.disabled = false;
      if (label) label.textContent = original;
    }
  });

  // 批量替换（优化点3）：全工程或当前筛选说话人范围内，子串批量改字
  byId("btn-replace").addEventListener("click", () => openReplaceDialog());

  // 纪要（T-129）：用自备 Provider 把逐字稿整理成摘要/议题/决议/行动项
  byId("btn-notes").addEventListener("click", () => openNotesDialog());
  byId("btn-translate").addEventListener("click", () => openTranslationDialog());

  // 术语表（T-102 / v0.16.0）：热词下次转写时随请求带给云端 ASR。
  // 现在是**全系统一套**（用户在工程里看到什么词、设置页看到的就是同一份），
  // 所以这里不再按 pid 存，只是「在工程上下文里顺手编辑一下全局表」。
  byId("btn-glossary").addEventListener("click", () => openGlossaryDialog({
    name: S.project.name, onSaved: reload,
  }));

  // 打开工程目录（优化点5）：返回路径 + macOS 下在 Finder 中显示
  byId("btn-open-dir").addEventListener("click", async () => {
    const btn = byId("btn-open-dir");
    btn.disabled = true;
    try {
      const r = await VS.openFolder(PID, true);
      toast(r.revealed ? "已在 Finder 中打开：" + r.path : "工程目录：" + r.path, "ok", 6000);
    } catch (err) { toastError(err); } finally { btn.disabled = false; }
  });

  wirePanelDialogs();
  // 说话人栏：工具栏按钮与栏内「收起」都走同一个开关（口径一致）
  byId("btn-toggle-rail").addEventListener("click", () => setRailOpen(!railOpen()));
  byId("btn-rail-hide").addEventListener("click", () => setRailOpen(false));
  setRailOpen(railOpen());
}

function wireSearch() {
  const q = byId("q");
  let timer = 0;
  q.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { S.query = q.value; applyFilterTo(); }, 180);
  });
  q.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { q.value = ""; S.query = ""; applyFilterTo(); }
  });
}

function wireSpeakerSearch() {
  const q = byId("spk-search");
  if (!q) return;
  let timer = 0;
  q.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      S.speakerQuery = q.value;
      const box = byId("rail-speakers");
      if (box) box.open = true;
      renderSpeakerPanel();
    }, 100);
  });
  q.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      q.value = "";
      S.speakerQuery = "";
      renderSpeakerPanel();
    }
  });
}

// ---------------- 纪要（S3 T-129/T-131）----------------

const NOTE_STATUS = { queued: "排队中", running: "生成中", ok: "成稿",
  partial: "部分成功（缺简洁版）", failed: "失败" };

/**
 * 生成纪要前的付费确认。金额是后端按字符量、分段阈值与 Provider 单价给出的
 * 保守区间，不是报价；用户必须在创建 note / 入队之前明确点“确认生成”。
 */
async function confirmNoteGeneration(estimate) {
  return new Promise((resolve) => {
    const est = estimate.cost_estimate || {};
    const provider = estimate.provider || {};
    const range = est.priced
      ? "¥" + Number(est.min_yuan || 0).toFixed(3) + "–" + Number(est.max_yuan || 0).toFixed(3)
      : "Provider 未配置单价，无法估算金额";
    const calls = Number(est.min_calls || 0) + "–" + Number(est.max_calls || 0) + " 次";
    let settled = false;
    const finish = (yn) => {
      if (settled) return;
      settled = true;
      resolve(yn);
      d.close();
    };
    const btnCancel = el("button", {
      class: "btn ghost", type: "button", text: "取消", onclick: () => finish(false),
    });
    const btnGo = el("button", {
      class: "btn primary", type: "button", text: "确认生成", onclick: () => finish(true),
    });
    const dl = el("dl", { class: "kv" }, [
      el("dt", { text: "模型" }),
      el("dd", { text: (provider.name || "-") + " · " + (provider.model || "-") }),
      el("dt", { text: "逐字稿" }),
      el("dd", { text: Number(estimate.chars || 0).toLocaleString() + " 字符" }),
      el("dt", { text: "预计调用" }),
      el("dd", { text: calls }),
      el("dt", { text: "预计费用" }),
      el("dd", { class: "strong", text: range }),
    ]);
    const body = el("div", {}, [
      dl,
      el("p", { class: "small muted", style: { marginBottom: "0" },
        text: est.basis || "按当前逐字稿与 Provider 单价估算。" }),
      el("p", { class: "xs muted", style: { marginBottom: "0" },
        text: "估算不是最终账单，实际以「设置 → AI 交互记录」中的 usage 与费用为准。" }),
    ]);
    const d = dialog("确认生成纪要并产生费用", body, {
      footer: [btnCancel, btnGo],
      onClose: () => { if (!settled) { settled = true; resolve(false); } },
    });
    requestAnimationFrame(() => btnCancel.focus());
  });
}

/** 引用角标 → 点一下跳回原句并播放（纪要必须能溯源，否则没法核对）。 */
function citeChip(seq) {
  const u = ((S.transcript && S.transcript.utterances) || []).find((x) => x.seq === seq);
  return el("button", {
    class: "tag", type: "button", text: "#" + seq,
    title: u ? "第 " + seq + " 句：" + u.text.slice(0, 30) : "逐字稿里没有第 " + seq + " 句",
    onclick: () => {
      if (!u) { toast("逐字稿里没有第 " + seq + " 句", "info"); return; }
      if (S.list) S.list.scrollToUtt(u.id);
      if (S.player) S.player.seekMs(u.start_ms, { play: true });
    },
  });
}

function citesOf(cites) {
  const list = Array.isArray(cites) ? cites.filter((x) => Number.isInteger(x)) : [];
  if (!list.length) return el("span", { class: "xs muted", text: "" });
  return el("span", { class: "row", style: { gap: "4px", flexWrap: "wrap", flex: "0 0 auto" } },
    list.map(citeChip));
}

/**
 * 纪要编辑器：文本字段就地可改，引用角标只读。
 * 刻意改的是结构化 content 而不是 markdown —— docx 导出的就是 content，
 * 只改 markdown 会出现「屏幕上看到的」和「导出的」不一致。
 */
function noteEditor(content) {
  const c = content && typeof content === "object" ? JSON.parse(JSON.stringify(content)) : {};
  const binds = [];
  const box = el("div", {});
  const ta = (obj, key, rows) => {
    const n = el("textarea", { rows: String(rows || 2), style: { width: "100%", flex: "1" },
      text: String(obj[key] ?? "") });
    binds.push([obj, key, n]);
    return n;
  };
  const inp = (obj, key, width) => {
    const n = el("input", { type: "text", style: { width: width || "100%", flex: "1" },
      value: String(obj[key] ?? "") });
    binds.push([obj, key, n]);
    return n;
  };
  const head = (text) => el("div", { class: "small muted", style: { margin: "10px 0 2px" }, text });
  const withCites = (node, cites) => el("div", {
    class: "row", style: { alignItems: "flex-start", gap: "6px", marginBottom: "4px" } }, [node, citesOf(cites)]);

  box.appendChild(head("摘要"));
  box.appendChild(ta(c, "summary", 3));

  c.topics = Array.isArray(c.topics) ? c.topics : [];
  box.appendChild(head("议题"));
  for (const t of c.topics) {
    t.points = Array.isArray(t.points) ? t.points : [];
    const group = el("div", { style: { marginLeft: "8px", marginBottom: "8px" } }, [inp(t, "title")]);
    for (const p of t.points) group.appendChild(withCites(ta(p, "text", 2), p.cites));
    box.appendChild(group);
  }

  c.decisions = Array.isArray(c.decisions) ? c.decisions : [];
  if (c.decisions.length) {
    box.appendChild(head("决议"));
    for (const dec of c.decisions) box.appendChild(withCites(ta(dec, "text", 2), dec.cites));
  }

  c.actions = Array.isArray(c.actions) ? c.actions : [];
  if (c.actions.length) {
    box.appendChild(head("行动项（负责人 / 截止 / 事项）"));
    for (const a of c.actions) {
      box.appendChild(withCites(
        el("div", { class: "row", style: { gap: "6px", flex: "1" } }, [
          inp(a, "owner", "100px"), inp(a, "due", "100px"), ta(a, "item", 2),
        ]), a.cites));
    }
  }

  return {
    node: box,
    collect() {
      for (const [obj, key, n] of binds) obj[key] = n.value;
      return c;
    },
  };
}

/** 调用用途的中文标签（与 settings.js「AI 交互记录」同口径）。 */
const CALL_PURPOSE_LABEL = {
  connectivity_test: "连通测试", notes_map: "纪要·分段要点",
  notes_reduce: "纪要·合并成稿", notes_minutes: "纪要·一次成稿",
  notes_brief: "纪要·简洁版成稿", notes_brief_reduce: "纪要·简洁版合并",
  profile_map: "画像·分段取素材", profile_reduce: "画像·合并成稿",
  profile_final: "画像·一次成稿",
};

/**
 * 极简 Markdown → DOM（H7：前端不引外部库）。只认标题 / 引用 / 列表 / 粗体 / 段落 ——
 * 够把纪要读成一份文档即可；表格、嵌套这些复杂结构走「下载 md」用别的编辑器看。
 */
function mdToNode(md) {
  const root = el("div", {});
  const inline = (s) => String(s).split(/(\*\*[^*]+\*\*)/g).map((p) => (
    p.length > 4 && p.startsWith("**") && p.endsWith("**")
      ? el("strong", { text: p.slice(2, -2) })
      : document.createTextNode(p)));
  let list = null;
  for (const raw of String(md || "").split(/\r?\n/)) {
    const line = raw.replace(/\s+$/, "");
    if (!line.trim() || line.startsWith("```")) { list = null; continue; }
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) {
      list = null;
      const size = ["17px", "15px", "14px", "13px"][h[1].length - 1];
      root.appendChild(el("div", { style: { fontWeight: "600", fontSize: size, margin: "12px 0 4px" } },
        inline(h[2])));
      continue;
    }
    if (line.startsWith("> ")) {
      list = null;
      root.appendChild(el("div", { class: "small muted",
        style: { margin: "3px 0", paddingLeft: "8px", borderLeft: "2px solid var(--line)" } },
        inline(line.slice(2))));
      continue;
    }
    const li = /^[-*]\s+(.*)$/.exec(line);
    if (li) {
      if (!list) { list = el("ul", { style: { margin: "4px 0 4px 20px" } }); root.appendChild(list); }
      list.appendChild(el("li", { style: { margin: "2px 0" } }, inline(li[1])));
      continue;
    }
    list = null;
    root.appendChild(el("p", { style: { margin: "6px 0" } }, inline(line)));
  }
  return root;
}

async function openNotesDialog() {
  S.notesOpen = true;
  const listHost = el("div", {});
  const viewHost = el("div", { style: { marginTop: "10px" } });
  const status = el("div", { class: "small muted", style: { marginTop: "6px" } });
  // 生成前可挑模型：不选 = 用设置里的默认 Provider（S9）
  const modelSel = el("select", { title: "这次生成用哪个模型；默认 = 设置里带「默认」标签的那个" });
  const body = el("div", {}, [
    el("p", { class: "small muted",
      text: "点「生成纪要」＝ 把当前最新的逐字稿打包，各配一份提示词（详细纪要 Prompt / 简洁纪要 Prompt）" +
            "发给大模型，一次生成产出两份 Markdown —— 详细纪要（摘要 / 议题 / 决议 / 行动项，带可溯源引用）" +
            "与简洁纪要（只留会议基本信息、会议结论、核心内容与最明确的几项待办）。每次生成新增一个版本号" +
            "（最新的排在第一行），两份 md 都作为资产存进工程目录，随时能打开或下载；" +
            "每一版的「交互过程」都能看到发给模型的和它回的原文。" }),
    listHost, viewHost, status,
  ]);
  const btnNew = el("button", { class: "btn primary", text: "生成纪要" });
  const btnExport = el("button", { class: "btn ghost", text: "导出 docx…" });
  const d = dialog("会议纪要", body, {
    wide: true,
    onClose: () => { S.notesOpen = false; },
    footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() }),
             btnExport, modelSel, btnNew],
  });

  /** 模型下拉：默认项 + 每个启用的 Provider；拉不到就藏起来（生成仍走默认）。 */
  const loadModelOptions = async () => {
    try {
      const r = await VS.providers();
      const items = (r.items || []).filter((p) => p.enabled !== false);
      if (!items.length) { modelSel.hidden = true; return; }
      const def = items.find((p) => p.is_default) || items[0];
      modelSel.replaceChildren(
        el("option", { value: "", text: "默认模型（" + def.name + " · " + def.model + "）" }),
        ...items.map((p) => el("option", { value: p.id, text: p.name + " · " + p.model })),
      );
      modelSel.hidden = false;
    } catch { modelSel.hidden = true; }
  };

  /** 一版纪要的「交互过程」：逐条列出那次生成发给模型的与模型回的原文。 */
  const openCallsDetail = async (ids) => {
    const pre = (label, text) => el("div", { style: { marginBottom: "8px" } }, [
      el("div", { class: "small muted", text: label }),
      el("pre", { class: "mono xs", style: { whiteSpace: "pre-wrap", maxHeight: "30vh", overflow: "auto",
        background: "var(--bg-soft, #f6f8fa)", padding: "8px", borderRadius: "6px", margin: "4px 0 0" },
        text: text || "(空)" }),
    ]);
    const host = el("div", {}, [el("div", { class: "small muted pulse", text: "读取中…" })]);
    const dd = dialog("这一版的交互过程", host, { wide: true,
      footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => dd.close() })] });
    try {
      const blocks = [];
      for (let i = 0; i < ids.length; i++) {
        const c = await VS.llmCall(ids[i]);
        const msgs = (c.request && c.request.messages) || [];
        blocks.push(el("div", { class: "card tight", style: { marginBottom: "10px" } }, [
          el("div", { class: "small", text: "第 " + (i + 1) + "/" + ids.length + " 次调用 · " +
            (CALL_PURPOSE_LABEL[c.purpose] || c.purpose) + " · " + c.model +
            " · 延迟 " + (c.latency_ms ?? "-") + " ms · token " + (c.total_tokens ?? "-") }),
          ...msgs.map((m) => pre(String(m.role || "message"), m.content)),
          c.status !== "ok" ? pre("错误", c.error || "(无)") : null,
          pre("模型回复", c.response_text),
        ]));
      }
      host.replaceChildren(...blocks);
    } catch (err) {
      host.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" }, text: "读取失败" }));
      toastError(err);
    }
  };

  /**
   * 查看某一版：详细 / 简洁两个页签，各自一份 Markdown 资产（T-202）。
   * 详细版若是老的结构化 content → 给结构化编辑器（改的是 content，导出才一致）；
   * 其余一律按 Markdown 渲染。简洁版只认 Markdown；缺这一份时给出失败原因 +
   * 一键「补生成简洁版」—— 只花一次调用的钱，不重跑 map 段。
   */
  const showNote = async (nid, initialKind = "detail") => {
    viewHost.replaceChildren(el("div", { class: "small muted pulse", text: "读取中…" }));
    let n;
    try {
      n = await VS.note(nid);
    } catch (err) {
      viewHost.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" },
        text: "纪要读取失败" }));
      toastError(err);
      return;
    }

    let kind = initialKind === "brief" ? "brief" : "detail";
    let md = n.markdown || "";
    let mdBrief = n.markdown_brief || "";
    const structured = !!(n.content && Object.keys(n.content).length > 0);
    const editor = structured ? noteEditor(n.content) : null;
    const ta = el("textarea", { rows: "18", style: { width: "100%" } });
    let editing = false;

    const tabDetail = el("button", { class: "btn xs", text: "详细纪要" });
    const tabBrief = el("button", { class: "btn xs", text: "简洁纪要" });
    const btnSave = el("button", { class: "btn primary sm", text: "保存修改" });
    const btnEdit = el("button", { class: "btn xs ghost", text: "编辑 Markdown" });
    const btnMd = el("button", { class: "btn xs ghost", text: "下载 md" });
    const btnDocx = el("button", { class: "btn xs ghost", text: "导出 docx" });
    const btnRetry = el("button", { class: "btn xs", text: "补生成简洁版" });
    const btnDir = el("button", { class: "btn xs ghost", text: "打开工程目录",
      title: "两份 md 资产就在工程目录里（notes_vN.md / notes_vN_brief.md）" });
    const briefNote = el("div", { style: { marginBottom: "6px" } });
    const viewBox = el("div", { style: { maxHeight: "46vh", overflow: "auto",
      border: "1px solid var(--line)", borderRadius: "6px", padding: "8px 10px" } });

    const bodyOf = () => (kind === "brief" ? mdBrief : md);
    const briefMissing = () => !mdBrief.trim();

    const renderBody = () => {
      const isBrief = kind === "brief";
      tabDetail.className = isBrief ? "btn xs ghost" : "btn xs primary";
      tabBrief.className = isBrief ? "btn xs primary" : "btn xs ghost";
      tabBrief.textContent = briefMissing() ? "简洁纪要（缺）" : "简洁纪要";

      const useEditor = structured && !isBrief;
      if (useEditor) {
        viewBox.replaceChildren(editor.node);
      } else {
        const text = bodyOf();
        ta.value = text;
        viewBox.replaceChildren(editing ? ta : (text ? mdToNode(text)
          : el("div", { class: "small muted",
              text: isBrief ? "（这一版还没有简洁纪要）" : "（这一版没有正文）" })));
      }
      const missing = isBrief && briefMissing();
      btnEdit.hidden = useEditor || missing;
      btnEdit.textContent = editing ? "退出编辑" : "编辑 Markdown";
      btnSave.hidden = !useEditor && !editing;
      btnMd.hidden = missing;
      btnDocx.hidden = missing;
      btnRetry.hidden = !missing;
      briefNote.replaceChildren();
      if (missing) {
        briefNote.appendChild(el("div", {
          class: n.brief_error ? "small" : "small muted",
          style: n.brief_error ? { color: "var(--bad)" } : null,
          text: n.brief_error
            ? "上次生成简洁纪要失败：" + n.brief_error + "（点「补生成简洁版」，只花一次调用的钱）"
            : "这一版还没有简洁纪要（多为补跑前的老版本）。点「补生成简洁版」即可，不必重跑详细版。" }));
      }
    };

    tabDetail.addEventListener("click", () => { kind = "detail"; editing = false; renderBody(); });
    tabBrief.addEventListener("click", () => { kind = "brief"; editing = false; renderBody(); });
    btnEdit.addEventListener("click", () => { editing = !editing; renderBody(); });
    btnSave.addEventListener("click", async () => {
      btnSave.disabled = true;
      try {
        if (kind === "brief") await VS.patchNote(nid, { markdown_brief: ta.value });
        else if (structured) await VS.patchNote(nid, { content: editor.collect() });
        else await VS.patchNote(nid, { markdown: ta.value });
        const n2 = await VS.note(nid);
        n = n2;
        md = n2.markdown || "";
        mdBrief = n2.markdown_brief || "";
        editing = false;
        renderBody();
        toast("已保存（工程目录里的 md 同步更新）", "ok");
      } catch (err) { toastError(err); } finally { btnSave.disabled = false; }
    });
    btnMd.addEventListener("click", async () => {
      btnMd.disabled = true;
      try {
        const { blob, filename } = await VS.noteMarkdown(nid, kind);
        saveBlob(blob, filename);
        toast("已下载 " + filename, "ok");
      } catch (err) { toastError(err); } finally { btnMd.disabled = false; }
    });
    btnDocx.addEventListener("click", async () => {
      btnDocx.disabled = true;
      try {
        const { blob, filename } = await VS.noteDocx(nid, kind);
        saveBlob(blob, filename);
        toast("已导出 " + filename, "ok");
      } catch (err) { toastError(err); } finally { btnDocx.disabled = false; }
    });
    btnRetry.addEventListener("click", async () => {
      btnRetry.disabled = true;
      status.replaceChildren(el("span", { class: "small muted pulse",
        text: "正在补生成简洁纪要…（只调一次模型，不重跑详细版）" }));
      try {
        const r = await VS.retryNote(nid);
        const snap = await waitTask(r.task_id, 900);
        const t = snap && snap.task;
        if (!t || t.status !== "succeeded") {
          throw new Error(t && (t.error || t.stage_label) ||
            "补生成超时，可到「设置 → AI 交互记录」看调用过程");
        }
        status.replaceChildren(el("span", { class: "small", text: "简洁纪要已补生成" }));
        toast("简洁纪要已补生成", "ok");
        await reload();
        await showNote(nid, "brief");
      } catch (err) {
        status.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" },
          text: String((err && err.message) || err) }));
        toastError(err);
      } finally { btnRetry.disabled = false; }
    });
    btnDir.addEventListener("click", async () => {
      try {
        const r = await VS.openFolder(PID, true);
        toast(r.revealed ? "已在 Finder 中打开：" + r.path : r.path, "ok", 6000);
      } catch (err) { toastError(err); }
    });

    viewHost.replaceChildren(
      el("div", { class: "row",
        style: { marginBottom: "6px", gap: "6px", flexWrap: "wrap", alignItems: "center" } }, [
        el("strong", { class: "small",
          text: "v" + n.version + " · " + fmtDate(n.created_at) + " · " + (n.model || "-") }),
        el("span", { class: "tag", text: NOTE_STATUS[n.status] || n.status }),
        n.has_md_file ? el("span", { class: "tag auto", text: "详细 md 已存入工程目录" }) : null,
        mdBrief.trim() ? el("span", { class: "tag auto", text: "简洁 md 已存入工程目录" }) : null,
        el("span", { class: "spacer", style: { flex: "1" } }),
        btnEdit, btnMd, btnDocx, btnDir, btnSave,
      ].filter(Boolean)),
      el("div", { class: "row", style: { marginBottom: "6px", gap: "4px", alignItems: "center" } },
        [tabDetail, tabBrief]),
      briefNote,
      viewBox);
    renderBody();
  };

  const del = async (nid) => {
    if (!confirm("删除这一版纪要？已下载 / 已导出的文件不受影响。")) return;
    try { await VS.deleteNote(nid); toast("已删除", "ok"); await reload(); }
    catch (err) { toastError(err); }
  };

  const reload = async () => {
    listHost.replaceChildren(el("div", { class: "small muted pulse", text: "加载中…" }));
    let r;
    try {
      r = await VS.notes(PID);
    } catch (err) {
      listHost.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
      toastError(err);
      return;
    }
    const items = r.items || [];
    if (!items.length) {
      viewHost.replaceChildren();
      listHost.replaceChildren(el("div", { class: "small muted",
        text: "还没有纪要。点「生成纪要」：模型按你的纪要提示词输出一份 Markdown 成稿，" +
              "最新的版本排在最上面。" }));
      return;
    }
    const t = el("table", { class: "list" });
    t.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "版本" }), el("th", { text: "时间" }), el("th", { text: "模型" }),
      el("th", { text: "产物" }), el("th", { text: "状态" }), el("th", { text: "" }),
    ])]));
    const tb = el("tbody");
    for (const n of items) {
      const dlBtn = (kind, label) => {
        const b = el("button", { class: "btn xs ghost", text: label });
        b.addEventListener("click", async () => {
          b.disabled = true;
          try {
            const { blob, filename } = await VS.noteMarkdown(n.id, kind);
            saveBlob(blob, filename);
            toast("已下载 " + filename, "ok");
          } catch (err) { toastError(err); } finally { b.disabled = false; }
        });
        return b;
      };
      const ops = [
        el("button", { class: "btn xs ghost", text: "查看", onclick: () => showNote(n.id) }),
        dlBtn("detail", "下载详细 md"),
      ];
      if (n.has_brief) ops.push(dlBtn("brief", "下载简洁 md"));
      if ((n.call_ids || []).length) {
        ops.push(el("button", { class: "btn xs ghost", text: "交互过程",
          title: "看这一版发给模型的和模型回的原文",
          onclick: () => openCallsDetail(n.call_ids) }));
      }
      ops.push(el("button", { class: "btn xs bad", text: "删除", onclick: () => del(n.id) }));
      tb.appendChild(el("tr", {}, [
        el("td", { class: "small mono", text: "v" + n.version }),
        el("td", { class: "small", text: fmtDate(n.created_at) }),
        el("td", { class: "small mono", text: n.model || "-" }),
        el("td", { class: "small", style: { whiteSpace: "nowrap" } }, [
          el("span", { class: "tag" + (n.has_md_file ? " auto" : ""),
            text: "详细 " + (n.has_md_file ? "✓" : "✗") }),
          el("span", { class: "tag" + (n.has_brief ? " auto" : ""),
            text: "简洁 " + (n.has_brief ? "✓" : (n.brief_error ? "✗" : "–")) }),
        ]),
        el("td", { class: "small", style: n.status === "ok" ? null : { color: "var(--warn)" },
          text: NOTE_STATUS[n.status] || n.status }),
        el("td", { class: "row", style: { gap: "4px", flexWrap: "wrap" } }, ops),
      ]));
    }
    t.appendChild(tb);
    listHost.replaceChildren(t, el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "共 " + items.length + " 版 · 最新的在最上面（v 越大越新）· 每版两份 md（详细 / 简洁）" +
            "都在工程目录里，点「打开工程目录」直接看" }));
    // 「部分成功」也是能看的成稿（详细版在），别让默认视图跳过它去开更老的一版
    const first = items.find((n) => n.status === "ok" || n.status === "partial") || items[0];
    if (first) await showNote(first.id);
  };

  btnNew.addEventListener("click", async () => {
    btnNew.disabled = true;
    try {
      const providerId = modelSel.hidden || !modelSel.value ? "" : modelSel.value;
      status.replaceChildren(el("span", { class: "small muted pulse", text: "正在估算费用…" }));
      const estimate = await VS.estimateNote(PID, providerId);
      if (!await confirmNoteGeneration(estimate)) {
        status.replaceChildren(el("span", { class: "small muted", text: "已取消，未生成、未产生费用。" }));
        return;
      }
      const pick = modelSel.hidden || !modelSel.options.length
        ? "默认模型"
        : (modelSel.options[modelSel.selectedIndex] || modelSel.options[0]).text;
      status.replaceChildren(el("span", { class: "small muted pulse",
        text: "已提交（" + pick + "），正在生成…（长会议要分段跑，可能要一两分钟）" }));
      const r = await VS.createNote(PID,
        modelSel.hidden || !modelSel.value ? {} : { provider_id: modelSel.value });
      S.jobStack?.refresh();
      const est = r.cost_estimate || {};
      const estText = est.priced
        ? "预计 ¥" + Number(est.min_yuan || 0).toFixed(3) + "–" +
          Number(est.max_yuan || 0).toFixed(3) + "（" +
          Number(est.min_calls || 0) + "–" + Number(est.max_calls || 0) + " 次调用）"
        : "Provider 未配置单价，无法估算金额";
      status.replaceChildren(el("span", { class: "small muted",
        text: estText + "；正在生成…（长会议要分段跑，可能要一两分钟）" }));
      const snap = await waitTask(r.task_id, 900);
      const t = snap && snap.task;
      if (!t || t.status !== "succeeded") {
        throw new Error(t && (t.error || t.stage_label) ||
          "生成超时，可到「设置 → AI 交互记录」看调用过程");
      }
      status.replaceChildren(el("span", { class: "small",
        text: "v" + (r.version ?? "?") + " 已生成，md 已存入工程目录" }));
      toast("纪要生成完成（v" + (r.version ?? "?") + "）", "ok");
      await reload();
    } catch (err) {
      status.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" },
        text: String((err && err.message) || err) }));
      toastError(err);
    } finally { btnNew.disabled = false; }
  });

  // 一个「导出」按钮，点了再问导哪一版 —— 不再摆一排导出按钮让人猜。
  const doExport = async (kind) => {
    btnExport.disabled = true;
    try {
      const { blob, filename } = await VS.exportNotesDocx(PID, kind);
      saveBlob(blob, filename);
      toast("已导出 " + filename, "ok");
    } catch (err) { toastError(err); } finally { btnExport.disabled = false; }
  };
  btnExport.addEventListener("click", () => {
    const dd = dialog("导出纪要 docx", el("p", { class: "small muted",
      text: "导出最近一版成稿纪要（status = 成稿 / 部分成功）。详细纪要内容完整（摘要 / 议题 / 决议 / " +
            "行动项，带可溯源引用）；简洁纪要只含会议基本信息、会议结论、核心内容与最明确的几项待办。" }),
      { footer: [
        el("button", { class: "btn ghost", text: "取消", onclick: () => dd.close() }),
        el("button", { class: "btn", text: "简洁纪要", onclick: () => { dd.close(); doExport("brief"); } }),
        el("button", { class: "btn primary", text: "详细纪要",
          onclick: () => { dd.close(); doExport("detail"); } }),
      ] });
  });

  await loadModelOptions();
  await reload();
  return d;
}

// ---------------- 启动 ----------------

async function main() {
  initChrome();
  if (!PID) { location.href = "/"; return; }
  // 撤销/重做单例（T-103）：所有改认名/改文字的动作都要能被 Cmd+Z 回退
  S.undo = createUndo({
    pid: PID,
    getUtterances: () => (S.transcript && S.transcript.utterances) || [],
    onApplied: reload,
    // v0.16.10：Cmd+Z 撤销「撤销认名」之后，同样把恢复出来的「说话人 N」卡送到眼前
    // （点弹窗按钮那条路已经会定位，这条是 Cmd+Z 那条路 —— 少它等于「撤销后又找不到了」）。
    onStepApplied: (entry) => {
      if (entry && entry.action === "unassign" && entry.raws && entry.raws.length) {
        revealUnnamedCard(entry.raws);
      }
    },
  });
  wireHeader();
  wireBulk();
  wireShortcuts();
  wireSearch();
  wireSpeakerSearch();
  window.addEventListener("resize", fitTranscriptHeight);
  const playerPanel = byId("player-panel");
  if (playerPanel && window.ResizeObserver) {
    new ResizeObserver(() => fitTranscriptHeight()).observe(playerPanel);
  }
  // v0.16.8：切回这个标签时静默重拉一次数据。用户常同时开着同一工程的多个标签
  // （已实测到 6 个），在 A 标签里撤销了认名、回到 B 标签却还是旧数据 —— 那会让人
  // 以为「改了没生效」或者「右侧没有说话人 2」。只在人离开过一会儿、并且没有正在
  // 编辑的输入框时才重拉，避免把用户正在改的那一行冲掉。
  let hiddenAt = 0;
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden) { hiddenAt = Date.now(); return; }
    if (!hiddenAt || Date.now() - hiddenAt < 20000) return;
    const ae = document.activeElement;
    if (ae && (ae.tagName === "TEXTAREA" || ae.tagName === "INPUT" || ae.isContentEditable)) return;
    try { await loadAll({ keepScroll: true }); } catch { /* 重拉失败就维持现状 */ }
    S.jobStack?.refresh();
  });
  try {
    await loadAll();
    await loadChapters();
    S.jobStack = createJobStack(byId("project-jobs"), PID, {
      kinds: ["translation", "notes", "chapters"],
      onComplete: onBackgroundJobComplete,
    });
    await S.jobStack.start();
    if (S.project.status === "processing" || S.project.status === "created") {
      // 处理中：逐字稿还没有，等终态后自动重拉（progress 面板的 onTerminal）
      toast("正在处理，完成后会自动加载逐字稿", "info");
    }
    await initPlayer();
    // 知识库检索/引用跳转：?utt=<utterance_id> 直接定位并播放该句。
    const targetUtt = qs("utt");
    if (targetUtt && S.list) {
      setTimeout(() => {
        const found = (S.transcript?.utterances || []).find((u) => u.id === targetUtt);
        if (!found) return;
        setFilter({ kind: "all", value: null });
        S.list.scrollToUtt(found.id);
        S.player?.seekMs(found.start_ms, { play: true });
      }, 80);
    }
  } catch (err) {
    toastError(err);
    byId("p-name").textContent = "加载失败";
  }
}

main();
