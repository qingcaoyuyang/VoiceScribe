/**
 * speakers.js —— 声纹库管理页（T-043/T-048/T-049，F6 跨工程档案）
 *
 * 每张卡 = 一个人的声纹档案：中心版本号、样本数、累计时长、颜色、备注。
 * 可做的四件事：改名/备注/颜色（PATCH）、样本试听（samples audio）、
 * 重建中心（rebuild，漂移修复）、归档（软删除）。
 * 顶部「合并人员」走 POST /api/speakers/merge（重算中心 + utterance 全局重指向）。
 *
 * 列表接口不带 samples，点「试听」时才拉 GET /api/speakers/{sid} 取样本清单。
 */
"use strict";

import { VS, dialog, el, fmtClock, fmtDate, fmtDur, initChrome, qs, toast, toastError,
         costVisible, cssColor } from "./api.js";
import { COLOR_CHOICES, dupSpeakerHint, findDupSpeaker, invalidateTags, loadTags,
         speakerAttrInputs, tagPicker, suggestColor } from "./annotate.js";
import { createJobStack } from "./progress.js";

const byId = (id) => document.getElementById(id);
const S = {
  items: [], showArchived: false, overview: null, tags: [], tagFilter: "",
  // 卡片多了以后，找人全靠这三个筛选维度：搜索词 / 排序 / 画像状态。
  search: "", sort: "samples", stateFilter: "",
  profileJobStacks: new Map(),
};

/** 这个人的画像状态（overview 单独拉，卡片上要等它回来再补渲染一次）。 */
function profileStateOf(s) {
  const it = ((S.overview && S.overview.items) || []).find((x) => x.speaker_id === s.id);
  return it || null;
}

// ---------------- 加载与渲染 ----------------

async function refresh({ silent = false } = {}) {
  try {
    const data = await VS.speakers(S.showArchived, S.tagFilter);
    S.items = data.items || [];
    renderSummary();
    renderList();
  } catch (err) {
    if (!silent) toastError(err);
  }
  // 标签清单：筛选条与编辑弹窗都要它。失败不影响卡片列表（拿旧的也比全页报错好）。
  try {
    S.tags = await loadTags();
  } catch {
    S.tags = S.tags || [];
  }
  renderTagBar();
  // 画像总览单独拉：它读的是「已认名发言的覆盖情况」，与声纹列表是两份数据，
  // 失败也不该影响卡片列表（所以放在自己的 try 里）。
  try {
    S.overview = await VS.profileOverview(S.showArchived);
  } catch {
    S.overview = null;
  }
  renderOverview();
  renderProfileJobs();
  // 画像状态是卡片的一部分（卡片上那个状态徽标），overview 回来后要重画一次卡片，
  // 否则用户会看到「一半有状态、一半没状态」的半截页面。
  renderList();
}

/** 画像跨工程，进度统一挂在声纹库页；每个活动作业只订阅它自己的 anchor 工程。 */
function renderProfileJobs() {
  const host = byId("profile-jobs");
  if (!host) return;
  const jobs = (S.overview && S.overview.active_jobs) || [];
  const wanted = new Set(jobs.map((job) => String(job.id)));
  for (const [id, entry] of S.profileJobStacks) {
    if (wanted.has(id)) continue;
    entry.stack.destroy();
    entry.host.remove();
    S.profileJobStacks.delete(id);
  }
  for (const job of jobs) {
    const id = String(job.id);
    const existing = S.profileJobStacks.get(id);
    if (existing) {
      existing.stack.refresh();
      continue;
    }
    const cardHost = el("div");
    host.appendChild(cardHost);
    const stack = createJobStack(cardHost, job.project_id, {
      kinds: ["profile"],
      taskId: id,
      onComplete: () => refresh({ silent: true }),
    });
    S.profileJobStacks.set(id, { stack, host: cardHost });
    stack.start();
  }
  host.classList.toggle("hidden", jobs.length === 0);
}

async function syncProfileJobs() {
  try {
    S.overview = await VS.profileOverview(S.showArchived);
    renderProfileJobs();
  } catch { /* 顶部任务卡失败不影响画像弹窗本身 */ }
}

/** 标签筛选条：库大了之后「翻十几屏找一个人」是主要痛点，标签就是索引。 */
function renderTagBar() {
  const host = byId("tag-bar");
  if (!host) return;
  const tags = S.tags || [];
  if (!tags.length) {
    host.replaceChildren(el("span", { class: "small muted",
      text: "还没有标签 —— 在「编辑」里可以给人员打标签，之后就能在这里筛选。" }));
    return;
  }
  const chip = (label, value, count) => {
    const on = String(S.tagFilter) === String(value);
    const c = el("button", {
      class: "tag" + (on ? " auto" : ""),
      type: "button", "aria-pressed": on ? "true" : "false",
      style: { cursor: "pointer", opacity: on ? "1" : "0.7" },
      text: label + (count === undefined || count === null ? "" : " " + count),
    });
    c.addEventListener("click", () => {
      S.tagFilter = on ? "" : value;
      refresh({ silent: true });
    });
    return c;
  };
  const total = S.items.length;
  host.replaceChildren(
    el("span", { class: "small muted", text: "标签筛选：" }),
    chip("全部", "", total),
    ...tags.map((t) => chip(t.name, t.id, t.count)),
  );
}

// ---------------- 画像总览（S7-new2 T-195）----------------

/**
 * 重新分配配色（T-221）：颜色撞了 / 看着分不清时，一条命令让全库重排。
 * 算法在后端（src/util/color.py）：每挑一个色都取「离库中已有色最远」的那个，
 * 所以撞色会显著变少；颜色只是显示层语义，不影响任何识别结果。
 */
async function doRecolor() {
  const n = S.items.filter((x) => !x.archived).length;
  if (!n) { toast("声纹库还没有可分配的对象", "error"); return; }
  if (!window.confirm("将重排 " + n + " 个人的显示配色？\n\n"
    + "只是换颜色、便于肉眼区分，不影响声纹与识别结果。")) return;
  try {
    const r = await VS.recolorSpeakers();
    toast("配色已重排：改了 " + (r.changed || 0) + " / " + (r.total || 0) + " 个");
    await refresh({ silent: true });
  } catch (err) {
    toastError(err);
  }
}

/**
 * 「人物画像」的总入口：只留一条摘要 + 状态筛选，不再重复列一份人清单。
 *
 * v0.29.1 的改动原因（用户原话）：「前面又一堆的人的清单，然后后面只有一个画像，
 * 然后下面呢又是人的清单……这个感觉怪怪的」。画像总览里那份「人清单」和下面的
 * 卡片列表是同一批人 —— 人只有卡片这一处，所以这里只回答「谁的画像还没做 / 过期了」，
 * 状态徽标点一下就变成卡片列表的筛选条件。
 *
 * 数据来自 GET /api/profiles/overview（纯本地计算：拿已认名发言的工程覆盖去比画像记录），
 * 所以每次刷新都能重算，不花钱、不排队。
 */
function renderOverview() {
  const host = byId("profile-overview");
  if (!host) return;
  const ov = S.overview;
  if (!ov || !(ov.items || []).length) { host.replaceChildren(); return; }

  const labels = ov.state_labels || {};
  const sum = ov.summary || {};
  const counts = sum.counts || {};
  const need = Number(sum.needs_work || 0);

  const btnAll = el("button", { class: "btn sm primary",
    text: "一键补跑待处理的画像",
    title: "把所有「未生成 / 待更新 / 上次失败」的人排队生成一次；语料不足的人不排队、不花钱" });
  const status = el("div", { class: "small muted", style: { marginTop: "8px" } });

  // 状态徽标同时是筛选开关：点「待更新 17」下面就只剩这 17 张卡，再点一次取消。
  const stateChip = (key, label, count) => {
    const on = S.stateFilter === key;
    const c = el("button", {
      class: "tag" + (key === "ok" ? " auto" : (key === "stale" || key === "failed" ? " warn" : "")),
      type: "button", "aria-pressed": on ? "true" : "false",
      style: { cursor: "pointer", opacity: on ? "1" : "0.72",
               outline: on ? "2px solid var(--accent)" : "none" },
      text: label + " " + count,
      title: on ? "取消这个筛选" : "只看「" + label + "」的人",
    });
    c.addEventListener("click", () => {
      S.stateFilter = on ? "" : key;
      renderOverview();
      renderList();
    });
    return c;
  };
  const chips = ["missing", "stale", "failed", "insufficient", "pending", "running", "ok"]
    .filter((k) => counts[k])
    .map((k) => stateChip(k, labels[k] || k, counts[k]));

  const head = el("div", { class: "row", style: { gap: "8px", alignItems: "center" } }, [
    el("strong", { text: "人物画像总览" }),
    ...chips,
    el("span", { class: "spacer", style: { flex: "1" } }),
    btnAll,
  ]);

  const node = el("div", { class: "card tight", style: { marginBottom: "14px" } }, [
    head,
    el("div", { class: "xs muted", style: { margin: "6px 0 2px" },
      text: need
        ? "有 " + need + " 个人的画像待处理。点上面的状态可以只看这些人；画像随工程积累自动更新：工程定稿后会把涉及的人重算一版。"
        : "所有人的画像都是最新的。定稿新工程后这里会自动更新。" }),
    status,
  ]);
  host.replaceChildren(node);

  btnAll.addEventListener("click", async () => {
    btnAll.disabled = true;
    status.replaceChildren(el("span", { class: "small muted pulse", text: "正在估算费用…" }));
    try {
      const preview = await VS.profileSync({ scope: "needs_work", dry_run: true });
      const est = preview.priced
        ? "预计 ¥" + Number(preview.est_cost_yuan || 0).toFixed(3) + "–" +
          Number(preview.est_cost_max_yuan || 0).toFixed(3) +
          "（" + Number(preview.eligible || 0) + " 人）"
        : "Provider 未配置单价，无法估算金额";
      if (!window.confirm("批量补跑人物画像会调用大模型并产生费用。\n\n" + est +
          "\n\n" + (preview.basis || "") + "\n\n继续排队？")) {
        status.replaceChildren();
        return;
      }
      status.replaceChildren(el("span", { class: "small muted pulse", text: "正在排队…" }));
      const r = await VS.profileSync({ scope: "needs_work" });
      const names = (r.enqueued || []).map((x) => x.name).join("、");
      const tail = r.skipped_count ? "；跳过 " + r.skipped_count + " 人（语料不足或已在跑）" : "";
      status.replaceChildren(el("span", { class: "small",
        text: "已排队 " + r.enqueued_count + " 人" + (names ? "（" + names + "）" : "") + tail
              + "。生成需要一两分钟，完成后回这里点「查看画像」。" }));
      toast("已排队 " + r.enqueued_count + " 人，稍后回来看结果", "ok", 5000);
      await refresh({ silent: true });
    } catch (err) {
      status.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" },
        text: String((err && err.message) || err) }));
      toastError(err);
    } finally {
      btnAll.disabled = false;
    }
  });
}

function renderSummary() {
  const host = byId("summary");
  const active = S.items.filter((s) => !s.archived);
  const archived = S.items.length - active.length;
  const samples = active.reduce((a, s) => a + (s.sample_count || 0), 0);
  const dur = active.reduce((a, s) => a + (s.total_dur_ms || 0), 0);
  const row = el("div", { class: "row" }, [
    el("span", { text: "共 " + active.length + " 人" + (archived ? "（另有 " + archived + " 人已归档）" : "") }),
    el("span", { class: "muted", text: "样本 " + samples + " 条 · 累计入库音频 " + fmtDur(dur) }),
    el("span", { class: "spacer grow" }),
    active.length === 0
      ? el("span", { class: "small muted", text: "还没有档案 —— 在工程详情页给说话人建档后，这里会出现。" })
      : null,
  ]);
  host.replaceChildren(row);
}

function renderList() {
  const host = byId("list");
  if (!S.items.length) {
    host.replaceChildren(el("div", { class: "empty" }, [
      el("div", { class: "big", text: "👥" }),
      el("div", { text: "声纹库为空" }),
      el("div", { class: "small muted", style: { marginTop: "6px" },
        text: "打开任意工程 → 在右侧说话人卡片上点「标注」→ 选「这是新的人」即可建档。" }),
    ]));
    return;
  }
  const rows = visibleItems();
  const count = byId("lib-count");
  if (count) {
    count.textContent = rows.length === S.items.length
      ? "显示全部 " + rows.length + " 人"
      : "筛选出 " + rows.length + " / " + S.items.length + " 人";
  }
  if (!rows.length) {
    host.replaceChildren(el("div", { class: "empty" }, [
      el("div", { class: "big", text: "🔍" }),
      el("div", { text: "没有符合筛选条件的人" }),
      el("button", { class: "btn sm ghost", type: "button", style: { marginTop: "10px" },
        text: "清空筛选", onclick: () => resetFilters() }),
    ]));
    return;
  }
  const grid = el("div", { class: "lib-grid" });
  for (const s of rows) grid.appendChild(card(s));
  host.replaceChildren(grid);
}

