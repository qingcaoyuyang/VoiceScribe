/**
 * glossary.js —— 术语表（热词）编辑（S1 T-102）
 *
 * 术语表就是火山 ASR 的热词：把「人名、专有名词」提前喂给云端转写，
 * 显著降低「尹总 / 颖总」这类同音错字（T-101 只开了 PATCH 白名单，这里是 UI）。
 *
 * 用多行文本框而不是逐条增删列表：真实用法是「从会议名单里一次粘 50 个」,
 * 一行一个词，增删改都是编辑文本 —— 比一张表格少一半代码，还更好用。
 */
"use strict";

import { VS, dialog, el, toast, toastError } from "./api.js";

const MAX_HOTWORDS = 200;

export function parseTerms(text) {
  const seen = new Set();
  const out = [];
  for (const raw of String(text || "").split(/[\r\n]+/)) {
    // 兼容从表格粘贴：每行取第一个字段
    const word = raw.split(",")[0].trim();
    if (!word || seen.has(word)) continue;
    seen.add(word);
    out.push(word);
  }
  return out;
}

/** @param {{pid:string, name:string, hotwords:string[], onSaved?:Function}} o */
export function openGlossaryDialog(o) {
  const ta = el("textarea", { rows: 12, style: { width: "100%" }, spellcheck: "false" });
  ta.value = (o.hotwords || []).join("\n");
  const count = el("span", { class: "small muted" });
  const refresh = () => {
    const n = parseTerms(ta.value).length;
    count.textContent = n + " / " + MAX_HOTWORDS + " 条";
    count.style.color = n > MAX_HOTWORDS ? "var(--bad)" : "";
  };
  ta.addEventListener("input", refresh);
  refresh();

  const file = el("input", { type: "file", accept: ".csv,.txt", style: { display: "none" } });
  file.addEventListener("change", async () => {
    const f = file.files && file.files[0];
    file.value = "";
    if (!f) return;
    const terms = parseTerms(await f.text());
    ta.value = parseTerms(ta.value + "\n" + terms.join("\n")).join("\n");
    refresh();
    toast("已导入 " + terms.length + " 条", "ok");
  });

  const body = el("div", {}, [
    el("div", { class: "small muted", style: { marginBottom: "6px" },
      text: "一行一个词。下次转写时随请求带给云端 ASR（也自动带上已建档人名），只影响之后的识别。" }),
    ta,
    el("div", { class: "row", style: { marginTop: "8px" } }, [
      count,
      el("span", { class: "spacer", style: { flex: "1" } }),
      el("button", { class: "btn xs ghost", type: "button", text: "导入 CSV",
        onclick: () => file.click() }),
      el("button", { class: "btn xs ghost", type: "button", text: "导出 CSV", onclick: () => {
        const blob = new Blob([parseTerms(ta.value).join("\n") + "\n"], { type: "text/csv" });
        const url = URL.createObjectURL(blob);
        const a = el("a", { href: url, download: (o.name || "terms") + "-术语表.csv" });
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 4000);
      } }),
      file,
    ]),
  ]);

  const btnSave = el("button", { class: "btn primary", text: "保存术语表" });
  const d = dialog("术语表（热词）", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  btnSave.addEventListener("click", async () => {
    const terms = parseTerms(ta.value);
    if (terms.length > MAX_HOTWORDS) {
      toast("最多 " + MAX_HOTWORDS + " 条，请先精简到 " + MAX_HOTWORDS + " 条以内", "error");
      return;
    }
    btnSave.disabled = true;
    try {
      await VS.patchProject(o.pid, { hotwords: terms });
      toast("已保存 " + terms.length + " 条术语", "ok");
      d.close();
      if (o.onSaved) await o.onSaved();
    } catch (err) {
      toastError(err);
    } finally {
      btnSave.disabled = false;
    }
  });
  setTimeout(() => ta.focus(), 60);
  return d;
}
