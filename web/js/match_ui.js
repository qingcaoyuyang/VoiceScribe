/**
 * match_ui.js —— 「声纹匹配排行」看板（T-199 · 只读 · ¥0 · 不写库）
 *
 * 用户原话（2026-09）：「在工程右侧的说话人这部分，点开说话人的时候可以看到在声纹库里
 * 跟每一个人匹配的百分比……或者在『重新认名』里点一下，对整工程的说话人做一次分析，
 * 弹出对话框，把说话人1/2/3 逐个列出，每人按倒序看到库里每个人的匹配情况，
 * 我就能在里面指定这一组属于谁；匹配度高于阈值就提示我按最高的那个人来指定。」
 *
 * 两个入口：
 *   openMatchesDialog        单个说话人组 vs 声纹库**每个人**的排行（降序）
 *   openMatchAnalysisDialog  整工程：每个组一段排行（「重新认名」弹窗）
 *
 * 两条硬边界：
 *   1) 这里只**读**（GET /speakers/{raw}/matches、GET /match-analysis），不写库、不花一分钱。
 *      真正指定归属仍走既有的 POST /speakers/{raw}/resolve，由调用方用 onApply 传进来 ——
 *      于是撤销栈、刷新、审计留痕全都沿用原来那一套，不在这里另起炉灶。
 *   2) 库里**每个人都要出现**（不是只给 Top-K）：用户要能确认「确实不是他」，才敢新建档。
 *      分数很低的也在，这一点是有意为之（与后端 rank_all 的注释同源）。
 */
"use strict";

import { STATE_LABEL, VS, dialog, el, fmtDur, toast, toastError } from "./api.js";
import { playCompare } from "./player.js";
import { firstSampleUrl, paletteColorAt, pctWidget } from "./annotate.js";

// raw 编号的稳定配色 = 后端 palette_color 的逐值同一实现（annotate.js 的黄金角算法）。
// 这里复用它而不是各写一份「10 色循环」：那是历史遗留的两份拷贝（注释谎称「与后端同序」），
// 会让排行/分组色与右侧卡片、逐字稿行色对不上。annotate.js 不反向 import 本模块，无环。
function rawColor(raw) { return paletteColorAt((Number(raw) || 1) - 1); }

/** 卡片/分组的显示名：认过名用名字，否则「说话人 N」（与右侧卡片同口径）。
 *  混组里那张 kind="unnamed" 的卡只代表「还没认名的那批」，名字要带句数，
 *  否则和同编号的代表卡（顶着某人名字）在弹窗里看着一模一样，用户分不清点的是哪张。 */
function who(card) {
  if (card && card.kind === "unnamed") {
    return "说话人 " + card.speaker_raw + " · " + (card.utterance_count || 0) + " 句未认名";
  }
  return card.name || ("说话人 " + card.speaker_raw);
}

/**
 * 「认给他」按钮：确认 → onApply(raw, body) → 关窗。
 *
 * consent 必须为 true（T-162）：确认认名会把这段声音写进本地声纹库，后端要一句知情同意。
 * 这里用 window.confirm 而不是自建勾选框：同意流程已经在标注弹窗里有一套，
 * 排行榜只做「快速指定」，不该再复制一份表单；文案里把「写进声纹库」说清楚即可。
 */