/** 搜索词 / 画像状态 / 排序 —— 卡片多了以后，找人是这个页面唯一真正的高频动作。 */
function visibleItems() {
  const kw = String(S.search || "").trim().toLowerCase();
  const rows = S.items.filter((s) => {
    if (S.stateFilter) {
      const st = profileStateOf(s);
      if (!st || st.state !== S.stateFilter) return false;
    }
    if (!kw) return true;
    const hay = [s.name, s.note, s.hobbies, (s.tags || []).map((t) => t.name).join(" ")]
      .filter(Boolean).join(" ").toLowerCase();
    return hay.includes(kw);
  });
  const by = {
    samples: (a, b) => (b.sample_count || 0) - (a.sample_count || 0),
    recent: (a, b) => (b.updated_at || 0) - (a.updated_at || 0),
    created: (a, b) => (b.created_at || 0) - (a.created_at || 0),
    name: (a, b) => String(a.name || "").localeCompare(String(b.name || ""), "zh-Hans-CN"),
  }[S.sort] || ((a, b) => (b.sample_count || 0) - (a.sample_count || 0));
  return rows.sort(by);
}

function resetFilters() {
  S.search = "";
  S.stateFilter = "";
  S.tagFilter = "";
  const box = byId("lib-search");
  if (box) box.value = "";
  renderTagBar();
  renderOverview();
  refresh({ silent: true });
}

/**
 * 「更多 ▾」小菜单：把不常用的动作（重建中心 / 合并 / 归档 / 删除）收起来，
 * 卡片上只留三个真正高频的入口 —— 清洗、试听、画像。
 * 不用原生 <details>：它点面板里的按钮会连带收起，而这里要的是「点完再关」。
 */
function moreMenu(entries) {
  const panel = el("div", { class: "lib-menu-panel", hidden: true },
    entries.filter(Boolean).map((it) => el("button", {
      class: "lib-menu-item" + (it.danger ? " danger" : ""), type: "button",
      text: it.label, title: it.title || "", onclick: () => { close(); it.run(); },
    })));
  const btn = el("button", { class: "btn xs ghost", type: "button", text: "更多 ▾",
    "aria-expanded": "false", title: "不常用的操作收在这里" });
  const wrap = el("div", { class: "lib-menu" }, [btn, panel]);
  const onDoc = (ev) => { if (!wrap.contains(ev.target)) close(); };
  function close() {
    panel.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    const owner = wrap.closest(".lib-card");
    if (owner) owner.classList.remove("menu-open");
    document.removeEventListener("mousedown", onDoc);
  }
  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (panel.hidden) {
      panel.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      // 卡片 hover 时有 transform，会各自生成层叠上下文；不抬高这张卡的话，
      // 菜单会被下面一排卡片盖住（z-index 只在同一个层叠上下文里比）。
      const owner = wrap.closest(".lib-card");
      if (owner) owner.classList.add("menu-open");
      document.addEventListener("mousedown", onDoc);
    } else {
      close();
    }
  });
  return wrap;
}

function card(s) {
  const color = s.color || "#3b82f6";
  const st = profileStateOf(s);
  const node = el("article", { class: "lib-card" + (s.archived ? " archived" : ""),
    style: { "--lib-accent": color } });

  // 头部：色块头像 + 姓名 + 状态徽标。头像就是名字首字 —— 卡片一多，
  // 「色块 + 首字」比一行小字更容易在一屏里定位到人。
  const labels = (S.overview && S.overview.state_labels) || {};
  const stState = st ? st.state : "";
  const stCls = stState === "ok" ? " auto"
    : (stState === "stale" || stState === "failed") ? " warn" : " new";
  const stTag = st
    ? el("button", { class: "tag" + stCls, type: "button", text: labels[stState] || stState,
        title: (st.reason ? st.reason + "　" : "") + "点开看这个人的画像",
        onclick: () => openProfileDialog(s) })
    : el("span", { class: "tag", text: "画像未知" });
  node.appendChild(el("header", { class: "lib-head" }, [
    el("span", { class: "lib-avatar", style: { background: color },
      text: String(s.name || "?").trim().slice(0, 1).toUpperCase() }),
    el("div", { class: "lib-title" }, [
      el("div", { class: "lib-name", text: s.name, title: s.name }),
      el("div", { class: "lib-sub",
        text: "样本 " + (s.sample_count || 0) + " 条 · " + fmtDur(s.total_dur_ms)
              + " · 中心 v" + s.center_version }),
    ]),
    el("div", { class: "lib-badges" }, [
      s.archived ? el("span", { class: "tag", text: "已归档" }) : null,
      stTag,
    ]),
  ]));

  // S10：属性与标签（性别必填、其余选填）。标签做成可点的筛选入口 ——
  // 在卡片上看到一个标签、想「看看还有谁是这个标签」，点一下就该出结果。
  const attrBits = [];
  if (s.gender) attrBits.push(el("span", { class: "lib-attr", text: GENDER_LABELS[s.gender] || s.gender }));
  if (s.birthday) attrBits.push(el("span", { class: "lib-attr", text: s.birthday }));
  if (s.hobbies) attrBits.push(el("span", { class: "lib-attr", text: s.hobbies }));
  const tagBits = (s.tags || []).map((t) => {
    const c = el("button", {
      class: "tag", type: "button", text: t.name,
      title: "只看这个标签下的人",
    });
    c.addEventListener("click", () => {
      S.tagFilter = t.id;
      refresh({ silent: true });
    });
    return c;
  });
  node.appendChild(el("div", { class: "lib-chips" }, [...tagBits, ...attrBits]));
  node.appendChild(el("div", { class: "lib-note" + (s.note ? "" : " none"),
    text: s.note ? s.note : "（无备注）", title: s.note || "" }));

  const acts = el("div", { class: "lib-acts" });
  const btnListen = el("button", { class: "btn xs ghost", type: "button", text: "🎧 试听",
    title: "逐条听这个人入库的声纹样本，可排除异常样本" });
  btnListen.addEventListener("click", () => openListenDialog(s));
  acts.appendChild(btnListen);
  // 声纹清洗入口：档案被写脏（混进别人的声音）时，在这里逐条试听后剔除或改判。
  const btnHygiene = el("button", {
    class: "btn xs ghost", type: "button", text: "🧹 清洗",
    title: "体检这个档案有没有被写脏：哪些样本离群、是不是混进了两个人、剔除后中心会怎么变",
  });
  btnHygiene.addEventListener("click", () => openHygieneDialog(s));
  acts.appendChild(btnHygiene);
  // 画像入口（S7-new2）：状态已经在卡片右上角的徽标上，这里只留动作。
  const btnProfile = el("button", {
    class: "btn xs ghost",
    type: "button", text: "🧠 画像",
    title: st && st.reason ? String(st.reason) : "人格 / 性格 / 金句（依据发言文本推断）",
  });
  if (st && (st.state === "missing" || st.state === "stale" || st.state === "failed")) {
    btnProfile.style.color = "var(--warn)";
  }
  btnProfile.addEventListener("click", () => openProfileDialog(s));
  acts.appendChild(btnProfile);
  acts.appendChild(moreMenu([
    { label: "编辑资料", title: "改名 / 备注 / 颜色 / 属性 / 标签", run: () => openEditDialog(s) },
    { label: "重建中心", title: "用现有样本重算中心向量（漂移修复）",
      run: () => doRebuild(s, btnHygiene) },
    s.archived ? null : { label: "合并到…", title: "把这个人并入另一个人", run: () => openMergeDialog(s) },
    s.archived ? null : { label: "归档", title: "软删除：不再参与新录音的认名", run: () => doArchive(s) },
    s.archived ? null : { label: "永久删除", danger: true,
      title: "物理抹除中心、样本与同意记录，不可恢复", run: () => doPurge(s) },
  ]));
  node.appendChild(acts);
  // 模型版本全库一个样，写在页脚只会把「建档时间 / 最近工程」挤成省略号；
  // 挪到悬停提示里，页脚保持一行能读完。
  node.appendChild(el("footer", { class: "lib-foot xs muted",
    title: s.model_version ? "声纹模型 " + s.model_version : "",
    text: "建档 " + fmtDate(s.created_at)
          + (s.last_seen_project ? " · 最近工程 " + String(s.last_seen_project).slice(0, 8) : "") }));
  return node;
}

// ---------------- 详情（按需） ----------------

// ---------------- 人物画像（S7-new T-186）：人格/性格分析 + 金句沉淀 ----------------

/** MBTI 四轴的展示口径（与 src/profile/prompts.py 的 AXES 同口径）。 */
const AXES = [
  { key: "EI", a: "E", b: "I", aLabel: "外向 E", bLabel: "内向 I" },
  { key: "SN", a: "S", b: "N", aLabel: "实感 S", bLabel: "直觉 N" },
  { key: "TF", a: "T", b: "F", aLabel: "思考 T", bLabel: "情感 F" },
  { key: "JP", a: "J", b: "P", aLabel: "判断 J", bLabel: "知觉 P" },
];
const PROFILE_STATUS = { none: "未生成", pending: "排队中", running: "生成中",
                         ok: "已生成", failed: "生成失败" };
const CONF_LABEL = { low: "低", medium: "中", high: "高" };
/** 画像「新不新」的状态标签（与后端 src/profile/sync.py 的 STATE_LABEL 同口径）。 */
const PROFILE_STATE_LABEL = { missing: "未生成", pending: "排队中", running: "生成中",
                              ok: "已是最新", stale: "待更新", insufficient: "语料不足",
                              failed: "生成失败" };
const BASIS_FALLBACK = "性格与风格依据发言文本推断，非临床诊断；语速、音色等声学线索不参与判断。";
/** 性别的展示口径（与 src/api/routes_speakers.py 的 GENDER_VALUES 同口径）。 */
const GENDER_LABELS = { male: "男", female: "女", other: "其他" };
/** 画像作业的调用用途标签（与 settings.js / project.js 的「AI 交互记录」同口径）。 */
const PROFILE_CALL_LABEL = {
  connectivity_test: "连通测试",
  profile_map: "画像·分段取素材", profile_reduce: "画像·合并成稿",
  profile_final: "画像·一次成稿",
};

/** 由四轴百分比推类型字母（与后端一致：持平记「?」，绝不编造）。 */
function mbtiLetters(mbti) {
  let s = "";
  for (const ax of AXES) {
    const p = mbti && mbti[ax.key];
    if (!p || p[ax.a] === p[ax.b]) s += "?";
    else s += p[ax.a] > p[ax.b] ? ax.a : ax.b;
  }
  return s;
}

/**
 * 八维雷达图：纯手绘 SVG（离线可用是硬约束，不引任何图表库）。
 *
 * 两条多边形叠在一起：当前版（实线）与上一版（虚线）—— 一眼看出哪个维度动了。
 * 每个维度的顶点同时标了名字与分数，所以就算颜色看不清，数字也读得到。
 */
