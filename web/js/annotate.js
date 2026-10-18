/**
 * annotate.js —— 说话人标注弹窗 + 试听对比（T-044/T-045/T-046，《01》§7.3）
 *
 * 你的核心诉求原话：「让用户来试听并从可能声纹里面去选择，标注可能性的百分比」。
 * 所以这里的体验重心不是百分比数字本身，而是**耳朵能验证**：
 *   · 每段代表片段可单独试听；
 *   · 每个候选有「试听对比」——先播当前片段 → 停 300ms → 播该候选的历史样本，
 *     播到哪一步在 UI 上明示（否则你不知道自己在听谁）。
 *
 * 三个入口：
 *   openSpeakerDialog  整个说话人组（apply_all=true，批量认名/建档）
 *   openUttDialog      单句改派（→ match_state=manual, corrected=1）
  *   openUttDialog      单句改判（→ match_state=manual, corrected=1）或 单句建档（S9）
 *   openTextDialog     单句改文字
 */
"use strict";

import { STATE_LABEL, VS, dialog, el, fmtClock, fmtDur, toast, toastError } from "./api.js";
import { createSegmentPlayer, playCompare } from "./player.js";

export const COLOR_CHOICES = [
  "#3B82F6", "#10B981", "#F59E0B", "#EF4444", "#8B5CF6",
  "#06B6D4", "#EC4899", "#84CC16", "#F97316", "#6366F1",
];

/**
 * 同名判定的尺子（与后端 repo_speakers.name_key 同口径：NFKC + 去掉全部空白 + 大小写不敏感）。
 *
 * 为什么不能只做「字面完全相等」：用户在两个入口手打同一个名字，常带全角/半角空格、
 * 首尾空格或大小写差异；字面比较会放它进门，库里于是出现两张看着一模一样的卡，
 * 之后再想指定「这是谁」就分不清了 —— 用户明确要求杜绝这件事（T-215）。
 *
 * 注意是**去掉全部空白**而不是 trim：后端 `"".join(s.split())` 会把「张 总」也折成「张总」，
 * 前端若只 trim，就会出现「前端放行、后端 409」的错位 —— 用户填完表单才被退回来。
 */
export function speakerNameKey(name) {
  return String(name == null ? "" : name).normalize("NFKC").replace(/\s+/g, "").toLowerCase();
}

/**
 * T-215 本地重名预检：在候选清单里找与 name 同名的那个人。
 *
 * 后端本来就会返回 409，但用户要的是「名字一敲进去就知道」，而不是填完一整张表单、
 * 点了保存才被拦回来。这里做的是**同一把尺子**的前置检查，两处口径必须一致，
 * 否则会出现「前端放行、后端拒绝」的错位。
 *
 * @param {string} name 待检查的姓名
 * @param {Array<object>} items 候选人员清单（speakerIndex / 声纹库列表）
 * @param {{excludeId?: string}} [opts] excludeId：改名的场景要排除自己
 * @returns {object|null} 库中同名的那位，没有则 null
 */
export function findDupSpeaker(name, items, opts) {
  const key = speakerNameKey(name);
  if (!key) return null;
  const skipId = (opts && opts.excludeId) || "";
  const list = items || [];
  for (const s of list) {
    if (!s || s.archived || s.id === skipId) continue;
    if (speakerNameKey(s.name) === key) return s;
  }
  return null;
}

/** 重名提示的统一文案（两个入口共用，免得一处说「重复」一处说「已存在」）。 */
export function dupSpeakerHint(dup) {
  return "声纹库里已经有「" + (dup.name || "") + "」了 —— 如果是同一个人，请直接选他/她把这段归过去；" +
    "确实要给另一个人建档，请换个能区分的名字（同名档案只能有一份）。";
}

/** 弹窗关闭时释放 Audio（否则后台还在响）。 */
function onDialogGone(root, cleanup) {
  const mo = new MutationObserver(() => {
    if (!document.body.contains(root)) {
      mo.disconnect();
      try { cleanup(); } catch { /* 已释放 */ }
    }
  });
  mo.observe(document.body, { childList: true, subtree: false });
}

/** 取某人员第一条可试听样本的 URL（试听对比用）；没有则 null。
 *  match_ui.js 的「匹配排行」弹窗复用同一个取样本口径，所以对外导出。 */
