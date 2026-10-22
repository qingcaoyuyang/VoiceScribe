/**
 * list.js —— 工程列表页（T-024 上传 / T-025 导出导入 / T-026 卡片）
 *
 * 上传即建工程并入队，接口秒回（TC-040：3 个并发上传 <1s）；
 * 处理中的卡片自带迷你进度条，2s 轮询一次列表 —— 不建 SSE，
 * 因为列表页只关心「有没有跑完」，轮询足够且不会留下一堆连接（N6 精神）。
 */
"use strict";

import {
  STATUS_LABEL, VS, costVisible, dialog, el, fmtDate, fmtDur, fmtSize, initChrome, toast, toastError,
} from "./api.js";
import { miniBar } from "./progress.js";
// 标签配色与声纹用的是同一套引擎（annotate.js 与 src/util/color.py 逐值一致）：
// 「自动配色」按钮算出来的色 = 后端入库算出来的色，用户不会看到「预览一个色、存完另一个」。
import { COLOR_CHOICES, suggestColor } from "./annotate.js";

const byId = (id) => document.getElementById(id);
// view：卡片式(cards) / 清单式(list) / 按日期分组(groups) —— 用户对「工程多起来之后
// 怎么找」的需求是分场景的：认脸用卡片、比对用清单、回想「上个月那次会」用月份分组。
// 选择记忆在 localStorage：这是一个偏好，不是每次都要重新做的决定。
const VIEW_KEY = "vs_project_view";
// 分组视图里「哪些组被收起来了」也是偏好（用户收起「未打标签」这一堆之后，
// 不该每次刷新都弹回来）。键名带视图前缀，避免按日期与按标签的同名组互相干扰。
const COLLAPSE_KEY = "vs_group_collapsed";
const PAGE_SIZE = 100;
const S = {
  items: [], status: "", tagFilter: "", tags: [], view: "cards", pollTimer: 0,
  uploading: 0, total: 0, loadingMore: false,
};

const STATUS_FILTERS = [
  { key: "", label: "全部" },
  { key: "processing", label: "处理中" },
  { key: "completed_need_review", label: "待确认" },
  { key: "finalized", label: "已定稿" },
  { key: "failed", label: "失败" },
  { key: "empty", label: "空工程" },
];

const VIEWS = [
  { key: "cards", label: "卡片式", icon: "▦" },
  { key: "list", label: "清单式", icon: "☰" },
  { key: "groups", label: "按日期", icon: "🗓" },
  // T-233：按标签分组。工程多了之后，「同一类事」（某客户 / 某季度）比「同一个月」
  // 更接近用户脑子里的分类方式 —— 标签本来就是用户自己定的。
  { key: "tags", label: "按标签", icon: "🏷" },
];

/** 视图 → 渲染函数（新增视图只改这两处，别在 render 里堆三元表达式）。 */
const VIEW_RENDERERS = {
  cards: cardView,
  list: listView,
  groups: groupView,
  tags: tagGroupView,
};

function loadView() {
  try {
    const v = localStorage.getItem(VIEW_KEY);
    if (VIEWS.some((x) => x.key === v)) return v;
  } catch { /* 隐私模式：用默认值，不因此报错 */ }
  return "cards";
}

function saveView(v) {
  try { localStorage.setItem(VIEW_KEY, v); } catch { /* 存不下只在本次会话生效 */ }
}

// ---------------- 列表 ----------------

async function refresh({ silent = false, append = false, keepLoaded = false } = {}) {
  try {
    // 静默轮询不能把用户已经「加载更多」出来的页缩回第一页：
    // 首屏仍是 PAGE_SIZE，之后按已加载数量重取，滚动位置与列表长度保持稳定。
    const limit = append
      ? PAGE_SIZE
      : (keepLoaded ? Math.max(PAGE_SIZE, S.items.length) : PAGE_SIZE);
    const data = await VS.listProjects({
      limit,
      offset: append ? S.items.length : 0,
      status: S.status || undefined,
      tag: S.tagFilter || undefined,
    });
    const incoming = data.items || [];
    S.items = append ? [...S.items, ...incoming] : incoming;
    S.total = Number(data.total || 0);
    render();
    byId("count").textContent = S.items.length < S.total
      ? "已显示 " + S.items.length + " / 共 " + S.total + " 个"
      : "共 " + S.total + " 个";
    schedulePoll();
  } catch (err) {
    if (!silent) toastError(err);
  }
  // 标签清单单独拉：它失败不该让整个列表空掉（拿旧的也比全页报错好）。
  try {
    const t = await VS.projectTags();
    S.tags = t.items || [];
  } catch {
    S.tags = S.tags || [];
  }
  renderTagBar();
}

/** 追加下一页；筛选变化时 refresh() 会回到 offset=0，不会把旧结果混进来。 */
async function loadMore(btn) {
  if (S.loadingMore || S.items.length >= S.total) return;
  S.loadingMore = true;
  if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
  try {
    await refresh({ silent: true, append: true });
  } finally {
    S.loadingMore = false;
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.textContent = "加载更多";
    }
  }
}

/** 有工程在跑 → 2s 轮询；没有就停（不留常驻定时器）。 */
function schedulePoll() {
  const busy = S.items.some((p) => p.status === "processing" || p.status === "created");
  if (busy && !S.pollTimer) {
    S.pollTimer = setInterval(() => refresh({ silent: true, keepLoaded: true }), 2000);
  }
  if (!busy && S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = 0; }
}