function applyButton(cand, opts) {
  const card = opts.card;
  // 混组的「说话人 N」卡：作用域只有那批没认名的句子（与右侧卡片同一口径）。
  // 不带上 only_unnamed，这一按就会把同编号已认给别人的几百句一起改写 —— 撤销认名白做。
  const unnamed = Boolean(card && card.kind === "unnamed");
  const noNeedN = Number(card && card.no_need_count || 0);
  const btn = el("button", { class: "btn xs primary", type: "button", text: opts.label || "认给他" });
  btn.addEventListener("click", async () => {
    const n = unnamed
      ? "这 " + (card.utterance_count || 0) + " 句未认名的发言"
      : (card.utterance_count ? "全部 " + card.utterance_count + " 段" : "全部发言");
    const msg = "确认把「" + who(card) + "」的" + n + "认给「" + cand.name + "」？\n\n"
      + "同时会把这段声音写进「" + cand.name + "」的本地声纹库（需已获得本人同意，记录会留痕可查）。"
      + (!unnamed && noNeedN
        ? "\n\n本组还有 " + noNeedN + " 句「无需识别」，确认后会一并恢复并认给该人员。"
        : "");
    if (!window.confirm(msg)) return;
    btn.disabled = true;
    try {
      await opts.onApply(card.speaker_raw, unnamed ? {
        action: "confirm", speaker_id: cand.speaker_id, apply_all: true, consent: true,
        only_unnamed: true,
      } : {
        action: "confirm", speaker_id: cand.speaker_id, apply_all: true, consent: true,
      });
      toast("已认给「" + cand.name + "」", "ok");
      if (opts.close) opts.close();
    } catch (err) {
      toastError(err);
      btn.disabled = false;
    }
  });
  return btn;
}

/**
 * 「试听对比」：先播当前组的代表片段 → 停 300ms → 播该候选的历史样本。
 * 顺序在界面上明示（「▶ 当前片段 / ▶ 历史样本」），否则不知道自己在听谁 —— 与
 * 标注弹窗（《01》§7.3）同一套体验，不重新发明。
 */
function compareButton(cand, opts) {
  const rep = (opts.card.representatives || [])[0];
  const state = el("span", { class: "small muted", style: { minWidth: "76px" } });
  if (!rep) {
    state.textContent = "无可对比片段";
    return el("span", { class: "small muted" }, [state]);
  }
  const btn = el("button", { class: "btn xs ghost", type: "button", text: "试听对比",
    title: "先播这一组的代表片段，再播对方在声纹库里的历史样本" });
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      const sampleUrl = await firstSampleUrl(cand.speaker_id);
      if (!sampleUrl) {
        toast("「" + cand.name + "」暂无可试听的历史样本", "info");
        return;
      }
      await playCompare(opts.pid, rep, sampleUrl, {
        onStep: (step) => {
          state.textContent = step === "current" ? "▶ 当前片段"
            : step === "candidate" ? "▶ 历史样本" : "✓ 播完";
          opts.row.classList.toggle("playing", step !== "done");
          if (step === "done") setTimeout(() => { state.textContent = ""; }, 1600);
        },
      });
    } catch (err) {
      toastError(err);
      state.textContent = "";
    } finally {
      btn.disabled = false;
    }
  });
  return el("span", { class: "row", style: { gap: "6px" } }, [btn, state]);
}

/** 排行一行：名次 / 色块 / 姓名 / 原始余弦 / 全库相对概率 / 试听对比 / 认给他。 */
function rankRow(cand, idx, opts) {
  // score=null → 未比对（该组全是短句，算不出相似度）：不显示 0 分假数字，仍可指认。
  const scored = cand.score !== null && cand.score !== undefined;
  const row = el("div", { class: "match-row" + (idx === 0 && scored ? " best" : "") });
  row.append(
    el("span", { class: "rank", text: "#" + (idx + 1) }),
    el("i", { class: "swatch", style: { background: cand.color || rawColor(idx + 1), width: "12px", height: "12px" } }),
    el("span", { class: "nm", text: cand.name || "（未命名）" }),
    el("span", { class: "score", title: scored ? "原始余弦相似度：只说明像不像" : "该组没有可建库长片段，未做声纹比对",
      text: scored ? "相似度 " + Number(cand.score).toFixed(3) : "未比对" }),
    el("span", { class: "pct-w" }, [scored ? pctWidget(cand.pct) : el("span", { class: "tag", text: "人工指认" })]),
  );
  const acts = el("span", { class: "acts" }, [
    compareButton(cand, { pid: opts.pid, card: opts.card, row: row }),
    applyButton(cand, { card: opts.card, onApply: opts.onApply, close: opts.close }),
  ]);
  row.appendChild(acts);
  return row;
}

