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

/** 工程卡片内的迷你进度条。 */
export function miniBar(host, progress, status) {
  const p = Math.max(0, Math.min(1, Number(progress) || 0));
  const fill = el("i", { style: { width: `${Math.round(p * 100)}%` } });
  if (status === "failed") fill.style.background = "var(--bad)";
  else if (status === "succeeded" || p >= 1) fill.style.background = "var(--ok)";
  host.className = "proj-bar";
  host.replaceChildren(fill);
}