function render() {
  const host = byId("list");
  if (!S.items.length) {
    host.replaceChildren(el("div", { class: "empty" }, [
      el("div", { class: "big", text: "🎙️" }),
      el("div", {
        text: S.status || S.tagFilter
          ? "没有符合当前筛选条件的工程"
          : "还没有工程 —— 把录音拖到上方，或点「新建工程」",
      }),
    ]));
    return;
  }
  // 视图 → 渲染函数查表（新视图只往 VIEW_RENDERERS 里加一项，不会再长出嵌套三元）。
  // 查不到就回卡片式：localStorage 里可能是旧版遗留的失效键值。
  const paint = VIEW_RENDERERS[S.view] || cardView;
  host.replaceChildren(paint());
  if (S.items.length < S.total) {
    const more = el("button", {
      class: "btn ghost", type: "button",
      text: "加载更多（还有 " + (S.total - S.items.length) + " 个）",
      style: { display: "block", margin: "18px auto 0" },
    });
    more.addEventListener("click", () => { void loadMore(more); });
    host.appendChild(more);
  }
}

function cardView() {
  const grid = el("div", { class: "proj-grid" });
  for (const p of S.items) grid.appendChild(card(p));
  return grid;
}

/** 清单式（S11）：一屏能看到更多行，适合「比对两个工程的时长/状态/日期」。 */
function listView() {
  const wrap = el("div", { class: "proj-table-wrap" });
  const table = el("table", { class: "list proj-table" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "名称" }),
    el("th", { text: "状态" }),
    el("th", { text: "时长" }),
    el("th", { text: "大小" }),
    el("th", { text: "标签" }),
    el("th", { text: "创建时间" }),
    el("th", { text: "" }),
  ])]));
  const body = el("tbody", {});
  for (const p of S.items) {
    const tr = el("tr", { class: "proj-tr", title: p.name, style: { cursor: "pointer" } });
    tr.addEventListener("click", () => { location.href = "/project.html?id=" + encodeURIComponent(p.id); });
    tr.appendChild(el("td", {}, [el("span", { class: "strong", text: p.name })]));
    tr.appendChild(el("td", {}, [el("span", {
      class: "tag " + p.status, text: STATUS_LABEL[p.status] || p.status,
    })]));
    tr.appendChild(el("td", { class: "num", text: p.source_kind === "empty" ? "—" : fmtDur(p.duration_ms) }));
    tr.appendChild(el("td", { class: "num", text: p.source_kind === "empty" ? "—" : fmtSize(p.size_bytes) }));
    tr.appendChild(el("td", {}, [tagStrip(p)]));
    tr.appendChild(el("td", { class: "num", text: fmtDate(p.created_at) }));
    const acts = el("td", { class: "num" });
    const b1 = el("button", { class: "btn xs ghost", text: "标签" });
    b1.addEventListener("click", (e) => { e.stopPropagation(); openTagDialog(p); });
    const b2 = el("button", { class: "btn xs ghost", text: "删除" });
    b2.addEventListener("click", (e) => { e.stopPropagation(); confirmDelete(p); });
    const b3 = el("button", { class: "btn xs ghost", text: "导出" });
    b3.addEventListener("click", (e) => { e.stopPropagation(); doExport(p); });
    acts.append(b3, b1, b2);
    tr.appendChild(acts);
    body.appendChild(tr);
  }
  table.appendChild(body);
  wrap.appendChild(table);
  return wrap;
}

// ---------------- 分组视图：组头可折叠（日期 / 标签共用一套） ----------------
//
// 折叠状态记在 localStorage：用户把「未打标签」这一大堆收起来，是想让它一直收着，
// 不是「这一次收起来」。键里带分组类型（date/tag），否则「2026年10月」和某个
// 同名标签会互相带上折叠状态。

function loadCollapsed(kind) {
  try {
    const raw = localStorage.getItem(COLLAPSE_KEY);
    const all = raw ? JSON.parse(raw) : {};
    const set = all && all[kind];
    return new Set(Array.isArray(set) ? set.map(String) : []);
  } catch {
    return new Set();   // 隐私模式 / 脏数据：当作「都没折叠」，不因此报错
  }
}

function saveCollapsed(kind, set) {
  try {
    const raw = localStorage.getItem(COLLAPSE_KEY);
    const all = raw ? JSON.parse(raw) : {};
    all[kind] = [...set];
    localStorage.setItem(COLLAPSE_KEY, JSON.stringify(all));
  } catch { /* 存不下只在本次会话生效 */ }
}

/**
 * 一个可折叠的分组（组头 + 组内容）。
 *
 * @param {string} kind     分组类型（date / tag / untagged），折叠状态的隔离键
 * @param {string} key      本组在 kind 内的唯一键
 * @param {string} title    组头标题
 * @param {number} count    组内工程数
 * @param {HTMLElement[]} cards 组内卡片
 */
