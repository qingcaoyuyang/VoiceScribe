/**
 * promptedit.js —— 纪要提示词的大编辑器（S10）
 *
 * 为什么单独做一个弹层：设置页两栏 grid 里塞一个 3200 字的模板，等于在邮票上写文章 ——
 * 上下只有 6 行、左右被挤到 300px，用户改一版提示词要滚半天，改完还看不出整体结构。
 * 这里把它请进一个 820px 宽的弹层：等宽字体、20 行起步、可纵向拉伸、实时字数、
 * 一键「载入内置默认」当改写起点、并把内置默认原文列出来供对照。
 *
 * 三条约定：
 *   · 弹层里的 textarea 是**草稿**，点「保存并生效」才写回设置页那个控件并发 PUT ——
 *     中途关掉弹层不会偷偷改掉设置（取消就是取消）；
 *   · 内置默认原文来自 GET /api/settings/prompt-defaults（只读），不在前端复制一份常量 ——
 *     否则后端改了默认值，前端还照着老版本给人看，比不给看更坏；
 *   · 清空 = 回落内置默认（后端语义），所以「清空」按钮的文案要说清楚这件事。
 */
"use strict";

import { VS, dialog, el, toast, toastError } from "./api.js";

/** 内置提示词原文的进程内缓存：同一页面里反复打开弹层不必反复请求。 */
const DEFAULTS = { loaded: false, prompts: {}, error: "" };

async function loadDefaults() {
  if (DEFAULTS.loaded) return DEFAULTS;
  try {
    const r = await VS.promptDefaults();
    DEFAULTS.prompts = (r && r.prompts) || {};
    DEFAULTS.loaded = true;
  } catch (err) {
    // 拉不到不影响编辑：只是「对照内置默认」这一块显示不出来，如实说明即可
    DEFAULTS.error = err && err.message ? err.message : String(err);
  }
  return DEFAULTS;
}

/**
 * 打开提示词编辑器。
 *
 * @param {{key:string, title:string, hint?:string, value:string, onSave:Function}} o
 *   key     设置键（只用于标识与文案）
 *   title   弹层标题
 *   hint    一句话说明这份提示词在流程里的位置（显示在编辑器上方）
 *   value   当前生效值（空串 = 用内置默认）
 *   onSave  收下最终文本，返回 Promise<boolean>（true = 已落库并生效）
 */