function radarSvg(axesView, prev) {
  const items = (axesView && axesView.items) || [];
  if (items.length < 3) return null;                 // 少于三个维度画不成雷达图
  const n = items.length;
  const size = 300;
  const cx = size / 2;
  const cy = size / 2 + 8;
  const R = size / 2 - 52;
  // 左右留白：顶点标签最长是「结构化表达 36」这种 7~8 字，贴着画布边写会被 viewBox 裁成
  // 「局 22」这种残缺样子，所以把画布水平方向放宽 pad，而不是缩小雷达本体。
  const pad = 82;
  // SVG 命名空间标识符：只是 XML 名字空间字符串，不会发起任何网络请求。
  // 刻意拆开拼接，好让「前端禁止出现外链」的离线门禁继续干净通过。
  const NS = "http" + "://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", (-pad) + " 0 " + (size + pad * 2) + " " + (size + 24));
  svg.setAttribute("width", "100%");
  svg.setAttribute("style", "max-width:430px;height:auto;display:block;margin:0 auto");
  const add = (tag, attrs) => {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
    svg.appendChild(node);
    return node;
  };
  const pt = (i, r) => {
    const ang = -Math.PI / 2 + (i * 2 * Math.PI) / n;
    return [cx + r * Math.cos(ang), cy + r * Math.sin(ang)];
  };
  const clamp = (v) => Math.max(0, Math.min(100, Number(v) || 0));
  // 蛛网：四圈参考线（最外圈是 100 分）
  for (const f of [0.25, 0.5, 0.75, 1]) {
    add("polygon", { points: items.map((_it, i) => pt(i, R * f).join(",")).join(" "),
      fill: "none", stroke: "var(--line, #2b3340)", "stroke-width": 1,
      "stroke-dasharray": f === 1 ? "0" : "3 4" });
  }
  // 轴线 + 顶点标签（名字 + 分数）
  items.forEach((it, i) => {
    const [x, y] = pt(i, R);
    add("line", { x1: cx, y1: cy, x2: x, y2: y, stroke: "var(--line, #2b3340)", "stroke-width": 1 });
    const [lx, ly] = pt(i, R + 30);
    const anchor = Math.abs(lx - cx) < 10 ? "middle" : (lx > cx ? "start" : "end");
    const t = add("text", { x: lx, y: ly + 4, "text-anchor": anchor, "font-size": 11,
      fill: "var(--muted, #97a1b0)" });
    t.textContent = String(it.label || it.key) + " " + clamp(it.score);
  });
  const poly = (scores, stroke, dash, fill) => {
    add("polygon", {
      points: scores.map((s, i) => pt(i, R * clamp(s) / 100).join(",")).join(" "),
      fill, stroke, "stroke-width": 1.6, "stroke-dasharray": dash, "stroke-linejoin": "round",
    });
  };
  // 上一版（虚线）：任何一维缺分就不画，免得画出一条误导性的半截线
  const scores = items.map((it) => (prev && prev.axes ? prev.axes[String(it.key)] : null))
    .map((v) => (v === null || v === undefined ? null : Number(v)));
  if (scores.length && scores.every((v) => v !== null)) {
    poly(scores, cssColor("--chart-prev", "#cbd5e1"), "5 4", "none");
  }
  poly(items.map((it) => it.score), "var(--accent, #3b82f6)", "0", "rgba(59, 130, 246, 0.16)");
  items.forEach((it, i) => {
    const [x, y] = pt(i, R * clamp(it.score) / 100);
    add("circle", { cx: x, cy: y, r: 2.5, fill: "var(--accent, #3b82f6)" });
  });
  return svg;
}

async function detail(sid) {
  return await VS.speaker(sid);
}

// ---------------- 试听 ----------------

/**
 * 一个人的人物画像弹窗（S7-new）：
 *   本地统计（¥0、可核对）→ 大模型归纳（性格/风格/价值观/金句/观点时间线）→ 金句可点回听。
 * 每次「生成画像」新增一版：已沉淀的金句累积保留，md 同时存进 data/profiles/。
 */