function groupSection(kind, key, title, count, cards) {
  const collapsed = loadCollapsed(kind);
  const isFolded = collapsed.has(String(key));
  const body = el("div", { class: "proj-grid" }, cards);
  body.hidden = isFolded;
  const arrow = el("span", { class: "proj-group-arrow", text: isFolded ? "▸" : "▾" });
  const head = el("div", {
    class: "proj-group-head" + (isFolded ? " folded" : ""),
    role: "button",
    tabindex: "0",
    title: isFolded ? "展开这一组" : "收起这一组",
  }, [
    arrow,
    el("span", { class: "proj-group-title", text: title }),
    el("span", { class: "small muted", text: count + " 个工程" }),
  ]);
  const toggle = () => {
    const set = loadCollapsed(kind);
    if (set.has(String(key))) set.delete(String(key)); else set.add(String(key));
    saveCollapsed(kind, set);
    const nowFolded = set.has(String(key));
    body.hidden = nowFolded;
    head.classList.toggle("folded", nowFolded);
    arrow.textContent = nowFolded ? "▸" : "▾";
    head.title = nowFolded ? "展开这一组" : "收起这一组";
  };
  head.addEventListener("click", toggle);
  head.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
  });
  return el("div", { class: "proj-group" }, [head, body]);
}

function cardsOf(items) {
  return items.map((p) => card(p));
}

/** 按日期分组（S11）：以「YYYY年M月」为组头，组内仍按时间倒序 —— 回想「上个月那场会」最快的路径。 */
function groupView() {
  const groups = new Map();
  for (const p of S.items) {
    const key = monthKey(p.created_at);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(p);
  }
  const wrap = el("div", { class: "proj-groups" });
  for (const [key, items] of groups) {
    wrap.appendChild(groupSection("date", key, key, items.length, cardsOf(items)));
  }
  return wrap;
}

/**
 * 按标签分组（T-233）：一个工程挂多个标签 → 在多个组里都出现。
 *
 * 这不是 bug 而是刻意的：用户想的是「把这个客户的所有会捞出来」，一个工程同时属于
 * 「A客户」和「Q4复盘」时，两个组里都该看得到它 —— 只放一组就得替用户决定「算哪个」，
 * 而那个决定没有正确答案。没有标签的工程归到「未打标签」组（放最后，方便一眼看到
 * 「还有哪些没归类」）。
 */
function tagGroupView() {
  const byTag = new Map();     // tag_id → {tag, items}
  const untagged = [];
  for (const p of S.items) {
    const tags = p.tags || [];
    if (!tags.length) { untagged.push(p); continue; }
    for (const t of tags) {
      const key = String(t.id);
      if (!byTag.has(key)) byTag.set(key, { tag: t, items: [] });
      byTag.get(key).items.push(p);
    }
  }
  const wrap = el("div", { class: "proj-groups" });
  // 组顺序跟随筛选条上的标签顺序（按名称），用户在两处看到的是同一个序
  for (const t of S.tags || []) {
    const hit = byTag.get(String(t.id));
    if (!hit || !hit.items.length) continue;
    wrap.appendChild(groupSection("tag", hit.tag.id, hit.tag.name, hit.items.length, cardsOf(hit.items)));
  }
  // 兜底：工程上挂的标签不在 S.tags 里（清单拉取失败时用了旧数据）也不能丢
  for (const [key, hit] of byTag) {
    if ((S.tags || []).some((t) => String(t.id) === key)) continue;
    wrap.appendChild(groupSection("tag", hit.tag.id, hit.tag.name, hit.items.length, cardsOf(hit.items)));
  }
  if (untagged.length) {
    wrap.appendChild(groupSection("tag", "__untagged__", "未打标签", untagged.length, cardsOf(untagged)));
  }
  if (!wrap.childNodes.length) {
    wrap.appendChild(el("div", { class: "empty" }, [
      el("div", { class: "big", text: "🏷" }),
      el("div", { text: "还没有工程标签 —— 在工程卡片上点「标签」给它打一个，这里就能按标签分组看。" }),
    ]));
  }
  return wrap;
}

function monthKey(ts) {
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "未知时间";
  return d.getFullYear() + "年" + (d.getMonth() + 1) + "月";
}

/**
 * 卡片/清单共用的标签条：点标签即筛选（与声纹库同一交互口径）。
 *
 * 自定义标签**不共用状态那颗长椭圆**（.tag）：状态是系统给的、要扫一眼就认出；
 * 标签是用户自己定的、数量不定。两者同形会让一行里挤满一样的胶囊，分不清哪个是
 * 状态、哪个是标签。所以标签走 .proj-tag（方角 + 左侧色条），颜色由后端自动分配（T-233）。
 */
function tagStrip(p) {
  const bits = (p.tags || []).map((t) => {
    const color = String(t.color || "").trim();
    const c = el("span", {
      class: "proj-tag",
      // 颜色通过 CSS 变量下发：前端不写死任何色值，换配色只改后端那一处
      style: color ? { "--tag-c": color } : {},
      title: t.name + " · 点一下按这个标签筛选",
      text: t.name,
    });
    c.addEventListener("click", (e) => {
      e.stopPropagation();
      S.tagFilter = String(t.id);
      renderViewBar();
      renderTagBar();
      refresh();
    });
    return c;
  });
  return el("span", { class: "proj-tagstrip" }, bits);
}