export async function firstSampleUrl(sid) {
  try {
    const s = await VS.speaker(sid);
    const list = s.samples || [];
    const sm = list.find((x) => x.project_id && x.utterance_id) || list[0];
    return sm ? VS.sampleAudioUrl(sid, sm.id) : null;
  } catch {
    return null;
  }
}

/** 百分比条 + 数字（候选人行的右半部分）。
 *
 *  入参是全库相对概率的**分数**（0~1，与后端 matcher 的 pct 同口径）—— 归一化放在这里，
 *  调用方直接传后端原值即可。此前调用方传 0.87 而这里按 0~100 渲染，界面显示成「1%」
 *  （库越大越离谱），用户吐槽的「1%、0% 都认一个人」有一半就来自这个口径错位。
 *  两个弹窗（标注 / 匹配排行）必须长一样，否则同一份数据会看起来像两个含义。 */
export function pctWidget(frac) {
  const pct = Math.max(0, Math.min(100, (Number(frac) || 0) * 100));
  const wrap = el("div", { class: "row", style: { gap: "6px" } });
  const bar = el("div", { class: "pctbar" });
  bar.appendChild(el("i", { style: { width: Math.max(2, pct) + "%" } }));
  wrap.append(bar, el("span", { class: "mono small", text: pct.toFixed(0) + "%" }));
  return wrap;
}

/**
 * 说话人组标注弹窗（T-045/T-046）。
 * @param {object} o
 * @param {string} o.pid
 * @param {object} o.card          GET /projects/{pid}/speakers 的一张卡
 * @param {Array}  o.speakerIndex  全库人员 [{id,name,color}]（用于「选其他人」）
 * @param {Function} [o.run]       执行改派（调用方包了撤销栈时传这个，返回值同 VS.resolveSpeaker）
 * @param {Function} [o.onSaved]   保存成功后刷新页面数据（未传 o.run 时的旧契约）
 */