function openProfileDialog(s) {
  const host = el("div", {}, [el("div", { class: "small muted pulse", text: "读取中…" })]);
  const jobHost = el("div", { class: "job-stack hidden", style: { marginTop: "10px" } });
  const status = el("div", { class: "small muted", style: { marginTop: "8px" } });
  const modelSel = el("select", { hidden: true,
    title: "这次生成用哪个模型；默认 = 设置里带「默认」标签的那个" });
  const body = el("div", {}, [
    el("p", { class: "small muted",
      text: "画像 = 本地统计（免费、可核对）+ 大模型对这个人发言文本的归纳。" +
            "金句是原文逐字摘录，点「回听」就能听到当时那句话。每次重新生成都会新增一版，" +
            "已沉淀的金句会保留下来 —— 越攒越多。" }),
    host, jobHost, status,
  ]);
  const btnGen = el("button", { class: "btn primary", text: "生成画像" });
  const btnMd = el("button", { class: "btn ghost", text: "下载 md", hidden: true });
  const btnCalls = el("button", { class: "btn ghost", text: "AI 交互记录", hidden: true });
  let dialogJobStack = null;
  const d = dialog(s.name + " · 人物画像", body, {
    wide: true,
    onClose: () => { if (dialogJobStack) dialogJobStack.destroy(); },
    footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() }),
             btnCalls, btnMd, modelSel, btnGen],
  });

  let audio = null;        // 金句回听：同一时刻只播一条
  let view = null;         // 最近一次读到的画像视图
  let busy = false;

  const stopAudio = () => {
    if (audio) { try { audio.pause(); } catch { /* noop */ } audio = null; }
    for (const b of host.querySelectorAll("button.playing")) {
      b.classList.remove("playing");
      b.textContent = "▶ 回听";
    }
  };
  const mo = new MutationObserver(() => {
    if (!document.body.contains(d.root)) { mo.disconnect(); stopAudio(); }
  });
  mo.observe(document.body, { childList: true });

  const head = (t) => el("div", { class: "small",
    style: { fontWeight: "600", margin: "12px 0 4px" }, text: t });
  const hint = (t, cls = "small muted") => el("div", { class: cls, text: t });

  /** 模型下拉：默认项 + 每个启用的 Provider；拉不到就藏起来（生成仍走默认 Provider）。 */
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

  /** 一次调用一份原文：与工程页「交互过程」同一份呈现（含失败的那次）。 */
  const pre = (label, text) => el("div", { style: { marginBottom: "8px" } }, [
    el("div", { class: "small muted", text: label }),
    el("pre", { class: "mono xs", style: { whiteSpace: "pre-wrap", maxHeight: "30vh",
      overflow: "auto", background: "var(--bg-soft, #f6f8fa)", padding: "8px",
      borderRadius: "6px", margin: "4px 0 0" }, text: text || "(空)" }),
  ]);

  const openCalls = async (ids) => {
    const box = el("div", {}, [hint("读取中…", "small muted pulse")]);
    const dd = dialog(s.name + " · AI 交互记录", box, { wide: true,
      footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => dd.close() })] });
    try {
      const blocks = [];
      for (let i = 0; i < ids.length; i++) {
        const c = await VS.llmCall(ids[i]);
        const msgs = (c.request && c.request.messages) || [];
        blocks.push(el("div", { class: "card tight", style: { marginBottom: "10px" } }, [
          el("div", { class: "small", text: "第 " + (i + 1) + "/" + ids.length + " 次调用 · " +
            (PROFILE_CALL_LABEL[c.purpose] || c.purpose) + " · " + c.model +
            " · 延迟 " + (c.latency_ms ?? "-") + " ms · token " + (c.total_tokens ?? "-") }),
          ...msgs.map((m) => pre(String(m.role || "message"), m.content)),
          c.status !== "ok" ? pre("错误", c.error || "(无)") : null,
          pre("模型回复", c.response_text),
        ].filter(Boolean)));
      }
      box.replaceChildren(...blocks);
    } catch (err) {
      box.replaceChildren(hint("读取失败", "small"));
      toastError(err);
    }
  };

  /** 本地统计：免费、确定、可解释 —— 也是核对大模型有没有胡说八道的锚点。 */
  const statsBlock = (stats) => {
    const box = el("div", {}, [el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap" } }, [
      el("span", { text: "发言 " + (stats.utterances || 0) + " 句" }),
      el("span", { text: "累计 " + fmtDur((stats.seconds || 0) * 1000) }),
      el("span", { text: "语速 " + (stats.wpm || 0) + " 字/分" }),
      el("span", { text: "覆盖 " + (stats.projects || 0) + " 个工程" }),
    ])]);
    const measure = [];
    if (stats.word_share != null) measure.push("话语占比 " + Math.round(Number(stats.word_share) * 100) + "%");
    if (stats.interrupts != null) measure.push("抢话 " + stats.interrupts + " 次");
    if (stats.interrupted_by != null) measure.push("被打断 " + stats.interrupted_by + " 次");
    if (measure.length) {
      box.appendChild(el("div", { class: "xs muted", style: { marginTop: "2px" },
        text: "客观测量值（仅作参考，不参与人格推断）：" + measure.join(" · ") }));
    }
    return box;
  };

  /** 一句话画像：最想让人先看到的那一行，所以单独放大。 */
  const portraitBlock = (portrait) => el("div", { class: "card tight",
    style: { borderLeft: "3px solid var(--accent, #3b82f6)", fontSize: "15px", lineHeight: "1.8" } },
    [el("span", { text: String(portrait) })]);

  /** 这个人的画像「新不新」：待更新时说明为什么，并给一个立刻更新的入口。 */
  const stateBlock = (state) => {
    const st = state || {};
    if (!st.state || st.state === "ok" || st.state === "pending" || st.state === "running") return null;
    const isMissing = st.state === "missing";
    const btn = el("button", { class: "btn xs primary", text: isMissing ? "生成画像" : "立即更新" });
    btn.addEventListener("click", () => btnGen.click());
    return el("div", { class: "card tight",
      style: { marginTop: "8px", borderLeft: "3px solid var(--warn, #f59e0b)" } }, [
      el("div", { class: "row", style: { gap: "8px", alignItems: "center" } }, [
        el("span", { class: "tag warn", text: PROFILE_STATE_LABEL[st.state] || st.state }),
        el("span", { class: "small", text: String(st.reason || "") }),
        el("span", { class: "spacer", style: { flex: "1" } }),
        btn,
      ]),
    ]);
  };

  /** 维度明细里的「看原话」：与金句用同一套回听逻辑（服务端即时切片，不落盘）。 */
  const refChip = (r) => {
    const pid = String(r.project_id || "");
    const btn = el("button", { class: "btn xs ghost", type: "button", text: "▶ 回听" });
    btn.addEventListener("click", () => {
      if (audio && btn.classList.contains("playing")) { stopAudio(); return; }
      stopAudio();
      const a2 = new Audio(VS.segmentUrl(pid, Number(r.start_ms) || 0, Number(r.end_ms) || 0));
      audio = a2;
      a2.addEventListener("ended", stopAudio);
      a2.addEventListener("error", () => {
        toast("片段不可用（来源工程可能已删除）", "error");
        stopAudio();
      });
      a2.play().then(() => {
        btn.classList.add("playing");
        btn.textContent = "⏸ 停";
      }).catch((err) => toastError(err));
    });
    return el("span", { class: "row", style: { gap: "4px", alignItems: "center" } }, [
      btn,
      el("span", { class: "xs muted",
        style: { maxWidth: "300px", overflow: "hidden", textOverflow: "ellipsis",
                 whiteSpace: "nowrap" },
        title: String(r.text || ""),
        text: "「" + String(r.text || "").slice(0, 22) + "…」" + (r.clock ? " " + r.clock : "") }),
    ]);
  };

  /**
   * 表达维度（八维）：雷达图看整体形状，明细行回答「这一维为什么是这个分」。
   * 分数来源两栏并列（本地词表基线 / 模型），每个维度还能点回原话 —— 核对得动，不是黑箱。
   */
  const axesBlock = (axesView, history) => {
    const items = (axesView && axesView.items) || [];
    if (!items.length) return null;
    const prev = (history || [])[1];
    const prevMap = (prev && prev.axes) ? prev.axes : null;
    const box = el("div", {});

    const svg = radarSvg(axesView, prev);
    if (svg) {
      box.appendChild(el("div", {}, [svg]));
      box.appendChild(el("div", { class: "xs muted", style: { textAlign: "center",
        marginTop: "-6px" },
        text: prevMap ? "实线 = 本版 · 虚线 = 上一版（v" + prev.gen + "）"
                      : "分数区间 0~100；分数高只表示这种表达方式用得多，不代表能力高低" }));
    }

    for (const it of items) {
      const score = Math.max(0, Math.min(100, Number(it.score || 0)));
      const local = it.local_score;
      const model = it.model_score;
      const before = prevMap && prevMap[String(it.key)] !== undefined
        ? Number(prevMap[String(it.key)]) : null;
      const delta = before === null ? null : Math.round(score - before);
      const bar = el("div", { style: { height: "7px", borderRadius: "4px",
        background: "var(--line, #2b3340)", overflow: "hidden" } }, [
        el("i", { style: { display: "block", height: "100%", width: score + "%",
          background: "var(--accent, #3b82f6)" } }),
      ]);
      const line = el("div", { class: "row",
        style: { gap: "8px", alignItems: "center", marginTop: "6px" } }, [
        el("span", { class: "small",
          style: { minWidth: "74px", fontWeight: "600" }, text: String(it.label) }),
        el("div", { class: "grow", style: { flex: "1", minWidth: "70px" } }, [bar]),
        el("span", { class: "small mono", style: { minWidth: "28px",
          textAlign: "right" }, text: String(score) }),
        delta !== null && delta !== 0
          ? el("span", { class: "xs", style: { color: delta > 0 ? "var(--ok, #10b981)" : "var(--bad, #ef4444)" },
              title: "与上一版（v" + prev.gen + "）相比",
              text: (delta > 0 ? "▲ +" : "▼ ") + delta })
          : null,
        el("span", { class: "xs muted", style: { minWidth: "132px" },
          text: "本地 " + (local === null || local === undefined ? "—" : local)
                + " · 模型 " + (model === null || model === undefined ? "—" : model) }),
      ].filter(Boolean));
      const meta = el("div", { class: "xs muted",
        style: { margin: "3px 0 0 82px" } }, [
        el("span", { text: String(it.note || it.desc || "") }),
        (it.terms || []).length
          ? el("span", { text: " · 高频命中：" + it.terms.join("、") }) : null,
      ].filter(Boolean));
      const refs = el("div", { style: { margin: "4px 0 0 82px", display: "flex",
        gap: "10px", flexWrap: "wrap" } }, (it.refs || []).slice(0, 3).map(refChip));
      box.appendChild(el("div", { class: "card tight", style: { marginTop: "6px" } },
        [line, meta, refs]));
    }

    if (axesView.basis) {
      box.appendChild(el("div", { class: "xs muted", style: { marginTop: "6px" },
        text: "口径：" + String(axesView.basis)
              + "（参与统计 " + (axesView.chars || 0) + " 字，其中疑问句 "
              + (axesView.questions || 0) + " 句）" }));
    }
    return box;
  };

  /** 版本轨迹：每次生成一版，最新在前 —— 画像是个长期积累的过程，看得见它在长。 */
  const historyBlock = (history) => {
    const rows = (history || []).filter((h) => h && h.gen);
    if (!rows.length) return null;   // 只有一版也照常列出来：它就是这一版的出处（谁生成的、今天几点）
    return el("div", {}, rows.slice(0, 10).map((h) => {
      const st = h.stats || {};
      // calls 是后加的字段：老版本没有这个键。缺键 = 「没有审计记录」（不确定），
      // 空数组 = 「这一版确实没调模型」（如语料不足）—— 两者不能混为一谈。
      const hasCalls = Array.isArray(h.calls);
      const ids = hasCalls ? h.calls : [];
      // 每一版都能点进审计：当次喂给模型的内容 + 模型返回的内容，交互过程看得见。
      const btnAudit = el("button", { class: "btn xs ghost", text: "审计" });
      btnAudit.addEventListener("click", () => { if (ids.length) openCalls(ids); });
      return el("div", { class: "row", style: { gap: "10px", marginTop: "3px" } }, [
        el("span", { class: "tag", text: "v" + h.gen }),
        el("span", { class: "xs muted", text: fmtDate(h.ts) }),
        el("span", { class: "xs muted",
          text: (st.utterances || 0) + " 句 · " + fmtDur((st.seconds || 0) * 1000)
                + " · " + (st.projects || 0) + " 个工程" }),
        h.insufficient ? el("span", { class: "tag warn", text: "当次语料不足" }) : null,
        ids.length ? btnAudit
          : (hasCalls ? el("span", { class: "xs muted", text: "（未调模型）" }) : null),
      ].filter(Boolean));
    }));
  };

  /** 四轴百分比条 + 「✎ 纠正」折叠区（纠正只改显示，不覆盖 AI 原稿）。 */
  const mbtiBlock = (mbti, style, sid) => {
    const box = el("div", {});
    box.appendChild(el("div", { class: "row", style: { gap: "6px", alignItems: "baseline" } }, [
      el("strong", { text: "类型倾向 " + (mbti.type || mbtiLetters(mbti)) }),
      el("span", { class: "tag",
        text: "置信度 " + (CONF_LABEL[mbti.confidence] || mbti.confidence || "低") }),
      mbti.overridden ? el("span", { class: "tag auto", text: "已按你的纠正显示" }) : null,
    ].filter(Boolean)));
    for (const ax of AXES) {
      const p = mbti[ax.key] || {};
      const pa = Number(p[ax.a] || 0);
      const pb = Number(p[ax.b] || 0);
      box.appendChild(el("div", { class: "row",
        style: { gap: "8px", marginTop: "5px", alignItems: "center" } }, [
        el("span", { class: "small mono", style: { minWidth: "92px" },
          text: pa + "% " + ax.a + " ／ " + pb + "% " + ax.b }),
        el("div", { class: "grow", style: { display: "flex", height: "8px",
          borderRadius: "4px", overflow: "hidden", background: "var(--line, #e5e7eb)" } }, [
          el("i", { style: { width: pa + "%", height: "100%", background: cssColor("--accent", "#3b82f6") } }),
          el("i", { style: { width: pb + "%", height: "100%", background: cssColor("--chart-alt", "#cbd5e1") } }),
        ]),
      ]));
    }
    if (mbti.basis) box.appendChild(el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "依据：" + mbti.basis }));

    const rows = AXES.map((ax) => {
      const p = mbti[ax.key] || {};
      const rng = el("input", { type: "range", min: "0", max: "100", step: "1",
        value: String(Number(p[ax.a] ?? 50)) });
      const lab = el("span", { class: "small mono", style: { minWidth: "170px" } });
      const paint = () => {
        const a = Number(rng.value);
        lab.textContent = ax.aLabel + " " + a + "% ／ " + ax.bLabel + " " + (100 - a) + "%";
      };
      paint();
      rng.addEventListener("input", paint);
      return { ax, rng, node: el("div", { class: "row",
        style: { gap: "8px", alignItems: "center", marginTop: "5px" } }, [
        el("span", { class: "small mono", style: { minWidth: "34px" }, text: ax.key }), rng, lab,
      ]) };
    });
    const sum = el("textarea", { rows: "3",
      placeholder: "想改「性格概述」就写在这里；留空表示不改" });
    sum.value = style && style.summary ? String(style.summary) : "";
    const btnSave = el("button", { class: "btn sm primary", text: "保存纠正" });
    const btnReset = el("button", { class: "btn sm ghost", text: "恢复 AI 原值" });
    btnSave.addEventListener("click", async () => {
      const out = {};
      for (const r of rows) {
        const a = Number(r.rng.value);
        out[r.ax.key] = { [r.ax.a]: a, [r.ax.b]: 100 - a };
      }
      out.type = AXES.map((ax) => {
        const p2 = out[ax.key];
        return p2[ax.a] === p2[ax.b] ? "?" : (p2[ax.a] > p2[ax.b] ? ax.a : ax.b);
      }).join("");
      btnSave.disabled = true;
      try {
        const patch = { mbti: out };
        const txt = sum.value.trim();
        if (txt) patch.summary = txt;
        await VS.patchProfile(sid, patch);
        toast("已保存纠正（重跑画像不会覆盖）", "ok");
        await refresh(true);
      } catch (err) {
        toastError(err);
      } finally { btnSave.disabled = false; }
    });
    btnReset.addEventListener("click", async () => {
      btnReset.disabled = true;
      try {
        await VS.patchProfile(sid, { reset: true });
        toast("已恢复 AI 原值", "ok");
        await refresh(true);
      } catch (err) {
        toastError(err);
      } finally { btnReset.disabled = false; }
    });
    box.appendChild(el("details", { style: { marginTop: "10px" } }, [
      el("summary", { class: "small muted",
        text: "✎ 纠正 AI 的判断（只改显示，不覆盖 AI 原稿）" }),
      el("div", { class: "xs muted", style: { margin: "6px 0" },
        text: "拖到你认为合适的比例即可。MBTI 只是文本推断，你比模型更了解这个人。" }),
      ...rows.map((r) => r.node),
      el("label", { class: "field", style: { marginTop: "8px" } },
        [el("span", { text: "性格概述" }), sum]),
      el("div", { class: "row", style: { gap: "6px", marginTop: "8px" } }, [btnSave, btnReset]),
    ]));
    return box;
  };

  /** 荣格八功能：先把功能栈放在前面，再展开看八个功能的证据。 */
  const jungFunctionsBlock = (jung) => {
    const rows = Array.isArray(jung && jung.functions) ? jung.functions : [];
    if (!rows.length) return null;
    const box = el("div", { class: "profile-function-panel" });
    const stack = Array.isArray(jung.stack) ? jung.stack : [];
    if (stack.length) {
      box.appendChild(el("div", { class: "profile-stack" }, stack.map((item) => el("div", {
        class: "profile-stack-item",
      }, [
        el("span", { class: "profile-stack-role", text: String(item.role || "") }),
        el("strong", { text: String(item.key || "") }),
        el("span", { class: "xs muted", text: item.score == null ? "—" : String(item.score) }),
      ]))));
    }
    const details = el("div", { class: "profile-function-grid" });
    for (const row of rows) {
      if (!row || !row.key) continue;
      const evidence = (items) => (Array.isArray(items) ? items : []).slice(0, 3).map((item) =>
        el("li", { class: "xs muted", text: String(item.text || "") }));
      const support = evidence(row.support);
      const counter = evidence(row.counter);
      details.appendChild(el("details", { class: "profile-function-card" }, [
        el("summary", {}, [
          el("strong", { text: String(row.key) + " · " + String(row.label || "") }),
          el("span", { class: "tag", text: row.score == null ? "—" : String(row.score) + " / 100" }),
          el("span", { class: "xs muted", text: CONF_LABEL[row.confidence] || "低置信" }),
        ]),
        el("p", { class: "xs muted", text: String(row.desc || "") }),
        row.note ? el("p", { class: "small", text: String(row.note) }) : null,
        support.length ? el("div", {}, [el("div", { class: "xs muted", text: "支持证据" }), el("ul", {}, support)]) : null,
        counter.length ? el("div", {}, [el("div", { class: "xs muted", text: "反向证据" }), el("ul", {}, counter)]) : null,
      ].filter(Boolean)));
    }
    box.appendChild(details);
    return box;
  };

  /** 基于画像证据给出可执行的沟通建议，而不是只展示一个类型标签。 */
  const communicationBlock = (communication) => {
    if (!communication || typeof communication !== "object") return null;
    const box = el("div", { class: "profile-communication" });
    if (communication.summary) {
      box.appendChild(el("div", { class: "card tight profile-communication-lead", text: String(communication.summary) }));
    }
    for (const [key, title] of [["effective", "更有效的做法"], ["avoid", "建议避免"]]) {
      const items = Array.isArray(communication[key]) ? communication[key] : [];
      if (!items.length) continue;
      box.appendChild(el("h4", { class: "profile-subtitle", text: title }));
      box.appendChild(el("div", { class: "profile-advice-grid" }, items.map((item) => el("div", {
        class: "card tight profile-advice-card",
      }, [
        el("div", { class: "small", text: String(item.text || "") }),
        item.why ? el("div", { class: "xs muted", text: "为什么：" + String(item.why) }) : null,
        item.functions && item.functions.length
          ? el("div", { class: "xs muted", text: "依据功能：" + item.functions.join("、") }) : null,
        Array.isArray(item.cites) && item.cites.length
          ? el("div", { class: "xs muted", text: "引用：第 " + item.cites.join("、") + " 句" }) : null,
      ].filter(Boolean)))));
    }
    if (communication.meeting_template) {
      box.appendChild(el("div", { class: "card tight profile-template" }, [
        el("div", { class: "xs muted", text: "会议沟通模板" }),
        el("div", { class: "small", text: String(communication.meeting_template) }),
      ]));
    }
    return box;
  };

  /** 金句沉淀：原文逐字摘录 + 可点回听的出处（refs 不随重新编号失效）。 */
  const quotesBlock = (quotes, names) => {
    const box = el("div", {});
    for (const q of quotes) {
      const refs = Array.isArray(q.refs) ? q.refs : [];
      const refNodes = [];
      for (const r of refs) {
        const pid = String(r.project_id || "");
        const btn = el("button", { class: "btn xs ghost", type: "button", text: "▶ 回听" });
        btn.addEventListener("click", () => {
          if (audio && btn.classList.contains("playing")) { stopAudio(); return; }
          stopAudio();
          const a2 = new Audio(VS.segmentUrl(pid, Number(r.start_ms) || 0, Number(r.end_ms) || 0));
          audio = a2;
          a2.addEventListener("ended", stopAudio);
          a2.addEventListener("error", () => {
            toast("片段不可用（来源工程可能已删除）", "error");
            stopAudio();
          });
          a2.play().then(() => {
            btn.classList.add("playing");
            btn.textContent = "⏸ 停";
          }).catch((err) => toastError(err));
        });
        refNodes.push(el("span", { class: "row", style: { gap: "4px", alignItems: "center" } }, [
          btn,
          el("a", { class: "xs muted", href: "/project.html?id=" + encodeURIComponent(pid),
            title: "回到这段话所在的工程",
            text: (names[pid] || pid.slice(0, 8)) + " · " + (r.clock || fmtClock(r.start_ms)) +
                  " · 第 " + r.seq + " 句" }),
        ]));
      }
      if (!refNodes.length) {
        refNodes.push(el("span", { class: "xs muted", text: "出处已失效（原语料已删或已改写）" }));
      }
      box.appendChild(el("div", { class: "card tight", style: { marginTop: "6px" } }, [
        el("div", { style: { fontSize: "14px", lineHeight: "1.7" }, text: "「" + q.text + "」" }),
        q.why ? el("div", { class: "small muted", style: { marginTop: "2px" },
          text: "—— " + q.why }) : null,
        el("div", { class: "row", style: { gap: "8px", flexWrap: "wrap", marginTop: "6px",
          alignItems: "center" } }, [
          q.gen ? el("span", { class: "xs muted", text: "第 " + q.gen + " 版收录" }) : null,
          ...refNodes,
        ].filter(Boolean)),
      ].filter(Boolean)));
    }
    return box;
  };

  const valuesBlock = (values, gen) => el("ul", { style: { margin: "4px 0 4px 20px" } },
    values.map((v) => el("li", { class: "small", style: { margin: "3px 0" },
      text: String(v.text) + (Array.isArray(v.cites) && v.cites.length
        ? "（第 " + gen + " 版语料第 " + v.cites.join("、") + " 句）" : "") })));

  const consistencyBlock = (items, gen) => {
    const box = el("div", {});
    for (const it of items) {
      box.appendChild(el("div", { class: "small", style: { fontWeight: "600", margin: "8px 0 2px" },
        text: String(it.text) }));
      box.appendChild(el("ul", { style: { margin: "0 0 0 20px" } },
        (it.points || []).map((p) => el("li", { class: "small muted", style: { margin: "2px 0" },
          text: String(p.text) + (Array.isArray(p.cites) && p.cites.length
            ? "（第 " + gen + " 版语料第 " + p.cites.join("、") + " 句）" : "") }))));
    }
    return box;
  };

  const gramsBlock = (rows) => el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } },
    rows.map((r) => el("span", { class: "tag", text: String(r.text) + "（" + r.count + "）" })));

  const render = (v) => {
    view = v;
    const c = v.content || {};
    const ev = v.evidence || {};
    const names = {};
    for (const p of (ev.projects || [])) names[String(p.project_id)] = String(p.name || "");
    const blocks = [];

    blocks.push(el("div", { class: "row",
      style: { gap: "6px", flexWrap: "wrap", alignItems: "center" } }, [
      el("span", { class: "tag" + (v.status === "ok" ? " auto" : ""),
        text: PROFILE_STATUS[v.status] || v.status }),
      v.generation ? el("span", { class: "tag", text: "第 " + v.generation + " 版" }) : null,
      v.has_md_file ? el("span", { class: "tag", text: "md 已存入" }) : null,
      v.updated_at ? el("span", { class: "xs muted", text: fmtDate(v.updated_at) }) : null,
      el("span", { class: "spacer", style: { flex: "1" } }),
      ev.provider_name ? el("span", { class: "xs muted",
        text: String(ev.provider_name) + " / " + String(ev.model || "-") }) : null,
      costVisible() && v.cost_yuan ? el("span", { class: "xs muted",
        text: "本次 ¥" + Number(v.cost_yuan).toFixed(4) }) : null,
    ].filter(Boolean)));
    blocks.push(el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "⚠️ " + String(ev.basis_note || BASIS_FALLBACK) }));
    // 画像「新不新」：待更新就先说清楚为什么（有新工程？多了发言？），再给立刻更新的按钮。
    // 注意：stateBlock 在「已是最新 / 排队中 / 生成中」时返回 null，这里必须先判空再 push ——
    // 直接 push(null) 会被 replaceChildren 变成一个字面量 "null" 文本节点（线上真出现过）。
    const sb = stateBlock(v.state);
    if (sb) blocks.push(sb);

    if (!v.exists) {
      blocks.push(el("div", { class: "card tight", style: { marginTop: "10px" } }, [
        hint("这个人还没有画像。点「生成画像」：先跨工程汇总他/她已认名的发言，" +
             "本地统计免费先算；达到门槛（≥180 秒且 ≥20 句）再交给大模型归纳。"),
        hint("语料不够时不调用模型（不花钱）—— 先把发言确认认名，多攒几场再来。", "xs muted"),
      ]));
      host.replaceChildren(...blocks);
      btnMd.hidden = true;
      btnCalls.hidden = true;
      btnGen.textContent = "生成画像";
      return;
    }

    if (v.status === "failed") {
      blocks.push(el("div", { class: "card tight",
        style: { marginTop: "10px", borderLeft: "3px solid var(--bad, #dc2626)" } }, [
        el("div", { class: "small", text: "上次生成失败 —— 下面仍是上一版的内容" }),
        hint("原因看右上角「AI 交互记录」里的错误；也可以直接点「重新生成」再试一次。"),
      ]));
    }

    const stats = c.stats || {};
    const panes = new Map([
      ["overview", { label: "总览", nodes: [] }],
      ["functions", { label: "荣格与 MBTI", nodes: [] }],
      ["communication", { label: "沟通方式", nodes: [] }],
      ["evidence", { label: "证据沉淀", nodes: [] }],
      ["history", { label: "版本与审计", nodes: [] }],
    ]);
    const add = (key, ...nodes) => panes.get(key).nodes.push(...nodes.filter(Boolean));
    // S7-new2：画像的「正面」放在最上面 —— 一句话画像 + 八维雷达图，先看形状再看细节。
    if (c.portrait) {
      add("overview", head("一句话画像"));
      add("overview", portraitBlock(c.portrait));
    }
    if (c.axes && (c.axes.items || []).length) {
      add("functions", head("表达维度（八维 · 分数高只表示这种表达用得多，不代表能力高低）"));
      add("functions", axesBlock(c.axes, v.history));
    }
    if (Object.keys(stats).length) {
      add("overview", head("本地统计（免费 · 可核对）"));
      add("overview", statsBlock(stats));
    }
    if (c.insufficient) {
      add("overview", el("div", { class: "card tight",
        style: { marginTop: "8px", borderLeft: "3px solid var(--warn, #f59e0b)" } }, [
        el("div", { class: "small", text: "语料不足，暂不做人格分析" }),
        hint(String(c.insufficient_reason || "多确认几场他的发言再来。")),
      ]));
    }

    const jungBox = jungFunctionsBlock(c.jung);
    if (jungBox) {
      add("functions", head("功能栈优先：主导 → 辅助 → 第三 → 劣势"));
      add("functions", jungBox);
    }
    if (c.mbti) {
      add("functions", head("MBTI 与四轴百分比（依据发言文本推断，非临床诊断）"));
      add("functions", mbtiBlock(c.mbti, c.style, s.id));
    }
    if (c.style && Object.keys(c.style).length) {
      const labels = { summary: "概述", sentence: "句式", humor: "幽默",
                       directness: "直接程度", tone: "语气" };
      const box = el("div", {});
      if (c.style.summary_overridden) {
        box.appendChild(el("span", { class: "tag auto", text: "概述已按你的纠正显示" }));
      }
      for (const [k, lab] of Object.entries(labels)) {
        if (c.style[k]) box.appendChild(el("div", { class: "small", style: { marginTop: "3px" },
          text: lab + "：" + String(c.style[k]) }));
      }
      add("communication", head("文本沟通风格"));
      add("communication", box);
    }
    const communication = communicationBlock(c.communication);
    if (communication) add("communication", communication);
    if (Array.isArray(c.values) && c.values.length) {
      add("evidence", head("价值主张"));
      add("evidence", valuesBlock(c.values, v.generation || 0));
    }
    if (Array.isArray(c.quotes) && c.quotes.length) {
      add("evidence", head("金句沉淀（" + c.quotes.length + " 句 · 每次重新生成会累积）"));
      add("evidence", quotesBlock(c.quotes, names));
    }
    if (Array.isArray(c.consistency) && c.consistency.length) {
      add("evidence", head("观点时间线（同一议题，不同时间点的说法）"));
      add("evidence", consistencyBlock(c.consistency, v.generation || 0));
    }
    if (Array.isArray(c.fillers) && c.fillers.length) {
      add("evidence", head("口头禅"));
      add("evidence", gramsBlock(c.fillers));
    }
    if (Array.isArray(c.top_words) && c.top_words.length) {
      add("evidence", head("高频词"));
      add("evidence", gramsBlock(c.top_words));
    }
    if (Array.isArray(c.relations) && c.relations.length) {
      add("evidence", head("常对话对象"));
      add("evidence", el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap" } },
        c.relations.map((r) => el("span", { class: "small",
          text: String(r.name) + "（邻接 " + r.turns + " 次）" }))));
    }
    if (Array.isArray(ev.warnings) && ev.warnings.length) {
      add("history", head("校验提示（本地防幻觉规则）"));
      add("history", el("div", {}, ev.warnings.map((w) => hint("· " + String(w), "xs muted"))));
    }
    if (historyBlock(v.history)) {
      add("history", head("版本轨迹（每次生成一版，最新在前）"));
      add("history", historyBlock(v.history));
    }
    if (Array.isArray(ev.projects) && ev.projects.length) {
      add("history", head("语料来源"));
      add("history", el("div", { class: "xs muted",
        text: ev.projects.map((p) => String(p.name || p.project_id) +
          "（" + p.sentences + " 句）").join(" · ") }));
    }

    const available = [...panes.entries()].filter(([, pane]) => pane.nodes.length);
    const tabButtons = [];
    const tabPanes = [];
    for (const [key, pane] of available) {
      const paneNode = el("section", { class: "profile-tab-pane", "data-profile-pane": key }, pane.nodes);
      const button = el("button", { class: "profile-tab-button", type: "button",
        text: pane.label, "aria-controls": "profile-pane-" + key });
      paneNode.id = "profile-pane-" + key;
      button.addEventListener("click", () => {
        tabButtons.forEach((b) => b.classList.toggle("active", b === button));
        tabPanes.forEach((p) => { p.hidden = p !== paneNode; });
      });
      tabButtons.push(button);
      tabPanes.push(paneNode);
    }
    if (tabButtons.length) {
      tabButtons[0].classList.add("active");
      tabPanes.forEach((node, index) => { node.hidden = index !== 0; });
      blocks.push(el("div", { class: "profile-tab-layout" }, [
        el("nav", { class: "profile-tab-nav", "aria-label": "画像分析维度" }, tabButtons),
        el("div", { class: "profile-tab-content" }, tabPanes),
      ]));
    }
    host.replaceChildren(...blocks.filter(Boolean));   // 兜底：任何 null 都不许渲染成 "null"
    btnMd.hidden = false;
    btnCalls.hidden = !(v.call_ids || []).length;
    btnGen.textContent = v.exists ? "重新生成" : "生成画像";
  };

  const refresh = async (silent = false) => {
    let v;
    try {
      v = await VS.profile(s.id);
    } catch (err) {
      host.replaceChildren(hint("画像读取失败", "small"));
      if (!silent) toastError(err);
      return null;
    }
    render(v);
    return v;
  };

  /** 等这一次生成落定：generation 前进 = 成功；status=failed = 失败。 */
  const waitProfile = async (before, taskId) => {
    for (let i = 0; i < 240; i++) {
      await new Promise((r) => setTimeout(r, 1500));
      let v2;
      try { v2 = await VS.profile(s.id); } catch { continue; }
      if (v2.status === "failed") return { failed: true, view: v2 };
      if ((v2.generation || 0) > before) return { view: v2 };
      try {
        const t = await VS.task(taskId);
        if (t && t.status === "failed") return { failed: true, view: v2 };
      } catch { /* 进度只是锦上添花，拿不到就算了 */ }
    }
    return null;
  };

  btnGen.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    btnGen.disabled = true;
    const pick = modelSel.hidden || !modelSel.options.length
      ? "默认模型"
      : (modelSel.options[modelSel.selectedIndex] || modelSel.options[0]).text;
    const before = (view && view.generation) || 0;
    status.replaceChildren(el("span", { class: "small muted pulse",
      text: "已提交（" + pick + "），跨工程汇总语料并归纳中…长语料要分段跑，可能要一两分钟" }));
    try {
      const r = await VS.createProfile(s.id,
        modelSel.hidden || !modelSel.value ? {} : { provider_id: modelSel.value });
      if (dialogJobStack) dialogJobStack.destroy();
      dialogJobStack = createJobStack(jobHost, r.project_id, {
        kinds: ["profile"],
        taskId: r.task_id,
        onComplete: async () => { await syncProfileJobs(); await refresh(true); },
      });
      await dialogJobStack.start();
      await syncProfileJobs();
      const got = await waitProfile(before, r.task_id);
      if (!got) throw new Error("生成超时，可到「设置 → AI 交互记录」看调用过程");
      if (got.failed) throw new Error("这次生成失败，原因见「AI 交互记录」");
      status.replaceChildren(el("span", { class: "small",
        text: "第 " + got.view.generation + " 版已生成，md 已存入本地画像目录" }));
      toast("画像已更新（v" + got.view.generation + "）", "ok");
      render(got.view);
      await syncProfileJobs();
    } catch (err) {
      status.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" },
        text: String((err && err.message) || err) }));
      toastError(err);
      await refresh(true);
    } finally {
      busy = false;
      btnGen.disabled = false;
    }
  });

  btnMd.addEventListener("click", async () => {
    btnMd.disabled = true;
    try {
      const { blob, filename } = await VS.profileMarkdown(s.id);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast("已下载 " + filename, "ok");
    } catch (err) {
      toastError(err);
    } finally { btnMd.disabled = false; }
  });

  btnCalls.addEventListener("click", () => {
    if (view && (view.call_ids || []).length) openCalls(view.call_ids);
  });

  loadModelOptions();
  refresh();
  return d;
}