function card(p) {
  const node = el("div", { class: "proj" });
  node.addEventListener("click", () => { location.href = "/project.html?id=" + encodeURIComponent(p.id); });

  const busy = p.status === "processing" || p.status === "created";
  // T-233：状态与标签**同一行**（用户原话：「标签应该放在状态的后面，而不是应该单独起一行，
  // 这样把整个卡片做的太高了」）。标签紧随状态徽标，卡片宽度不够时整体折行 ——
  // 折行仍比多占一整行高度省空间，且「状态 + 标签」在视觉上还是一组。
  node.appendChild(el("div", { class: "row proj-head", style: { marginBottom: "4px" } }, [
    el("span", { class: "tag " + p.status, text: STATUS_LABEL[p.status] || p.status }),
    (p.tags || []).length ? tagStrip(p) : null,
    busy ? el("span", { class: "small muted pulse", text: "阶段 " + (p.last_stage || 1) + "/8" }) : null,
    p.status === "failed" && p.error ? el("span", { class: "small muted", text: String(p.error).slice(0, 42) }) : null,
  ]));
  node.appendChild(el("div", { class: "name", title: p.name, text: p.name }));
  node.appendChild(el("div", { class: "meta" }, [
    // 空工程（S8a）：还没音频，时长/大小都是 0 —— 别让它看起来像「0 秒的坏文件」
    p.source_kind === "empty"
      ? el("span", { class: "muted", text: "未导入音频 · 点开导入或录制" })
      : el("span", { text: fmtDur(p.duration_ms) }),
    p.source_kind === "empty" ? null : el("span", { text: fmtSize(p.size_bytes) }),
    p.source_kind === "empty" ? null : el("span", {
      text: (p.source_ext || "").toUpperCase() || (p.source_kind === "video" ? "视频" : "音频"),
    }),
    el("span", { text: fmtDate(p.created_at) }),
    // T-190：金额默认收起（设置页可打开）
    costVisible() && p.cost_yuan ? el("span", { text: "¥" + Number(p.cost_yuan).toFixed(3) }) : null,
  ]));
  const bar = el("div", {});
  if (busy || p.status === "failed") {
    node.appendChild(bar);
    // 进度从任务快照来（列表接口不带 task，用 last_stage 粗算，详情页才精确）
    const approx = p.status === "failed" ? (p.last_stage || 1) / 8 : Math.max(0.03, (p.last_stage || 1) / 8 - 0.04);
    miniBar(bar, approx, p.status === "failed" ? "failed" : "running");
  }

  const acts = el("div", { class: "actions" });
  const btnOpen = el("button", {
    class: "btn xs ghost",
    text: p.status === "processing" ? "看进度" : p.status === "empty" ? "导入音频" : "打开",
  });
  btnOpen.addEventListener("click", (e) => { e.stopPropagation(); location.href = "/project.html?id=" + p.id; });
  acts.appendChild(btnOpen);
  const btnExport = el("button", { class: "btn xs ghost", text: "导出" });
  btnExport.addEventListener("click", (e) => { e.stopPropagation(); doExport(p); });
  acts.appendChild(btnExport);
  const btnTag = el("button", { class: "btn xs ghost", text: (p.tags || []).length ? "标签 ✓" : "标签" });
  btnTag.addEventListener("click", (e) => { e.stopPropagation(); openTagDialog(p); });
  acts.appendChild(btnTag);
  const btnDel = el("button", { class: "btn xs ghost", text: "删除" });
  btnDel.addEventListener("click", (e) => { e.stopPropagation(); confirmDelete(p); });
  acts.appendChild(btnDel);
  node.appendChild(acts);
  return node;
}

async function doExport(p) {
  try {
    const { blob, filename } = await VS.exportProject(p.id);
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: filename });
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    toast("已导出 " + filename, "ok");
  } catch (err) { toastError(err); }
}

function confirmDelete(p) {
  const btnDel = el("button", { class: "btn bad", text: "确认删除" });
  const d = dialog("删除工程", el("div", {}, [
    el("p", { text: "删除「" + p.name + "」及其音频与逐字稿？" }),
    el("p", { class: "small muted", text: "声纹库里的人员档案会保留（跨工程复用）。此操作不可撤销。" }),
  ]), {
    dismissable: false,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnDel],
  });
  btnDel.addEventListener("click", async () => {
    btnDel.disabled = true;
    try {
      await VS.deleteProject(p.id, true);
      d.close();
      toast("已删除", "ok");
      await refresh({ silent: true, keepLoaded: true });
    } catch (err) { toastError(err); btnDel.disabled = false; }
  });
}

// ---------------- 合并工程（T-212）----------------

// ---------------- S11 工程标签 / 视图切换 ----------------

/** 标签筛选条：顶部一排 chip，最后一个是「管理标签」。工程多起来之后这是找工程的主要入口。 */
function renderTagBar() {
  const host = byId("tag-bar");
  if (!host) return;
  const tags = S.tags || [];
  // 标签 chip 带上它自己的颜色（后端自动分配的）：筛选条上光看名字认不出「客户A」，
  // 带色之后与卡片上的标签是同一种视觉，点哪个一眼能找到。
  const chip = (label, value, count, color = "") => {
    const on = String(S.tagFilter) === String(value);
    const c = String(color || "").trim();
    return el("button", {
      class: "chip" + (on ? " on" : "") + (c ? " tag-colored" : ""),
      type: "button", "aria-pressed": on ? "true" : "false",
      style: c ? { "--tag-c": c } : {},
      text: label + (count === undefined || count === null ? "" : " " + count),
      onclick: () => {
        S.tagFilter = on ? "" : String(value);
        renderTagBar();
        refresh();
      },
    });
  };
  const bits = [el("span", { class: "small muted", text: "标签：" })];
  if (!tags.length) {
    bits.push(el("span", {
      class: "small muted",
      text: "还没有工程标签 —— 点右侧「管理标签」新建，或在工程卡片上点「标签」直接贴。",
    }));
  } else {
    bits.push(chip("全部", "", null));
    for (const t of tags) bits.push(chip(t.name, t.id, t.count, t.color));
  }
  // 「管理标签」紧跟在标签后面（不再用 spacer 顶到最右）：整条工具栏已经并成一行，
  // 把它推到行尾要多占一大段空白，反而看不出它管的是「标签」这一栏。
  bits.push(el("button", {
    class: "btn xs ghost", text: "管理标签",
    onclick: () => openTagManageDialog(),
  }));
  host.replaceChildren(...bits);
}

