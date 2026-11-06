/**
 * taskdock.js —— 全站后台任务坞。
 *
 * 默认只回答一个问题：“现在有什么在跑？”历史任务放到独立页签按需查看。
 * 轮询使用 keyed 增量更新，已有卡片不重建、不重播动画；首次快照只建立失败基线，
 * 不把历史失败在每次切页时重新 toast。
 */
"use strict";

import { VS, dialog, el, fmtDur, toast, toastError } from "./api.js";

const POLL_MS = 2500;
const KIND_LABEL = {
  pipeline: "转写流水线",
  translation: "双语翻译",
  notes: "会议纪要",
  profile: "人物画像",
  recheck: "分离复核",
  chapters: "整理章节",
  knowledge_index: "同步云端索引",
};
const KIND_ICON = {
  pipeline: "◉",
  translation: "文/A",
  notes: "记",
  profile: "人",
  recheck: "检",
  chapters: "章",
  knowledge_index: "索",
};

let mounted = null;

function targetUrl(task) {
  if (task.kind === "profile" && task.ref_id) {
    return `/speakers.html?profile=${encodeURIComponent(task.ref_id)}`;
  }
  if (task.kind === "knowledge_index") {
    return "/knowledge.html?view=search&index=1";
  }
  return `/project.html?id=${encodeURIComponent(task.project_id)}`;
}

function statusLine(task) {
  if (task.status === "failed") return "任务失败";
  if (task.status === "succeeded") return "已完成";
  if (task.status === "cancelled") return "已取消";
  if (task.status === "interrupted") return "已中断";
  if (task.execution_state === "queued") return "排队中";
  return task.stage_label || "执行中";
}

function elapsed(task) {
  const end = task.finished_at ? Number(task.finished_at) * 1000 : Date.now();
  return Math.max(0, end - Number(task.started_at || 0) * 1000);
}

function isRunning(task) {
  return task.status === "running";
}