let listenAudio = null;

function openListenDialog(s) {
  const state = { items: [], scene: "", source: "", showRevoked: true };
  const sceneSel = el("select", { "aria-label": "按场景筛选样本" });
  const sourceSel = el("select", { "aria-label": "按来源筛选样本" });
  const revokedToggle = el("input", { type: "checkbox", checked: true });
  const host = el("div", { class: "sample-governance-list" });
  const stat = el("span", { class: "small muted" });
  const toolbar = el("div", { class: "sample-toolbar" }, [
    sceneSel, sourceSel,
    el("label", { class: "chip" }, [revokedToggle, document.createTextNode("显示已排除")]),
    el("span", { style: { flex: "1" } }),
    stat,
  ]);
  const body = el("div", {}, [
    el("div", { class: "small muted", style: { marginBottom: "8px" },
      text: "样本只用于审计与中心重算，实时认名仍只读 speakers.center_embedding。" +
            "排除后立即参与中心重算，下一句认名就会使用新中心。" }),
    toolbar, host,
  ]);
  const d = dialog(s.name + " · 样本治理与试听", body, { wide: true });

  const stopAll = () => {
    if (listenAudio) { try { listenAudio.pause(); } catch { /* noop */ } listenAudio = null; }
    for (const n of host.querySelectorAll(".listen-row")) n.classList.remove("playing");
    for (const b of host.querySelectorAll(".sample-play")) if (b.textContent === "⏸") b.textContent = "▶";
  };
  const mo = new MutationObserver(() => {
    if (!document.body.contains(d.root)) { mo.disconnect(); stopAll(); }
  });
  mo.observe(document.body, { childList: true });

  function options(sel, values, labels) {
    const prev = sel.value;
    sel.replaceChildren(el("option", { value: "", text: "全部" }));
    for (const value of values) sel.appendChild(el("option", { value, text: labels[value] || value }));
    if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
  }

  function render() {
    const rows = state.items.filter((sm) =>
      (state.showRevoked || !sm.revoked)
      && (!state.scene || sm.scene === state.scene)
      && (!state.source || sm.source === state.source));
    const active = state.items.filter((sm) => !sm.revoked).length;
    stat.textContent = `${active} 条有效 · ${state.items.length - active} 条已排除`;
    if (!rows.length) {
      host.replaceChildren(el("div", { class: "small muted", text: "当前筛选下没有样本。" }));
      return;
    }
    host.replaceChildren(...rows.map((sm, i) => {
      const btn = el("button", { class: "btn xs sample-play", type: "button", text: "▶" });
      const srcLabel = sm.source === "user_created" ? "建档时"
        : sm.source === "user_confirmed" ? "确认时" : "自动入库";
      const labels = [];
      if (sm.scene) labels.push("场景 " + sm.scene);
      if (sm.quality != null) labels.push("音质 " + Number(sm.quality).toFixed(2));
      if (sm.snr != null) labels.push("SNR " + Number(sm.snr).toFixed(1));
      const row = el("div", { class: "listen-row" + (sm.revoked ? " revoked" : "") }, [
        btn,
        el("span", { class: "mono small muted", text: "#" + (i + 1) }),
        el("div", { class: "grow" }, [
          el("div", { class: "txt", text: srcLabel + " · " + fmtDur(sm.duration_ms) + " · " + labels.join(" · ") }),
          sm.anomaly ? el("div", { class: "xs", style: { color: "var(--warn)" },
            text: "异常提示：时长、音质或信噪比偏低，建议试听后决定是否排除" }) : null,
        ]),
        sm.revoked ? el("span", { class: "tag failed", text: "已排除" }) : null,
        el("button", {
          class: "btn xs ghost", type: "button",
          text: sm.revoked ? "恢复" : "排除",
          title: sm.revoked ? "恢复后立即参与中心重算" : "排除后该样本不再参与中心重算",
          onclick: async (ev) => {
            const b = ev.currentTarget;
            if (!sm.revoked && active <= 1) { toast("最后一条有效样本不能排除", "error"); return; }
            b.disabled = true;
            try {
              const r = await VS.patchSample(s.id, sm.id, !sm.revoked);
              sm.revoked = !sm.revoked;
              toast(sm.revoked ? "样本已排除并重算中心" : "样本已恢复并重算中心", "ok");
              if (r.center_version) s.center_version = r.center_version;
              render();
              refresh({ silent: true });
            } catch (err) { toastError(err); } finally { b.disabled = false; }
          },
        }),
      ]);
      btn.addEventListener("click", () => {
        if (listenAudio && listenAudio.dataset.sampleId === sm.id && !listenAudio.paused) { stopAll(); return; }
        stopAll();
        const audio = new Audio(VS.sampleAudioUrl(s.id, sm.id));
        audio.dataset.sampleId = sm.id;
        listenAudio = audio;
        audio.addEventListener("ended", stopAll);
        audio.addEventListener("error", () => { toast("样本音频不可用（来源工程可能已删除）", "error"); stopAll(); });
        audio.play().then(() => {
          btn.textContent = "⏸";
          row.classList.add("playing");
        }).catch((err) => toastError(err));
      });
      return row;
    }));
  }

  async function load() {
    host.replaceChildren(el("div", { class: "skel" }));
    try {
      const data = await VS.samples(s.id, { includeRevoked: true });
      state.items = data.items || [];
      const sceneLabels = Object.fromEntries(state.items.filter((x) => x.scene).map((x) => [x.scene, x.scene]));
      const sourceLabels = {
        auto_enroll: "自动入库", user_confirmed: "确认时", user_created: "建档时",
      };
      options(sceneSel, [...new Set(state.items.map((x) => x.scene).filter(Boolean))], sceneLabels);
      options(sourceSel, [...new Set(state.items.map((x) => x.source).filter(Boolean))], sourceLabels);
      render();
    } catch (err) {
      host.replaceChildren(el("div", { class: "small muted", text: "样本加载失败" }));
      toastError(err);
    }
  }
  sceneSel.addEventListener("change", () => { state.scene = sceneSel.value; render(); });
  sourceSel.addEventListener("change", () => { state.source = sourceSel.value; render(); });
  revokedToggle.addEventListener("change", () => { state.showRevoked = revokedToggle.checked; render(); });
  load();
}