/** 视图切换条：卡片 / 清单 / 按日期。 */
function renderViewBar() {
  const host = byId("view-bar");
  if (!host) return;
  host.replaceChildren(
    el("span", { class: "small muted", text: "视图：" }),
    ...VIEWS.map((v) => el("button", {
      class: "chip" + (S.view === v.key ? " on" : ""),
      type: "button", "aria-pressed": S.view === v.key ? "true" : "false",
      text: v.icon + " " + v.label,
      onclick: () => {
        S.view = v.key;
        saveView(v.key);
        renderViewBar();
        render();
      },
    })),
  );
}

/**
 * 给单个工程贴/去标签。标签清单实时拉取：用户常在「刚想起来的分类」上动手，
 * 弹窗打开时再拉一次，避免用到过期清单（别处新建的标签这里也要能选）。
 */
async function openTagDialog(p) {
  let tags;
  try {
    tags = (await VS.projectTags()).items || [];
  } catch (err) { toastError(err); return; }

  const picked = new Set((p.tags || []).map((t) => String(t.id)));
  const host = el("div", { class: "tag-picker", style: { display: "flex", gap: "6px", flexWrap: "wrap" } });
  const newInput = el("input", { type: "text", placeholder: "新建标签名…", style: { minWidth: "160px" } });

  function renderChips() {
    host.replaceChildren(...tags.map((t) => {
      const on = picked.has(String(t.id));
      const c = el("button", {
        class: "chip" + (on ? " on" : ""), type: "button",
        "aria-pressed": on ? "true" : "false",
        text: t.name + (on ? " ✓" : ""),
        onclick: () => { if (on) picked.delete(String(t.id)); else picked.add(String(t.id)); renderChips(); },
      });
      return c;
    }));
    if (!tags.length) host.appendChild(el("span", { class: "small muted", text: "还没有标签，在下面输入一个即可。" }));
  }

  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const d = dialog("给「" + p.name + "」贴标签", el("div", {}, [
    el("div", { class: "small muted", style: { marginBottom: "8px" }, text: "标签是跨工程的分类（客户 / 季度 / 评审…），点一下即选中。保存后列表可按标签筛选。" }),
    host,
    el("div", { class: "row", style: { marginTop: "12px" } }, [newInput,
      el("button", {
        class: "btn ghost", text: "＋ 新建并选中",
        onclick: async () => {
          const nm = String(newInput.value || "").trim();
          if (!nm) { toast("先输入标签名", "info"); return; }
          try {
            const r = await VS.createProjectTag(nm);
            if (r.existed) toast("已有同名标签，直接选中", "info");
            if (!tags.some((t) => t.id === r.tag.id)) tags.push(r.tag);
            picked.add(String(r.tag.id));
            newInput.value = "";
            renderChips();
          } catch (err) { toastError(err); }
        },
      })]),
  ]), {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      btnSave,
    ],
  });
  btnSave.addEventListener("click", async () => {
    btnSave.disabled = true;
    try {
      const res = await VS.patchProject(p.id, { tags: [...picked] });
      p.tags = res.tags || [];
      d.close();
      toast("标签已更新", "ok");
      await refresh({ silent: true, keepLoaded: true });
    } catch (err) { toastError(err); btnSave.disabled = false; }
  });
  renderChips();
}