/** 排行列表（已降序）；limit 用于「每个组只看前 N 人」。 */
function rankList(items, opts) {
  const host = el("div", { style: { marginTop: "8px" } });
  const list = opts.limit ? items.slice(0, opts.limit) : items;
  list.forEach((c, i) => host.appendChild(rankRow(c, i, opts)));
  return host;
}

/** 「建议认给 X」条（绿）与「不下结论」条（黄）——阈值口径全部来自后端 thresholds。 */
function suggestionBox(g, opts) {
  if (g.suggestion) {
    const s = g.suggestion;
    return el("div", { class: "match-suggest" }, [
      el("div", { class: "grow" }, [
        el("strong", { text: "建议认给「" + s.name + "」" }),
        el("div", { class: "small", text: g.reason }),
      ]),
      applyButton(s, { card: opts.card, onApply: opts.onApply, close: opts.close }),
    ]);
  }
  if (!g.reason) return null;
  return el("div", { class: "match-hint" }, [el("div", { class: "small", text: g.reason })]);
}

function legend(data) {
  const th = data.thresholds || {};
  return el("div", { class: "match-legend" }, [
    el("div", { text: "「相对概率」= 在整个声纹库里他最有可能是谁（分母里已计入「库里没有这个人」"
      + "的参照分），所以库大库小都能横向比；「相似度」是原始余弦，只说明像不像。" }),
    el("div", { text: "自动认名线：相似度 ≥ " + Number(th.high || 0).toFixed(2) + " 且相对概率 ≥ "
      + Math.round(Number(th.auto_confirm_pct || 0) * 100) + "%。相似度低于 "
      + Number(th.low || 0).toFixed(2) + " 连「可能是他」都算不上 —— 这种情况建议直接新建档。" }),
    el("div", { text: "本页只做比对与建议，不写声纹库、不调用云端（¥0）。指定归属需要你点「认给他」确认。" }),
  ]);
}

/**
 * 单个说话人组 vs 声纹库每个人的排行弹窗。
 * @param {object} o
 * @param {string} o.pid
 * @param {object} o.card   说话人卡片（至少 speaker_raw/name）；representatives 用于试听对比
 * @param {boolean} [o.onlyUnnamed]  true 时只拿这一组里「还没认名」的句子去比
 *        （右侧「说话人 N」卡用）—— 否则排行会被同组已认给别人的几百句带偏
 * @param {Function} o.onApply  (raw, body) => Promise —— 真正的写库（调用方包撤销栈 + 刷新）
 */
export async function openMatchesDialog(o) {
  const card = o.card;
  const unnamed = Boolean(o.onlyUnnamed || (card && card.kind === "unnamed"));
  const host = el("div", {}, [el("div", { class: "small muted", text: "正在和声纹库逐个比对…" })]);
  const d = dialog("声纹匹配排行 · " + who(card), host, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() })],
  });

  let data;
  try {
    data = await VS.speakerMatches(o.pid, card.speaker_raw, unnamed);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "比对失败，请稍后重试。" }));
    toastError(err);
    return d;
  }

  const box = el("div");
  const close = () => d.close();
  box.appendChild(el("div", { class: "row", style: { marginBottom: "10px" } }, [
    el("span", { class: "tag " + card.match_state, text: STATE_LABEL[card.match_state] || card.match_state }),
    el("span", { class: "small muted", text: (unnamed ? "只比这 " + card.utterance_count + " 句未认名的 · " : "共 " + card.utterance_count + " 段 · ")
      + fmtDur(card.duration_ms) + " · 可建库 " + card.enrollable_count + " 段（"
      + (Number(data.enrollable_ms || 0) / 1000).toFixed(1) + "s）" }),
    el("span", { class: "small muted", text: "声纹库 " + data.library_size + " 人" }),
  ]));

  if (unnamed) {
    box.appendChild(el("div", { class: "small muted", style: { marginBottom: "10px" },
      text: "这是同一编号下还没认给任何人的那批句子（含你撤销过认名的）。已认给别人的句子"
        + "不在比对里，点「认给他」也只改这 " + card.utterance_count + " 句。" }));
  }

  const sug = suggestionBox(data, { card: card, onApply: o.onApply, close: close });
  if (sug) box.appendChild(sug);

  if (data.items && data.items.length) {
    box.appendChild(el("div", { class: "small muted", style: { marginBottom: "2px" },
      text: (data.items[0].score === null || data.items[0].score === undefined)
        ? "该组没有可比对的长片段：下面是库内全部人员（未比对），试听后直接指认；匹配不上不代表不是本人"
        : "和库里每个人逐一比对（降序）—— 分数很低的也列出来，方便你确认「确实不是他」" }));
    box.appendChild(rankList(data.items, {
      pid: o.pid, card: card, onApply: o.onApply, close: close,
    }));
  } else if (!data.reason) {
    box.appendChild(el("div", { class: "small muted", text: "声纹库还没有人可比。" }));
  }

  box.appendChild(legend(data));
  host.replaceChildren(box);
  return d;
}