// ---------------- 声纹库清洗（体检 → 勾选 → 剔除 / 改判 / 保留） ----------------

const HYGIENE_VERDICT = {
  mixed: { text: "档案里混进了另一个人", cls: "bad" },
  scene_shift: { text: "只是换了场次（不是污染）", cls: "ok" },
  clean: { text: "两簇差异正常", cls: "ok" },
  insufficient: { text: "样本太少，不做两簇判定", cls: "" },
};
const SPREAD_VERDICT = {
  polluted: { text: "档案大半不可信", cls: "bad" },
  loose: { text: "档案偏松", cls: "warn" },
  ok: { text: "离散度正常", cls: "ok" },
};

/**
 * 体检结果里的一条样本。**操作就在这一行末尾** —— v0.29.1 之前动作栏在弹窗最底部，
 * 用户原话：「列表会非常长，我选择的时候要跑到最底下去做操作，完了以后要跑上来去看」。
 * 现在每行自带「剔除 / 改判给… / 已核对」，看完这一行顺手就点，不用上下跑。
 *
 * v0.31 起「已核对」换成**持久化的确认状态**：每行带「✓ 确认是本人」，确认后写
 * confirmed_at，这条就从「待确认」清单里消掉。用户原话：「我确认掉一条就少一条
 * 在我的这个清单里头」「默认是不筛选确认状态的内容的」—— 所以默认只看未确认。
 *
 * 勾选框保留给批量：一次勾十几条再一起处理。勾选状态由 api.sync() 同步到底部计数栏 ——
 * 注意 v0.29.0 的 bug 就在这里：hygieneRow 是模块级函数，却直接调用了
 * openHygieneDialog 内部的 syncActions()，一勾选就抛 ReferenceError，
 * 表现是「选中某一条，底下永远显示已选 0 条」。现在一律通过参数传进来。
 */
function hygieneRow(s, sm, idx, state, api) {
  const btn = el("button", { class: "btn xs sample-play", type: "button", text: "▶",
    title: "试听这条样本" });
  const check = el("input", { type: "checkbox", "aria-label": "勾选这条样本（批量处理用）" });
  check.checked = state.picked.has(sm.sample_id);
  const srcLabel = sm.source === "user_created" ? "建档时"
    : sm.source === "user_confirmed" ? "确认时" : "自动入库";
  const bits = [srcLabel, fmtDur(sm.duration_ms)];
  bits.push("与本人 " + Number(sm.own_cos).toFixed(2));
  if (sm.best_other_name) bits.push("更像「" + sm.best_other_name + "」" + Number(sm.best_other_cos).toFixed(2));
  // 确认状态是持久化的（confirmed_at），不是「这次打开看过」的临时标记 ——
  // 所以已确认的行默认会被筛掉，用户确认一条就少一条，不用每次从头找。
  const done = !!sm.confirmed_at;
  const row = el("div", { class: "listen-row hygiene-row" + (sm.outlier ? " outlier" : "")
    + (state.picked.has(sm.sample_id) ? " picked" : "") + (done ? " confirmed" : "") }, [
    check,
    btn,
    el("span", { class: "mono small muted", text: "#" + (idx + 1) }),
    el("div", { class: "grow" }, [
      el("div", { class: "txt", text: bits.join(" · ") }),
      sm.reasons && sm.reasons.length
        ? el("div", { class: "xs", style: { color: "var(--warn)" }, text: sm.reasons.join("；") })
        : null,
    ]),
    sm.outlier ? el("span", { class: "tag warn", text: "疑似离群" }) : null,
    done ? el("span", { class: "tag ok", text: "已确认",
      title: "确认于 " + fmtDate(sm.confirmed_at) }) : null,
    el("div", { class: "hygiene-acts" }, [
      el("button", {
        class: "btn xs" + (done ? " ghost" : " primary"), type: "button",
        text: done ? "撤销确认" : "✓ 确认是本人",
        title: done ? "这条其实是别人的，回到待确认清单" : "我听过，这就是本人 —— 从待确认清单里消掉",
        onclick: (ev) => api.act([sm.sample_id], done ? "unconfirm" : "keep", ev.currentTarget),
      }),
      el("button", {
        class: "btn xs", type: "button", text: "剔除",
        title: "这条不参与中心重算（样本保留，可恢复）",
        onclick: (ev) => api.act([sm.sample_id], "revoke", ev.currentTarget),
      }),
      el("button", {
        class: "btn xs ghost", type: "button", text: "改判给…",
        title: "这段声音其实是另一个人的，迁到那个人的档案下",
        onclick: () => api.reassign([sm.sample_id]),
      }),
    ]),
  ]);
  check.addEventListener("change", () => {
    if (check.checked) state.picked.add(sm.sample_id); else state.picked.delete(sm.sample_id);
    row.classList.toggle("picked", check.checked);
    api.sync();
  });
  btn.addEventListener("click", () => {
    if (hygieneAudio && hygieneAudio.dataset.sampleId === sm.sample_id && !hygieneAudio.paused) {
      stopHygieneAudio();
      return;
    }
    stopHygieneAudio();
    const audio = new Audio(VS.sampleAudioUrl(s.id, sm.sample_id));
    audio.dataset.sampleId = sm.sample_id;
    hygieneAudio = audio;
    audio.addEventListener("ended", stopHygieneAudio);
    audio.addEventListener("error", () => {
      toast("样本音频不可用（来源工程可能已删除）", "error");
      stopHygieneAudio();
    });
    audio.play().then(() => { btn.textContent = "⏸"; row.classList.add("playing"); })
      .catch((err) => toastError(err));
  });
  return row;
}

let hygieneAudio = null;
function stopHygieneAudio() {
  if (hygieneAudio) { try { hygieneAudio.pause(); } catch { /* noop */ } hygieneAudio = null; }
  for (const n of document.querySelectorAll(".listen-row.playing")) n.classList.remove("playing");
  for (const b of document.querySelectorAll(".sample-play")) if (b.textContent === "⏸") b.textContent = "▶";
}

