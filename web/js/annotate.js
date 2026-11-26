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

/* ---------------- 自动配色引擎（T-221，与 src/util/color.py 是同一份算法）----------------
 *
 * 为什么前端也要有一份：用户在标注弹窗里能看到「系统将要给他分配的颜色」，
 * 若这个预览色与后端真正存下的颜色不一致，用户就会看到「预览一个色、存完另一个色」。
 * 所以这里**逐行照抄** colorsys.hls_to_rgb 的公式与 δE 的算法，保证同一输入同一输出
 * （tests/test_frontend_flow.py 有 node ↔ python 的逐值比对）。
 *
 * 改动纪律：这一段任何一个常数或运算顺序变了，src/util/color.py 必须同步改。 */

const GOLDEN_ANGLE = 137.508;   // 色相铺开步长：任意前缀两两都不会挤在一起
const PALETTE_SAT = 0.62;       // 与后端 _SAT 同值
const PALETTE_LIGHT = 0.52;     // 与后端 _LIGHT 同值
const HUE_STEP = 6;             // 候选色相步长（60 个候选）

/** Python 的 % 语义（结果恒非负）。JS 的 % 对负数返回负数，直接用会让色相落到环外。 */
function pyMod(a, b) { return ((a % b) + b) % b; }

/** 0~1 → 0~255，四舍五入（.5 向上）。与 Python int(v+0.5) 同口径。 */
function channelToByte(v) {
  return Math.floor(Math.max(0, Math.min(1, v)) * 255 + 0.5);
}

const ONE_THIRD = 1.0 / 3.0;
const ONE_SIXTH = 1.0 / 6.0;
const TWO_THIRD = 2.0 / 3.0;

/** colorsys._v 的移植。参数顺序与 Python 一致：(m1, m2, hue)。 */
function hueChannel(m1, m2, hue) {
  const h = pyMod(hue, 1.0);
  if (h < ONE_SIXTH) return m1 + (m2 - m1) * h * 6.0;
  if (h < 0.5) return m2;
  if (h < TWO_THIRD) return m1 + (m2 - m1) * (TWO_THIRD - h) * 6.0;
  return m1;
}

/** colorsys.hls_to_rgb 的逐行移植。 */
function hlsToRgb(h, l, s) {
  if (s === 0.0) return [l, l, l];
  const m2 = l <= 0.5 ? l * (1.0 + s) : l + s - (l * s);
  const m1 = 2.0 * l - m2;
  return [hueChannel(m1, m2, h + ONE_THIRD), hueChannel(m1, m2, h), hueChannel(m1, m2, h - ONE_THIRD)];
}

function bytesToHex(rgb) {
  return "#" + rgb.map(channelToByte).map((v) => v.toString(16).toUpperCase().padStart(2, "0")).join("");
}

/** 色相 0-360 + 饱和/明度 → '#RRGGBB'（与后端 hls_to_hex 同值）。 */
export function hlsToHex(hue, sat, light) {
  return bytesToHex(hlsToRgb(pyMod(hue, 360.0) / 360.0, light, sat));
}

function parseHex(color) {
  const m = /^#?([0-9a-fA-F]{6})$/.exec(String(color == null ? "" : color).trim());
  if (!m) return null;
  const h = m[1];
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}

function srgbLinear(c) {
  const x = c / 255.0;
  return x <= 0.04045 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
}

function labF(t) {
  const d = 6.0 / 29.0;
  return t > Math.pow(d, 3) ? Math.pow(t, 1.0 / 3.0) : t / (3.0 * d * d) + 4.0 / 29.0;
}

/** '#RRGGBB' → CIELAB(D65)。非法输入按中灰（与后端一致）。 */
export function hexToLab(color) {
  const rgb = parseHex(color);
  if (!rgb) return [50.0, 0.0, 0.0];
  const [r, g, b] = rgb.map(srgbLinear);
  const x = r * 0.4124 + g * 0.3576 + b * 0.1805;
  const y = r * 0.2126 + g * 0.7152 + b * 0.0722;
  const z = r * 0.0193 + g * 0.1192 + b * 0.9505;
  const fx = labF(x / 0.95047);
  const fy = labF(y / 1.0);
  const fz = labF(z / 1.08883);
  return [116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)];
}