/**
 * 快速确认系统已经给出的人名：只确认当前 person 在工程里的那批句子。
 *
 * 与「调整归属 / 建档」分开：这里不提供撤销、建档、无需识别等复杂动作，
 * 只显示系统当前识别结果、匹配百分比和其他候选，让用户二次确认以防误点。
 */
export async function openQuickConfirmDialog(o) {
  const card = o.card;
  const currentId = String(card && card.speaker_id ? card.speaker_id : "");
  if (!currentId) {
    toast("这张卡片还没有系统识别结果，请使用「确认身份 / 建档」", "info");
    return null;
  }

  const host = el("div", {}, [
    el("div", { class: "small muted", text: "正在读取这个人当前的声纹匹配…" }),
  ]);
  const consent = el("input", { type: "checkbox", id: "quick-confirm-consent" });
  const confirm = el("button", {
    class: "btn primary", type: "button", text: "确认匹配", disabled: true,
  });
  const selectionNote = el("span", { class: "quick-confirm-selection" });
  const cancel = el("button", {
    class: "btn ghost", type: "button", text: "取消",
  });
  const footer = [cancel, selectionNote, confirm];
  const d = dialog("确认匹配 · " + (card.name || "当前识别结果"), host, { footer });
  cancel.addEventListener("click", () => d.close());

  let data;
  try {
    data = await VS.speakerMatches(o.pid, card.speaker_raw, false, currentId);
  } catch (err) {
    host.replaceChildren(el("div", { class: "quick-confirm-error" }, [
      el("strong", { text: "暂时无法读取匹配结果" }),
      el("span", { class: "small muted", text: (err && err.message) || "请稍后重试" }),
    ]));
    selectionNote.textContent = "读取失败";
    return d;
  }

  const items = Array.isArray(data.items) ? data.items : [];
  const current = items.find((item) => item.speaker_id === currentId) || {
    speaker_id: currentId,
    name: card.name || "当前人员",
    color: card.color,
    score: Number(card.confidence || 0),
    pct: 0,
  };
  const others = items.filter((item) => item.speaker_id !== currentId).slice(0, 5);
  const candidates = [current, ...others];
  let selectedId = currentId;

  const list = el("div", {
    class: "quick-confirm-list", role: "radiogroup", "aria-label": "声纹匹配候选",
  });

  function pct(cand) {
    const value = Math.max(0, Math.min(1, Number(cand.pct) || 0));
    return Math.round(value * 100);
  }

  // score/pct=null → 未比对（该批句子没有可建库长片段）：不显示「0%」假数字。
  function unscored(cand) {
    return cand.score === null || cand.score === undefined;
  }

  function choose(speakerId) {
    selectedId = speakerId;
    const selected = candidates.find((item) => item.speaker_id === selectedId) || current;
    selectionNote.textContent = selected.speaker_id === currentId
      ? "将确认系统当前识别结果"
      : "将把当前这批发言确认给所选人员";
    confirm.textContent = selected.speaker_id === currentId
      ? "确认当前匹配" : "确认并设为“" + (selected.name || "所选人员") + "”";
    for (const node of list.querySelectorAll(".quick-confirm-option")) {
      const on = node.dataset.speakerId === selectedId;
      node.classList.toggle("selected", on);
      const input = node.querySelector("input");
      if (input) input.checked = on;
    }
  }

  for (const cand of candidates) {
    const input = el("input", {
      type: "radio",
      name: "quick-confirm-candidate",
      value: cand.speaker_id,
      checked: cand.speaker_id === currentId,
    });
    const option = el("label", {
      class: "quick-confirm-option" + (cand.speaker_id === currentId ? " selected" : ""),
      "data-speaker-id": cand.speaker_id,
    }, [
      input,
      el("i", { class: "swatch", style: { background: cand.color || rawColor(card.speaker_raw) } }),
      el("span", { class: "quick-confirm-person" }, [
        el("strong", { text: cand.name || "（未命名）" }),
        el("span", {
          class: "small muted",
          text: cand.speaker_id === currentId ? "系统当前识别" : "其他候选",
        }),
      ]),
      el("span", { class: "quick-confirm-score" }, [
        el("strong", { text: unscored(cand) ? "未比对" : pct(cand) + "%" }),
        el("span", {
          class: "xs muted",
          text: unscored(cand) ? "无可建库长片段" : "相似度 " + Number(cand.score).toFixed(3),
        }),
      ]),
    ]);
    input.addEventListener("change", () => choose(cand.speaker_id));
    list.appendChild(option);
  }

  consent.addEventListener("change", () => {
    confirm.disabled = !consent.checked;
  });
  confirm.addEventListener("click", async () => {
    if (!consent.checked) return;
    confirm.disabled = true;
    try {
      await o.onApply(card.speaker_raw, {
        action: "confirm",
        speaker_id: selectedId,
        apply_all: true,
        only_speaker_id: currentId,
        consent: true,
      });
      toast("已确认「" + (card.name || current.name || "当前人员") + "」的匹配", "ok");
      d.close();
    } catch (err) {
      toastError(err);
      confirm.disabled = false;
    }
  });

  const otherCount = Math.max(0, items.length - 1);
  const noNeedN = Number(card && card.no_need_count || 0);
  host.replaceChildren(
    el("div", { class: "quick-confirm-lead" }, [
      el("span", { class: "quick-confirm-check", "aria-hidden": "true", text: "✓" }),
      el("div", {}, [
        el("strong", { text: "系统识别为「" + (current.name || card.name || "当前人员") + "」" }),
        el("p", {
          text: (unscored(current) ? "这批句子没有可比对的长片段（未比对）" : "匹配度 " + pct(current) + "%")
            + (otherCount ? "；下方列出另外 " + Math.min(otherCount, others.length) + " 位接近候选。" : "。"),
        }),
      ]),
    ]),
    el("div", { class: "quick-confirm-scope" }, [
      el("strong", { text: "只确认当前这批发言" }),
      el("span", {
        text: "不会改动同一说话人编号下的其他人员或未认名句。"
          + (Number(o.count || 0) ? " 本次涉及 " + Number(o.count) + " 句。" : "")
          + (noNeedN
            ? " 本组另有 " + noNeedN + " 句「无需识别」，快速确认不会恢复它们；"
              + "如果整组都属于此人，请使用「调整归属」一并恢复。"
            : ""),
      }),
    ]),
    list,
    el("label", { class: "quick-confirm-consent", for: "quick-confirm-consent" }, [
      consent,
      el("span", { text: "已获得该说话人同意，可将其声音写入本地声纹库" }),
    ]),
  );
  choose(currentId);
  return d;
}

