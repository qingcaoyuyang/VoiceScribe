/**
 * progress.js —— 8 阶段进度面板 + SSE 订阅 + 剩余时间推算（T-061/T-062/T-063）
 *
 * 设计要点：
 * 1) 先拉 /progress 快照渲染首屏，再连 SSE 续传 —— 关页面再回来进度不丢（TC-063）。
 * 2) EventSource 自带 Last-Event-ID 重连；服务端终态后主动关流，收到即停订阅，
 *    不让浏览器无限重连。掉线时回落到 3s 轮询快照，保证最终一致。
 * 3) 剩余时间用「已耗时 / 全局进度」外推（《03》§3.8）。阶段③云端不回报进度，
 *    显示封顶 95% 并给出轮询次数，绝不假装完成。
 */
"use strict";

import { STAGE_LABELS, VS, el, fmtDur, subscribeEvents, toast, toastError } from "./api.js";

const TRANSCRIBE_CAP = 0.95;   // src/constants.py TRANSCRIBE_PROGRESS_CAP 同口径
const TOTAL_STAGES = 8;
const FALLBACK_POLL_MS = 4000; // SSE 之外的兜底轮询

/**
 * 建一个进度面板挂到 host。
 * onTerminal(snap|null) 在成功/失败/取消/工程消失时回调一次（详情页据此刷新逐字稿）。
 */