function labDistance(a, b) {
  const d0 = a[0] - b[0], d1 = a[1] - b[1], d2 = a[2] - b[2];
  return Math.sqrt(d0 * d0 + d1 * d1 + d2 * d2);
}

/** CIE76 色差。 */
export function deltaE(a, b) { return labDistance(hexToLab(a), hexToLab(b)); }

const PALETTE_CANDIDATES = (() => {
  const out = [];
  for (let hue = 0; hue < 360; hue += HUE_STEP) out.push(hlsToHex(hue, PALETTE_SAT, PALETTE_LIGHT));
  return out;
})();
const PALETTE_CANDIDATE_LABS = PALETTE_CANDIDATES.map(hexToLab);

/** 按序号稳定取色（黄金角铺开）。仅用于「空库的第一个色」与老包的兜底回填 ——
 *  正常分配走 suggestColor / distinctColors 的贪心（见下），那个更能分开人。 */
export function paletteColorAt(index) {
  return hlsToHex(pyMod(Number(index) * GOLDEN_ANGLE, 360.0), PALETTE_SAT, PALETTE_LIGHT);
}

/** 在候选色里挑「到 labs 的最小距离最大」的那一个（平手取下标靠前，无随机数）。 */
function farthestFrom(labs) {
  if (!labs.length) return paletteColorAt(0);
  let best = paletteColorAt(0);
  let bestScore = -1.0;
  for (let i = 0; i < PALETTE_CANDIDATES.length; i += 1) {
    const lc = PALETTE_CANDIDATE_LABS[i];
    let score = Infinity;
    for (const le of labs) {
      const d0 = lc[0] - le[0], d1 = lc[1] - le[1], d2 = lc[2] - le[2];
      score = Math.min(score, Math.sqrt(d0 * d0 + d1 * d1 + d2 * d2));
    }
    if (score > bestScore) { bestScore = score; best = PALETTE_CANDIDATES[i]; }
  }
  return best;
}

/** 整库重排：n 个尽量互不相撞的颜色。**与后端 distinct_colors 同算法**（逐轮贪心），
 *  不是「第 i 个 = 黄金角第 i 步」—— 后者 25 人时最坏一对色差只有 6.6（会看错人）。
 *  与自动配色共用同一条路径，纯自动分配长起来的库点重排时不会有人的颜色被改。 */
export function distinctColors(n) {
  const out = [];
  const labs = [];
  for (let i = 0; i < Math.max(0, Math.floor(n)); i += 1) {
    const pick = farthestFrom(labs);
    out.push(pick);
    labs.push(hexToLab(pick));
  }
  return out;
}

/** 从候选色里挑「离既有色最远」的一个（最大化**最小**色差）。平手取下标靠前者 — 无随机数。
 *  @param {string|Array<string>|null} existing 库里已用的颜色 */
export function suggestColor(existing) {
  let pairs;
  // 认不出的脏色直接淘汰：它若按中灰参与计算，就是一个假的「已占用」竞争者。
  if (typeof existing === "string" || existing == null) pairs = parseHex(existing) ? [existing] : [];
  else pairs = Array.from(existing).filter((c) => c && parseHex(c));
  if (!pairs.length) return paletteColorAt(0);
  const labs = pairs.map(hexToLab);
  return farthestFrom(labs);
}

/* ---------------- 声纹属性 + 标签（S10 T-222/T-223）----------------
 *
 * 属性（性别/生日/爱好）与标签在两个「新建人员」入口（工程页整组弹窗、单句建档）
 * 和声纹库编辑弹窗里都要出现。三处各写一遍必然长歪（一处说「男」一处说「男性」），
 * 所以表单主体只在这里实现一次，各入口按需挂载。
 *
 * 性别标「必填」：它是画像分析里区分「同一个人」的强特征，也是用户最容易填的一项；
 * 生日/爱好/标签留空都行。但**必填只在界面把关**（后端不强制）—— 库里在性别字段
 * 出现之前建的档案都还没有它，在数据层硬性要求会让老库直接不可用。
 */

