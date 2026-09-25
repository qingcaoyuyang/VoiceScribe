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

import { VS, dialog, el, fmtClock, fmtDate, fmtDur, initChrome, toast, toastError,
         costVisible } from "./api.js";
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
  const btnProfile = el("button", { class: "btn xs ghost", text: "🧠 人物画像" });
  btnProfile.addEventListener("click", () => openProfileDialog(s));
  acts.appendChild(btnProfile);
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

// ---------------- 人物画像（S7-new T-186）：人格/性格分析 + 金句沉淀 ----------------

/** MBTI 四轴的展示口径（与 src/profile/prompts.py 的 AXES 同口径）。 */
const AXES = [
  { key: "EI", a: "E", b: "I", aLabel: "外向 E", bLabel: "内向 I" },
  { key: "SN", a: "S", b: "N", aLabel: "实感 S", bLabel: "直觉 N" },
  { key: "TF", a: "T", b: "F", aLabel: "思考 T", bLabel: "情感 F" },
  { key: "JP", a: "J", b: "P", aLabel: "判断 J", bLabel: "知觉 P" },
];
const PROFILE_STATUS = { none: "未生成", pending: "排队中", running: "生成中",
                         ok: "已生成", failed: "生成失败" };
const CONF_LABEL = { low: "低", medium: "中", high: "高" };
const BASIS_FALLBACK = "性格与风格依据发言文本推断，非临床诊断；语速、音色等声学线索不参与判断。";
/** 画像作业的调用用途标签（与 settings.js / project.js 的「AI 交互记录」同口径）。 */
const PROFILE_CALL_LABEL = {
  connectivity_test: "连通测试",
  profile_map: "画像·分段取素材", profile_reduce: "画像·合并成稿",
  profile_final: "画像·一次成稿",
};

/** 由四轴百分比推类型字母（与后端一致：持平记「?」，绝不编造）。 */
function mbtiLetters(mbti) {
  let s = "";
  for (const ax of AXES) {
    const p = mbti && mbti[ax.key];
    if (!p || p[ax.a] === p[ax.b]) s += "?";
    else s += p[ax.a] > p[ax.b] ? ax.a : ax.b;
  }
  return s;
}

async function detail(sid) {
  return await VS.speaker(sid);
}

// ---------------- 试听 ----------------

/**
 * 一个人的人物画像弹窗（S7-new）：
 *   本地统计（¥0、可核对）→ 大模型归纳（性格/风格/价值观/金句/观点时间线）→ 金句可点回听。
 * 每次「生成画像」新增一版：已沉淀的金句累积保留，md 同时存进 data/profiles/。
 */
