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

import { VS, dialog, el, fmtDate, fmtDur, initChrome, toast, toastError } from "./api.js";
import { COLOR_CHOICES } from "./annotate.js";

const byId = (id) => document.getElementById(id);
const S = { items: [], showArchived: false };

// ---------------- 加载与渲染 ----------------

async function refresh({ silent = false } = {}) {
  try {
    const data = await VS.speakers(S.showArchived);
    S.items = data.items || [];
    renderSummary();
    renderList();
  } catch (err) {
    if (!silent) toastError(err);
  }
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
  const grid = el("div", { class: "spk-list" });
  for (const s of S.items) grid.appendChild(card(s));
  host.replaceChildren(grid);
}

function card(s) {
  const node = el("div", { class: "spk-card",
    style: { borderLeftColor: s.color || "#3b82f6", opacity: s.archived ? "0.55" : "1" } });
  node.appendChild(el("div", { class: "head" }, [
    el("i", { class: "swatch", style: { background: s.color || "#3b82f6", width: "12px", height: "12px" } }),
    el("span", { class: "who", text: s.name }),
    s.archived ? el("span", { class: "tag", text: "已归档" }) : null,
    el("span", { class: "spacer" }),
    el("span", { class: "small muted mono", text: "中心 v" + s.center_version }),
  ]));
  node.appendChild(el("div", { class: "stats" }, [
    el("span", { text: "样本 " + (s.sample_count || 0) + " 条" }),
    el("span", { text: "入库音频 " + fmtDur(s.total_dur_ms) }),
    el("span", { text: "建档 " + fmtDate(s.created_at) }),
    s.last_seen_project ? el("span", { text: "最近工程 " + String(s.last_seen_project).slice(0, 8) }) : null,
    el("span", { class: "mono", text: s.model_version || "" }),
  ]));
  if (s.note) node.appendChild(el("div", { class: "small muted", style: { marginTop: "6px" }, text: "备注：" + s.note }));

  const acts = el("div", { class: "acts" });
  const btnListen = el("button", { class: "btn xs ghost", text: "🎧 试听样本" });
  btnListen.addEventListener("click", () => openListenDialog(s));
  acts.appendChild(btnListen);
  const btnEdit = el("button", { class: "btn xs ghost", text: "编辑" });
  btnEdit.addEventListener("click", () => openEditDialog(s));
  acts.appendChild(btnEdit);
  const btnRebuild = el("button", { class: "btn xs ghost", text: "重建中心" });
  btnRebuild.addEventListener("click", () => doRebuild(s, btnRebuild));
  acts.appendChild(btnRebuild);
  if (!s.archived) {
    const btnMerge = el("button", { class: "btn xs ghost", text: "合并到…" });
    btnMerge.addEventListener("click", () => openMergeDialog(s));
    acts.appendChild(btnMerge);
    const btnArchive = el("button", { class: "btn xs ghost", text: "归档" });
    btnArchive.addEventListener("click", () => doArchive(s));
    acts.appendChild(btnArchive);
    const btnPurge = el("button", { class: "btn xs bad", text: "删除" });
    btnPurge.addEventListener("click", () => doPurge(s));
    acts.appendChild(btnPurge);
  }
  node.appendChild(acts);
  return node;
}

// ---------------- 详情（按需） ----------------

async function detail(sid) {
  return await VS.speaker(sid);
}

// ---------------- 试听 ----------------

let listenAudio = null;