export const GENDER_OPTIONS = [
  { value: "", label: "请选择" },
  { value: "male", label: "男" },
  { value: "female", label: "女" },
  { value: "other", label: "其他" },
];

/**
 * 标签清单的短时缓存（3 秒）。
 *
 * 为什么要有缓存：整组弹窗、单句建档、声纹库筛选条三处都要这份清单，而用户常常
 * 连着开好几个弹窗。每次现拉一遍既慢又会让「刚建的标签」在某些弹窗里看不到。
 * 3 秒足够覆盖「连续操作」这个场景，又不会让别处的新标签长时间不出现。
 * 建/改/删标签后由调用方 invalidateTags() 主动失效，保证即刻可见。
 */
let _tagsCache = { at: 0, items: null };
const TAGS_TTL_MS = 3000;

export async function loadTags(force = false) {
  const now = Date.now();
  if (!force && _tagsCache.items && now - _tagsCache.at < TAGS_TTL_MS) return _tagsCache.items;
  try {
    const r = await VS.tags();
    _tagsCache = { at: now, items: (r.items || []) };
  } catch {
    _tagsCache = { at: now, items: _tagsCache.items || [] };
  }
  return _tagsCache.items;
}

export function invalidateTags() { _tagsCache = { at: 0, items: null }; }

/** 性别下拉。必填与否只影响placeholder文案，校验在调用方。 */
export function genderSelect(value) {
  const sel = el("select", {});
  for (const o of GENDER_OPTIONS) sel.appendChild(el("option", { value: o.value, text: o.label }));
  sel.value = String(value || "");
  return sel;
}

/** 属性输入组（性别 / 生日 / 爱好）。返回 { host, values() } —— 调用方只管取值。 */
export function speakerAttrInputs(o) {
  const opts = o || {};
  const gender = genderSelect(opts.gender);
  const birthday = el("input", { type: "text", value: opts.birthday || "",
    placeholder: "例：1985-03-12 或 03-12（可只填月日）" });
  const hobbies = el("input", { type: "text", value: opts.hobbies || "",
    placeholder: "可选：跑步、围棋、摄影…" });
  const host = el("div", {}, [
    el("label", { class: "field" }, [
      el("span", { text: "性别" + (opts.requireGender ? "（必填）" : "") }), gender,
    ]),
    el("label", { class: "field" }, [el("span", { text: "生日" }), birthday]),
    el("label", { class: "field" }, [el("span", { text: "爱好" }), hobbies]),
  ]);
  return {
    host,
    gender,
    values: () => ({
      gender: gender.value,
      birthday: birthday.value.trim(),
      hobbies: hobbies.value.trim(),
    }),
  };
}

/**
 * 标签选择器：可多选、可现场新建、可删除（删除是全局的，会问一次）。
 *
 * @param {object} o
 * @param {Array}  o.tags      全部标签 [{id,name,count}]
 * @param {Array}  [o.selected] 已选标签 id
 * @param {boolean}[o.manage]   是否显示「删除标签」（编辑档案时给，选人时不给）
 * @returns {{host: HTMLElement, selected: () => Array<string>}}
 */