export function createProgressPanel(host, pid, { onTerminal } = {}) {
  let sub = null;
  let poll = null;
  let startedAt = 0;          // 服务端 task.started_at（秒）
  let startedLocal = Date.now();
  let lastSnap = null;
  let finished = false;
  let terminalFired = false;

  const box = el("div");
  const titleRow = el("div", { class: "row", style: { marginBottom: "10px" } });
  const titleText = el("strong", { text: "处理中" });
  const pctText = el("span", { class: "muted mono", text: "0%" });
  const btnRetry = el("button", { class: "btn sm", text: "从失败处续跑", style: { display: "none" } });
  const btnCancel = el("button", { class: "btn ghost sm", text: "取消" });
  titleRow.append(titleText, pctText, el("span", { style: { flex: "1" } }), btnRetry, btnCancel);

  const bar = el("div", { class: "progress" });
  const barFill = el("i");
  bar.appendChild(barFill);
  const steps = el("div", { class: "stage-steps" });
  const eta = el("div", { class: "eta" });
  const errBox = el("div", { class: "card tight", style: { marginTop: "10px", display: "none" } });
  box.append(titleRow, bar, steps, eta, errBox);
  host.replaceChildren(box);

  for (let i = 1; i <= TOTAL_STAGES; i += 1) {
    steps.appendChild(el("span", {
      class: "stage-step",
      "data-stage": String(i),
      text: `${i}. ${STAGE_LABELS[i] || `阶段${i}`}`,
    }));
  }

  const elapsedSec = () =>
    startedAt ? Math.max(0, Date.now() / 1000 - startedAt) : Math.max(0, (Date.now() - startedLocal) / 1000);

  function etaText(progress) {
    const used = elapsedSec();
    const usedTxt = used < 60 ? `${Math.round(used)} 秒` : fmtDur(used * 1000);
    if (progress <= 0.02) return `已用 ${usedTxt} · 预计剩余 计算中…`;
    const left = Math.max(0, used / progress - used);
    return `已用 ${usedTxt} · 预计剩余 ${fmtDur(left * 1000)}`;
  }

  // 阶段③的 ETA 不能用「已用/进度」反推：进度被 TRANSCRIBE_CAP 封顶后，
  // 反推出来的剩余时间会随着等待一起变大（越长越像卡死）。超过预估就换个诚实的说法。
  function transcribeEtaText(shown) {
    const used = elapsedSec();
    const usedTxt = used < 60 ? `${Math.round(used)} 秒` : fmtDur(used * 1000);
    if (shown < TRANSCRIBE_CAP) return etaText(shown);
    return `已用 ${usedTxt} · 已超出预估时长，云端仍在转写`;
  }

  function paint(v) {
    const st = Math.max(1, Math.min(TOTAL_STAGES, Number(v.stage) || 1));
    const raw = Math.max(0, Math.min(1, Number(v.progress) || 0));
    // 阶段③显示封顶：云端可能超出预估，走到 100% 却没结果比停在 95% 更让人以为卡死
    const shown = st === 3 && v.status === "running" ? Math.min(raw, TRANSCRIBE_CAP) : raw;
    barFill.style.width = `${Math.round(shown * 100)}%`;
    bar.className =
      "progress" + (v.status === "succeeded" ? " done" : v.status === "failed" ? " failed" : "");
    pctText.textContent = `${Math.round(shown * 100)}%`;

    for (const node of steps.children) {
      const n = Number(node.dataset.stage);
      node.className =
        "stage-step" + (n < st || v.status === "succeeded" ? " done" : n === st ? " active" : "");
    }

    if (v.status === "succeeded") {
      titleText.textContent = "处理完成";
      eta.textContent = `总耗时 ${fmtDur(elapsedSec() * 1000)}`;
    } else if (v.status === "failed") {
      titleText.textContent = "处理失败";
      eta.textContent = `在「${STAGE_LABELS[st] || st}」阶段中断`;
    } else if (v.status === "cancelled") {
      titleText.textContent = "已取消";
      eta.textContent = "";
    } else {
      titleText.textContent = `处理中 · ${STAGE_LABELS[st] || st}`;
      let e = st === 3 ? transcribeEtaText(shown) : etaText(shown);
      if (st === 3) {
        const polls = v.pollCount ?? 0;
        e += polls ? ` · 云端已轮询 ${polls} 次` : " · 云端转写中";
      }
      eta.textContent = e;
    }

    const failed = v.status === "failed" && v.error;
    errBox.style.display = failed ? "" : "none";
    if (failed) {
      errBox.replaceChildren(
        el("div", { class: "tag failed", text: v.errorCode || "ERROR" }),
        el("div", { class: "small", style: { marginTop: "6px" }, text: String(v.error) }),
      );
    }
    btnRetry.style.display = failed ? "" : "none";
    btnCancel.style.display = v.status === "running" || v.status === "queued" ? "" : "none";
  }

  function stopStreams() {
    if (sub) { sub.close(); sub = null; }
    if (poll) { clearInterval(poll); poll = null; }
    finished = true;
  }

  function fireTerminal() {
    if (terminalFired) return;
    terminalFired = true;
    if (onTerminal) onTerminal(lastSnap);
  }

  function viewFrom(snap, evOverride) {
    const t = (snap && snap.task) || {};
    const ev = (snap && snap.last_event) || {};
    const ev2 = evOverride || {};
    const detail = { ...(ev.detail || {}), ...(ev2.detail || {}), ...t };
    const status =
      t.status ||
      (detail.failed ? "failed" : detail.done ? "succeeded" : "running");
    return {
      stage: ev2.stage ?? t.stage ?? ev.stage ?? 1,
      progress: ev2.progress ?? t.progress ?? ev.progress ?? 0,
      status,
      error: t.error || detail.error || null,
      errorCode: t.error_code || detail.error_code || null,
      pollCount: t.poll_count ?? detail.poll_count ?? 0,
    };
  }

  async function refresh() {
    try {
      lastSnap = await VS.progress(pid);
    } catch {
      stopStreams();
      fireTerminal();
      return null;
    }
    const v = viewFrom(lastSnap);
    paint(v);
    if (["succeeded", "failed", "cancelled"].includes(v.status)) {
      stopStreams();
      fireTerminal();
    }
    return lastSnap;
  }

  function connect() {
    if (sub) sub.close();
    sub = subscribeEvents(pid, {
      onEvent: (ev) => {
        paint(viewFrom(lastSnap, ev));
      },
      onEnd: async () => {
        await refresh(); // 以服务端快照为最终事实（事件里不一定带终态 status）
      },
      onError: () => {
        // 流被关但任务未终态：回落轮询，别让面板僵死
        if (!finished && !poll) poll = setInterval(() => refresh(), 3000);
      },
    });
  }

  btnCancel.addEventListener("click", async () => {
    const tid = lastSnap?.task?.id;
    if (!tid) return;
    try {
      // 后端对已终态的任务会回 cancelled=false（没什么可取消的，别报「已请求」）
      const d = await VS.cancelTask(tid);
      toast(d && d.cancelled === false ? "任务已经结束了，无需取消" : "已请求取消", "info");
      await refresh();
    } catch (err) { toastError(err); }
  });

  btnRetry.addEventListener("click", async () => {
    const tid = lastSnap?.task?.id;
    if (!tid) return;
    try {
      await VS.retryTask(tid);
      finished = false;
      terminalFired = false;
      startedAt = 0;
      startedLocal = Date.now();
      connect();
      poll = poll || setInterval(() => { if (!finished) refresh(); }, FALLBACK_POLL_MS);
      await refresh();
      toast("已重新入队，会从失败阶段继续（不会重复付费）", "ok");
    } catch (err) { toastError(err); }
  });

  async function start() {
    const snap = await refresh();
    const st = snap?.task?.status;
    const live = snap && (!st || st === "running" || st === "queued");
    if (live) {
      connect();
      if (!poll) poll = setInterval(() => { if (!finished) refresh(); }, FALLBACK_POLL_MS);
    }
    return snap;
  }

  return {
    start,
    refresh,
    destroy() { stopStreams(); host.replaceChildren(); },
    get snapshot() { return lastSnap; },
  };
}