export function initTaskDock() {
  if (mounted) return mounted;
  const topbar = document.querySelector(".topbar");
  if (!topbar) return null;

  const button = el("button", {
    class: "btn ghost sm taskdock-toggle idle",
    id: "taskdock-toggle",
    type: "button",
    "aria-expanded": "false",
    "aria-controls": "taskdock",
    title: "查看所有工程正在运行的后台任务",
  }, [
    el("span", { class: "taskdock-dot", "aria-hidden": "true" }),
    el("span", { class: "taskdock-button-text", text: "后台任务 · 空闲" }),
    el("span", { class: "taskdock-meter", "aria-hidden": "true" }, [
      el("i", { style: { width: "0%" } }),
    ]),
  ]);
  const health = topbar.querySelector("#health");
  topbar.insertBefore(button, health || null);

  const count = el("span", { class: "taskdock-count", text: "0 项" });
  const summary = el("span", { class: "muted small", text: "当前没有运行中的任务" });
  const body = el("div", { class: "taskdock-body", id: "taskdock-body" });
  const runningCount = el("b", { text: "0" });
  const historyCount = el("b", { text: "0" });
  const pendingCount = el("b", { text: "0" });
  const tabRunning = el("button", {
    class: "taskdock-tab active", type: "button", role: "tab",
    "aria-selected": "true", "data-tab": "running",
  }, [el("span", { text: "正在执行" }), runningCount]);
  const tabHistory = el("button", {
    class: "taskdock-tab", type: "button", role: "tab",
    "aria-selected": "false", "data-tab": "history",
  }, [el("span", { text: "最近记录" }), historyCount]);
  const tabPending = el("button", {
    class: "taskdock-tab", type: "button", role: "tab",
    "aria-selected": "false", "data-tab": "pending",
  }, [el("span", { text: "待生成" }), pendingCount]);
  const tabs = el("div", {
    class: "taskdock-tabs", role: "tablist", "aria-label": "后台任务视图",
  }, [tabRunning, tabPending, tabHistory]);
  const close = el("button", {
    class: "modal-close taskdock-close", type: "button", "aria-label": "关闭后台任务",
    text: "✕",
  });
  const drawer = el("aside", {
    class: "taskdock", id: "taskdock", role: "dialog", "aria-label": "后台任务",
    "aria-hidden": "true",
  }, [
    el("div", { class: "taskdock-head" }, [
      el("div", null, [
        el("strong", { text: "后台任务" }),
        el("div", { class: "small muted", text: "所有工程 · 当前优先" }),
      ]),
      el("span", { class: "spacer", style: { flex: "1" } }),
      count,
      close,
    ]),
    summary,
    tabs,
    body,
  ]);
  document.body.append(drawer);

  const state = {
    open: false,
    items: [],
    pending: null,
    tab: "running",
    failuresSeen: new Set(),
    firstSnapshot: true,
    timer: 0,
    busy: false,
    cardViews: new Map(),
  };

  function setOpen(on, { resetTab = false } = {}) {
    state.open = !!on;
    if (state.open && resetTab) state.tab = "running";
    drawer.classList.toggle("open", state.open);
    drawer.setAttribute("aria-hidden", state.open ? "false" : "true");
    button.setAttribute("aria-expanded", state.open ? "true" : "false");
    if (state.open) {
      render();
      close.focus({ preventScroll: true });
    }
  }
  button.addEventListener("click", () => setOpen(!state.open));
  close.addEventListener("click", () => { setOpen(false); button.focus(); });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.open) {
      setOpen(false);
      button.focus();
    }
  });
  window.addEventListener("vs:open-taskdock", () => setOpen(true, { resetTab: true }));

  function paintButton(items) {
    const running = items.filter(isRunning);
    const pending = Number(state.pending && state.pending.summary
      ? state.pending.summary.total : 0);
    const pct = running.length
      ? Math.round(running.reduce((sum, t) => sum + Number(t.progress || 0), 0) / running.length * 100)
      : 0;
    const label = running.length
      ? `后台任务 ${running.length} · ${pct}%`
      : pending ? `待生成 · ${pending}` : "后台任务 · 空闲";
    const labelNode = button.querySelector(".taskdock-button-text");
    if (labelNode.textContent !== label) labelNode.textContent = label;
    const meter = button.querySelector(".taskdock-meter > i");
    const width = `${pct}%`;
    if (meter.style.width !== width) meter.style.width = width;
    button.title = running.length
      ? `${running.length} 项后台任务运行中，平均 ${pct}%。点击查看阶段与详情`
      : pending
        ? `${pending} 项纪要/画像等待确认生成，点击查看来源与费用`
        : "当前没有运行中的后台任务，点击可查看最近记录";
    button.classList.toggle("meter-active", running.length > 0);
    button.classList.toggle("idle", running.length === 0 && pending === 0);
    button.classList.toggle("running", running.length > 0);
    button.classList.toggle("has-pending", running.length === 0 && pending > 0);
    count.textContent = running.length
      ? `${running.length} 项运行中`
      : pending ? `${pending} 项待生成` : "空闲";
  }

  function actionRow(task) {
    const open = el("a", {
      class: "btn xs primary", href: targetUrl(task),
      text: task.kind === "profile"
        ? "查看画像"
        : task.kind === "knowledge_index" ? "查看索引" : "打开工程",
    });
    const actions = el("div", { class: "taskdock-actions" }, [open]);
    if (task.status === "failed") {
      const retry = el("button", { class: "btn xs", type: "button", text: "重试" });
      retry.addEventListener("click", async () => {
        retry.disabled = true;
        try {
          await VS.retryTask(task.id);
          toast("任务已重新入队", "ok");
          await refresh();
        } catch (err) {
          toastError(err);
        } finally {
          retry.disabled = false;
        }
      });
      actions.append(retry);
    } else if (task.status === "running" && task.kind !== "translation") {
      const cancel = el("button", { class: "btn xs ghost", type: "button", text: "取消" });
      cancel.addEventListener("click", async () => {
        cancel.disabled = true;
        try {
          const r = await VS.cancelTask(task.id);
          toast(r && r.cancelled === false ? (r.reason || "任务已结束") : "已请求取消", "info");
          await refresh();
        } catch (err) {
          toastError(err);
        } finally {
          cancel.disabled = false;
        }
      });
      actions.append(cancel);
    }
    return actions;
  }

  function createTaskView(task) {
    const barFill = el("i", { style: { width: "0%" } });
    const p = Math.max(0, Math.min(1, Number(task.progress) || 0));
    const pct = Math.round(p * 100);
    const bar = el("div", {
      class: "progress taskdock-progress",
      role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100",
      "aria-valuenow": String(pct),
    }, [barFill]);
    const kind = el("span", {
      class: "taskdock-kind", title: task.kind_label || KIND_LABEL[task.kind] || task.kind,
      text: KIND_ICON[task.kind] || "•",
    });
    const title = el("strong");
    const project = el("span", { class: "small muted" });
    const pctNode = el("span", { class: "mono taskdock-pct" });
    const detail = el("div", { class: "small taskdock-detail" });
    const elapsedNode = el("span", { class: "xs muted mono" });
    const actions = el("div", { class: "taskdock-actions" });
    const root = el("section", {
      class: "taskdock-card", "data-task-id": task.id,
    }, [
      el("div", { class: "taskdock-card-head" }, [
        kind,
        el("div", { class: "taskdock-card-title" }, [
          title,
          project,
        ]),
        pctNode,
      ]),
      bar,
      detail,
      el("div", { class: "taskdock-foot" }, [
        elapsedNode,
        el("span", { class: "spacer", style: { flex: "1" } }),
        actions,
      ]),
    ]);
    return {
      root, bar, barFill, kind, title, project, pctNode, detail, elapsedNode, actions,
      statusKey: "",
    };
  }

  function paintTaskView(view, task) {
    const p = Math.max(0, Math.min(1, Number(task.progress) || 0));
    const pct = Math.round(p * 100);
    const statusClass = task.status === "failed" ? " failed"
      : task.status === "succeeded" ? " done"
        : task.status === "cancelled" || task.status === "interrupted" ? " stopped" : "";
    const className = "taskdock-card" + statusClass;
    if (view.root.className !== className) view.root.className = className;
    const kindTitle = task.kind_label || KIND_LABEL[task.kind] || task.kind;
    if (view.kind.title !== kindTitle) view.kind.title = kindTitle;
    const icon = KIND_ICON[task.kind] || "•";
    if (view.kind.textContent !== icon) view.kind.textContent = icon;
    const title = KIND_LABEL[task.kind] || task.kind_label || "后台任务";
    if (view.title.textContent !== title) view.title.textContent = title;
    const project = task.project_name || task.target_label || "";
    if (view.project.textContent !== project) view.project.textContent = project;
    const pctText = `${pct}%`;
    if (view.pctNode.textContent !== pctText) view.pctNode.textContent = pctText;
    const width = `${pct}%`;
    if (view.barFill.style.width !== width) view.barFill.style.width = width;
    view.bar.setAttribute("aria-valuenow", String(pct));
    const detail = task.status === "failed"
      ? String(task.error || task.error_code || "请打开工程查看失败原因")
      : [task.target_label || task.project_name, statusLine(task)].filter(Boolean).join(" · ");
    if (view.detail.textContent !== detail) view.detail.textContent = detail;
    const elapsedText = "已用 " + fmtDur(elapsed(task));
    if (view.elapsedNode.textContent !== elapsedText) view.elapsedNode.textContent = elapsedText;
    const statusKey = `${task.status}:${task.kind}`;
    if (view.statusKey !== statusKey) {
      view.statusKey = statusKey;
      view.actions.replaceChildren(actionRow(task));
    }
  }

  function moneyRange(item) {
    const cost = item && item.cost;
    if (!cost) return "费用待配置";
    if (!cost.priced) return "Provider 未填单价";
    return `预计 ¥${Number(cost.est_cost_yuan || 0).toFixed(3)}–¥${Number(cost.est_cost_max_yuan || 0).toFixed(3)}`;
  }

  function sourceProjects(item) {
    const rows = Array.isArray(item.source_projects) ? item.source_projects : [];
    const host = el("div", { class: "taskdock-source-list" });
    for (const source of rows) {
      host.appendChild(el("a", {
        class: "taskdock-source",
        href: `/project.html?id=${encodeURIComponent(source.project_id)}`,
        title: "打开这个来源工程",
      }, [
        el("span", { text: source.name || source.project_id }),
        el("span", { class: "muted", text: ` · ${Number(source.sentences || 0)} 句` }),
        source.is_new ? el("span", { class: "tag candidate", text: "新" }) : null,
      ]));
    }
    return host;
  }

  async function generateOne(item, button) {
    if (!item.eligible) {
      toast(item.disabled_reason || "当前任务不可生成", "info");
      return;
    }
    if (button) button.disabled = true;
    try {
      if (item.kind === "notes") {
        await VS.createNote(item.project_id, {});
      } else if (item.kind === "profile") {
        await VS.createProfile(item.speaker_id, {});
      } else {
        throw new Error("未知待生成任务类型");
      }
      toast(`${item.kind_label}「${item.title}」已确认生成`, "ok");
      await refresh();
    } catch (err) {
      toastError(err);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function cancelOne(item, button) {
    if (button) button.disabled = true;
    try {
      await VS.cancelPendingGeneration({ keys: [item.key], all: false });
      toast(`${item.kind_label}「${item.title}」已移出待生成`, "info");
      await refresh();
    } catch (err) {
      toastError(err);
    } finally {
      if (button) button.disabled = false;
    }
  }

  function showBatchResult(results) {
    const ok = results.filter((row) => row.ok);
    const failed = results.filter((row) => !row.ok);
    const body = el("div");
    body.appendChild(el("p", {
      text: failingText(ok.length, failed.length),
    }));
    const list = el("div", { class: "taskdock-result-list" });
    for (const row of results) {
      list.appendChild(el("div", {
        class: "taskdock-result " + (row.ok ? "ok" : "failed"),
      }, [
        el("strong", { text: row.item.kind_label }),
        el("span", { text: " · " + row.item.title }),
        el("div", { class: "small muted", text: row.ok ? "已进入后台队列" : (row.message || "生成失败") }),
      ]));
    }
    body.appendChild(list);
    const d = dialog("一键生成结果", body, {
      wide: true,
      footer: [el("button", { class: "btn primary", text: "知道了", onclick: () => d.close() })],
    });
  }

  function failingText(okCount, failedCount) {
    if (!failedCount) return `已成功确认生成 ${okCount} 项。`;
    if (!okCount) return `全部 ${failedCount} 项都没有成功，请查看逐项原因后重试。`;
    return `部分失败：成功 ${okCount} 项，失败 ${failedCount} 项。成功项已在后台运行，失败项可按原因重试。`;
  }

  async function generateAll(data, button) {
    const eligible = data.items.filter((item) => item.eligible && item.cost);
    const skipped = data.items.filter((item) => !item.eligible || !item.cost);
    if (!eligible.length) {
      toast("当前没有可生成的任务；先处理 Provider 或不可生成原因", "info");
      return;
    }
    const providerText = data.provider
      ? `${data.provider.name} / ${data.provider.model}`
      : "未配置";
    const itemLines = eligible.map((item, idx) =>
      `${idx + 1}. ${item.kind_label}｜${item.title}｜${moneyRange(item)}`);
    const skipText = skipped.length
      ? `\n\n将跳过 ${skipped.length} 项：\n` + skipped.map((item) =>
        `- ${item.kind_label}｜${item.title}：${item.disabled_reason || "缺少费用信息"}`).join("\n")
      : "";
    const total = data.summary.priced
      ? `预计合计 ¥${Number(data.summary.est_cost_yuan || 0).toFixed(3)}`
        + `–¥${Number(data.summary.est_cost_max_yuan || 0).toFixed(3)}`
      : `费用无法估算：Provider 未填写单价（${Number(data.summary.unpriced || 0)} 项）`;
    const msg = `将使用 Provider：${providerText}\n${total}\n\n` + itemLines.join("\n") + skipText
      + "\n\n确认后逐项进入现有后台队列；部分失败不会隐藏成功项。";
    if (!window.confirm(msg)) return;
    if (button) button.disabled = true;
    const results = [];
    for (const item of eligible) {
      try {
        if (item.kind === "notes") await VS.createNote(item.project_id, {});
        else if (item.kind === "profile") await VS.createProfile(item.speaker_id, {});
        else throw new Error("未知待生成任务类型");
        results.push({ item, ok: true });
      } catch (err) {
        results.push({
          item,
          ok: false,
          message: err && err.message ? err.message : String(err),
        });
      }
    }
    try {
      await refresh();
      showBatchResult(results);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function cancelAll(data, button) {
    const total = Array.isArray(data.items) ? data.items.length : 0;
    if (!total) return;
    if (!window.confirm(
      `将 ${total} 项任务移出“待生成”？\n\n`
      + "不会删除已有纪要或画像，也不会产生费用；"
      + "以后有新工程或新增确认语料时，它们会自动重新出现。",
    )) return;
    if (button) button.disabled = true;
    try {
      const result = await VS.cancelPendingGeneration({ all: true, keys: [] });
      toast(`已取消 ${Number(result.cancelled || 0)} 项待生成任务`, "info");
      await refresh();
    } catch (err) {
      toastError(err);
    } finally {
      if (button) button.disabled = false;
    }
  }

  function pendingMetric(label, value) {
    return el("div", { class: "taskdock-pending-metric" }, [
      el("span", { text: label }),
      el("b", { text: value }),
    ]);
  }

  function pendingCard(item, data) {
    const disabled = !item.eligible;
    const confirm = el("button", {
      class: "btn xs primary", type: "button", text: "确认生成", disabled,
      title: disabled ? (item.disabled_reason || "当前不可生成") : "确认后进入后台队列",
    });
    confirm.addEventListener("click", () => generateOne(item, confirm));
    const cancel = el("button", {
      class: "btn xs ghost taskdock-pending-cancel", type: "button", text: "取消",
      title: "移出待生成；有新语料时会自动重新出现",
    });
    cancel.addEventListener("click", () => cancelOne(item, cancel));
    const sourceRows = Array.isArray(item.source_projects) ? item.source_projects : [];
    const corpus = item.kind === "profile"
      ? `${Number(item.seconds || 0)} 秒 · ${Number(item.sentences || 0)} 句`
      : `${Number(item.sentences || 0)} 句 · ${Number(item.chars || 0)} 字`;
    return el("section", {
      class: "taskdock-pending-card" + (disabled ? " blocked" : ""),
      "data-pending-key": item.key,
    }, [
      el("div", { class: "taskdock-pending-head" }, [
        el("span", { class: "taskdock-kind", text: item.kind === "notes" ? "记" : "人" }),
        el("div", { class: "taskdock-pending-title" }, [
          el("div", { class: "taskdock-pending-titleline" }, [
            el("strong", { text: item.title }),
            el("span", {
              class: "tag " + (disabled ? "candidate" : "auto"),
              text: disabled ? "不可生成" : "待确认",
            }),
          ]),
          el("p", { text: item.reason || "" }),
        ]),
      ]),
      el("div", { class: "taskdock-source-block" }, [
        el("div", { class: "taskdock-source-head" }, [
          el("span", { text: "来源工程" }),
          el("span", { class: "mono", text: `${sourceRows.length} 个项目` }),
        ]),
        sourceProjects(item),
      ]),
      el("div", { class: "taskdock-pending-meta" }, [
        pendingMetric("语料", corpus),
        pendingMetric("费用", moneyRange(item)),
        pendingMetric("Provider", data.provider ? data.provider.name : "未配置"),
      ]),
      item.disabled_reason ? el("div", { class: "small taskdock-disabled",
        text: item.disabled_reason }) : null,
      el("div", { class: "taskdock-pending-actions" }, [
        el("a", {
          class: "btn xs ghost",
          href: item.kind === "profile"
            ? `/speakers.html?profile=${encodeURIComponent(item.speaker_id)}`
            : `/project.html?id=${encodeURIComponent(item.project_id)}`,
          text: item.kind === "profile" ? "查看人物" : "查看工程",
        }),
        el("div", { class: "taskdock-pending-buttons" }, [cancel, confirm]),
      ]),
    ]);
  }

  function renderPending(data) {
    body.removeAttribute("data-empty-state");
    const items = Array.isArray(data.items) ? data.items : [];
    const summary = data.summary || {};
    if (!items.length) {
      body.replaceChildren(el("div", { class: "taskdock-empty" }, [
        el("div", { class: "taskdock-empty-icon", text: "✓" }),
        el("strong", { text: "没有待生成的纪要和画像" }),
        el("span", { class: "small muted",
          text: "工程完成、画像有新语料或生成失败时，会在这里等用户确认，不会自动扣费。" }),
      ]));
      return;
    }
    const eligibleCount = Number(summary.eligible || 0);
    const head = el("div", { class: "taskdock-pending-toolbar" }, [
      el("div", { class: "grow" }, [
        el("strong", { text: `待生成 · ${items.length} 项` }),
        el("div", { class: "small muted",
          text: `可生成 ${eligibleCount} 项 · ` + (summary.priced
            ? `预计 ¥${Number(summary.est_cost_yuan || 0).toFixed(3)}`
              + `–¥${Number(summary.est_cost_max_yuan || 0).toFixed(3)}`
            : `费用无法估算（${Number(summary.unpriced || 0)} 项未填单价）`)
            + ` · ${data.provider ? data.provider.name : "未配置 Provider"}` }),
      ]),
    ]);
    const generateAllButton = el("button", {
      class: "btn sm primary", type: "button", text: "一键生成全部",
      disabled: eligibleCount === 0,
    });
    generateAllButton.addEventListener("click", () => generateAll(data, generateAllButton));
    const cancelAllButton = el("button", {
      class: "btn sm ghost taskdock-pending-cancel", type: "button", text: "全部取消",
    });
    cancelAllButton.addEventListener("click", () => cancelAll(data, cancelAllButton));
    head.appendChild(el("div", { class: "taskdock-pending-toolbar-actions" }, [
      cancelAllButton,
      generateAllButton,
    ]));
    const cards = items.map((item) => pendingCard(item, data));
    body.replaceChildren(head, ...cards);
  }

  function switchTab(tab) {
    state.tab = tab === "history" || tab === "pending" ? tab : "running";
    render();
  }
  tabRunning.addEventListener("click", () => switchTab("running"));
  tabPending.addEventListener("click", () => switchTab("pending"));
  tabHistory.addEventListener("click", () => switchTab("history"));

  function renderTabs(running, history) {
    const pending = Number(state.pending && state.pending.summary
      ? state.pending.summary.total : 0);
    runningCount.textContent = String(running.length);
    historyCount.textContent = String(history.length);
    pendingCount.textContent = String(pending);
    for (const [tab, node] of [
      ["running", tabRunning], ["pending", tabPending], ["history", tabHistory],
    ]) {
      const active = state.tab === tab;
      node.classList.toggle("active", active);
      node.setAttribute("aria-selected", active ? "true" : "false");
    }
  }

  function renderEmpty(kind, history) {
    const signature = `${kind}:${history.length}`;
    if (body.dataset.emptyState === signature && body.querySelector(".taskdock-empty")) return;
    const children = kind === "running"
      ? [
          el("div", { class: "taskdock-empty-icon", text: "—" }),
          el("strong", { text: "当前没有正在执行的任务" }),
          el("span", { class: "small muted", text: "转写、翻译、纪要、画像或章节任务开始后，会在这里显示真实进度。" }),
          history.length
            ? el("button", {
                class: "btn xs ghost", type: "button",
                text: `查看最近记录 · ${history.length}`,
                onclick: () => switchTab("history"),
              })
            : null,
        ]
      : [
          el("div", { class: "taskdock-empty-icon", text: "○" }),
          el("strong", { text: "还没有最近记录" }),
          el("span", { class: "small muted", text: "任务结束、失败或取消后会保留在这里，方便按需回看。" }),
        ];
    body.replaceChildren(el("div", { class: "taskdock-empty" }, children));
    body.dataset.emptyState = signature;
  }

  function syncCards(items) {
    body.removeAttribute("data-empty-state");
    const empty = body.querySelector(".taskdock-empty");
    if (empty) empty.remove();
    const desired = items.map((task) => {
      let view = state.cardViews.get(task.id);
      if (!view) {
        view = createTaskView(task);
        state.cardViews.set(task.id, view);
      }
      paintTaskView(view, task);
      return view.root;
    });
    const wanted = new Set(desired);
    for (const node of [...body.querySelectorAll(":scope > .taskdock-card")]) {
      if (!wanted.has(node)) node.remove();
    }
    desired.forEach((node, index) => {
      const current = body.children[index];
      if (current !== node) body.insertBefore(node, current || null);
    });
  }

  function render() {
    const running = state.items.filter(isRunning);
    const history = state.items.filter((task) => !isRunning(task));
    paintButton(state.items);
    renderTabs(running, history);
    if (state.tab === "pending") {
      const data = state.pending || { items: [], summary: {}, provider: null };
      const total = Number(data.summary && data.summary.total ? data.summary.total : 0);
      summary.textContent = total
        ? `${total} 项待生成 · 只有你确认后才会调用模型计费`
        : "没有等待确认的纪要或画像";
      renderPending(data);
      return;
    }
    const visible = state.tab === "history" ? history : running;
    if (state.tab === "history") {
      summary.textContent = history.length
        ? `最近 ${history.length} 条 · 仅回看，不影响当前任务`
        : "还没有最近记录";
    } else {
      const avg = running.length
        ? Math.round(running.reduce((n, t) => n + Number(t.progress || 0), 0) / running.length * 100)
        : 0;
      summary.textContent = running.length
        ? `${running.length} 项运行中 · 平均 ${avg}%`
        : "当前没有运行中的任务";
    }
    for (const node of body.querySelectorAll(
      ":scope > .taskdock-pending-toolbar, :scope > .taskdock-pending-card",
    )) node.remove();
    if (!visible.length) renderEmpty(state.tab, history);
    else syncCards(visible);
  }

  function noteNewFailures(items) {
    const failed = items.filter((task) => task.status === "failed");
    if (state.firstSnapshot) {
      for (const task of failed) state.failuresSeen.add(task.id);
      state.firstSnapshot = false;
      return;
    }
    for (const task of failed) {
      if (state.failuresSeen.has(task.id)) continue;
      state.failuresSeen.add(task.id);
      toast(`${KIND_LABEL[task.kind] || "后台任务"}失败：${task.error || "请查看详情"}`, "error", 5200);
    }
  }

  function pruneCardViews(items) {
    const keep = new Set(items.map((task) => task.id));
    for (const [id, view] of state.cardViews) {
      if (keep.has(id)) continue;
      view.root.remove();
      state.cardViews.delete(id);
    }
  }

  async function refresh() {
    if (state.busy) return;
    state.busy = true;
    try {
      const [activeResult, pendingResult] = await Promise.allSettled([
        VS.activeTasks(),
        VS.pendingGeneration(),
      ]);
      if (activeResult.status === "fulfilled") {
        const data = activeResult.value;
        state.items = Array.isArray(data.items) ? data.items : [];
        noteNewFailures(state.items);
        pruneCardViews(state.items);
      }
      if (pendingResult.status === "fulfilled") {
        state.pending = pendingResult.value || { items: [], summary: {}, provider: null };
      }
      render();
    } catch {
      // 服务短暂不可用时保留上次内容；健康灯会独立报告服务状态。
    } finally {
      state.busy = false;
    }
  }

  render();
  refresh();
  state.timer = setInterval(refresh, POLL_MS);
  window.addEventListener("vs:tasks-changed", refresh);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });

  mounted = {
    refresh,
    open: () => setOpen(true, { resetTab: true }),
    destroy() {
      clearInterval(state.timer);
      window.removeEventListener("vs:tasks-changed", refresh);
      drawer.remove();
      button.remove();
      mounted = null;
    },
  };
  return mounted;
}