/** 标签管理：改名 / 改色 / 删除（删标签只解除关联，绝不删工程）。 */
async function openTagManageDialog() {
  let tags;
  try {
    tags = (await VS.projectTags()).items || [];
  } catch (err) { toastError(err); return; }
  const host = el("div", { class: "spk-list" });
  const newName = el("input", { type: "text", placeholder: "新标签名…", style: { minWidth: "160px" } });

  // 改色：color 传具体色即用户指定，传空串即请后端「按离库内已有色最远」重算。
  async function applyColor(t, color) {
    try {
      const r = await VS.patchProjectTag(t.id, { color });
      t.color = r.color || color || t.color;
      toast(color ? "颜色已更新" : "已恢复自动配色", "ok");
      await refresh({ silent: true, keepLoaded: true });
      renderRows();
      renderTagBar();
    } catch (err) { toastError(err); }
  }

  function renderRows() {
    host.replaceChildren();
    if (!tags.length) {
      host.appendChild(el("div", { class: "small muted", text: "还没有工程标签。" }));
    }
    for (const t of tags) {
      const input = el("input", { type: "text", value: t.name, style: { flex: "1 1 90px", minWidth: "80px" } });
      // T-228：配色入口。标签色由系统自动分配（后端 suggest_color + 启动时补齐存量），
      // 但用户看到某个色不称心要能就地改，所以这里给「改色」而不是新建设计时才决定。
      const swatch = el("span", {
        class: "swatch tag-swatch",
        title: "改颜色 / 恢复自动配色",
        style: { background: t.color || "var(--bg-soft)" },
      });
      const palette = el("div", { class: "row tag-palette", hidden: true, style: { gap: "6px", flexWrap: "wrap" } });
      const paintPalette = () => {
        palette.replaceChildren();
        // 第一格恒为「自动配色」：不传具体色，交回后端按「离库内已有色最远」重算。
        palette.appendChild(el("span", {
          class: "swatch tag-auto",
          title: "恢复自动配色（离库内已有色最远）",
          style: { background: suggestColor(tags.map((x) => x.color).filter(Boolean)) },
          onclick: async () => { await applyColor(t, ""); },
        }));
        for (const c of COLOR_CHOICES.filter((x) => x.toUpperCase() !== String(t.color || "").toUpperCase())) {
          palette.appendChild(el("span", {
            class: "swatch",
            title: c,
            style: { background: c },
            onclick: async () => { await applyColor(t, c); },
          }));
        }
      };
      swatch.addEventListener("click", () => {
        if (palette.hidden) { paintPalette(); palette.hidden = false; }
        else palette.hidden = true;
      });
      const btnRename = el("button", { class: "btn xs", text: "改名" });
      btnRename.addEventListener("click", async () => {
        const nm = String(input.value || "").trim();
        if (!nm || nm === t.name) return;
        try {
          await VS.patchProjectTag(t.id, { name: nm });
          t.name = nm;
          toast("已改名", "ok");
          await refresh({ silent: true, keepLoaded: true });
          renderRows();
        } catch (err) { toastError(err); }
      });
      const btnDel = el("button", { class: "btn xs bad", text: "删除" });
      btnDel.addEventListener("click", () => {
        const d2 = dialog("删除标签", el("div", {}, [
          el("p", { text: "删除标签「" + t.name + "」？" }),
          el("p", { class: "small muted", text: "只解除它与 " + (t.count || 0) + " 个工程的关联，不会删除任何工程。" }),
        ]), {
          footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d2.close() }),
            el("button", {
              class: "btn bad", text: "确认删除",
              onclick: async () => {
                try {
                  await VS.deleteProjectTag(t.id);
                  d2.close();
                  tags = tags.filter((x) => x.id !== t.id);
                  if (String(S.tagFilter) === String(t.id)) S.tagFilter = "";
                  toast("已删除标签", "ok");
                  renderRows();
                  renderTagBar();
                  await refresh({ silent: true, keepLoaded: true });
                } catch (err) { toastError(err); }
              },
            })],
        });
      });
      // 一行放完：色块 + 名字 + 计数 + 改名 + 删除。放不下时靠输入框收缩让位，
      // 而不是把按钮挤到第二行（弹窗本身不宽，两行会让每组看着像两个标签）。
      host.appendChild(el("div", { class: "row tag-row" }, [
        swatch, input, el("span", { class: "small muted", text: (t.count || 0) + " 个工程" }), btnRename, btnDel,
      ]));
      host.appendChild(palette);
    }
  }

  dialog("管理工程标签", el("div", {}, [
    el("div", { class: "small muted", style: { marginBottom: "10px" }, text: "标签用于跨工程归类与快速筛选；删除标签不影响工程本身。" }),
    host,
    el("div", { class: "row", style: { marginTop: "12px" } }, [newName,
      el("button", {
        class: "btn primary", text: "＋ 新建",
        onclick: async () => {
          const nm = String(newName.value || "").trim();
          if (!nm) { toast("先输入标签名", "info"); return; }
          try {
            const r = await VS.createProjectTag(nm);
            if (r.existed) toast("已有同名标签", "info");
            else tags.push(r.tag);
            newName.value = "";
            renderRows();
            renderTagBar();
          } catch (err) { toastError(err); }
        },
      })]),
  ]), { wide: true });
  renderRows();
}