export function openPromptEditor(o) {
  const ta = el("textarea", {
    class: "prompt-editor", rows: "20", spellcheck: "false",
    placeholder: "留空 = 使用内置默认模板（点下面的「载入内置默认」可以拿它当改写起点）",
  });
  ta.value = o.value || "";

  const count = el("span", { class: "small muted" });
  const stateLine = el("span", { class: "small" });
  const refresh = () => {
    const n = ta.value.trim().length;
    count.textContent = n ? n + " 字" : "（空）";
    stateLine.textContent = n
      ? "这一栏会用你写的模板"
      : "这一栏会用内置默认模板";
    stateLine.style.color = n ? "var(--accent)" : "var(--muted)";
  };
  ta.addEventListener("input", refresh);
  refresh();

  /** 聚焦并把光标/视口放回开头。
   *
   * 赋完 value 后浏览器会把光标留在文末，3000+ 字的模板一进弹层就直接甩到最后一屏，
   * 用户看到的第一眼是文末的对照表，会以为「打开的是空的 / 打开错了」。
   */
  const focusTop = () => {
    ta.focus();
    ta.selectionStart = 0;
    ta.selectionEnd = 0;
    ta.scrollTop = 0;
  };

  // ---- 内置默认对照区（默认收起，点了才展开，避免喧宾夺主）----
  const defaultsBox = el("div", { class: "prompt-default-box", hidden: true });
  const btnDefaults = el("button", {
    class: "btn xs ghost", type: "button", text: "查看内置默认",
    title: "设置页留空时真正发给大模型的那份提示词",
  });
  const paintDefaults = (D) => {
    const item = (D.prompts || {})[o.key] || {};
    if (D.error || !item.system) {
      defaultsBox.replaceChildren(el("div", { class: "xs muted",
        text: D.error ? "内置默认读取失败：" + D.error : "内置默认暂时读不到。" }));
      return;
    }
    const blocks = [
      el("div", { class: "small muted", style: { marginBottom: "6px" },
        text: "留空时发给大模型的系统提示词（只读；点「载入内置默认」可以把它复制进编辑器再改）：" }),
      el("pre", { class: "mono xs prompt-pre", text: item.system }),
    ];
    if (item.reduce_appendix) {
      // 逐字稿超过「纪要分段阈值」时会走 map-reduce，reduce 段会再追加这段 ——
      // 自定义模板也照加，所以对照时得知道它存在，否则「我明明写了完整结构」会被误解。
      blocks.push(el("div", { class: "small muted", style: { margin: "10px 0 6px" },
        text: "另外：逐字稿超过「纪要分段阈值」时会先分段取要点，再在合并成稿时自动追加下面这段要求（自定义模板也一样追加）：" }));
      blocks.push(el("pre", { class: "mono xs prompt-pre", text: item.reduce_appendix }));
    }
    defaultsBox.replaceChildren(...blocks);
  };
  btnDefaults.addEventListener("click", async () => {
    defaultsBox.hidden = !defaultsBox.hidden;
    btnDefaults.textContent = defaultsBox.hidden ? "查看内置默认" : "收起内置默认";
    if (defaultsBox.hidden || defaultsBox.childElementCount) return;
    defaultsBox.replaceChildren(el("div", { class: "xs muted pulse", text: "读取内置默认…" }));
    paintDefaults(await loadDefaults());
  });

  const btnLoad = el("button", {
    class: "btn xs ghost", type: "button", text: "载入内置默认",
    title: "把内置默认原文复制进编辑器，作为修改的起点",
  });
  btnLoad.addEventListener("click", async () => {
    const D = await loadDefaults();
    const item = (D.prompts || {})[o.key] || {};
    if (!item.system) {
      toast(D.error ? "内置默认读取失败：" + D.error : "内置默认暂时读不到", "error");
      return;
    }
    if (ta.value.trim() && !confirm("编辑器里已经有内容，用内置默认覆盖它？")) return;
    ta.value = item.system;
    refresh();
    focusTop();
  });

  const btnClear = el("button", {
    class: "btn xs ghost", type: "button", text: "清空（= 用内置默认）",
    title: "空模板不会让纪要没有要求，而是回落内置默认那一份",
  });
  btnClear.addEventListener("click", () => {
    if (ta.value.trim() && !confirm("清空这一栏？空模板 = 使用内置默认，不会让纪要失去基本要求。")) return;
    ta.value = "";
    refresh();
    focusTop();
  });

  const body = el("div", {}, [
    o.hint ? el("div", { class: "small muted", style: { marginBottom: "8px" }, text: o.hint }) : null,
    ta,
    el("div", { class: "row", style: { marginTop: "8px", gap: "6px", flexWrap: "wrap" } }, [
      stateLine, count, el("span", { class: "spacer", style: { flex: "1" } }),
      btnLoad, btnClear, btnDefaults,
    ]),
    defaultsBox,
  ]);

  const btnSave = el("button", { class: "btn primary", text: "保存并生效" });
  const d = dialog(o.title || "编辑提示词", body, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  btnSave.addEventListener("click", async () => {
    btnSave.disabled = true;
    btnSave.textContent = "保存中…";
    try {
      const okSaved = await o.onSave(ta.value);
      if (okSaved) {
        refresh();
        d.close();
      }
    } catch (err) {
      toastError(err);
    } finally {
      btnSave.disabled = false;
      btnSave.textContent = "保存并生效";
    }
  });
  setTimeout(focusTop, 60);
  return d;
}