/** 全量重认确认：把“会改哪些结果”说清楚，避免用户把人工确认也误清掉。 */
function openRematchConfirm(o) {
  const preserve = el("input", { type: "checkbox" });
  preserve.checked = true;
  const body = el("div", { class: "rematch-confirm" }, [
    el("p", { text: o.includeNoNeed
      ? "将把标为「无需识别」的句子恢复为待认名，并连同其他机器结果一起按当前声纹库重新匹配。"
      : "将按当前声纹库重新匹配全工程；这是修复声纹结果被搞乱后的完整重算。" }),
    el("label", { class: "chip" }, [
      preserve,
      document.createTextNode("保留已人工确认的结果（推荐）"),
    ]),
    o.includeNoNeed
      ? el("p", { class: "small muted", text:
          "本工程有 " + Number(o.noNeedCount || 0)
          + " 句「无需识别」。如果你只是误操作把它们整批标掉了，这一步会恢复并重认；"
          + "如果确实有旁听者，重认后仍可再标回无需识别。" })
      : el("p", { class: "small muted", text:
          "不会修改文字、转写或录音；只重算说话人归属。机器旧结论会清空后重算，"
          + "人工确认默认保留。"
          + (Number(o.noNeedCount || 0)
            ? "本组还有 " + Number(o.noNeedCount) + " 句「无需识别」会继续保留；"
              + "如果要恢复它们，请使用「恢复无需识别并重认」。"
            : "") }),
  ]);
  const go = el("button", { class: "btn primary", text: "开始重新匹配" });
  const d = dialog("全量重新匹配", body, {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      go,
    ],
  });
  go.addEventListener("click", async () => {
    go.disabled = true;
    try {
      await o.onConfirm({
        scope: "all",
        preserve_manual: preserve.checked,
        include_no_need: Boolean(o.includeNoNeed),
      });
      d.close();
    } catch (err) {
      toastError(err);
    } finally {
      go.disabled = false;
    }
  });
  return d;
}