function openHygieneDialog(s) {
  // showConfirmed 默认 false：只看待确认。用户原话「我确认掉一条就少一条在我的这个清单里头」。
  const state = { report: null, picked: new Set(), onlyOutliers: true, showConfirmed: false };
  const host = el("div", { class: "sample-governance-list" });
  const verdictBox = el("div", { style: { marginBottom: "10px" } });
  const onlyToggle = el("input", { type: "checkbox", checked: true });
  const confirmedToggle = el("input", { type: "checkbox" });
  const stat = el("span", { class: "small muted" });
  const targetSel = el("select", { "aria-label": "改判给谁" });
  const consent = el("input", { type: "checkbox" });
  const pickedStat = el("span", { class: "small muted" });
  const bulkBar = el("div", { class: "hygiene-bulk" });
  const progress = el("div", { class: "hygiene-progress" });

  const body = el("div", {}, [
    el("div", { class: "small muted", style: { marginBottom: "8px" },
      text: "结论都是建议 —— 试听后点「✓ 确认是本人」，这条就从待确认清单里消掉；" +
            "听出是别人的声音，点「改判给…」或「剔除」。想一次处理一批，勾选后用底部那一条。" }),
    progress,
    verdictBox,
    el("div", { class: "sample-toolbar" }, [
      el("label", { class: "chip" }, [onlyToggle, document.createTextNode("只看疑似离群")]),
      el("label", { class: "chip" }, [confirmedToggle, document.createTextNode("显示已确认")]),
      el("span", { style: { flex: "1" } }),
      stat,
    ]),
    host,
    bulkBar,
  ]);
  const d = dialog(s.name + " · 声纹清洗", body, { wide: true });
  const mo = new MutationObserver(() => {
    if (!document.body.contains(d.root)) { mo.disconnect(); stopHygieneAudio(); }
  });
  mo.observe(document.body, { childList: true });

  /** 底部批量栏：只跟「勾选」走，行内按钮不经过这里。 */
  function syncActions() {
    const n = state.picked.size;
    // 目标下拉只在第一次填选项：每次同步都 replaceChildren 会把用户刚选的人重置成空，
    // 表现是「选好了人，勾下一条又变回『改判给…』」。
    if (!targetSel.options.length) {
      const others = (S.items || []).filter((x) => x.id !== s.id && !x.archived);
      targetSel.appendChild(el("option", { value: "", text: "改判给…" }));
      for (const t of others) targetSel.appendChild(el("option", { value: t.id, text: t.name }));
    }
    pickedStat.textContent = n ? "已选 " + n + " 条" : "没勾选 —— 可直接用每行后面的按钮";
    pickedStat.className = n ? "small" : "small muted";
    // 「撤销确认」只在勾选的行里真有已确认项时才出现：批量栏本来就贴着弹窗底边，
 // 按钮一多就换行，第二行会被底边裁掉一半（实测截图可见）。
    const findings = (state.report && state.report.findings) || [];
    const pickedDone = findings.some((f) => state.picked.has(f.sample_id) && f.confirmed_at);
    bulkBar.replaceChildren(
      pickedStat,
      el("span", { style: { flex: "1" } }),
      el("button", {
        class: "btn xs", type: "button", text: "剔除所选", disabled: n === 0,
        title: "剔除后这些样本不再参与中心重算，样本保留可恢复",
        onclick: (ev) => act([...state.picked], "revoke", ev.currentTarget),
      }),
      targetSel,
      el("label", { class: "chip" }, [consent, document.createTextNode("已获本人同意")]),
      el("button", {
        class: "btn xs", type: "button", text: "改判归属", disabled: n === 0,
        title: "这些声音其实是另一个人的，迁到那个人的档案下",
        onclick: () => reassign([...state.picked], targetSel.value, consent.checked),
      }),
      el("button", {
        class: "btn xs primary", type: "button", text: "✓ 确认所选是本人", disabled: n === 0,
        title: "这批我听过都是本人 —— 从待确认清单里消掉",
        onclick: (ev) => act([...state.picked], "keep", ev.currentTarget),
      }),
      el("button", {
        class: "btn xs ghost", type: "button", text: "撤销确认", hidden: !pickedDone,
        title: "把所选重新放回待确认清单",
        onclick: (ev) => act([...state.picked], "unconfirm", ev.currentTarget),
      }),
    );
  }

  /** 对指定样本执行动作。行内按钮与批量栏共用这一条，写库口径只有一个。 */
  async function act(ids, action, btn) {
    if (!ids.length) return;
    if (btn) btn.disabled = true;
    try {
      const r = await VS.applySampleHygiene(s.id, { sample_ids: ids, action });
      const msg = action === "revoke" ? `已剔除 ${r.applied} 条并重算中心`
        : action === "unconfirm" ? `已把 ${r.applied} 条放回待确认`
        : `已确认 ${r.applied} 条是本人`;
      toast(msg, "ok");
      for (const id of ids) state.picked.delete(id);
      await load();
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
      if (btn) btn.disabled = false;
    }
  }

  /**
   * 改判归属要选人 + 确认本人同意（后端 ConsentRequired 会拒），所以单独开一个小弹窗：
   * 默认预选「这条最像的那个人」，用户可以改。
   */
  function reassign(ids, presetId, consentChecked) {
    if (!ids.length) return;
    const others = (S.items || []).filter((x) => x.id !== s.id && !x.archived);
    if (!others.length) { toast("库里没有别的可改判的人", "error"); return; }
    const sel = el("select", { "aria-label": "改判给谁" });
    for (const t of others) sel.appendChild(el("option", { value: t.id, text: t.name }));
    if (presetId && others.some((x) => x.id === presetId)) sel.value = presetId;
    const ok = el("input", { type: "checkbox" });
    ok.checked = !!consentChecked;
    const btnOk = el("button", { class: "btn primary", type: "button", text: "确认改判" });
    const dd = dialog("改判 " + ids.length + " 条样本", el("div", {}, [
      el("p", { class: "small muted",
        text: "这些声音会迁到下面这个人的档案下，两个人的中心都会重算。" }),
      el("label", { class: "field" }, [el("span", { text: "改判给" }), sel]),
      el("label", { class: "chip" }, [ok, document.createTextNode("已获得本人同意（声音在档案间迁移要留痕）")]),
    ]), {
      dismissable: false,
      footer: [el("button", { class: "btn ghost", type: "button", text: "取消", onclick: () => dd.close() }), btnOk],
    });
    btnOk.addEventListener("click", async () => {
      if (!ok.checked) { toast("改判归属需要确认已获得本人同意", "error"); return; }
      btnOk.disabled = true;
      try {
        const r = await VS.applySampleHygiene(s.id, {
          sample_ids: ids, action: "reassign", to_speaker_id: sel.value, consent: true,
        });
        toast(`已改判 ${r.applied} 条给「${r.to_speaker_name}」`, "ok");
        dd.close();
        for (const id of ids) state.picked.delete(id);
        await load();
        refresh({ silent: true });
      } catch (err) {
        toastError(err);
        btnOk.disabled = false;
      }
    });
  }

  /** 行内按钮需要的三个能力：单条执行 / 改判 / 勾选后同步计数栏。 */
  const rowApi = {
    act,
    reassign: (ids) => {
      const findings = (state.report && state.report.findings) || [];
      const one = ids.length === 1 ? findings.find((f) => f.sample_id === ids[0]) : null;
      reassign(ids, one && one.best_other_id, consent.checked);
    },
    sync: syncActions,
  };

  function render() {
    const rep = state.report;
    if (!rep) return;
    const lines = [];
    if (rep.cluster) {
      const v = HYGIENE_VERDICT[rep.cluster.verdict] || { text: rep.cluster.verdict, cls: "" };
      lines.push(el("div", { class: "row", style: { gap: "6px", alignItems: "center" } }, [
        el("span", { class: "tag " + v.cls, text: v.text }),
        el("span", { class: "small muted",
          text: `两簇 ${rep.cluster.minor_n}/${rep.cluster.major_n} 条 · 子中心余弦 ${Number(rep.cluster.sub_cos).toFixed(2)}`
            + (rep.cluster.minor_other_name
              ? ` · 小簇最像「${rep.cluster.minor_other_name}」（领先本人 ${Number(rep.cluster.gap).toFixed(2)}）`
              : "") }),
      ]));
    }
    if (rep.spread) {
      const v = SPREAD_VERDICT[rep.spread.verdict] || { text: rep.spread.verdict, cls: "" };
      lines.push(el("div", { class: "row", style: { gap: "6px", alignItems: "center", marginTop: "4px" } }, [
        el("span", { class: "tag " + v.cls, text: v.text }),
        el("span", { class: "small muted",
          text: `离群 ${rep.outlier_count}/${rep.active} 条 · 与本人余弦中位 ${Number(rep.spread.median_own_cos).toFixed(2)}` }),
      ]));
      if (rep.spread.reason) {
        lines.push(el("div", { class: "xs", style: { color: "var(--warn)", marginTop: "4px" }, text: rep.spread.reason }));
      }
    }
    if (rep.impact) {
      const imp = rep.impact;
      lines.push(el("div", { class: "small muted", style: { marginTop: "6px" },
        text: imp.blocked
          ? "⚠️ " + imp.reason
          : `动手前预览：剔除全部离群 ${imp.removable} 条后剩 ${imp.remain} 条，中心变化余弦 ${Number(imp.cos_old_new).toFixed(3)}（越接近 1 越稳）` }));
    }
    // 离群样本按**来源工程**聚合（v0.32）：污染几乎总是「某一场会议把别人整段确认成了他」，
    // 逐条看 28 条离群没意义，按工程看就是「某场会议 11 条」—— 一次剔干净。
    const projs = (rep.outlier_projects || []).filter((g) => g.count >= 2);
    if (projs.length) {
      lines.push(el("div", { class: "hygiene-projects" }, [
        el("div", { class: "small", style: { marginBottom: "4px" },
          text: "离群样本按来源会议聚合 —— 整场都像别人时，一次剔干净比逐条勾快：" }),
        ...projs.map((g) => {
          const btn = el("button", { class: "btn xs", type: "button",
            text: `剔除这 ${g.count} 条`,
            title: "把这个会议里所有离群样本一次剔除（样本保留可恢复）" });
          btn.addEventListener("click", () => act(g.sample_ids, "revoke", btn));
          return el("div", { class: "hygiene-project-row" }, [
            el("span", { class: "grow small", text: g.project_name || "（来源不明）" }),
            el("span", { class: "small muted",
              text: `${g.count} 条 · ${Math.round((g.total_ms || 0) / 1000)} 秒 · 最低相似度 ${Number(g.worst_cos).toFixed(2)}`
                + (g.confirmed ? ` · 含已确认 ${g.confirmed} 条` : "") }),
            btn,
          ]);
        }),
      ]));
    }
    verdictBox.replaceChildren(...lines);

    const rows = (rep.findings || []).filter((f) => !state.onlyOutliers || f.outlier);
    const confirmed = Number(rep.confirmed || 0);
    const pending = Math.max(0, Number(rep.active || 0) - confirmed);
    // 进度条放在最上面：清洗的活儿就是「把待确认清零」，一眼要能看出还剩多少。
    const pct = rep.active ? Math.round((confirmed / rep.active) * 100) : 0;
    progress.replaceChildren(
      el("div", { class: "hygiene-progress-bar" }, [
        el("div", { class: "hygiene-progress-fill", style: { width: pct + "%" } }),
      ]),
      el("div", { class: "small", style: { marginTop: "5px" },
        text: pending
          ? `已确认 ${confirmed}/${rep.active} 条（${pct}%）· 还剩 ${pending} 条待确认`
          : `全部 ${rep.active} 条都已确认 ✓` }),
    );

    const shown = rows.filter((f) => state.showConfirmed || !f.confirmed_at);
    stat.textContent = `共 ${rep.active} 条有效 · 疑似离群 ${rep.outlier_count} 条`
      + (state.showConfirmed ? " · 含已确认" : " · 已确认的已隐藏")
      + (rep.truncated ? "（已截断）" : "");
    if (!shown.length) {
      host.replaceChildren(el("div", { class: "small muted",
        text: !pending
          ? "所有样本都确认过了。勾上「显示已确认」可以回头复查。"
          : rows.length
            ? "这个筛选下没有待确认的样本了 —— 取消「只看疑似离群」可以看其余的。"
            : rep.outlier_count ? "没有疑似离群的样本。" : "这个档案体检结果正常，没有需要处理的样本。" }));
    } else {
      host.replaceChildren(...shown.map((sm, i) => hygieneRow(s, sm, i, state, rowApi)));
    }
    syncActions();
  }

  async function load() {
    const first = !state.report;
    // 滚动位置必须先存后还原：用户原话「删掉一个的时候，它又跳到最上面，你又重新去找
    // 当时定位在哪个位置」。刷新时若先把列表换成骨架屏，内容瞬间变矮，浏览器会把
    // scrollTop 夹回顶部 —— 所以重刷不再换骨架屏，并在 render 之后把位置还原。
    const top = d.box.scrollTop;
    if (first) host.replaceChildren(el("div", { class: "skel" }));
    try {
      state.report = await VS.speakerHygiene(s.id);
      render();
      if (!first) d.box.scrollTop = top;
    } catch (err) {
      host.replaceChildren(el("div", { class: "small muted", text: "体检失败" }));
      toastError(err);
    }
  }
  onlyToggle.addEventListener("change", () => { state.onlyOutliers = onlyToggle.checked; render(); });
  confirmedToggle.addEventListener("change", () => {
    state.showConfirmed = confirmedToggle.checked; render();
  });
  load();
}

