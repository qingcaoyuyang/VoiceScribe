/**
 * undo.js —— 30 步撤销 / 重做（S1 T-103）
 *
 * 后端是唯一事实源：撤销 = 把旧值写回 `POST /utterances/restore`，重做 = 写回新值。
 * 前端不做快照回滚（那种「先在内存里改回来」的快路径会和库状态漂移，刷新就打脸）。
 *
 * 只接管四类会改「认名结果」的操作：批量替换、整组重认、单句改派、合并与拆分。
 * 用法：`const u = createUndo({...})`，每个动作包一层 `await u.capture(label, uids, fields, fn)`。
 */
"use strict";

import { VS, toast, toastError } from "./api.js";

const MAX = 30;
const EDITABLE = /^(INPUT|TEXTAREA|SELECT)$/;

export function createUndo({ pid, getUtterances, onApplied, onStepApplied }) {
  let past = [];    // 已执行（末尾最新）
  let future = [];  // 已撤销、可重做
  let busy = false;
  let lastAction = null;   // 最近一次 capture 的动作名与涉及编号（撤销时用来定位，见 step）

  /** 从当前已加载的逐字稿里抓指定 uid 的指定列；uid 已消失（如合并后被改写）则跳过。 */
  function snap(uids, fields) {
    const byId = new Map((getUtterances() || []).map((u) => [u.id, u]));
    const out = [];
    for (const uid of uids) {
      const u = byId.get(uid);
      if (!u) continue;
      const item = { uid };
      for (const f of fields) item[f] = u[f] === undefined ? null : u[f];
      out.push(item);
    }
    return out;
  }

  async function write(items) {
    // 只有 uid 的条目后端会当「无字段」跳过，但仍然白跑一次请求 → 先过滤
    const real = items.filter((x) => Object.keys(x).length > 1);
    if (real.length) await VS.restoreUtterances(pid, real);
  }

  /**
   * 执行一个可撤销的动作。
   * @param {string} label 展示名（如「批量替换」）
   * @param {string[]} uids 涉及的句子
   * @param {string[]} fields 需要记进快照的列（只列该动作真会改的列，别多带）
   * @param {() => Promise<any>} fn 真正的动作
   */
  async function capture(label, uids, fields, fn) {
    const before = snap(uids, fields);
    const result = await fn();
    if (onApplied) await onApplied();
    const after = snap(uids, fields);
    const changed = before.length && after.length &&
      JSON.stringify(before) !== JSON.stringify(after);
    if (changed) {
      // v0.16.10：把「撤销认名」这个动作名与它涉及的编号一起记进条目。
      // 用户按 Cmd+Z 撤销的正是这个动作；撤销后那批句子会回到「说话人 N」，
      // step() 靠这两个字段把面板定位到恢复出来的那张卡（参数是通用的，写库动作都能用）。
      lastAction = { action: (result && result.action) || null,
        raws: [...new Set(before.map((b) => b.speaker_raw).filter((v) => v !== null && v !== undefined))] };
      past.push({ label, before, after, ...lastAction });
      if (past.length > MAX) past.shift();
      future = [];
    }
    return result;
  }

  async function step(from, to, verb) {
    if (busy || !from.length) {
      if (!from.length) toast("没有可" + verb + "的操作", "info", 1600);
      return;
    }
    busy = true;
    const entry = from.pop();
    try {
      await write(entry[to === "redo" ? "after" : "before"]);
      if (onApplied) await onApplied();
      // v0.16.10：撤销「撤销认名」之后，这批句子又回到「说话人 N」—— 让页面把那张卡
      // 送到眼前（onStepApplied = reveal）。之前只有点弹窗按钮那条路径会定位，
      // 用户改用 Cmd+Z 撤销时，卡片恢复了却还停在原地，等于「又找不到了」。
      if (onStepApplied) onStepApplied(entry);
      (to === "redo" ? future : past).push(entry);
      toast("已" + verb + "：" + entry.label, "ok", 2000);
    } catch (err) {
      from.push(entry);
      toastError(err);
    } finally {
      busy = false;
    }
  }

  const undo = () => step(past, "undo", "撤销");
  const redo = () => step(future, "redo", "重做");

  function onKey(e) {
    const t = e.target;
    if (t && (EDITABLE.test(t.tagName) || t.isContentEditable)) return;
    if (!(e.metaKey || e.ctrlKey) || String(e.key).toLowerCase() !== "z") return;
    e.preventDefault();
    if (e.shiftKey) redo();
    else undo();
  }

  document.addEventListener("keydown", onKey);

  return {
    capture,
    undo,
    redo,
    get canUndo() { return past.length > 0; },
    get canRedo() { return future.length > 0; },
    destroy() { document.removeEventListener("keydown", onKey); },
  };
}