const JOB_META = {
  translation: {
    title: "双语翻译",
    running: "正在逐句翻译",
    done: "译文已就绪",
    failed: "翻译未完成",
    cancellable: false,
  },
  notes: {
    title: "会议纪要",
    running: "正在整理逐字稿",
    done: "纪要已生成",
    failed: "纪要生成失败",
    cancellable: true,
  },
  profile: {
    title: "人物画像",
    running: "正在汇总跨工程语料",
    done: "画像已更新",
    failed: "画像生成失败",
    cancellable: true,
  },
  recheck: {
    title: "分离复核",
    running: "正在比对声纹",
    done: "复核完成",
    failed: "复核失败",
    cancellable: true,
  },
  chapters: {
    title: "整理章节",
    running: "正在理解整篇会议",
    done: "章节已整理",
    failed: "章节整理失败",
    cancellable: true,
  },
};

const JOB_STAGE_KIND = {
  101: "notes",
  102: "recheck",
  103: "profile",
  104: "translation",
  105: "chapters",
};

function jobKindOf(task) {
  return task.kind || JOB_STAGE_KIND[Number(task.stage)] || "";
}

function jobDetailText(kind, detail) {
  const d = detail || {};
  if (kind === "translation") {
    const done = Number(d.sentences_done);
    const total = Number(d.sentences_total);
    if (Number.isFinite(done) && Number.isFinite(total) && total > 0) {
      const extra = Number(d.failed || 0) ? ` · 失败 ${Number(d.failed)} 句` : "";
      return `${done} / ${total} 句${extra}`;
    }
    return "按已完成的句子数计算进度";
  }
  if (kind === "notes") {
    if (d.stage === "map") return `整理分段 ${d.part || "?"} / ${d.total || "?"}`;
    if (d.stage === "reduce") return "合并分段并生成成稿";
    if (d.stage === "retry") return "模型输出不合格，正在自动重试";
    if (d.stage === "call") return "正在生成详细与简洁两版";
  }
  if (kind === "profile") {
    if (d.stage === "map") return `整理语料 ${d.part || "?"} / ${d.total || "?"}`;
    if (d.stage === "reduce") return "合并跨工程语料";
    if (d.stage === "retry") return "模型输出不合格，正在自动重试";
  }
  if (kind === "recheck") return "逐句比对组内声纹，不改动任何结论";
  if (kind === "chapters") {
    if (d.stage === "prepare") return `通读 ${d.sentences || "?"} 句，规划章节结构`;
    if (d.stage === "map") return `理解分段 ${d.part || "?"} / ${d.total || "?"}`;
    if (d.stage === "map_done") return `分段 ${d.part || "?"} / ${d.total || "?"} 已归纳`;
    if (d.stage === "reduce") return "全篇归纳阶段与议题边界";
    if (d.stage === "retry") return "结构校验未通过，正在自动重答";
    if (d.stage === "save") return `已生成 ${d.chapters || 0} 个章节`;
  }
  return "后台任务正在运行";
}