/** 弹窗选 N 个工程并排序 → 后端拼音频/平移逐字稿/保留认名 → 直接进新工程页。 */
async function openMergeDialog() {
  let items;
  try {
    // 不用 S.items —— 它受当前状态筛选与分页影响，合并要能看到全库。
    // 逐页拉到 total 为止，避免第 201 个以后永远无法参与合并。
    const all = [];
    let total = Infinity;
    while (all.length < total) {
      const data = await VS.listProjects({ limit: PAGE_SIZE, offset: all.length });
      const batch = data.items || [];
      all.push(...batch);
      total = Number(data.total || 0);
      if (!batch.length) break;
    }
    items = all.filter(
      (p) => p.source_kind !== "empty" && p.duration_ms &&
        p.status !== "processing" && p.status !== "created",
    );
  } catch (err) { toastError(err); return; }
  if (items.length < 2) {
    toast("可合并的工程不足 2 个（空工程与处理中的工程不参与合并）", "info", 5000);
    return;
  }

  const picked = [];   // 选中工程 id，数组顺序 = 合并顺序
  const poolHost = el("div", { class: "merge-pool" });
  const orderHost = el("div", { class: "merge-order" });
  const btnGo = el("button", { class: "btn primary", text: "开始合并" });
  btnGo.disabled = true;

  function renderPool() {
    poolHost.replaceChildren(...items.map((p) => {
      const on = picked.includes(p.id);
      const row = el("div", { class: "merge-row" + (on ? " on" : ""), title: p.name }, [
        el("span", { class: "tag " + p.status, text: STATUS_LABEL[p.status] || p.status }),
        el("span", { class: "name", text: p.name }),
        el("span", { class: "small muted", text: fmtDur(p.duration_ms) }),
        el("span", { class: "small muted", text: fmtDate(p.created_at) }),
      ]);
      row.addEventListener("click", () => {
        if (on) picked.splice(picked.indexOf(p.id), 1);
        else if (picked.length >= 20) toast("一次最多合并 20 个工程", "info");
        else picked.push(p.id);
        renderPool();
        renderOrder();
      });
      return row;
    }));
  }

  function renderOrder() {
    btnGo.disabled = picked.length < 2;
    if (!picked.length) {
      orderHost.replaceChildren(el("div", {
        class: "small muted",
        text: "点左侧工程加入（至少 2 个）。清单顺序即合并顺序：音频首尾相接，逐字稿依序平移，已确认的认名一并带走。",
      }));
      return;
    }
    const rows = picked.map((pid, i) => {
      const p = items.find((x) => x.id === pid);
      return el("div", { class: "merge-row on" }, [
        el("span", { class: "small", text: "#" + (i + 1) }),
        el("span", { class: "name", title: p ? p.name : pid, text: p ? p.name : pid }),
        el("button", {
          class: "btn xs ghost", text: "↑", title: "上移", disabled: i === 0,
          onclick: (e) => { e.stopPropagation(); swap(i, i - 1); },
        }),
        el("button", {
          class: "btn xs ghost", text: "↓", title: "下移", disabled: i === picked.length - 1,
          onclick: (e) => { e.stopPropagation(); swap(i, i + 1); },
        }),
        el("button", {
          class: "btn xs ghost", text: "✕", title: "移出",
          onclick: (e) => { e.stopPropagation(); picked.splice(i, 1); renderPool(); renderOrder(); },
        }),
      ]);
    });
    const first = items.find((x) => x.id === picked[0]);
    if (first) rows.push(el("div", { class: "small muted", text: "新工程名称：" + first.name + "（取第一个工程的名字）" }));
    orderHost.replaceChildren(...rows);
  }

  function swap(i, j) {
    if (j < 0 || j >= picked.length) return;
    const t = picked[i];
    picked[i] = picked[j];
    picked[j] = t;
    renderOrder();
  }

  const body = el("div", { class: "merge-body" }, [
    el("div", { class: "merge-col" }, [el("div", { class: "small muted", text: "可选工程" }), poolHost]),
    el("div", { class: "merge-col" }, [el("div", { class: "small muted", text: "合并顺序" }), orderHost]),
  ]);
  const d = dialog("合并工程", body, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnGo],
  });
  btnGo.addEventListener("click", async () => {
    btnGo.disabled = true;
    btnGo.textContent = "合并中…（拼接音频需要一点时间）";
    try {
      const res = await VS.mergeProjects(picked);
      d.close();
      toast("已合并 " + res.merged_count + " 个工程 · 共 " + res.utterance_count + " 句", "ok");
      location.href = "/project.html?id=" + encodeURIComponent(res.project.id);
    } catch (err) {
      toastError(err);
      btnGo.disabled = false;
      btnGo.textContent = "开始合并";
    }
  });
  renderPool();
  renderOrder();
}

// ---------------- 上传 / 导入 ----------------

function buildForm(file) {
  const fd = new FormData();
  fd.append("file", file);
  return fd;
}

async function retryFailed(files) {
  if (!files.length) return;
  await uploadFiles(files);
}

async function uploadFiles(files) {
  const list = Array.from(files || []);
  if (!list.length) return;
  const note = byId("queue-note");
  note.classList.remove("hidden");
  const controller = new AbortController();
  const cancel = el("button", {
    class: "btn xs ghost", type: "button", text: "取消剩余上传",
    style: { marginLeft: "10px" },
  });
  cancel.addEventListener("click", () => {
    controller.abort();
    cancel.disabled = true;
    cancel.textContent = "正在取消…";
  });
  let okN = 0;
  let failN = 0;
  const failedFiles = [];
  for (let i = 0; i < list.length; i++) {
    if (controller.signal.aborted) break;
    const f = list[i];
    S.uploading += 1;
    const progress = el("span", { text: "0%" });
    note.replaceChildren(
      el("span", {
        text: "正在上传 " + f.name + "（" + fmtSize(f.size) + "）… " +
          (list.length > 1 ? "[" + (i + 1) + "/" + list.length + "] " : ""),
      }),
      progress,
      cancel,
    );
    try {
      // 顺序提交：每建一个工程就立即入队；同一时刻只占一个上传带宽，
      // 但进度、取消、超时和失败重试都在单个文件粒度上可见。
      await VS.createProjectUpload(buildForm(f), {
        signal: controller.signal,
        timeoutMs: Math.max(120_000, Math.ceil(f.size / (256 * 1024)) * 1000),
        onProgress: ({ ratio, loaded, total }) => {
          progress.textContent = ratio === null
            ? fmtSize(loaded)
            : Math.round(ratio * 100) + "%（" + fmtSize(loaded) + " / " + fmtSize(total) + "）";
        },
      });
      okN += 1;
    } catch (err) {
      if (controller.signal.aborted) break;
      failN += 1;
      failedFiles.push(f);
      toastError(err, {
        actionLabel: "立即重试",
        onAction: () => retryFailed([f]),
      });
    } finally {
      S.uploading -= 1;
    }
  }
  const cancelled = controller.signal.aborted;
  if (cancelled) {
    note.textContent = "上传已取消：已完成 " + okN + " 个；未开始的文件没有创建工程。";
  } else if (failedFiles.length) {
    const retry = el("button", {
      class: "btn xs", type: "button", id: "btn-retry-failed-upload",
      text: "重试失败项（" + failedFiles.length + "）",
      onclick: () => { void retryFailed(failedFiles); },
    });
    note.replaceChildren(
      el("span", {
        text: "上传完成：" + okN + " 个成功、" + failN + " 个失败。" +
          "可立即重试失败文件；若失败前服务端其实已建好工程，请先刷新列表确认，避免重复。",
      }),
      retry,
    );
  } else {
    note.textContent = "已创建 " + okN + " 个工程，正在排队处理 —— 点卡片可看 8 阶段实时进度。";
  }
  toast(
    cancelled
      ? "已取消剩余上传（已完成 " + okN + " 个）"
      : (failN ? okN + " 个已创建，" + failN + " 个失败" : okN + " 个工程已创建并开始处理"),
    cancelled || failN ? "error" : "ok",
  );
  await refresh({ silent: true, keepLoaded: true });
  if (!failedFiles.length) setTimeout(() => note.classList.add("hidden"), 9000);
}