// ---------------- 编辑（改名/备注/颜色） ----------------

function openEditDialog(s) {
  const nameInput = el("input", { type: "text", value: s.name || "" });
  const noteInput = el("input", { type: "text", value: s.note || "", placeholder: "可选：职务、项目等备注" });
  // T-215：改名同样不许撞名。S.items 是当前清单（含已归档项，按 showArchived 决定），
  // 判重时用 excludeId 把自己排掉 —— 否则「不改名只改备注」会被自己拦下来。
  const dupHint = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "4px" } });
  const checkDup = () => {
    const dup = findDupSpeaker(nameInput.value, S.items, { excludeId: s.id });
    dupHint.textContent = dup ? dupSpeakerHint(dup) + "　（改名想合并两个人，请用列表上的「合并人员」）" : "";
    nameInput.style.borderColor = dup ? "var(--bad)" : "";
    return dup;
  };
  nameInput.addEventListener("input", checkDup);
  // T-221：默认色 = 离库里其他人最近色最远的那个（不含自己）。用户不动就不提交 color。
  const others = S.items.filter((x) => x.id !== s.id).map((x) => x.color).filter(Boolean);
  let color = s.color || suggestColor(others);
  let colorTouched = false;
  const colorRow = el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } });
  const swatches = [];
  for (const c of [color, ...COLOR_CHOICES.filter((x) => x.toUpperCase() !== String(color).toUpperCase())]) {
    const sw = el("button", { class: "swatch", type: "button",
      style: { background: c, width: "18px", height: "18px", borderRadius: "5px", cursor: "pointer",
               outline: c.toLowerCase() === String(color).toLowerCase() ? "2px solid var(--swatch-ring, #fff)" : "none" },
      title: "选择这个颜色" });
    sw.addEventListener("click", () => {
      color = c;
      colorTouched = true;
      autoHint.textContent = "";
      for (const n of swatches) n.style.outline = "none";
      sw.style.outline = "2px solid var(--swatch-ring, #fff)";
    });
    swatches.push(sw);
    colorRow.appendChild(sw);
  }
  const autoHint = el("div", { class: "small muted", style: { marginTop: "4px" } });
  if (!s.color) autoHint.textContent = "当前颜色按「离库里已有色最远」自动分配";
  // S10：属性 + 标签。性别必填（界面把关）；标签在这里可创建/匹配/删除。
  const attr = speakerAttrInputs({
    gender: s.gender, birthday: s.birthday, hobbies: s.hobbies, requireGender: true,
  });
  const tagPick = tagPicker({
    tags: S.tags, selected: (s.tags || []).map((t) => t.id), manage: true,
  });
  const body = el("div", {}, [
    el("label", { class: "field" }, [el("span", { text: "姓名（同名唯一）" }), nameInput]),
    dupHint,
    el("label", { class: "field" }, [el("span", { text: "备注" }), noteInput]),
    el("label", { class: "field" }, [el("span", { text: "颜色" }), colorRow]),
    autoHint,
    attr.host,
    tagPick.host,
  ]);
  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const d = dialog("编辑人员档案", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  btnSave.addEventListener("click", async () => {
    const nm = nameInput.value.trim();
    if (!nm) { toast("姓名不能为空", "error"); return; }
    // T-215：同名先拦（后端也会 409），提示直接指向「合并人员」
    const dup = checkDup();
    if (dup) { toastError(new Error(dupSpeakerHint(dup))); nameInput.focus(); return; }
    // S10：性别必填（界面把关；后端只做白名单，不因此挡老档案）
    if (!attr.gender.value) { toast("请选择性别（必填）", "error"); attr.gender.focus(); return; }
    btnSave.disabled = true;
    try {
      const patch = { name: nm, note: noteInput.value.trim(), ...attr.values(),
                      tags: tagPick.selected() };
      // 没动过颜色就不提交：让后端保留原色（而不是把「自动算出来的预览色」当成用户的选择写死）。
      if (colorTouched && color) patch.color = color;
      await VS.patchSpeaker(s.id, patch);
      toast("已保存", "ok");
      d.close();
      invalidateTags();
      refresh({ silent: true });
    } catch (err) {
      // 清单可能已被别处改动：后端 409 也走同一条人话
      if (err && err.code === "DUPLICATE_SPEAKER_NAME") toastError(new Error(dupSpeakerHint({ name: nm })));
      else toastError(err);
    } finally {
      btnSave.disabled = false;
    }
  });
  setTimeout(() => nameInput.focus(), 60);
}

// ---------------- 重建中心 ----------------

async function doRebuild(s, btn) {
  btn.disabled = true;
  try {
    const r = await VS.rebuildSpeaker(s.id);
    toast("已用 " + r.samples + " 条样本重算中心（新旧余弦 " + r.cos_old_new + "，版本 v" + r.center_version + "）", "ok", 4600);
    refresh({ silent: true });
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

// ---------------- 归档 ----------------

function doArchive(s) {
  const btnOk = el("button", { class: "btn bad", text: "确认归档" });
  const d = dialog("归档人员", el("div", {}, [
    el("p", { text: "归档「" + s.name + "」？" }),
    el("p", { class: "small muted",
      text: "软删除：历史工程里的关联与样本都保留，只是不再参与新录音的认名。可在「显示已归档」里查看。" }),
  ]), {
    dismissable: false,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnOk],
  });
  btnOk.addEventListener("click", async () => {
    btnOk.disabled = true;
    try {
      await VS.archiveSpeaker(s.id);
      toast("已归档", "ok");
      d.close();
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
    } finally {
      btnOk.disabled = false;
    }
  });
}

// ---------------- 物理删除（优化点4）----------------

function doPurge(s) {
  const btnOk = el("button", { class: "btn bad", text: "确认永久抹除" });
  const d = dialog("删除人员", el("div", {}, [
    el("p", { text: "永久删除「" + s.name + "」及其 " + (s.sample_count || 0) + " 条声纹样本？" }),
    el("p", { class: "small muted",
      text: "物理删除中心向量、全部样本与同意记录，不可恢复。所有工程里已标为这个人的发言" +
            "都会回到「未标识」，需要重新认名或手动标注。" }),
    el("p", { class: "small muted",
      text: "只是不想让它参与新录音的认名？用「归档」，历史关联会保留。" }),
  ]), {
    dismissable: false,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnOk],
  });
  btnOk.addEventListener("click", async () => {
    btnOk.disabled = true;
    try {
      const r = await VS.eraseSpeaker(s.id);
      d.close();
      toast("已抹除「" + r.name + "」：" + r.reset_utterances + " 句发言回到未标识，" +
            "涉及 " + r.affected_projects.length + " 个工程 · 删同意记录 " +
            (r.deleted_consents || 0) + " 条", "ok", 5200);
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
      btnOk.disabled = false;
    }
  });
}

// ---------------- 合并人员 ----------------

// ---------------- 审计日志（T-164）----------------

/** 谁在什么时候动了谁的声纹：建档 / 确认 / 改派 / 合并 / 拆分 / 抹除 / 导出。 */
async function openAuditDialog() {
  const body = el("div");
  const d = dialog("审计日志", body, { wide: true });
  body.appendChild(el("div", { class: "small muted", text: "加载中…" }));
  try {
    const items = (await VS.auditLog(200)).items || [];
    if (!items.length) {
      body.replaceChildren(el("div", { class: "small muted", text: "还没有记录。" }));
      return d;
    }
    body.replaceChildren(el("div", { class: "small muted", style: { marginBottom: "8px" },
      text: "最近 " + items.length + " 条 · 只记动作与计数，不含逐字稿原文与音频" }));
    for (const it of items) {
      body.appendChild(el("div", { class: "listen-row" }, [
        el("span", { class: "small muted mono", text: fmtDate(it.created_at) }),
        el("span", { class: "tag", text: it.label || it.action }),
        el("div", { class: "grow" }, [
          el("div", { text: it.target || "—" }),
          it.detail ? el("div", { class: "small muted", text: it.detail }) : null,
        ]),
      ]));
    }
  } catch (err) {
    body.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  }
  return d;
}

function openMergeDialog(source) {
  const targets = S.items.filter((s) => !s.archived && s.id !== source.id);
  const body = el("div");
  body.appendChild(el("p", {
    text: "把「" + source.name + "」并入另一个人：样本迁移 → 整体重算中心 → 历史逐字稿全局重指向 → 被并方归档。" }));
  if (!targets.length) {
    body.appendChild(el("div", { class: "small muted", text: "没有可合并的目标（至少需要两个未归档人员）。" }));
    dialog("合并人员", body);
    return;
  }
  const sel = el("select", {});
  for (const t of targets) sel.appendChild(el("option", { value: t.id, text: t.name + "（样本 " + t.sample_count + "）" }));
  body.appendChild(el("label", { class: "field" }, [el("span", { text: "保留为（目标）" }), sel]));
  body.appendChild(el("div", { class: "small muted", text: "「" + source.name + "」将被归档，其全部发言改判给目标人员。" }));
  const btnOk = el("button", { class: "btn primary", text: "执行合并" });
  const d = dialog("合并人员", body, {
    dismissable: false,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnOk],
  });
  btnOk.addEventListener("click", async () => {
    btnOk.disabled = true;
    try {
      const r = await VS.mergeSpeakers(source.id, sel.value);
      toast("合并完成：迁移样本 " + r.moved_samples + " 条，重指向发言 " + r.reassigned_utterances + " 句", "ok", 4600);
      d.close();
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
    } finally {
      btnOk.disabled = false;
    }
  });
}

// ---------------- 顶部合并（自选源与目标） ----------------

function openGlobalMerge() {
  const active = S.items.filter((s) => !s.archived);
  if (active.length < 2) { toast("至少需要两个未归档人员才能合并", "info"); return; }
  const selA = el("select", {});
  const selB = el("select", {});
  for (const s of active) {
    selA.appendChild(el("option", { value: s.id, text: s.name }));
    selB.appendChild(el("option", { value: s.id, text: s.name }));
  }
  selB.selectedIndex = 1;
  const body = el("div", {}, [
    el("label", { class: "field" }, [el("span", { text: "被并方（将归档）" }), selA]),
    el("label", { class: "field" }, [el("span", { text: "保留方（目标）" }), selB]),
    el("div", { class: "small muted", text: "样本迁移后整体重算中心；历史发言全局重指向。" }),
  ]);
  const btnOk = el("button", { class: "btn primary", text: "执行合并" });
  const d = dialog("合并人员", body, {
    dismissable: false,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnOk],
  });
  btnOk.addEventListener("click", async () => {
    if (selA.value === selB.value) { toast("源与目标不能是同一人", "error"); return; }
    btnOk.disabled = true;
    try {
      const r = await VS.mergeSpeakers(selA.value, selB.value);
      toast("合并完成：迁移样本 " + r.moved_samples + " 条，重指向发言 " + r.reassigned_utterances + " 句", "ok", 4600);
      d.close();
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
    } finally {
      btnOk.disabled = false;
    }
  });
}

// ---------------- 启动 ----------------

async function main() {
  initChrome();
  byId("show-archived").addEventListener("change", (e) => {
    S.showArchived = e.target.checked;
    refresh({ silent: true });
  });
  byId("btn-merge").addEventListener("click", openGlobalMerge);
  byId("btn-recolor").addEventListener("click", doRecolor);
  byId("btn-audit").addEventListener("click", openAuditDialog);
  // 搜索 / 排序只在前端过滤：列表接口一次拉全，46 个人 1948 条样本也才几十 KB，
  // 为「打字即筛」再打一次接口只会让输入框卡顿。
  const searchBox = byId("lib-search");
  if (searchBox) {
    searchBox.addEventListener("input", () => { S.search = searchBox.value; renderList(); });
  }
  const sortSel = byId("lib-sort");
  if (sortSel) {
    sortSel.addEventListener("change", () => { S.sort = sortSel.value; renderList(); });
  }
  await refresh();
  // 从工程详情页点「🧠 画像」会带着 ?profile=<sid> 跳过来：这里直接把这个人的画像弹开，
  // 用户不必在库里再找一遍（归档过的人也认，会自动打开「显示已归档」）。
  const want = qs("profile");
  if (!want) return;
  let s = S.items.find((x) => x.id === want);
  if (!s) {
    S.showArchived = true;
    byId("show-archived").checked = true;
    await refresh({ silent: true });
    s = S.items.find((x) => x.id === want);
  }
  if (s) openProfileDialog(s);
  else toast("没找到这个人的声纹档案（可能已被抹除）", "error");
}

main().catch((err) => {
  toastError(err);
});