function openProfileDialog(s) {
  const host = el("div", {}, [el("div", { class: "small muted pulse", text: "读取中…" })]);
  const status = el("div", { class: "small muted", style: { marginTop: "8px" } });
  const modelSel = el("select", { hidden: true,
    title: "这次生成用哪个模型；默认 = 设置里带「默认」标签的那个" });
  const body = el("div", {}, [
    el("p", { class: "small muted",
      text: "画像 = 本地统计（免费、可核对）+ 大模型对这个人发言文本的归纳。" +
            "金句是原文逐字摘录，点「回听」就能听到当时那句话。每次重新生成都会新增一版，" +
            "已沉淀的金句会保留下来 —— 越攒越多。" }),
    host, status,
  ]);
  const btnGen = el("button", { class: "btn primary", text: "生成画像" });
  const btnMd = el("button", { class: "btn ghost", text: "下载 md", hidden: true });
  const btnCalls = el("button", { class: "btn ghost", text: "AI 交互记录", hidden: true });
  const d = dialog(s.name + " · 人物画像", body, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() }),
             btnCalls, btnMd, modelSel, btnGen],
  });

  let audio = null;        // 金句回听：同一时刻只播一条
  let view = null;         // 最近一次读到的画像视图
  let busy = false;

  const stopAudio = () => {
    if (audio) { try { audio.pause(); } catch { /* noop */ } audio = null; }
    for (const b of host.querySelectorAll("button.playing")) {
      b.classList.remove("playing");
      b.textContent = "▶ 回听";
    }
  };
  const mo = new MutationObserver(() => {
    if (!document.body.contains(d.root)) { mo.disconnect(); stopAudio(); }
  });
  mo.observe(document.body, { childList: true });

  const head = (t) => el("div", { class: "small",
    style: { fontWeight: "600", margin: "12px 0 4px" }, text: t });
  const hint = (t, cls = "small muted") => el("div", { class: cls, text: t });

  /** 模型下拉：默认项 + 每个启用的 Provider；拉不到就藏起来（生成仍走默认 Provider）。 */
  const loadModelOptions = async () => {
    try {
      const r = await VS.providers();
      const items = (r.items || []).filter((p) => p.enabled !== false);
      if (!items.length) { modelSel.hidden = true; return; }
      const def = items.find((p) => p.is_default) || items[0];
      modelSel.replaceChildren(
        el("option", { value: "", text: "默认模型（" + def.name + " · " + def.model + "）" }),
        ...items.map((p) => el("option", { value: p.id, text: p.name + " · " + p.model })),
      );
      modelSel.hidden = false;
    } catch { modelSel.hidden = true; }
  };

  /** 一次调用一份原文：与工程页「交互过程」同一份呈现（含失败的那次）。 */
  const pre = (label, text) => el("div", { style: { marginBottom: "8px" } }, [
    el("div", { class: "small muted", text: label }),
    el("pre", { class: "mono xs", style: { whiteSpace: "pre-wrap", maxHeight: "30vh",
      overflow: "auto", background: "var(--bg-soft, #f6f8fa)", padding: "8px",
      borderRadius: "6px", margin: "4px 0 0" }, text: text || "(空)" }),
  ]);

  const openCalls = async (ids) => {
    const box = el("div", {}, [hint("读取中…", "small muted pulse")]);
    const dd = dialog(s.name + " · AI 交互记录", box, { wide: true,
      footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => dd.close() })] });
    try {
      const blocks = [];
      for (let i = 0; i < ids.length; i++) {
        const c = await VS.llmCall(ids[i]);
        const msgs = (c.request && c.request.messages) || [];
        blocks.push(el("div", { class: "card tight", style: { marginBottom: "10px" } }, [
          el("div", { class: "small", text: "第 " + (i + 1) + "/" + ids.length + " 次调用 · " +
            (PROFILE_CALL_LABEL[c.purpose] || c.purpose) + " · " + c.model +
            " · 延迟 " + (c.latency_ms ?? "-") + " ms · token " + (c.total_tokens ?? "-") }),
          ...msgs.map((m) => pre(String(m.role || "message"), m.content)),
          c.status !== "ok" ? pre("错误", c.error || "(无)") : null,
          pre("模型回复", c.response_text),
        ].filter(Boolean)));
      }
      box.replaceChildren(...blocks);
    } catch (err) {
      box.replaceChildren(hint("读取失败", "small"));
      toastError(err);
    }
  };

  /** 本地统计：免费、确定、可解释 —— 也是核对大模型有没有胡说八道的锚点。 */
  const statsBlock = (stats) => {
    const box = el("div", {}, [el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap" } }, [
      el("span", { text: "发言 " + (stats.utterances || 0) + " 句" }),
      el("span", { text: "累计 " + fmtDur((stats.seconds || 0) * 1000) }),
      el("span", { text: "语速 " + (stats.wpm || 0) + " 字/分" }),
      el("span", { text: "覆盖 " + (stats.projects || 0) + " 个工程" }),
    ])]);
    const measure = [];
    if (stats.word_share != null) measure.push("话语占比 " + Math.round(Number(stats.word_share) * 100) + "%");
    if (stats.interrupts != null) measure.push("抢话 " + stats.interrupts + " 次");
    if (stats.interrupted_by != null) measure.push("被打断 " + stats.interrupted_by + " 次");
    if (measure.length) {
      box.appendChild(el("div", { class: "xs muted", style: { marginTop: "2px" },
        text: "客观测量值（仅作参考，不参与人格推断）：" + measure.join(" · ") }));
    }
    return box;
  };

  /** 四轴百分比条 + 「✎ 纠正」折叠区（纠正只改显示，不覆盖 AI 原稿）。 */
  const mbtiBlock = (mbti, style, sid) => {
    const box = el("div", {});
    box.appendChild(el("div", { class: "row", style: { gap: "6px", alignItems: "baseline" } }, [
      el("strong", { text: "类型倾向 " + (mbti.type || mbtiLetters(mbti)) }),
      el("span", { class: "tag",
        text: "置信度 " + (CONF_LABEL[mbti.confidence] || mbti.confidence || "低") }),
      mbti.overridden ? el("span", { class: "tag auto", text: "已按你的纠正显示" }) : null,
    ].filter(Boolean)));
    for (const ax of AXES) {
      const p = mbti[ax.key] || {};
      const pa = Number(p[ax.a] || 0);
      const pb = Number(p[ax.b] || 0);
      box.appendChild(el("div", { class: "row",
        style: { gap: "8px", marginTop: "5px", alignItems: "center" } }, [
        el("span", { class: "small mono", style: { minWidth: "92px" },
          text: pa + "% " + ax.a + " ／ " + pb + "% " + ax.b }),
        el("div", { class: "grow", style: { display: "flex", height: "8px",
          borderRadius: "4px", overflow: "hidden", background: "var(--line, #e5e7eb)" } }, [
          el("i", { style: { width: pa + "%", height: "100%", background: "#3b82f6" } }),
          el("i", { style: { width: pb + "%", height: "100%", background: "#cbd5e1" } }),
        ]),
      ]));
    }
    if (mbti.basis) box.appendChild(el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "依据：" + mbti.basis }));

    const rows = AXES.map((ax) => {
      const p = mbti[ax.key] || {};
      const rng = el("input", { type: "range", min: "0", max: "100", step: "1",
        value: String(Number(p[ax.a] ?? 50)) });
      const lab = el("span", { class: "small mono", style: { minWidth: "170px" } });
      const paint = () => {
        const a = Number(rng.value);
        lab.textContent = ax.aLabel + " " + a + "% ／ " + ax.bLabel + " " + (100 - a) + "%";
      };
      paint();
      rng.addEventListener("input", paint);
      return { ax, rng, node: el("div", { class: "row",
        style: { gap: "8px", alignItems: "center", marginTop: "5px" } }, [
        el("span", { class: "small mono", style: { minWidth: "34px" }, text: ax.key }), rng, lab,
      ]) };
    });
    const sum = el("textarea", { rows: "3",
      placeholder: "想改「性格概述」就写在这里；留空表示不改" });
    sum.value = style && style.summary ? String(style.summary) : "";
    const btnSave = el("button", { class: "btn sm primary", text: "保存纠正" });
    const btnReset = el("button", { class: "btn sm ghost", text: "恢复 AI 原值" });
    btnSave.addEventListener("click", async () => {
      const out = {};
      for (const r of rows) {
        const a = Number(r.rng.value);
        out[r.ax.key] = { [r.ax.a]: a, [r.ax.b]: 100 - a };
      }
      out.type = AXES.map((ax) => {
        const p2 = out[ax.key];
        return p2[ax.a] === p2[ax.b] ? "?" : (p2[ax.a] > p2[ax.b] ? ax.a : ax.b);
      }).join("");
      btnSave.disabled = true;
      try {
        const patch = { mbti: out };
        const txt = sum.value.trim();
        if (txt) patch.summary = txt;
        await VS.patchProfile(sid, patch);
        toast("已保存纠正（重跑画像不会覆盖）", "ok");
        await refresh(true);
      } catch (err) {
        toastError(err);
      } finally { btnSave.disabled = false; }
    });
    btnReset.addEventListener("click", async () => {
      btnReset.disabled = true;
      try {
        await VS.patchProfile(sid, { reset: true });
        toast("已恢复 AI 原值", "ok");
        await refresh(true);
      } catch (err) {
        toastError(err);
      } finally { btnReset.disabled = false; }
    });
    box.appendChild(el("details", { style: { marginTop: "10px" } }, [
      el("summary", { class: "small muted",
        text: "✎ 纠正 AI 的判断（只改显示，不覆盖 AI 原稿）" }),
      el("div", { class: "xs muted", style: { margin: "6px 0" },
        text: "拖到你认为合适的比例即可。MBTI 只是文本推断，你比模型更了解这个人。" }),
      ...rows.map((r) => r.node),
      el("label", { class: "field", style: { marginTop: "8px" } },
        [el("span", { text: "性格概述" }), sum]),
      el("div", { class: "row", style: { gap: "6px", marginTop: "8px" } }, [btnSave, btnReset]),
    ]));
    return box;
  };

  /** 金句沉淀：原文逐字摘录 + 可点回听的出处（refs 不随重新编号失效）。 */
  const quotesBlock = (quotes, names) => {
    const box = el("div", {});
    for (const q of quotes) {
      const refs = Array.isArray(q.refs) ? q.refs : [];
      const refNodes = [];
      for (const r of refs) {
        const pid = String(r.project_id || "");
        const btn = el("button", { class: "btn xs ghost", type: "button", text: "▶ 回听" });
        btn.addEventListener("click", () => {
          if (audio && btn.classList.contains("playing")) { stopAudio(); return; }
          stopAudio();
          const a2 = new Audio(VS.segmentUrl(pid, Number(r.start_ms) || 0, Number(r.end_ms) || 0));
          audio = a2;
          a2.addEventListener("ended", stopAudio);
          a2.addEventListener("error", () => {
            toast("片段不可用（来源工程可能已删除）", "error");
            stopAudio();
          });
          a2.play().then(() => {
            btn.classList.add("playing");
            btn.textContent = "⏸ 停";
          }).catch((err) => toastError(err));
        });
        refNodes.push(el("span", { class: "row", style: { gap: "4px", alignItems: "center" } }, [
          btn,
          el("a", { class: "xs muted", href: "/project.html?id=" + encodeURIComponent(pid),
            title: "回到这段话所在的工程",
            text: (names[pid] || pid.slice(0, 8)) + " · " + (r.clock || fmtClock(r.start_ms)) +
                  " · 第 " + r.seq + " 句" }),
        ]));
      }
      if (!refNodes.length) {
        refNodes.push(el("span", { class: "xs muted", text: "出处已失效（原语料已删或已改写）" }));
      }
      box.appendChild(el("div", { class: "card tight", style: { marginTop: "6px" } }, [
        el("div", { style: { fontSize: "14px", lineHeight: "1.7" }, text: "「" + q.text + "」" }),
        q.why ? el("div", { class: "small muted", style: { marginTop: "2px" },
          text: "—— " + q.why }) : null,
        el("div", { class: "row", style: { gap: "8px", flexWrap: "wrap", marginTop: "6px",
          alignItems: "center" } }, [
          q.gen ? el("span", { class: "xs muted", text: "第 " + q.gen + " 版收录" }) : null,
          ...refNodes,
        ].filter(Boolean)),
      ].filter(Boolean)));
    }
    return box;
  };

  const valuesBlock = (values, gen) => el("ul", { style: { margin: "4px 0 4px 20px" } },
    values.map((v) => el("li", { class: "small", style: { margin: "3px 0" },
      text: String(v.text) + (Array.isArray(v.cites) && v.cites.length
        ? "（第 " + gen + " 版语料第 " + v.cites.join("、") + " 句）" : "") })));

  const consistencyBlock = (items, gen) => {
    const box = el("div", {});
    for (const it of items) {
      box.appendChild(el("div", { class: "small", style: { fontWeight: "600", margin: "8px 0 2px" },
        text: String(it.text) }));
      box.appendChild(el("ul", { style: { margin: "0 0 0 20px" } },
        (it.points || []).map((p) => el("li", { class: "small muted", style: { margin: "2px 0" },
          text: String(p.text) + (Array.isArray(p.cites) && p.cites.length
            ? "（第 " + gen + " 版语料第 " + p.cites.join("、") + " 句）" : "") }))));
    }
    return box;
  };

  const gramsBlock = (rows) => el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } },
    rows.map((r) => el("span", { class: "tag", text: String(r.text) + "（" + r.count + "）" })));

  const render = (v) => {
    view = v;
    const c = v.content || {};
    const ev = v.evidence || {};
    const names = {};
    for (const p of (ev.projects || [])) names[String(p.project_id)] = String(p.name || "");
    const blocks = [];

    blocks.push(el("div", { class: "row",
      style: { gap: "6px", flexWrap: "wrap", alignItems: "center" } }, [
      el("span", { class: "tag" + (v.status === "ok" ? " auto" : ""),
        text: PROFILE_STATUS[v.status] || v.status }),
      v.generation ? el("span", { class: "tag", text: "第 " + v.generation + " 版" }) : null,
      v.has_md_file ? el("span", { class: "tag", text: "md 已存入" }) : null,
      v.updated_at ? el("span", { class: "xs muted", text: fmtDate(v.updated_at) }) : null,
      el("span", { class: "spacer", style: { flex: "1" } }),
      ev.provider_name ? el("span", { class: "xs muted",
        text: String(ev.provider_name) + " / " + String(ev.model || "-") }) : null,
      costVisible() && v.cost_yuan ? el("span", { class: "xs muted",
        text: "本次 ¥" + Number(v.cost_yuan).toFixed(4) }) : null,
    ].filter(Boolean)));
    blocks.push(el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "⚠️ " + String(ev.basis_note || BASIS_FALLBACK) }));

    if (!v.exists) {
      blocks.push(el("div", { class: "card tight", style: { marginTop: "10px" } }, [
        hint("这个人还没有画像。点「生成画像」：先跨工程汇总他/她已认名的发言，" +
             "本地统计免费先算；达到门槛（≥180 秒且 ≥20 句）再交给大模型归纳。"),
        hint("语料不够时不调用模型（不花钱）—— 先把发言确认认名，多攒几场再来。", "xs muted"),
      ]));
      host.replaceChildren(...blocks);
      btnMd.hidden = true;
      btnCalls.hidden = true;
      btnGen.textContent = "生成画像";
      return;
    }

    if (v.status === "failed") {
      blocks.push(el("div", { class: "card tight",
        style: { marginTop: "10px", borderLeft: "3px solid var(--bad, #dc2626)" } }, [
        el("div", { class: "small", text: "上次生成失败 —— 下面仍是上一版的内容" }),
        hint("原因看右上角「AI 交互记录」里的错误；也可以直接点「重新生成」再试一次。"),
      ]));
    }

    const stats = c.stats || {};
    if (Object.keys(stats).length) {
      blocks.push(head("本地统计（免费 · 可核对）"));
      blocks.push(statsBlock(stats));
    }
    if (c.insufficient) {
      blocks.push(el("div", { class: "card tight",
        style: { marginTop: "8px", borderLeft: "3px solid var(--warn, #f59e0b)" } }, [
        el("div", { class: "small", text: "语料不足，暂不做人格分析" }),
        hint(String(c.insufficient_reason || "多确认几场他的发言再来。")),
      ]));
    }

    if (c.mbti) {
      blocks.push(head("性格倾向（依据发言文本推断，非临床诊断）"));
      blocks.push(mbtiBlock(c.mbti, c.style, s.id));
    }
    if (c.style && Object.keys(c.style).length) {
      const labels = { summary: "概述", sentence: "句式", humor: "幽默",
                       directness: "直接程度", tone: "语气" };
      const box = el("div", {});
      if (c.style.summary_overridden) {
        box.appendChild(el("span", { class: "tag auto", text: "概述已按你的纠正显示" }));
      }
      for (const [k, lab] of Object.entries(labels)) {
        if (c.style[k]) box.appendChild(el("div", { class: "small", style: { marginTop: "3px" },
          text: lab + "：" + String(c.style[k]) }));
      }
      blocks.push(head("沟通风格"));
      blocks.push(box);
    }
    if (Array.isArray(c.values) && c.values.length) {
      blocks.push(head("价值主张"));
      blocks.push(valuesBlock(c.values, v.generation || 0));
    }
    if (Array.isArray(c.quotes) && c.quotes.length) {
      blocks.push(head("金句沉淀（" + c.quotes.length + " 句 · 每次重新生成会累积）"));
      blocks.push(quotesBlock(c.quotes, names));
    }
    if (Array.isArray(c.consistency) && c.consistency.length) {
      blocks.push(head("观点时间线（同一议题，不同时间点的说法）"));
      blocks.push(consistencyBlock(c.consistency, v.generation || 0));
    }
    if (Array.isArray(c.fillers) && c.fillers.length) {
      blocks.push(head("口头禅"));
      blocks.push(gramsBlock(c.fillers));
    }
    if (Array.isArray(c.top_words) && c.top_words.length) {
      blocks.push(head("高频词"));
      blocks.push(gramsBlock(c.top_words));
    }
    if (Array.isArray(c.relations) && c.relations.length) {
      blocks.push(head("常对话对象"));
      blocks.push(el("div", { class: "row", style: { gap: "10px", flexWrap: "wrap" } },
        c.relations.map((r) => el("span", { class: "small",
          text: String(r.name) + "（邻接 " + r.turns + " 次）" }))));
    }
    if (Array.isArray(ev.warnings) && ev.warnings.length) {
      blocks.push(head("校验提示（本地防幻觉规则）"));
      blocks.push(el("div", {}, ev.warnings.map((w) => hint("· " + String(w), "xs muted"))));
    }
    if (Array.isArray(ev.projects) && ev.projects.length) {
      blocks.push(head("语料来源"));
      blocks.push(el("div", { class: "xs muted",
        text: ev.projects.map((p) => String(p.name || p.project_id) +
          "（" + p.sentences + " 句）").join(" · ") }));
    }

    host.replaceChildren(...blocks);
    btnMd.hidden = false;
    btnCalls.hidden = !(v.call_ids || []).length;
    btnGen.textContent = v.exists ? "重新生成" : "生成画像";
  };

  const refresh = async (silent = false) => {
    let v;
    try {
      v = await VS.profile(s.id);
    } catch (err) {
      host.replaceChildren(hint("画像读取失败", "small"));
      if (!silent) toastError(err);
      return null;
    }
    render(v);
    return v;
  };

  /** 等这一次生成落定：generation 前进 = 成功；status=failed = 失败。 */
  const waitProfile = async (before, taskId, anchorPid) => {
    for (let i = 0; i < 240; i++) {
      await new Promise((r) => setTimeout(r, 1500));
      let v2;
      try { v2 = await VS.profile(s.id); } catch { continue; }
      if (v2.status === "failed") return { failed: true, view: v2 };
      if ((v2.generation || 0) > before) return { view: v2 };
      try {
        const snap = await VS.progress(anchorPid);
        const t = snap && snap.task;
        if (t && t.id === taskId && t.status === "failed") return { failed: true, view: v2 };
      } catch { /* 进度只是锦上添花，拿不到就算了 */ }
    }
    return null;
  };

  btnGen.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    btnGen.disabled = true;
    const pick = modelSel.hidden || !modelSel.options.length
      ? "默认模型"
      : (modelSel.options[modelSel.selectedIndex] || modelSel.options[0]).text;
    const before = (view && view.generation) || 0;
    status.replaceChildren(el("span", { class: "small muted pulse",
      text: "已提交（" + pick + "），跨工程汇总语料并归纳中…长语料要分段跑，可能要一两分钟" }));
    try {
      const r = await VS.createProfile(s.id,
        modelSel.hidden || !modelSel.value ? {} : { provider_id: modelSel.value });
      const got = await waitProfile(before, r.task_id, r.project_id);
      if (!got) throw new Error("生成超时，可到「设置 → AI 交互记录」看调用过程");
      if (got.failed) throw new Error("这次生成失败，原因见「AI 交互记录」");
      status.replaceChildren(el("span", { class: "small",
        text: "第 " + got.view.generation + " 版已生成，md 已存入本地画像目录" }));
      toast("画像已更新（v" + got.view.generation + "）", "ok");
      render(got.view);
    } catch (err) {
      status.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" },
        text: String((err && err.message) || err) }));
      toastError(err);
      await refresh(true);
    } finally {
      busy = false;
      btnGen.disabled = false;
    }
  });

  btnMd.addEventListener("click", async () => {
    btnMd.disabled = true;
    try {
      const { blob, filename } = await VS.profileMarkdown(s.id);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast("已下载 " + filename, "ok");
    } catch (err) {
      toastError(err);
    } finally { btnMd.disabled = false; }
  });

  btnCalls.addEventListener("click", () => {
    if (view && (view.call_ids || []).length) openCalls(view.call_ids);
  });

  loadModelOptions();
  refresh();
  return d;
}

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