function openListenDialog(s) {
  const body = el("div");
  body.appendChild(el("div", { class: "small muted", style: { marginBottom: "8px" },
    text: "样本来自历史工程的真实发言片段，点 ▶ 直接播（服务端即时切片，不落盘）。" }));
  const host = el("div");
  body.appendChild(host);
  const d = dialog(s.name + " · 样本试听", body);

  const stopAll = () => {
    if (listenAudio) { try { listenAudio.pause(); } catch { /* noop */ } listenAudio = null; }
    for (const n of host.querySelectorAll(".listen-row")) n.classList.remove("playing");
    for (const b of host.querySelectorAll("button")) if (b.textContent === "⏸") b.textContent = "▶";
  };
  const mo = new MutationObserver(() => {
    if (!document.body.contains(d.root)) { mo.disconnect(); stopAll(); }
  });
  mo.observe(document.body, { childList: true });

  host.replaceChildren(el("div", { class: "skel" }));
  detail(s.id).then((det) => {
    const samples = det.samples || [];
    if (!samples.length) {
      host.replaceChildren(el("div", { class: "small muted", text: "该人员暂无样本。" }));
      return;
    }
    host.replaceChildren();
    samples.slice(0, 12).forEach((sm, i) => {
      const btn = el("button", { class: "btn xs", type: "button", text: "▶" });
      const srcLabel = sm.source === "user_created" ? "建档时" : sm.source === "user_confirmed" ? "确认时" : "自动";
      const row = el("div", { class: "listen-row" }, [
        btn,
        el("span", { class: "mono small muted", text: "#" + (i + 1) }),
        el("div", { class: "grow" }, [el("div", { class: "txt",
          text: srcLabel + " · " + fmtDur(sm.duration_ms) +
                (sm.quality != null ? " · 音质 " + Number(sm.quality).toFixed(2) : "") })]),
        sm.project_id ? el("span", { class: "small muted mono", text: String(sm.project_id).slice(0, 8) }) : null,
      ]);
      btn.addEventListener("click", () => {
        if (listenAudio && listenAudio.dataset.sampleId === sm.id && !listenAudio.paused) { stopAll(); return; }
        stopAll();
        const url = VS.sampleAudioUrl(s.id, sm.id);
        const audio = new Audio(url);
        audio.dataset.sampleId = sm.id;
        listenAudio = audio;
        audio.addEventListener("ended", stopAll);
        audio.addEventListener("error", () => { toast("样本音频不可用（来源工程可能已删除）", "error"); stopAll(); });
        audio.play().then(() => {
          btn.textContent = "⏸";
          row.classList.add("playing");
        }).catch((err) => toastError(err));
      });
      host.appendChild(row);
    });
  }).catch((err) => {
    host.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  });
}

// ---------------- 编辑（改名/备注/颜色） ----------------

function openEditDialog(s) {
  const nameInput = el("input", { type: "text", value: s.name || "" });
  const noteInput = el("input", { type: "text", value: s.note || "", placeholder: "可选：职务、项目等备注" });
  let color = s.color || COLOR_CHOICES[0];
  const colorRow = el("div", { class: "row", style: { gap: "6px" } });
  const swatches = [];
  for (const c of COLOR_CHOICES) {
    const sw = el("span", { class: "swatch",
      style: { background: c, width: "18px", height: "18px", borderRadius: "5px", cursor: "pointer",
               outline: c.toLowerCase() === String(color).toLowerCase() ? "2px solid #fff" : "none" } });
    sw.addEventListener("click", () => {
      color = c;
      for (const n of swatches) n.style.outline = "none";
      sw.style.outline = "2px solid #fff";
    });
    swatches.push(sw);
    colorRow.appendChild(sw);
  }
  const body = el("div", {}, [
    el("label", { class: "field" }, [el("span", { text: "姓名（同名唯一）" }), nameInput]),
    el("label", { class: "field" }, [el("span", { text: "备注" }), noteInput]),
    el("label", { class: "field" }, [el("span", { text: "颜色" }), colorRow]),
  ]);
  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const d = dialog("编辑人员档案", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  btnSave.addEventListener("click", async () => {
    const nm = nameInput.value.trim();
    if (!nm) { toast("姓名不能为空", "error"); return; }
    btnSave.disabled = true;
    try {
      await VS.patchSpeaker(s.id, { name: nm, note: noteInput.value.trim(), color });
      toast("已保存", "ok");
      d.close();
      refresh({ silent: true });
    } catch (err) {
      toastError(err);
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
  await initChrome();
  byId("show-archived").addEventListener("change", (e) => {
    S.showArchived = e.target.checked;
    refresh({ silent: true });
  });
  byId("btn-merge").addEventListener("click", openGlobalMerge);
  byId("btn-audit").addEventListener("click", openAuditDialog);
  await refresh();
}

main().catch((err) => {
  toastError(err);
});