export async function openSpeakerDialog(o) {
  const pid = o.pid;
  const card = o.card;
  const raw = card.speaker_raw;
  const seg = createSegmentPlayer(pid);
  const cands = Array.isArray(card.candidates) ? card.candidates : [];
  const reps = Array.isArray(card.representatives) ? card.representatives : [];
  const lib = (o.speakerIndex || []).filter((s) => !s.archived);

  // 初始选择（优化点4：<30% 不替你猜）：
  //   已认名 → 预选该人；
  //   Top-1 相对概率 ≥30% → 预选候选人（听一遍确认即可）；
  //   <30% → 不预选，宁可让你听完代表片段再决定（确认某人 / 建档新人）。
  const MIN_PRESELECT_PCT = 30;
  const topPct = cands.length ? (Number(cands[0].pct) || 0) * 100 : 0;
  let mode = null;          // null=未选择；confirm | new | unassign | no_need
  let choice = "";
  if (card.speaker_id) { mode = "confirm"; choice = card.speaker_id; }
  else if (cands.length && topPct >= MIN_PRESELECT_PCT) {
    mode = "confirm"; choice = cands[0].speaker_id;
  }
  const playing = { repId: null, cmpBtn: null };

  const title = card.name
    ? card.name + " · 说话人 " + raw
    : "说话人 " + raw + " · " + card.utterance_count + " 段发言";

  const body = el("div");

  // ---- 概览 ----
  body.appendChild(el("div", { class: "row", style: { marginBottom: "12px" } }, [
    el("span", { class: "tag " + card.match_state, text: STATE_LABEL[card.match_state] || card.match_state }),
    el("span", { class: "small muted",
      text: "共 " + card.utterance_count + " 段 · " + fmtDur(card.duration_ms) + " · 可建库 " + card.enrollable_count + " 段" }),
    el("span", { class: "small muted mono", text: fmtClock(card.first_ms) + " ~ " + fmtClock(card.last_ms) }),
  ]));

  // ---- 代表片段试听（共用一个 seg player，同时只播一段）----
  body.appendChild(el("div", { class: "small muted", text: "代表性片段（时长最长的 3 段）", style: { marginBottom: "6px" } }));
  const repHost = el("div");
  const repBtns = new Map();
  const stopRep = () => {
    seg.stop();
    playing.repId = null;
    for (const [, b] of repBtns) b.textContent = "▶";
    for (const n of repHost.children) n.classList.remove("playing");
  };
  seg.onEnded = stopRep;
  if (!reps.length) repHost.appendChild(el("div", { class: "small muted", text: "该说话人没有可试听的片段" }));
  for (const rep of reps) {
    const btn = el("button", { class: "btn xs", type: "button", text: "▶" });
    repBtns.set(rep.utterance_id, btn);
    btn.addEventListener("click", async () => {
      if (playing.repId === rep.utterance_id) { stopRep(); return; }
      stopRep();
      try {
        await seg.play(rep.start_ms, rep.end_ms);
        playing.repId = rep.utterance_id;
        btn.textContent = "⏸";
        btn.closest(".listen-row").classList.add("playing");
      } catch (err) { toastError(err); }
    });
    repHost.appendChild(el("div", { class: "listen-row" }, [
      btn,
      el("span", { class: "mono small muted", text: fmtClock(rep.start_ms) }),
      el("div", { class: "grow" }, [el("div", { class: "txt", text: rep.text || "（无文本）" })]),
      el("span", { class: "small muted mono", text: ((rep.duration_ms || 0) / 1000).toFixed(1) + "s" }),
    ]));
  }
  body.appendChild(repHost);

  // ---- 候选人（带百分比 + 试听对比）----
  body.appendChild(el("div", { class: "divider" }));
  const radioName = "vs-annotate-" + raw;
  const candHost = el("div");
  if (cands.length) {
    candHost.appendChild(el("div", { class: "small muted", style: { marginBottom: "6px" },
      text: "系统猜测（百分比 = 相对可能性，已计入「这个人不在库里」的参照；越低越可能是新人）" }));
    if (!mode) {
      candHost.appendChild(el("div", { class: "small", style: {
        marginBottom: "8px", padding: "6px 10px", borderRadius: "6px",
        background: "rgba(245,158,11,0.12)", color: "var(--warn-fg, #f5c14e)",
      }, text: "相似度太低（Top-1 仅 " + topPct.toFixed(0) + "%），系统不替你猜。请先听上面的代表片段，再决定是下面某个人还是新建档。" }));
    }
    for (const c of cands) {
      const radio = el("input", { type: "radio", name: radioName, value: c.speaker_id });
      const row = el("label", { class: "listen-row", style: { cursor: "pointer" } }, [
        radio,
        el("i", { class: "swatch", style: { background: c.color || "#3b82f6" } }),
        el("div", { class: "grow" }, [
          el("strong", { text: c.name || "（未命名）" }),
          el("div", { class: "txt", text: "声纹相似度 " + (Number(c.score || 0)).toFixed(3) }),
        ]),
        pctWidget(c.pct),
      ]);
      const cmpBtn = el("button", { class: "btn xs ghost", type: "button", text: "试听对比" });
      const cmpState = el("span", { class: "small muted", text: "", style: { minWidth: "78px" } });
      cmpBtn.addEventListener("click", async (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        if (!reps.length) { toast("没有可对比的当前片段", "info"); return; }
        stopRep();
        if (playing.cmpBtn) playing.cmpBtn.disabled = false;
        cmpBtn.disabled = true;
        playing.cmpBtn = cmpBtn;
        try {
          const sampleUrl = await firstSampleUrl(c.speaker_id);
          if (!sampleUrl) {
            toast("「" + (c.name || "该人员") + "」暂无可试听的历史样本", "info");
            cmpState.textContent = "";
            return;
          }
          // 播放顺序必须在 UI 上明示（TC-055）
          await playCompare(pid, reps[0], sampleUrl, {
            onStep: (step) => {
              cmpState.textContent = step === "current" ? "▶ 当前片段" : step === "candidate" ? "▶ 历史样本" : "✓ 播完";
              row.classList.toggle("playing", step !== "done");
              if (step === "done") setTimeout(() => { cmpState.textContent = ""; }, 1600);
            },
          });
        } catch (err) {
          toastError(err);
          cmpState.textContent = "";
        } finally {
          cmpBtn.disabled = false;
          if (playing.cmpBtn === cmpBtn) playing.cmpBtn = null;
        }
      });
      row.append(cmpBtn, cmpState);
      radio.addEventListener("change", () => { mode = "confirm"; choice = c.speaker_id; });
      if (mode === "confirm" && choice === c.speaker_id) radio.checked = true;
      candHost.appendChild(row);
    }
  } else {
    candHost.appendChild(el("div", { class: "small muted",
      text: "声纹库里还没有这个人（首次使用时会这样）—— 请在下方建档。" }));
  }
  body.appendChild(candHost);

  // ---- 库里其他人（不在候选里的）----
  const others = lib.filter((s) => !cands.some((c) => c.speaker_id === s.id));
  if (others.length) {
    body.appendChild(el("div", { class: "divider" }));
    const sel = el("select", {});
    for (const s of others) sel.appendChild(el("option", { value: s.id, text: s.name }));
    const otherRadio = el("input", { type: "radio", name: radioName, value: "__other__" });
    sel.addEventListener("change", () => { mode = "confirm"; choice = sel.value; otherRadio.checked = true; });
    otherRadio.addEventListener("change", () => { mode = "confirm"; choice = sel.value; });
    body.appendChild(el("label", { class: "listen-row" }, [
      otherRadio, el("span", { text: "改判给库里其他人：" }), sel,
    ]));
  }

  // ---- 新人建档 ----
  body.appendChild(el("div", { class: "divider" }));
  const newRadio = el("input", { type: "radio", name: radioName, value: "__new__" });
  const nameInput = el("input", { type: "text", placeholder: "姓名（必填）", style: { marginTop: "6px" } });
  // T-215：重名即时提示。后端也会拦（409），但「敲完名字当场告诉我」比「填完表单再被退回来」好得多。
  const dupHint = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "4px" } });
  const pickNew = () => { mode = "new"; newRadio.checked = true; };
  const checkDup = () => {
    const dup = findDupSpeaker(nameInput.value, lib);
    dupHint.textContent = dup ? dupSpeakerHint(dup) : "";
    nameInput.style.borderColor = dup ? "var(--bad)" : "";
    return dup;
  };
  nameInput.addEventListener("input", () => { pickNew(); checkDup(); });
  nameInput.addEventListener("focus", pickNew);
  newRadio.addEventListener("change", () => { mode = "new"; });
  // raw 可能是 0（ASR 没给 speaker 字段时 stage_parse 默认 0）：JS 的 -1 % 10 是 -1，
  // 会取到 undefined —— 色板一个都不亮、新建档用什么颜色看不见。取模后归一到非负。
  const colorIdx = ((raw - 1) % COLOR_CHOICES.length + COLOR_CHOICES.length) % COLOR_CHOICES.length;
  let chosenColor = card.color || COLOR_CHOICES[colorIdx];
  const colorRow = el("div", { class: "row", style: { marginTop: "8px", gap: "6px" } });
  const swatches = [];
  for (const c of COLOR_CHOICES) {
    const sw = el("span", {
      class: "swatch",
      style: { background: c, width: "18px", height: "18px", borderRadius: "5px", cursor: "pointer",
               outline: c.toLowerCase() === String(chosenColor).toLowerCase() ? "2px solid var(--swatch-ring, #fff)" : "none" },
    });
    sw.addEventListener("click", () => {
      chosenColor = c;
      for (const n of swatches) n.style.outline = "none";
      sw.style.outline = "2px solid var(--swatch-ring, #fff)";
      pickNew();
    });
    swatches.push(sw);
    colorRow.appendChild(sw);
  }
  body.appendChild(el("label", { class: "listen-row" }, [
    newRadio,
    el("div", { class: "grow" }, [
      el("div", { text: "这是新的人 → 建档到本地声纹库" }),
      nameInput,
      dupHint,
      colorRow,
    ]),
  ]));

  // ---- 撤销认名 ----
  const unRadio = el("input", { type: "radio", name: radioName, value: "__unassign__" });
  unRadio.addEventListener("change", () => { mode = "unassign"; });
  body.appendChild(el("label", { class: "listen-row" }, [
    unRadio,
    el("span", { text: "撤销认名（改回「新说话人」，并剔除已污染的声纹样本）" }),
  ]));

  // ---- 无需识别（T-202）----
  // 旁听者/路人只说了一两句：不建档、不算待确认 —— 与 unassign 的区别是这是
  // **终局判定**（corrected=1，机器重认不再碰），工程因此能正常定稿。
  // 不写声纹库 → 不需要知情同意。
  const nnRadio = el("input", { type: "radio", name: radioName, value: "__no_need__" });
  nnRadio.addEventListener("change", () => { mode = "no_need"; });
  body.appendChild(el("label", { class: "listen-row" }, [
    nnRadio,
    el("div", { class: "grow" }, [
      el("div", { text: "无需识别（旁听者/路人：不建档、不算待确认，工程可直接定稿）" }),
      el("div", { class: "small muted",
        text: "适合只说了一两句、你不关心是谁的人 —— 若之前误认给了某人，会一并撤销其声纹样本。" }),
    ]),
  ]));

  // ---- 应用范围 ----
  const applyBox = el("input", { type: "checkbox", style: { marginRight: "6px" } });
  applyBox.checked = true;
  body.appendChild(el("label", { class: "chip", style: { marginTop: "12px" } }, [
    applyBox, document.createTextNode("应用到该说话人全部 " + card.utterance_count + " 段"),
  ]));
  body.appendChild(el("div", { class: "small muted", style: { marginTop: "4px" },
    text: "取消勾选 → 只改最长的那一句，标记为「手动指定」（不影响整组）。" }));

  // ---- 知情同意（T-162）----
  // 建档 / 确认认名会把这段声音写进本地声纹库：先要一句「已获得本人同意」，并留痕可查。
  const consentBox = el("input", { type: "checkbox", style: { marginRight: "6px" } });
  body.appendChild(el("label", { class: "chip", style: { marginTop: "8px" } }, [
    consentBox, document.createTextNode("已获得该说话人同意，其声音可存入本地声纹库"),
  ]));

  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const d = dialog(title, body, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  onDialogGone(d.root, () => seg.destroy());

  btnSave.addEventListener("click", async () => {
    const payload = { apply_all: applyBox.checked };
    if (!payload.apply_all) {
      const rep = reps[0];
      if (!rep) { toast("没有可用于单句改派的片段", "error"); return; }
      payload.utterance_id = rep.utterance_id;
    }
    if (mode === "new") {
      const nm = nameInput.value.trim();
      if (!nm) { toast("新建人员请填写姓名", "error"); nameInput.focus(); return; }
      // T-215：同名一律不许建（后端也会 409，这里先拦，省一次往返和一次「为什么被拒」的困惑）
      const dup = checkDup();
      if (dup) { toastError(new Error(dupSpeakerHint(dup))); nameInput.focus(); return; }
      payload.action = "new";
      payload.name = nm;
      payload.color = chosenColor;
    } else if (mode === "unassign") {
      payload.action = "unassign";
    } else if (mode === "no_need") {
      payload.action = "no_need";
    } else {
      if (mode !== "confirm" || !choice) {
        toast("请先选择处理方式：确认是某个人，或在下方填姓名建档", "error");
        return;
      }
      payload.action = "confirm";
      payload.speaker_id = choice;
    }
    if (payload.action === "new" || payload.action === "confirm") {
      if (!consentBox.checked) {
        toast("请先勾选「已获得说话人同意」（同意记录会留痕、可查）", "error");
        return;
      }
      payload.consent = true;
    }
    btnSave.disabled = true;
    try {
      // S1 T-103：调用方包了撤销栈就交给它执行（它会连带刷新）；没有则退回首版直连。
      const res = o.run ? await o.run(payload) : await VS.resolveSpeaker(pid, raw, payload);
      if (payload.action === "unassign") toast("已撤销认名，剔除样本 " + (res.revoked_samples || 0) + " 条", "ok");
      else if (payload.action === "no_need") toast("已标为无需识别（" + (res.applied || 0) + " 句）", "ok");
      else if (!payload.apply_all) toast("已改这一句（手动指定）", "ok");
      else toast("已应用到 " + (res.applied || card.utterance_count) + " 段", "ok");
      d.close();
      if (o.onSaved) await o.onSaved();
    } catch (err) {
      // T-215 兜底：即使本地预检漏了（清单刚被别处改过），同名冲突也换成行动指引
      if (err && err.code === "DUPLICATE_SPEAKER_NAME") toastError(new Error(dupSpeakerHint({ name: nameInput.value.trim() })));
      else toastError(err);
    } finally {
      btnSave.disabled = false;
    }
  });

  return d;
}

