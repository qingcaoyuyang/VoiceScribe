/**
 * glossary.js —— 术语表（热词）编辑（S1 T-102 / v0.16.0 升级为全局表）
 *
 * 术语表就是火山 ASR 的热词：把「人名、专有名词」提前喂给云端转写，
 * 显著降低「尹总 / 颖总」这类同音错字。
 *
 * v0.16.0：从「每工程一份」升级成「**全系统一套**」（后端 repo_glossary + /api/glossary）。
 * 理由很直接：同一批人名与黑话在每个工程里都一模一样，按工程各存一份等于每开一场会
 * 重填一遍；而且两处真相会让「为什么这个工程认得『颖总』、那个认不出」变成玄学。
 * 因此这个弹窗只认后端那唯一一份表 —— 设置页与工程页打开的是同一个东西。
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

/**
 * 打开术语表编辑器。
 *
 * @param {{name?:string, onSaved?:Function, hotwords?:string[]}} o
 *   name      导出 CSV 的文件名前缀（可省，默认「术语表」）
 *   onSaved   保存成功后的回调（工程页用它 reload）
 *   hotwords  可选的初始值；**省略时从 /api/glossary 拉最新**（推荐，避免拿到陈旧快照）
 *   返回的 d 上挂了一个 ready Promise：外部想 await「弹窗内容就绪」可以等它。
 */
export function openGlossaryDialog(o) {
  const ta = el("textarea", { rows: 12, style: { width: "100%" }, spellcheck: "false" });
  const seed = Array.isArray(o.hotwords) ? o.hotwords.join("\n") : null;
  ta.value = seed || "";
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
      text: "一行一个词，全系统共用这一份：在这里改完，所有工程下次转写都会带上" +
            "（另外自动带上已建档人名），只影响之后的识别。" }),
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
  const d = dialog("术语表（热词 · 全系统共用）", body, {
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
      await VS.putGlossary(terms);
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
  // 没给初值就从后端拉一次最新（打开工程页时 S.project.hotwords 就是最新的一份，
  // 但设置页没有工程上下文，必须自己拉；两条路径最终都落到同一张表）。
  if (seed === null) {
    const load = (async () => {
      try {
        const r = await VS.glossary();
        ta.value = ((r && r.items) || []).join("\n");
        refresh();
      } catch (err) {
        toastError(err);
      }
    })();
    d.ready = load;
  }
  return d;
}