export function tagPicker(o) {
  const opts = o || {};
  const store = { all: (opts.tags || []).slice() };
  const chosen = new Set((opts.selected || []).map(String));
  const chipBox = el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } });
  const input = el("input", { type: "text", placeholder: "新标签名", style: { width: "120px" } });
  const btnAdd = el("button", { class: "btn xs ghost", type: "button", text: "＋ 新建" });
  const hint = el("div", { class: "small muted", style: { marginTop: "6px" } });

  const render = () => {
    chipBox.replaceChildren();
    if (!store.all.length) {
      chipBox.appendChild(el("span", { class: "small muted", text: "还没有标签 —— 在右侧输入名字新建一个。" }));
    }
    for (const t of store.all) {
      const on = chosen.has(String(t.id));
      const chip = el("button", {
        class: "tag" + (on ? " auto" : ""),
        type: "button", "aria-pressed": on ? "true" : "false",
        style: { cursor: "pointer", opacity: on ? "1" : "0.65" },
        text: t.name + (t.count ? " " + t.count : ""),
        title: on ? "点击取消选择" : "点击选中",
      });
      chip.addEventListener("click", () => {
        if (on) chosen.delete(String(t.id)); else chosen.add(String(t.id));
        render();
      });
      if (opts.manage) {
        const x = el("button", { type: "button",
          style: { marginLeft: "4px", cursor: "pointer", opacity: "0.7" },
          text: "✕", title: "删除这个标签（所有人身上都会被移除）" });
        x.addEventListener("click", async (ev) => {
          ev.stopPropagation();
          if (!window.confirm("删除标签「" + t.name + "」？它会从所有人员身上移除（人员本身不受影响）。")) return;
          try {
            await VS.deleteTag(t.id);
            invalidateTags();
            store.all = store.all.filter((x2) => String(x2.id) !== String(t.id));
            chosen.delete(String(t.id));
            hint.textContent = "已删除标签「" + t.name + "」";
            render();
          } catch (err) { toastError(err); }
        });
        chip.appendChild(x);
      }
      chipBox.appendChild(chip);
    }
  };
  const addTag = async () => {
    const nm = input.value.trim();
    if (!nm) { toast("请先填标签名", "info"); return; }
    btnAdd.disabled = true;
    try {
      // 后端对同名标签返回已有那一个（existed=true）：用户「新建」了一个已存在的名字，
      // 意图是「用这个标签」，所以这里直接选中它，而不是报一个错。
      const r = await VS.createTag(nm);
      invalidateTags();
      const t = r && r.tag ? r.tag : null;
      if (t) {
        if (!store.all.some((x) => String(x.id) === String(t.id))) store.all.push(t);
        chosen.add(String(t.id));
        hint.textContent = r.existed ? "「" + t.name + "」已存在，已为你选中" : "已新建标签「" + t.name + "」";
      }
      input.value = "";
      render();
    } catch (err) {
      toastError(err);
    } finally {
      btnAdd.disabled = false;
    }
  };
  btnAdd.addEventListener("click", addTag);
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); addTag(); }
  });
  render();
  const host = el("div", {}, [
    el("div", { class: "small", text: "标签（用于选人时快速筛选）", style: { marginBottom: "6px" } }),
    chipBox,
    el("div", { class: "row", style: { gap: "6px", marginTop: "8px", alignItems: "center" } },
      [input, btnAdd]),
    hint,
  ]);
  return { host, selected: () => Array.from(chosen) };
}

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
  const reps = Array.isArray(card.representatives) ? card.representatives : [];
  const lib = (o.speakerIndex || []).filter((s) => !s.archived);
  let matchData = null;
  try {
    matchData = await VS.speakerMatches(pid, raw, card.kind === "unnamed");
  } catch {
    // 排行只是辅助证据；失败时仍可确认原归属或直接建档。
  }
  let cands = Array.isArray(matchData && matchData.items)
    ? matchData.items
    : (Array.isArray(card.candidates) ? card.candidates : []);
  // 排行算不出来（整组全是短句 / 比对失败）≠ 把库藏起来：库内全员兜底列出（标「未比对」），
  // 用户听完代表片段仍可直接指认已有人员，而不是被迫给库里已有的人重复建档。
  const unranked = !cands.length && lib.length > 0;
  if (unranked) {
    cands = lib.map((s) => ({ speaker_id: s.id, name: s.name, color: s.color, score: null, pct: null }));
  }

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

  // 混组提示（bug2）：这一组里既有「已认给某人」的句子，又有还挂着「说话人 N」的句子。
  // 典型成因是 AB 被认成同一人、用户把 B 那批撤销了认名。不点破的话，用户会以为整组
  // 都是某个人，也就找不到「说话人2」了。这里说明「本组确认只会写没被撤销的句子」，
  // 并给出去处（逐句处理 / 独立成新说话人，均在右侧卡片上）。
  const unnamedN = Number(card.unnamed_count || 0);
  const noNeedN = Number(card.no_need_count || 0);
  if (card.speaker_id && unnamedN > 0) {
    body.appendChild(el("div", { class: "small",
      style: { color: "var(--warn)", marginBottom: "10px" },
      text: "⚠ 这一组里还有 " + unnamedN + " 句没有认给任何人（含你撤销过认名的）。"
        + "下面的「确认」只作用于没被撤销的句子。要把这批句子单独认名，请用右侧清单里"
        + "同编号那张「说话人 N」卡（点「给这 N 句认名/建档」），或在卡片上「⧉ 独立成新说话人」"
        + "把它们拎成一个新编号再处理。" }));
  }
  if (noNeedN > 0 && card.kind !== "unnamed") {
    body.appendChild(el("div", { class: "small",
      style: { color: "var(--warn)", marginBottom: "10px" },
      text: (card.speaker_id ? "本组另有 " : "本组有 ") + noNeedN + " 句已标为「无需识别」。你确认整组身份时，"
        + "这些句子会一并恢复并认给所选人员；保存后不会继续残留这个标签。" }));
  }
  // 混组那张「说话人 N」卡（kind="unnamed"）：它本身就代表「还没认名的那批」，所以
  // 这里的动作天然只作用于这批句子（后端 only_unnamed）。不点破的话，用户会以为这一按
  // 会把同编号已认给别人的几百句一起改写，于是不敢动 —— 这正是他「找不到说话人2」之后
  // 的下一步。
  if (card.kind === "unnamed") {
    body.appendChild(el("div", { class: "small",
      style: { color: "var(--warn)", marginBottom: "10px" },
      text: "⚠ 这是同一编号下还没认给任何人的 " + card.utterance_count + " 句（含你撤销过认名的）。"
        + "这里的「确认 / 建档 / 撤销 / 无需识别」都只作用于这 " + card.utterance_count
        + " 句，已认给别人的句子不受影响。" }));
  }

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

  // ---- 全库声纹排行：搜索 + 相似度/相对概率 + 试听 + 确认身份 ----
  body.appendChild(el("div", { class: "divider" }));
  const radioName = "vs-annotate-" + raw;
  const workbench = el("div", { class: "speaker-workbench" });
  workbench.appendChild(el("div", { class: "row", style: { marginBottom: "6px" } }, [
    el("strong", { text: "全库声纹排行" }),
    el("span", { spacer: "", style: { flex: "1" } }),
    el("span", { class: "small muted",
      text: "库内 " + (matchData ? matchData.library_size : lib.length) + " 人 · 只读比对 ¥0" }),
  ]));
  workbench.appendChild(el("div", { class: "small muted", style: { marginBottom: "8px" },
    text: unranked
      ? "这一组没有可计算相似度的长片段（多为短句），已列出库内全部人员：请试听代表片段后直接指认；确实都不是，再到下方新建档案。"
      : "先听代表片段；相似度较高就直接确认身份。找不到合适的人，再到下方新建人员声纹档案。" }));
  const searchInput = el("input", {
    type: "search",
    class: "speaker-search",
    placeholder: "检索姓名（模糊匹配）",
    "aria-label": "检索姓名",
  });
  workbench.appendChild(searchInput);
  if (!mode && topPct && topPct < MIN_PRESELECT_PCT) {
    workbench.appendChild(el("div", { class: "small", style: {
      marginTop: "8px", padding: "6px 10px", borderRadius: "6px",
      background: "rgba(245,158,11,0.12)", color: "var(--warn-fg, #f5c14e)",
    }, text: "最相似的人也只有 " + topPct.toFixed(0)
      + "% 相对可能性，系统不替你猜。请试听比较，或直接建档。" }));
  }
  const rankHost = el("div", { class: "speaker-rank-list" });
  workbench.appendChild(rankHost);

  function renderRanking() {
    const q = String(searchInput.value || "").trim().toLowerCase();
    const shown = cands.filter((c) => !q || String(c.name || "").toLowerCase().includes(q));
    rankHost.replaceChildren();
    if (!shown.length) {
      rankHost.appendChild(el("div", { class: "small muted", style: { padding: "10px 0" },
        text: cands.length ? "库里没有叫这个名字的人 —— 确认拼写，或在下方新建档案。" : "声纹库还没有人可比，请在下方建档。" }));
      return;
    }
    shown.forEach((c, idx) => {
      const scored = c.score !== null && c.score !== undefined;
      const radio = el("input", { type: "radio", name: radioName, value: c.speaker_id });
      if (mode === "confirm" && choice === c.speaker_id) radio.checked = true;
      const row = el("label", {
        class: "listen-row speaker-rank-row" + (idx === 0 && !q && scored ? " best" : ""),
        style: { cursor: "pointer" },
      }, [
        radio,
        el("i", { class: "swatch", style: { background: c.color || "#3b82f6" } }),
        el("div", { class: "grow" }, [
          el("strong", { text: c.name || "（未命名）" }),
          el("div", { class: "txt", text: scored
            ? "声纹相似度 " + Number(c.score).toFixed(3)
              + " · 相对可能性 " + (Number(c.pct || 0) * 100).toFixed(0) + "%"
            : "未比对（无可建库长片段）· 试听代表片段后人工指认" }),
        ]),
        scored ? pctWidget(c.pct) : el("span", { class: "tag", text: "未比对" }),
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
          await playCompare(pid, reps[0], sampleUrl, {
            onStep: (step) => {
              cmpState.textContent = step === "current" ? "▶ 当前片段"
                : step === "candidate" ? "▶ 历史样本" : "✓ 播完";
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
      rankHost.appendChild(row);
    });
  }
  searchInput.addEventListener("input", renderRanking);
  renderRanking();
  body.appendChild(workbench);

  // ---- 新人建档 ----
  body.appendChild(el("div", { class: "divider" }));
  const newRadio = el("input", { type: "radio", name: radioName, value: "__new__" });
  const nameInput = el("input", { type: "text", placeholder: "姓名（必填）", style: { marginTop: "6px" } });
  // T-215：重名即时提示。后端也会拦（409），但「敲完名字当场告诉我」比「填完表单再被退回来」好得多。
  const dupHint = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "4px" } });
  const pickNew = () => { mode = "new"; newRadio.checked = true; };
  // S10：属性（性别必填 / 生日 / 爱好）与标签。三处建档入口共用同一套控件。
  const attr = speakerAttrInputs({ requireGender: true });
  const tagPick = tagPicker({ tags: await loadTags(), selected: [] });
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
  // T-221：默认色改成「离库里已有色最远」（不再是 10 色循环 —— 第 11 个人会和第 1 个撞色，
  // 工程页上两行色块一样，用户就分不出谁是谁了）。用户不动就**不提交颜色**，
  // 由后端在入库那一刻现算 —— 连开两个弹窗时，第二个拿到的仍是「含第一个」的分配结果。
  const libColors = lib.map((s) => s.color).filter(Boolean);
  let chosenColor = card.color || suggestColor(libColors);
  let colorTouched = !!card.color;
  const colorRow = el("div", { class: "row", style: { marginTop: "8px", gap: "6px", flexWrap: "wrap" } });
  const swatches = [];
  for (const c of [chosenColor, ...COLOR_CHOICES.filter((x) => x.toUpperCase() !== chosenColor.toUpperCase())]) {
    const sw = el("button", {
      class: "swatch",
      type: "button",
      title: c === chosenColor && !colorTouched ? "系统按「离库里已有色最远」自动分配" : "",
      style: { background: c, width: "18px", height: "18px", borderRadius: "5px", cursor: "pointer",
               outline: c.toLowerCase() === String(chosenColor).toLowerCase() ? "2px solid var(--swatch-ring, #fff)" : "none" },
    });
    sw.addEventListener("click", () => {
      chosenColor = c;
      colorTouched = true;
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
      el("div", { text: "新建人员声纹档案" }),
      nameInput,
      dupHint,
      el("div", { class: "small muted", style: { marginTop: "8px" },
        text: "颜色（默认按「离库里已有色最远」自动分配）" }),
      colorRow,
      attr.host,
      tagPick.host,
    ]),
  ]));

  // ---- 次要操作：不把低频动作和主流程混在一起 ----
  body.appendChild(el("div", { class: "divider" }));
  const secondary = el("div", { class: "speaker-secondary" }, [
    el("strong", { text: "次要操作" }),
    el("div", { class: "small muted", style: { marginTop: "4px" },
      text: "没有合适身份、要撤回，或这一组本身就混了多个人时，从这里处理。" }),
  ]);
  const secondaryRow = el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap", marginTop: "8px" } });
  if (!card.speaker_id || card.kind === "unnamed") {
    const btnNoNeed = el("button", { class: "btn xs ghost", type: "button", text: "无需识别" });
    btnNoNeed.addEventListener("click", () => { mode = "no_need"; choice = ""; syncSaveLabel(); });
    secondaryRow.appendChild(btnNoNeed);
  }
  if (card.speaker_id) {
    const btnUnassign = el("button", {
      class: "btn xs ghost", type: "button", text: "撤销认名",
      title: "改回新说话人，并剔除已污染的声纹样本",
    });
    btnUnassign.addEventListener("click", () => { mode = "unassign"; choice = ""; syncSaveLabel(); });
    secondaryRow.appendChild(btnUnassign);
  }
  if (card.speaker_id && unnamedN > 0) {
    const btnDetach = el("button", {
      class: "btn xs ghost", type: "button", text: "拆出组内未认名句子",
      title: "把本组里还没认名的句子独立成一个新编号，已认名句子不动",
    });
    btnDetach.addEventListener("click", async () => {
      btnDetach.disabled = true;
      try {
        const fn = o.onDetachUnnamed || (() => VS.detachUnnamed(pid, raw));
        const result = await fn();
        d.close();
        toast("已拆出 " + (result.moved || unnamedN) + " 句到「说话人 "
          + (result.new_raw || "?") + "」，可继续认名或建档", "ok", 6000);
        if (o.onSaved) await o.onSaved();
      } catch (err) {
        toastError(err);
      } finally {
        btnDetach.disabled = false;
      }
    });
    secondaryRow.appendChild(btnDetach);
  }
  const btnManualSplit = el("button", {
    class: "btn xs ghost", type: "button", text: "拆分手动选中的句子",
    title: "先在逐字稿勾选混在一起的多个人发言，再执行拆分",
  });
  btnManualSplit.addEventListener("click", () => {
    d.close();
    const splitBtn = document.getElementById("btn-bulk-split");
    if (splitBtn) splitBtn.click();
  });
  secondaryRow.appendChild(btnManualSplit);
  secondary.appendChild(secondaryRow);
  body.appendChild(secondary);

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

  const btnSave = el("button", { class: "btn primary", text: "请选择处理方式" });
  function syncSaveLabel() {
    btnSave.textContent = mode === "new" ? "建档并认名"
      : mode === "unassign" ? "确认撤销认名"
        : mode === "no_need" ? "标为无需识别"
          : mode === "confirm"
            ? (noNeedN > 0 ? "确认并恢复 " + noNeedN + " 句" : "确认身份")
            : "请选择处理方式";
  }
  body.addEventListener("change", syncSaveLabel);
  body.addEventListener("input", syncSaveLabel);
  syncSaveLabel();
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
      // S10：性别必填由界面把关（后端只做白名单校验，不强制 —— 老档案没有这个字段）。
      if (!attr.gender.value) {
        toast("请选择性别（必填）", "error");
        attr.gender.focus();
        return;
      }
      payload.action = "new";
      payload.name = nm;
      // 没改过颜色就不提交 color：入库那一刻由后端按当时的库现算，
      // 避免「连开两个弹窗都自动 → 两个人都拿到同一个色」。
      if (colorTouched && chosenColor) payload.color = chosenColor;
      Object.assign(payload, attr.values());
      payload.tags = tagPick.selected();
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
      if (payload.action === "unassign") {
        // v0.16.8：撤销后这批句子回到「说话人 N」—— 让调用方把右侧那张卡滚到眼前，
        // 用户不必自己在十几张卡里翻找（连续几轮反馈的痛点）。
        if (o.onUnassign) o.onUnassign();
        toast("已撤销认名，剔除样本 " + (res.revoked_samples || 0) + " 条；右侧已定位到「说话人 N」卡", "ok", 6000);
      }
      else if (payload.action === "no_need") toast("已标为无需识别（" + (res.applied || 0) + " 句）", "ok");
      else if (!payload.apply_all) toast("已改这一句（手动指定）", "ok");
      else {
        const restored = Number(res.restored_no_need || 0);
        const target = lib.find((s) => s.id === choice);
        toast(restored
          ? "已恢复 " + restored + " 句无需识别，并认给「" + (target && target.name || "所选人员") + "」"
          : "已应用到 " + (res.applied || card.utterance_count) + " 段", "ok", restored ? 6000 : 3000);
      }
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
  const openEnrollForm = async (mode) => {
    const errBox = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "6px" } });
    const nameInput = el("input", { type: "text", placeholder: "姓名 / 代号（例：张总、说话人2-李工）" });
    // T-215：与整组弹窗同一把尺子 —— 开录时就知道这个名字库里有没有，别等提交被退回
    const dupHint = el("div", { class: "small", style: { color: "var(--bad)", marginTop: "4px" } });
    const spkSel = el("select", {});
    for (const s of lib) spkSel.appendChild(el("option", { value: s.id, text: s.name }));
    const consent = el("input", { type: "checkbox" });
    // S10：单句建档同样要收属性与标签（与整组弹窗同一套控件）。
    const attr = speakerAttrInputs({ requireGender: true });
    const tagPick = tagPicker({ tags: await loadTags(), selected: [] });
    // T-221：自动配色。用户不动就不提交颜色，由后端入库时现算。
    const picked = { color: suggestColor(lib.map((s) => s.color).filter(Boolean)), touched: false };
    const swatches = el("div", { class: "row", style: { gap: "4px", flexWrap: "wrap" } },
      [picked.color, ...COLOR_CHOICES.filter((x) => x.toUpperCase() !== picked.color.toUpperCase())].map((c) => {
        const b = el("button", { type: "button", title: "选择这个颜色",
          style: { background: c, width: "16px", height: "16px", cursor: "pointer",
                   border: "0", borderRadius: "3px" } });
        b.addEventListener("click", () => {
          picked.color = c;
          picked.touched = true;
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
      rows.push(el("div", { class: "field" }, [
        el("span", { text: "颜色（默认自动分配）" }), swatches]));
      rows.push(attr.host);
      rows.push(tagPick.host);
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
        if (!payload.name) { errBox.textContent = "请填写姓名"; return; }
        // T-215：同名一律不许建（与整组弹窗、后端三处校验同一口径）
        const dup = checkDup();
        if (dup) { errBox.textContent = dupSpeakerHint(dup); return; }
        // S10：性别必填（界面把关；后端只做白名单，老档案不因此被挡）
        if (!attr.gender.value) { errBox.textContent = "请选择性别（必填）"; return; }
        if (picked.touched && picked.color) payload.color = picked.color;
        Object.assign(payload, attr.values());
        payload.tags = tagPick.selected();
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
  btnEnrollNew.addEventListener("click", () => { openEnrollForm("new").catch(toastError); });
  btnEnrollAdd.addEventListener("click", () => {
    if (!lib.length) { toast("声纹库还是空的，先点「＋ 新建人员」", "info"); return; }
    openEnrollForm("confirm").catch(toastError);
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