/**
 * 单句改派弹窗：PATCH /utterances/{uid} → match_state=manual + corrected=1（TC-057）。
 * @param {{pid:string, utt:object, speakerIndex:Array, run?:Function, onSaved?:Function}} o
 */
export async function openUttDialog(o) {
  const pid = o.pid;
  const utt = o.utt;
  const seg = createSegmentPlayer(pid);
  const lib = (o.speakerIndex || []).filter((s) => !s.archived);
  let chosen = utt.speaker_id || "";
  // T-207：单句弹窗也要能标「无需识别」。此前只有整组弹窗/批量条/区间改派有入口，
  // 而用户处理旁听者最常走的就是逐句 ✎ —— 入口不齐会让人以为功能不存在。
  let noNeed = false;

  const body = el("div");
  body.appendChild(el("div", { class: "listen-row" }, [
    el("span", { class: "mono small muted", text: fmtClock(utt.start_ms) + " → " + fmtClock(utt.end_ms) }),
    el("div", { class: "grow" }, [el("div", { class: "txt", style: { whiteSpace: "normal" }, text: utt.text })]),
  ]));
  const btnListen = el("button", { class: "btn xs", type: "button", text: "▶ 试听这一句" });
  const btnText = el("button", { class: "btn xs ghost", type: "button", text: "改文字" });
  btnListen.addEventListener("click", async () => {
    if (seg.isPlaying) { seg.stop(); btnListen.textContent = "▶ 试听这一句"; return; }
    try {
      await seg.play(utt.start_ms, utt.end_ms);
      btnListen.textContent = "⏸ 停止";
    } catch (err) { toastError(err); }
  });
  seg.onEnded = () => { btnListen.textContent = "▶ 试听这一句"; };
  body.appendChild(el("div", { class: "row", style: { margin: "8px 0 12px" } }, [btnListen, btnText]));

  body.appendChild(el("div", { class: "small muted", text: "改判给：", style: { marginBottom: "6px" } }));
  const listHost = el("div", { style: { maxHeight: "240px", overflowY: "auto" } });
  if (!lib.length) listHost.appendChild(el("div", { class: "small muted", text: "声纹库为空 —— 请先在说话人卡片里建档。" }));
  // 优化点6：每个库内人员带 ▶ 历史样本试听 —— 「这句其实是王五」时，
  // 不用关弹窗去声纹库页翻样本，直接点播对比再改判。
  const playingPerson = { btn: null, audio: null };
  for (const s of lib) {
    const radio = el("input", { type: "radio", name: "vs-utt-" + utt.id, value: s.id });
    if (s.id === chosen) radio.checked = true;
    radio.addEventListener("change", () => { chosen = s.id; noNeed = false; });
    const playBtn = el("button", { class: "btn xs ghost", type: "button", text: "▶",
      title: "试听「" + s.name + "」的历史样本" });
    playBtn.addEventListener("click", async (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      if (playingPerson.btn === playBtn && playingPerson.audio) {
        playingPerson.audio.pause();
        playingPerson.audio = null;
        playingPerson.btn.textContent = "▶";
        playingPerson.btn = null;
        return;
      }
      if (playingPerson.audio) { playingPerson.audio.pause(); playingPerson.audio = null; }
      if (playingPerson.btn) { playingPerson.btn.textContent = "▶"; }
      playBtn.textContent = "…";
      try {
        const url = await firstSampleUrl(s.id);
        if (!url) {
          toast("「" + s.name + "」暂无可试听的历史样本", "info");
          playBtn.textContent = "▶";
          return;
        }
        const audio = new Audio(url);
        playingPerson.audio = audio;
        playingPerson.btn = playBtn;
        audio.onended = () => {
          playBtn.textContent = "▶";
          if (playingPerson.audio === audio) { playingPerson.audio = null; playingPerson.btn = null; }
        };
        await audio.play();
        playBtn.textContent = "⏸";
      } catch (err) {
        toastError(err);
        playBtn.textContent = "▶";
      }
    });
    listHost.appendChild(el("label", { class: "listen-row", style: { cursor: "pointer" } }, [
      radio,
      el("i", { class: "swatch", style: { background: s.color || "#3b82f6" } }),
      el("span", { class: "grow", text: s.name }),
      s.id === utt.speaker_id ? el("span", { class: "tag", text: "当前" }) : null,
      playBtn,
    ]));
  }
  body.appendChild(listHost);

  // ---- S9：单句建档 ----
  // 为什么要有这一块：整组认名时短句会被有意留空 speaker_id（short_follow 策略），于是
  // 「说话人 2」这种组在右侧卡片上顶着别人的名字，逐字稿里却满屏是「说话人 2」——
  // 用户听清这一句是谁，就该能就地建档，而不必先去找同组里更长的一句。
  const durMs = Math.max(0, Number(utt.end_ms || 0) - Number(utt.start_ms || 0));
  const enrollHost = el("div", { style: { marginTop: "12px", borderTop: "1px solid var(--line)", paddingTop: "10px" } });
  enrollHost.appendChild(el("div", { class: "small muted", style: { marginBottom: "6px" },
    text: "或者，直接用这一句建声纹（不必先去找同组更长的一句）：" }));
  const btnEnrollNew = el("button", { class: "btn xs", type: "button", text: "＋ 新建人员" });
  const btnEnrollAdd = el("button", { class: "btn xs ghost", type: "button", text: "存为既有人员的样本" });
  enrollHost.appendChild(el("div", { class: "row", style: { gap: "6px" } }, [btnEnrollNew, btnEnrollAdd]));
  if (durMs > 0 && durMs < 1500) {
    enrollHost.appendChild(el("div", { class: "xs", style: { color: "var(--warn)", marginTop: "6px" },
      text: "⚠ 这一句只有 " + (durMs / 1000).toFixed(1) + "s（短于默认建库下限 1.5s）—— 建档很可能被拒绝，" +
        "建议改挑同组里更长的一句。" }));
  }
  const enrollForm = el("div", {});
  enrollHost.appendChild(enrollForm);
  body.appendChild(enrollHost);

  /** 展开建档小表单：new = 用这一句建新人员；confirm = 把这一句补进既有人员。 */
  const openEnrollForm = (mode) => {
    const errBox = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "6px" } });
    const nameInput = el("input", { type: "text", placeholder: "姓名 / 代号（例：张总、说话人2-李工）" });
    // T-215：与整组弹窗同一把尺子 —— 开录时就知道这个名字库里有没有，别等提交被退回
    const dupHint = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "4px" } });
    const spkSel = el("select", {});
    for (const s of lib) spkSel.appendChild(el("option", { value: s.id, text: s.name }));
    const consent = el("input", { type: "checkbox" });
    const picked = { color: COLOR_CHOICES[0] };
    const swatches = el("div", { class: "row", style: { gap: "4px" } },
      COLOR_CHOICES.map((c) => {
        const b = el("i", { style: { background: c, width: "16px", height: "16px", cursor: "pointer",
          borderRadius: "3px" } });
        b.addEventListener("click", () => {
          picked.color = c;
          for (const n of swatches.children) n.style.outline = "";
          b.style.outline = "2px solid var(--swatch-ring, #fff)";
        });
        return b;
      }));
    swatches.children[0].style.outline = "2px solid var(--swatch-ring, #fff)";
    const rows = [];
    if (mode === "new") {
      rows.push(el("div", { class: "field" }, [el("span", { text: "姓名" }), nameInput]));
      rows.push(dupHint);
      rows.push(el("div", { class: "field" }, [el("span", { text: "颜色" }), swatches]));
    } else {
      rows.push(el("div", { class: "field" }, [el("span", { text: "存进谁" }), spkSel]));
    }
    rows.push(el("label", { class: "chip", style: { margin: "8px 0" } }, [
      consent, el("span", { text: " 已获得说话人同意（这段声音会存进本地声纹库）" }),
    ]));
    const btnGo = el("button", { class: "btn primary sm",
      text: mode === "new" ? "建档并录入这一句" : "存为样本" });
    const btnCancel = el("button", { class: "btn xs ghost", type: "button", text: "取消",
      onclick: () => enrollForm.replaceChildren() });
    enrollForm.replaceChildren(el("div", { class: "card tight", style: { marginTop: "8px" } }, [
      ...rows,
      el("div", { class: "row", style: { gap: "6px", marginTop: "8px" } }, [btnGo, btnCancel]),
      errBox,
    ]));
    const checkDup = () => {
      const dup = findDupSpeaker(nameInput.value, lib);
      dupHint.textContent = dup ? dupSpeakerHint(dup) : "";
      nameInput.style.borderColor = dup ? "var(--bad)" : "";
      return dup;
    };
    if (mode === "new") nameInput.addEventListener("input", checkDup);
    btnGo.addEventListener("click", async () => {
      const payload = { action: mode, consent: consent.checked };
      if (mode === "new") {
        payload.name = nameInput.value.trim();
        payload.color = picked.color;
        if (!payload.name) { errBox.textContent = "请填写姓名"; return; }
        // T-215：同名一律不许建（与整组弹窗、后端三处校验同一口径）
        const dup = checkDup();
        if (dup) { errBox.textContent = dupSpeakerHint(dup); return; }
      } else {
        payload.speaker_id = spkSel.value;
        if (!payload.speaker_id) { errBox.textContent = "声纹库里还没有人，请用「＋ 新建人员」"; return; }
      }
      if (!payload.consent) { errBox.textContent = "请先勾选「已获得说话人同意」"; return; }
      btnGo.disabled = true;
      errBox.textContent = "";
      try {
        const r = await VS.enrollUtterance(pid, utt.id, payload);
        toast((mode === "new" ? "已建档「" + r.name + "」" : "已存为「" + r.name + "」的样本") +
          "（这一句 " + (Number(r.dur_ms || 0) / 1000).toFixed(1) + "s）", "ok");
        d.close();
        if (o.onSaved) await o.onSaved();
      } catch (err) {
        // 后端对短句的拒绝本身就是一句人话（含下限秒数），原样显示比「操作失败」有用得多。
        // T-215：同名冲突（409）统一换成「先选他 / 换名字」的行动指引，别只丢一个错误码。
        errBox.textContent = err && err.code === "DUPLICATE_SPEAKER_NAME"
          ? dupSpeakerHint(findDupSpeaker(nameInput.value, lib) || { name: nameInput.value.trim() })
          : (err && err.message) ? err.message : String(err);
        toastError(err);
      } finally { btnGo.disabled = false; }
    });
  };
  btnEnrollNew.addEventListener("click", () => openEnrollForm("new"));
  btnEnrollAdd.addEventListener("click", () => {
    if (!lib.length) { toast("声纹库还是空的，先点「＋ 新建人员」", "info"); return; }
    openEnrollForm("confirm");
  });

  // ---- 无需识别（T-207，与整组弹窗 T-202 同语义）----
  const nnRadio = el("input", { type: "radio", name: "vs-utt-" + utt.id, value: "__no_need__" });
  nnRadio.addEventListener("change", () => { noNeed = true; chosen = ""; });
  body.appendChild(el("div", { style: { marginTop: "12px", borderTop: "1px solid var(--line)", paddingTop: "10px" } }, [
    el("label", { class: "listen-row", style: { cursor: "pointer" } }, [
      nnRadio,
      el("div", { class: "grow" }, [
        el("div", { text: "无需识别（旁听者/路人：不建档、不算待确认）" }),
        el("div", { class: "small muted",
          text: "适合只说了一两句、你不关心是谁的人 —— 标完这一句即定稿；若之前误认给了某人，会一并撤销其声纹样本。" }),
      ]),
    ]),
  ]));

  const btnSave = el("button", { class: "btn primary", text: "改判这一句" });
  const d = dialog("单句改判 / 建档", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  onDialogGone(d.root, () => {
    if (playingPerson.audio) { try { playingPerson.audio.pause(); } catch { /* 已停 */ } }
    seg.destroy();
  });

  btnText.addEventListener("click", () => {
    d.close();
    openTextDialog({ pid, utt, onSaved: o.onSaved });
  });

  btnSave.addEventListener("click", async () => {
    if (noNeed) {
      btnSave.disabled = true;
      try {
        if (o.runNoNeed) await o.runNoNeed();
        else await VS.resolveSpeaker(pid, utt.speaker_raw,
          { action: "no_need", apply_all: false, utterance_id: utt.id });
        toast("已标为无需识别（这一句）", "ok");
        d.close();
        if (o.onSaved) await o.onSaved();
      } catch (err) { toastError(err); } finally { btnSave.disabled = false; }
      return;
    }
    if (!chosen) { toast("请选择一个人", "error"); return; }
    btnSave.disabled = true;
    try {
      if (o.run) await o.run({ speaker_id: chosen });
      else await VS.patchUtterance(pid, utt.id, { speaker_id: chosen });
      toast("已改判（标记为手动指定）", "ok");
      d.close();
      if (o.onSaved) await o.onSaved();
    } catch (err) {
      toastError(err);
    } finally {
      btnSave.disabled = false;
    }
  });
  return d;
}

/** 单句改文字弹窗。 */
export async function openTextDialog(o) {
  const pid = o.pid;
  const utt = o.utt;
  const ta = el("textarea", { rows: 5, style: { width: "100%" } });
  ta.value = utt.text || "";
  const body = el("div", {}, [
    el("div", { class: "small muted mono", style: { marginBottom: "6px" }, text: fmtClock(utt.start_ms) }),
    ta,
  ]);
  const btnSave = el("button", { class: "btn primary", text: "保存文本" });
  const d = dialog("修改文字", body, {
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnSave],
  });
  btnSave.addEventListener("click", async () => {
    const v = ta.value.trim();
    if (!v) { toast("内容不能为空", "error"); return; }
    btnSave.disabled = true;
    try {
      await VS.patchUtterance(pid, utt.id, { text: v });
      toast("已保存", "ok");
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