/**
 * 整工程匹配分析弹窗（「重新认名」的新入口）：每个说话人组一段「排行 + 建议」。
 * @param {object} o
 * @param {string} o.pid
 * @param {Array}  o.cards        当前页的说话人卡片（用来拿 representatives 试听）
 * @param {Function} o.onApply    (raw, body) => Promise —— 指定归属（同 openMatchesDialog）
 * @param {Function} [o.onAutoRematch] (opts) => Promise；执行重新认名写操作
 * @param {Function} [o.onRepairContamination] (raw, hit) => Promise；拆出组内混入人员
 */
export async function openMatchAnalysisDialog(o) {
  const host = el("div", {}, [el("div", { class: "small muted", text: "正在分析整工程的说话人…" })]);
  const footer = [];
  if (o.onAutoRematch) {
    const btnSafe = el("button", { class: "btn ghost", text: "仅补认未认名",
      title: "只认领还没归属的句子，不动已认名和「无需识别」" });
    btnSafe.addEventListener("click", async () => {
      btnSafe.disabled = true;
      try {
        await o.onAutoRematch({ scope: "pending" });
        d.close();
      } catch (err) {
        toastError(err);
      } finally {
        btnSafe.disabled = false;
      }
    });
    footer.push(btnSafe);

    const btnFull = el("button", { class: "btn primary", text: "全量重新匹配…",
      title: "清空机器旧结论后按当前声纹库重算；默认保留人工确认" });
    btnFull.addEventListener("click", () => {
      openRematchConfirm({
        includeNoNeed: false,
        noNeedCount,
        onConfirm: async (opts) => {
          btnFull.disabled = true;
          try {
            await o.onAutoRematch(opts);
            d.close();
          } finally {
            btnFull.disabled = false;
          }
        },
      });
    });
    footer.push(btnFull);
  }
  // 误操作恢复入口：只有真的存在 no_need 时才显示（数据加载后切换）。
  const btnRecover = el("button", { class: "btn ghost", text: "恢复无需识别并重认…",
    style: { display: "none" },
    title: "把标为「无需识别」的句子恢复为待认名，再按当前声纹库重新匹配" });
  if (o.onAutoRematch) {
    btnRecover.addEventListener("click", () => {
      openRematchConfirm({
        includeNoNeed: true,
        noNeedCount: Number(btnRecover.dataset.count || 0),
        onConfirm: async (opts) => {
          btnRecover.disabled = true;
          try {
            await o.onAutoRematch(opts);
            d.close();
          } finally {
            btnRecover.disabled = false;
          }
        },
      });
    });
    footer.push(btnRecover);
  }
  footer.push(el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() }));
  const d = dialog("匹配分析 · 全工程说话人", host, { wide: true, footer: footer });

  let data;
  try {
    data = await VS.matchAnalysis(o.pid);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "分析失败，请稍后重试。" }));
    toastError(err);
    return d;
  }

  const noNeedCount = Number((data.match_states || {}).no_need || 0);
  if (noNeedCount > 0) {
    btnRecover.style.display = "";
    btnRecover.dataset.count = String(noNeedCount);
    btnRecover.textContent = "恢复 " + noNeedCount + " 句无需识别并重认…";
  }

  const cards = Array.isArray(o.cards) ? o.cards : [];
  const close = () => d.close();
  // 分析卡片自己没有 representatives（那是逐字稿侧的信息），这里按 raw 回接到页面上的卡片；
  // 万一没有（比如工程刚重载完），就退化成一个「没有可试听片段」的最小卡片，弹窗照样能用。
  // 按 kind 回接：混组时接口会同时给「代表卡」（顶着某人名字）和「说话人 N 卡」，
  // 只按 speaker_raw 找会永远命中排在前面的代表卡 —— 那张「说话人 N」条目就会顶着
  // 别人的名字，用户还是找不到它（这正是用户报的第二个入口）。
  const wantKind = (g) => (g.kind === "unnamed" ? "unnamed" : "group");
  const cardOf = (g) => cards.find((c) => c.speaker_raw === g.speaker_raw
      && (c.kind || "group") === wantKind(g)) || {
    speaker_raw: g.speaker_raw, name: g.name, utterance_count: g.utterance_count,
    duration_ms: g.duration_ms, enrollable_count: g.enrollable_count,
    match_state: g.match_state, representatives: [], kind: g.kind || "group",
  };

  const groups = data.groups || [];
  const box = el("div");
  // 混组会同时给「代表卡」与「说话人 N 卡」，两条同编号 —— 只报编号数才不会被算成两组。
  const rawCount = new Set(groups.map((g) => g.speaker_raw)).size;
  const mixedN = groups.filter((g) => g.kind === "unnamed").length;
  box.appendChild(el("div", { class: "small muted", style: { marginBottom: "10px" },
    text: "工程内 " + rawCount + " 个说话人编号 · 声纹库 " + data.library_size
      + " 人 · " + data.suggested_count + " 组有明确建议"
      + (mixedN ? " · " + mixedN + " 个编号里混着未认名的句子（下面单独列出）" : "") }));

  if (!groups.length) {
    box.appendChild(el("div", { class: "small muted", text: "这个工程还没有说话人数据。" }));
  }

  for (const g of groups) {
    const card = cardOf(g);
    const own = g.speaker_id ? (g.items || []).find((x) => x.speaker_id === g.speaker_id) : null;
    const color = (own && own.color) || rawColor(g.speaker_raw);
    const grp = el("div", { class: "match-grp", style: { borderLeftColor: color } });
    grp.appendChild(el("div", { class: "head" }, [
      el("i", { class: "swatch", style: { background: color, width: "12px", height: "12px" } }),
      el("span", { class: "who", text: who(card) }),
      el("span", { class: "tag " + g.match_state, text: STATE_LABEL[g.match_state] || g.match_state }),
      el("span", { class: "small muted", text: g.utterance_count + " 段 · " + fmtDur(g.duration_ms)
        + (g.kind === "unnamed" ? " · 全是未认名的句子" : " · 已认名 " + g.named_count + " 句") }),
      // 混组提示（S9/bug2）：A、B 被切成同一编号、用户把 B 那批撤销认名之后，这一组
      // 的 named_count 看着没问题，于是「说话人2」在整工程分析里也隐身了。这里点名。
      // 但 kind="unnamed" 这条本身就是那批句子，再打一次「N 句未认名」是重复的。
      (Number(g.unnamed_count) > 0 && g.kind !== "unnamed" ? el("span", { class: "tag",
        style: { color: "var(--warn)" }, title: "组内这些句子还挂着「说话人 N」，没有认给任何人",
        text: "⚠ " + g.unnamed_count + " 句未认名" }) : null),
    ]));

    const sug = suggestionBox(g, { card: card, onApply: o.onApply, close: close });
    if (sug) grp.appendChild(sug);

    const contam = Array.isArray(g.contamination) ? g.contamination : [];
    if (contam.length && g.kind !== "unnamed") {
      const box = el("div", { class: "match-contam" }, [
        el("div", { class: "match-contam-head" }, [
          el("strong", { text: "⚠ 这一组里混入了更像其他人的句子" }),
          el("span", { class: "small muted", text:
            "整组中心会被多数派拉走，所以逐句比对才能发现。确认后再拆，不会自动改。" }),
        ]),
      ]);
      for (const hit of contam) {
        const btn = el("button", {
          class: "btn xs",
          text: "拆出 " + Number(hit.count || 0) + " 句并认给「" + (hit.name || "目标人员") + "」",
          title: "这些句子逐句比对后，最高分是这位人员；改判后会写入手工确认并留痕",
        });
        btn.addEventListener("click", async () => {
          const msg = "确认把这 " + Number(hit.count || 0) + " 句改判给「" + (hit.name || "目标人员")
            + "」？\n\n平均相似度 " + Number(hit.avg_score || 0).toFixed(3)
            + "，最高 " + Number(hit.max_score || 0).toFixed(3)
            + "。\n\n同时会把这段声音写入该人员的本地声纹库（需已获得本人同意）。";
          if (!window.confirm(msg)) return;
          if (!o.onRepairContamination) {
            toast("当前页面没有接入混入修复动作，请刷新后重试", "error");
            return;
          }
          btn.disabled = true;
          try {
            await o.onRepairContamination(g.speaker_raw, hit);
            toast("已拆出 " + Number(hit.count || 0) + " 句并认给「"
              + (hit.name || "目标人员") + "」", "ok", 6000);
            close();
          } catch (err) {
            toastError(err);
            btn.disabled = false;
          }
        });
        box.appendChild(el("div", { class: "match-contam-row" }, [
          el("i", { class: "swatch", style: { background: hit.color || "#3b82f6" } }),
          el("span", { class: "grow", text: (hit.name || "目标人员") + " · "
            + Number(hit.count || 0) + " 句 · 平均 "
            + Number(hit.avg_score || 0).toFixed(3) }),
          btn,
        ]));
      }
      grp.appendChild(box);
    }

    const items = g.items || [];
    if (items.length) {
      grp.appendChild(rankList(items, {
        pid: o.pid, card: card, onApply: o.onApply, close: close, limit: 3,
      }));
      if (items.length > 3) {
        grp.appendChild(el("div", { class: "row", style: { marginTop: "6px" } }, [
          el("button", { class: "btn xs ghost", text: "看全部 " + items.length + " 人排行 →",
            onclick: () => openMatchesDialog({
              pid: o.pid, card: card, onApply: o.onApply,
              onlyUnnamed: g.kind === "unnamed",
            }) }),
        ]));
      }
    }
    box.appendChild(grp);
  }

  box.appendChild(legend(data));
  host.replaceChildren(box);
  return d;
}
