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

const byId = (id) => document.getElementById(id);
const S = { items: [], status: "", pollTimer: 0, uploading: 0 };

const STATUS_FILTERS = [
  { key: "", label: "全部" },
  { key: "processing", label: "处理中" },
  { key: "completed_need_review", label: "待确认" },
  { key: "finalized", label: "已定稿" },
  { key: "failed", label: "失败" },
  { key: "empty", label: "空工程" },
];

// ---------------- 列表 ----------------

async function refresh({ silent = false } = {}) {
  try {
    const data = await VS.listProjects({ limit: 200, status: S.status || undefined });
    S.items = data.items || [];
    render();
    if (!silent) byId("count").textContent = "共 " + data.total + " 个";
    schedulePoll();
  } catch (err) {
    if (!silent) toastError(err);
  }
}

/** 有工程在跑 → 2s 轮询；没有就停（不留常驻定时器）。 */
function schedulePoll() {
  const busy = S.items.some((p) => p.status === "processing" || p.status === "created");
  if (busy && !S.pollTimer) S.pollTimer = setInterval(() => refresh({ silent: true }), 2000);
  if (!busy && S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = 0; }
}

function render() {
  const host = byId("list");
  if (!S.items.length) {
    host.replaceChildren(el("div", { class: "empty" }, [
      el("div", { class: "big", text: "🎙️" }),
      el("div", { text: S.status ? "没有符合该状态的工程" : "还没有工程 —— 把录音拖到上方，或点「新建工程」" }),
    ]));
    return;
  }
  const grid = el("div", { class: "proj-grid" });
  for (const p of S.items) grid.appendChild(card(p));
  host.replaceChildren(grid);
}

function card(p) {
  const node = el("div", { class: "proj" });
  node.addEventListener("click", () => { location.href = "/project.html?id=" + encodeURIComponent(p.id); });

  const busy = p.status === "processing" || p.status === "created";
  node.appendChild(el("div", { class: "row", style: { marginBottom: "4px" } }, [
    el("span", { class: "tag " + p.status, text: STATUS_LABEL[p.status] || p.status }),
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
      await refresh({ silent: true });
    } catch (err) { toastError(err); btnDel.disabled = false; }
  });
}

// ---------------- 合并工程（T-212）----------------

/** 弹窗选 N 个工程并排序 → 后端拼音频/平移逐字稿/保留认名 → 直接进新工程页。 */
async function openMergeDialog() {
  let items;
  try {
    // 不用 S.items —— 它受当前状态筛选影响，合并要能看到全库
    const data = await VS.listProjects({ limit: 200 });
    items = (data.items || []).filter(
      (p) => p.source_kind !== "empty" && p.duration_ms && p.status !== "processing" && p.status !== "created",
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

async function uploadFiles(files) {
  const list = Array.from(files || []);
  if (!list.length) return;
  const note = byId("queue-note");
  note.classList.remove("hidden");
  let okN = 0;
  let failN = 0;
  for (const f of list) {
    S.uploading += 1;
    note.textContent = "正在上传 " + f.name + "（" + fmtSize(f.size) + "）… " +
      (list.length > 1 ? "[" + S.uploading + "/" + list.length + "]" : "");
    try {
      // 并发上传：接口本身不阻塞（TC-040），但进度条更新更友好，所以顺序提交
      await VS.createProject(buildForm(f));
      okN += 1;
    } catch (err) {
      failN += 1;
      toastError(new Error((f.name + "：" + (err && err.message ? err.message : err))));
    } finally {
      S.uploading -= 1;
    }
  }
  note.textContent = failN
    ? "上传完成：" + okN + " 个成功、" + failN + " 个失败（失败原因见右下角提示）"
    : "已创建 " + okN + " 个工程，正在排队处理 —— 点卡片可看 8 阶段实时进度。";
  toast(failN ? okN + " 个已创建，" + failN + " 个失败" : okN + " 个工程已创建并开始处理", failN ? "error" : "ok");
  await refresh({ silent: true });
  setTimeout(() => note.classList.add("hidden"), 9000);
}

async function importFile(file) {
  if (!file) return;
  try {
    const fd = new FormData();
    fd.append("file", file);
    const res = await VS.importProject(fd);
    // 后端给的是**个数**（len(name_to_id)），不是数组 —— 早先这里写成 .length 拿不到值
    const n = res && res.imported_speakers ? Number(res.imported_speakers) : 0;
    toast("导入成功" + (n ? "，同时导入 " + n + " 个声纹档案" : ""), "ok");
    await refresh({ silent: true });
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
  host.replaceChildren(...STATUS_FILTERS.map((f) => el("span", {
    class: "chip" + (S.status === f.key ? " on" : ""),
    text: f.label,
    onclick: () => { S.status = f.key; wireFilters(); refresh(); },
  })));
}

async function main() {
  initChrome();
  wireUpload();
  wireFilters();
  await refresh();
}

main();