/**
 * 通用作业进度栈。
 *
 * 进度目标值只来自服务端（tasks.progress / SSE），前端只用 requestAnimationFrame
 * 平滑逼近，绝不自行递增。翻译任务不会渲染取消按钮；成功到 100% 后短暂停留、
 * 自动消失并回调一次刷新钩子。
 */
export function createJobStack(
  host,
  pid,
  { kinds = ["translation", "notes"], taskId = "", onComplete } = {},
) {
  let closed = false;
  let sub = null;
  let poll = null;
  const allowed = new Set(kinds);
  const cards = new Map();

  function syncHost() {
    host.classList.toggle("hidden", cards.size === 0);
    host.setAttribute("aria-live", "polite");
  }

  function removeCard(state) {
    if (state.removed) return;
    state.removed = true;
    if (state.raf) cancelAnimationFrame(state.raf);
    if (state.hideTimer) clearTimeout(state.hideTimer);
    cards.delete(state.task.id);
    state.box.remove();
    syncHost();
  }

  function buildCard(task) {
    const kind = jobKindOf(task);
    const meta = JOB_META[kind];
    const box = el("section", { class: "card tight job-card", "data-task-id": task.id });
    const title = el("strong", { text: meta.title });
    const statusText = el("span", { class: "small muted", text: meta.running });
    const pct = el("span", { class: "mono job-pct", text: "0%" });
    const bar = el("div", {
      class: "progress job-progress",
      role: "progressbar",
      "aria-valuemin": "0",
      "aria-valuemax": "100",
      "aria-valuenow": "0",
    });
    const fill = el("i");
    bar.appendChild(fill);
    const detail = el("div", { class: "small muted job-detail", text: "读取任务进度…" });
    const err = el("div", { class: "job-error", style: { display: "none" } });
    const btnRetry = el("button", { class: "btn sm", type: "button",
      text: "重试未完成项", style: { display: "none" } });
    const btnCancel = el("button", { class: "btn ghost sm", type: "button", text: "取消" });
    btnCancel.style.display = meta.cancellable ? "" : "none";
    const actions = el("div", { class: "row job-actions" }, [
      el("span", { style: { flex: "1" } }), btnRetry, btnCancel,
    ]);
    box.append(
      el("div", { class: "row job-head" }, [
        title, statusText, el("span", { style: { flex: "1" } }), pct,
      ]),
      bar,
      detail,
      err,
      actions,
    );
    host.appendChild(box);
    syncHost();

    const state = {
      task: { ...task, kind },
      detail: {},
      target: Math.max(0, Math.min(1, Number(task.progress) || 0)),
      shown: Math.max(0, Math.min(1, Number(task.progress) || 0)),
      status: task.status || "running",
      executionState: task.execution_state || "running",
      box, title, statusText, pct, bar, fill, detail, err, actions,
      btnRetry, btnCancel,
      raf: 0,
      hideTimer: 0,
      terminalHandled: false,
      removed: false,
    };

    function renderNumbers() {
      const p100 = Math.min(100, Math.max(0, state.shown * 100));
      fill.style.width = `${p100.toFixed(1)}%`;
      pct.textContent = `${Math.round(p100)}%`;
      bar.setAttribute("aria-valuenow", String(Math.round(p100)));
    }

    function animate() {
      if (closed || state.removed) return;
      state.raf = 0;
      const delta = state.target - state.shown;
      if (Math.abs(delta) < 0.0005) state.shown = state.target;
      else state.shown += delta * 0.18;
      renderNumbers();
      if (state.shown !== state.target) {
        state.raf = requestAnimationFrame(animate);
        return;
      }
      if (state.status === "succeeded" && state.target >= 0.999 && !state.terminalHandled) {
        state.terminalHandled = true;
        state.hideTimer = setTimeout(() => {
          if (closed || state.removed) return;
          state.box.classList.add("job-finish");
          state.hideTimer = setTimeout(() => {
            removeCard(state);
            if (onComplete) onComplete(kind, state.task);
          }, 360);
        }, 900);
      }
    }

    function setTarget(value) {
      const next = Math.max(0, Math.min(1, Number(value) || 0));
      state.target = Math.max(state.shown, next);
      if (!state.raf) state.raf = requestAnimationFrame(animate);
    }

    function renderStatus() {
      const succeeded = state.status === "succeeded";
      const failed = state.status === "failed";
      const cancelled = state.status === "cancelled";
      box.classList.toggle("failed", failed);
      box.classList.toggle("done", succeeded);
      btnRetry.style.display = failed ? "" : "none";
      btnCancel.style.display = meta.cancellable && state.status === "running" ? "" : "none";
      actions.style.display = failed || (meta.cancellable && state.status === "running")
        ? "" : "none";
      err.style.display = failed && state.task.error ? "" : "none";
      if (failed && state.task.error) {
        err.replaceChildren(
          el("span", { class: "tag failed", text: state.task.error_code || "FAILED" }),
          el("span", { class: "small", text: String(state.task.error) }),
        );
      }
      if (failed) statusText.textContent = meta.failed;
      else if (cancelled) statusText.textContent = "已取消";
      else if (succeeded) statusText.textContent = meta.done;
      else if (state.executionState === "queued") statusText.textContent = "排队中";
      else statusText.textContent = meta.running;
      detail.textContent = jobDetailText(kind, state.detail);
    }

    function update(taskUpdate, eventDetail = {}) {
      const merged = { ...state.task, ...(taskUpdate || {}) };
      state.task = { ...merged, kind };
      state.detail = { ...state.detail, ...(eventDetail || {}) };
      state.executionState = merged.execution_state || state.executionState;
      const rawStatus = merged.status || state.status;
      if (rawStatus === "succeeded") state.status = "succeeded";
      else if (rawStatus === "failed" || eventDetail.failed) state.status = "failed";
      else if (rawStatus === "cancelled") state.status = "cancelled";
      else state.status = "running";
      if (eventDetail.message && !state.task.error) {
        state.task.error = String(eventDetail.message);
        state.task.error_code = eventDetail.error_code || state.task.error_code;
      }
      const progress = eventDetail.ratio ?? merged.progress;
      if (progress !== undefined && progress !== null) setTarget(progress);
      if (state.status === "succeeded") setTarget(1);
      renderStatus();
    }

    state.update = update;

    btnCancel.addEventListener("click", async () => {
      const id = state.task.id;
      if (!id) return;
      btnCancel.disabled = true;
      try {
        const r = await VS.cancelTask(id);
        toast(r && r.cancelled === false
          ? (r.reason || "任务已经结束或不可取消")
          : "已请求取消", "info");
        await refresh();
      } catch (error) {
        toastError(error);
      } finally {
        btnCancel.disabled = false;
      }
    });

    btnRetry.addEventListener("click", async () => {
      const id = state.task.id;
      if (!id) return;
      btnRetry.disabled = true;
      try {
        await VS.retryTask(id);
        toast("已重新入队，只补未完成的部分", "ok");
        removeCard(state);
        await refresh();
      } catch (error) {
        toastError(error);
      } finally {
        btnRetry.disabled = false;
      }
    });

    renderStatus();
    renderNumbers();
    if (state.status === "succeeded") setTarget(1);
    return state;
  }

  function upsert(task, detail = {}, { fromEvent = false } = {}) {
    if (!task || !task.id) return null;
    const kind = jobKindOf(task);
    if (!allowed.has(kind)) return null;
    if (taskId && task.id !== taskId) return null;
    let state = cards.get(task.id);
    if (task.status === "cancelled") {
      if (state) removeCard(state);
      return null;
    }
    if (!state) {
      if (task.status === "succeeded" && !fromEvent) return null;
      state = buildCard(task);
    }
    state.update(task, detail);
    return state;
  }

  async function refresh() {
    try {
      if (taskId) {
        const task = await VS.task(taskId);
        const kind = jobKindOf(task);
        if (!allowed.has(kind)) return;
        for (const [id, state] of cards) {
          if (state.task.kind === kind && id !== task.id) removeCard(state);
        }
        upsert(task);
        return;
      }
      const snap = await VS.progress(pid);
      const jobs = (snap && snap.jobs) || {};
      for (const kind of allowed) {
        const task = jobs[kind];
        if (!task) continue;
        for (const [id, state] of cards) {
          if (state.task.kind === kind && id !== task.id) removeCard(state);
        }
        const detail = snap.last_event
          && String(snap.last_event.task_id) === String(task.id)
          ? (snap.last_event.detail || {})
          : {};
        upsert(task, detail);
      }
    } catch {
      // 快照失败不关闭现有卡片：SSE 仍可能补上后续状态。
    }
  }

  function connect() {
    if (closed) return;
    if (sub) sub.close();
    sub = subscribeEvents(pid, {
      onEvent: (event) => {
        if (taskId && String(event.task_id) !== String(taskId)) return;
        const kind = JOB_STAGE_KIND[Number(event.stage)];
        if (!allowed.has(kind)) return;
        let state = cards.get(event.task_id);
        if (!state) {
          const terminal = Boolean(event.detail && (event.detail.done || event.detail.failed));
          state = upsert({
            id: event.task_id,
            project_id: pid,
            kind,
            stage: event.stage,
            stage_label: event.stage_label,
            progress: event.progress,
            status: event.detail && event.detail.failed ? "failed" : terminal ? "succeeded" : "running",
            execution_state: "running",
            error: event.detail && event.detail.message,
            error_code: event.detail && event.detail.error_code,
          }, event.detail || {}, { fromEvent: true });
        } else {
          const terminal = Boolean(event.detail && (event.detail.done || event.detail.failed));
          state.update({
            ...state.task,
            progress: event.progress,
            status: event.detail && event.detail.failed
              ? "failed"
              : terminal ? "succeeded" : state.task.status,
            error: event.detail && event.detail.message ? event.detail.message : state.task.error,
            error_code: event.detail && event.detail.error_code
              ? event.detail.error_code : state.task.error_code,
          }, event.detail || {});
        }
      },
      onEnd: () => { refresh(); },
      onError: () => {
        if (!closed && !poll) poll = setInterval(refresh, 3000);
      },
    });
  }

  async function start() {
    syncHost();
    await refresh();
    if (closed) return;
    connect();
    poll = setInterval(refresh, 4000);
  }

  return {
    start,
    refresh,
    destroy() {
      closed = true;
      if (sub) sub.close();
      if (poll) clearInterval(poll);
      for (const state of [...cards.values()]) removeCard(state);
      host.replaceChildren();
    },
  };
}

/** 工程卡片内的迷你进度条。 */
export function miniBar(host, progress, status) {
  const p = Math.max(0, Math.min(1, Number(progress) || 0));
  const fill = el("i", { style: { width: `${Math.round(p * 100)}%` } });
  if (status === "failed") fill.style.background = "var(--bad)";
  else if (status === "succeeded" || p >= 1) fill.style.background = "var(--ok)";
  host.className = "proj-bar";
  host.replaceChildren(fill);
}
