/**
 * taskdock.js —— 全站后台任务坞。
 *
 * 任何页面只要调用 initChrome() 就会自动挂载。所有任务（流水线、翻译、纪要、画像、
 * 复核、章节）共用 /api/tasks/active；2.5 秒轮询 + CSS 平滑推进，并保留最近任务
 * 历史，不依赖用户恰好待在「任务所属页面」或恰好在任务完成前打开任务坞。
 */
"use strict";

import { VS, el, fmtDur, toast, toastError } from "./api.js";

const POLL_MS = 2500;
const KIND_LABEL = {
  pipeline: "转写流水线",
  translation: "双语翻译",
  notes: "会议纪要",
  profile: "人物画像",
  recheck: "分离复核",
  chapters: "整理章节",
};
const KIND_ICON = {
  pipeline: "◉",
  translation: "文/A",
  notes: "记",
  profile: "人",
  recheck: "检",
  chapters: "章",
};

let mounted = null;

function targetUrl(task) {
  if (task.kind === "profile" && task.ref_id) {
    return `/speakers.html?profile=${encodeURIComponent(task.ref_id)}`;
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
  const summary = el("span", { class: "muted small", text: "暂无运行中的任务" });
  const body = el("div", { class: "taskdock-body", id: "taskdock-body" });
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
        el("div", { class: "small muted", text: "所有工程 · 运行中与最近记录" }),
      ]),
      el("span", { class: "spacer", style: { flex: "1" } }),
      count,
      close,
    ]),
    summary,
    body,
  ]);
  document.body.append(drawer);

  const state = {
    open: false,
    items: [],
    failuresSeen: new Set(),
    timer: 0,
    busy: false,
  };

  function setOpen(on) {
    state.open = !!on;
    drawer.classList.toggle("open", state.open);
    drawer.setAttribute("aria-hidden", state.open ? "false" : "true");
    button.setAttribute("aria-expanded", state.open ? "true" : "false");
    if (state.open) close.focus({ preventScroll: true });
  }
  button.addEventListener("click", () => setOpen(!state.open));
  close.addEventListener("click", () => { setOpen(false); button.focus(); });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.open) {
      setOpen(false);
      button.focus();
    }
  });

  function paintButton(items) {
    const running = items.filter((t) => t.status === "running");
    const pct = running.length
      ? Math.round(running.reduce((sum, t) => sum + Number(t.progress || 0), 0) / running.length * 100)
      : 0;
    const failed = items.filter((t) => t.status === "failed").length;
    button.querySelector(".taskdock-button-text").textContent = running.length
      ? `后台任务 ${running.length} · ${pct}%`
      : failed
        ? `后台任务 · ${failed} 项失败`
        : items.length
          ? `任务记录 · ${items.length} 项`
          : "后台任务 · 空闲";
    button.querySelector(".taskdock-meter > i").style.width = `${pct}%`;
    button.title = running.length
      ? `${running.length} 项后台任务运行中，平均 ${pct}%。点击查看阶段与详情`
      : failed
        ? `${failed} 项后台任务失败。点击查看错误与重试`
        : items.length
          ? "查看最近的后台任务记录"
          : "查看所有工程的后台任务";
    button.classList.toggle("meter-active", running.length > 0);
    button.classList.toggle("idle", items.length === 0);
    button.classList.toggle("has-failed", items.some((t) => t.status === "failed"));
    count.textContent = `${items.length} 项`;
  }

  function actionRow(task) {
    const open = el("a", {
      class: "btn xs primary", href: targetUrl(task),
      text: task.kind === "profile" ? "查看画像" : "打开工程",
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

  function taskCard(task) {
    const p = Math.max(0, Math.min(1, Number(task.progress) || 0));
    const pct = Math.round(p * 100);
    const bar = el("div", {
      class: "progress taskdock-progress",
      role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100",
      "aria-valuenow": String(pct),
    }, [el("i", { style: { width: `${pct}%` } })]);
    const kind = el("span", {
      class: "taskdock-kind", title: task.kind_label || KIND_LABEL[task.kind] || task.kind,
      text: KIND_ICON[task.kind] || "•",
    });
    const detail = task.status === "failed"
      ? String(task.error || task.error_code || "请打开工程查看失败原因")
      : [task.target_label || task.project_name, statusLine(task)].filter(Boolean).join(" · ");
    return el("section", {
      class: "taskdock-card" + (task.status === "failed" ? " failed"
        : task.status === "succeeded" ? " done"
        : task.status === "cancelled" || task.status === "interrupted" ? " stopped" : ""),
      "data-task-id": task.id,
    }, [
      el("div", { class: "taskdock-card-head" }, [
        kind,
        el("div", { class: "taskdock-card-title" }, [
          el("strong", { text: KIND_LABEL[task.kind] || task.kind_label || "后台任务" }),
          el("span", { class: "small muted", text: task.project_name || task.target_label || "" }),
        ]),
        el("span", { class: "mono taskdock-pct", text: `${pct}%` }),
      ]),
      bar,
      el("div", { class: "small taskdock-detail", text: detail }),
      el("div", { class: "taskdock-foot" }, [
        el("span", { class: "xs muted mono", text: "已用 " + fmtDur(elapsed(task)) }),
        el("span", { class: "spacer", style: { flex: "1" } }),
        actionRow(task),
      ]),
    ]);
  }

  function render() {
    const items = state.items;
    paintButton(items);
    button.classList.toggle("running", items.some((t) => t.status === "running"));
    const running = items.filter((t) => t.status === "running");
    if (!items.length) {
      summary.textContent = "还没有任务记录";
      body.replaceChildren(el("div", { class: "taskdock-empty" }, [
        el("div", { class: "taskdock-empty-icon", text: "✓" }),
        el("strong", { text: "现在没有后台任务" }),
        el("span", { class: "small muted", text: "转写、翻译、纪要、画像或章节整理开始后，会在这里持续显示真实进度并保留记录。" }),
      ]));
      return;
    }
    const avg = running.length
      ? Math.round(running.reduce((n, t) => n + Number(t.progress || 0), 0) / running.length * 100)
      : 100;
    summary.textContent = running.length
      ? `${running.length} 项运行中 · 平均 ${avg}%`
      : `最近任务 · 共 ${items.length} 项`;
    body.replaceChildren(...items.map(taskCard));
  }

  async function refresh() {
    if (state.busy) return;
    state.busy = true;
    try {
      const data = await VS.activeTasks();
      state.items = Array.isArray(data.items) ? data.items : [];
      for (const task of state.items) {
        if (task.status === "failed" && !state.failuresSeen.has(task.id)) {
          state.failuresSeen.add(task.id);
          toast(`${KIND_LABEL[task.kind] || "后台任务"}失败：${task.error || "请查看详情"}`, "error", 5200);
        }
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
    open: () => setOpen(true),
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