async function importFile(file) {
  if (!file) return;
  try {
    const fd = new FormData();
    fd.append("file", file);
    const note = byId("queue-note");
    note.classList.remove("hidden");
    note.textContent = "正在导入 " + file.name + "（" + fmtSize(file.size) + "）… 0%";
    const res = await VS.importProject(fd, {
      timeoutMs: Math.max(120_000, Math.ceil(file.size / (256 * 1024)) * 1000),
      onProgress: ({ ratio, loaded, total }) => {
        note.textContent = "正在导入 " + file.name + " … " + (ratio === null
          ? fmtSize(loaded)
          : Math.round(ratio * 100) + "%（" + fmtSize(loaded) + " / " + fmtSize(total) + "）");
      },
    });
    // 后端给的是**个数**（len(name_to_id)），不是数组 —— 早先这里写成 .length 拿不到值
    const n = res && res.imported_speakers ? Number(res.imported_speakers) : 0;
    toast("导入成功" + (n ? "，同时导入 " + n + " 个声纹档案" : ""), "ok");
    note.textContent = "导入完成：" + file.name;
    setTimeout(() => note.classList.add("hidden"), 5000);
    await refresh({ silent: true, keepLoaded: true });
  } catch (err) { toastError(err); }
}

function wireUpload() {
  const fileInput = byId("upload-file");
  const importInput = byId("import-file");
  const drop = byId("drop");

  byId("btn-upload").addEventListener("click", () => fileInput.click());
  byId("btn-import").addEventListener("click", () => importInput.click());
  byId("btn-merge").addEventListener("click", () => { openMergeDialog(); });
  // S8b：实时录制（1.0 元/小时，实时只出字不出人名）。带 ?id= 进去表示存进那个空工程。
  byId("btn-record").addEventListener("click", () => { location.href = "/record.html"; });
  // S8a：建空工程（不入队、¥0）→ 直接进详情页，由用户导入音频或录制
  byId("btn-empty").addEventListener("click", async () => {
    const btn = byId("btn-empty");
    btn.disabled = true;
    try {
      const r = await VS.createEmptyProject({});
      location.href = "/project.html?id=" + encodeURIComponent(r.project.id);
    } catch (err) { toastError(err); btn.disabled = false; }
  });
  // （「录制」按钮的跳转在上方 wireUpload 开头注册）
  fileInput.addEventListener("change", () => { uploadFiles(fileInput.files); fileInput.value = ""; });
  importInput.addEventListener("change", () => {
    if (importInput.files && importInput.files[0]) importFile(importInput.files[0]);
    importInput.value = "";
  });

  drop.addEventListener("click", () => fileInput.click());
  for (const evName of ["dragenter", "dragover"]) {
    drop.addEventListener(evName, (e) => { e.preventDefault(); drop.classList.add("hot"); });
  }
  for (const evName of ["dragleave", "drop"]) {
    drop.addEventListener(evName, (e) => { e.preventDefault(); drop.classList.remove("hot"); });
  }
  drop.addEventListener("drop", (e) => {
    const dt = e.dataTransfer;
    if (!dt || !dt.files || !dt.files.length) return;
    // 拖进来的 .vsproj 走导入，其余走上传
    const all = Array.from(dt.files);
    const vsproj = all.filter((f) => /\.(vsproj|zip)$/i.test(f.name));
    const media = all.filter((f) => !/\.(vsproj|zip)$/i.test(f.name));
    if (media.length) uploadFiles(media);
    for (const f of vsproj) importFile(f);
  });
  // 整页拖拽也不弹浏览器默认预览
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => e.preventDefault());
}

function wireFilters() {
  const host = byId("status-filter");
  host.replaceChildren(...STATUS_FILTERS.map((f) => el("button", {
    class: "chip" + (S.status === f.key ? " on" : ""),
    type: "button", "aria-pressed": S.status === f.key ? "true" : "false",
    text: f.label,
    onclick: () => { S.status = f.key; wireFilters(); refresh(); },
  })));
}

async function main() {
  initChrome();
  wireUpload();
  wireFilters();
  // S11：视图选择是用户偏好，进页面时先恢复上一次的选择（loadView 已做白名单校验）。
  S.view = loadView();
  renderViewBar();
  await refresh();
}

main();
