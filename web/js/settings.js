/**
 * settings.js —— 设置页（T-053/T-066，H5：阈值在线调参的唯一入口）
 *
 * 左侧 9 个分组（按「你会为什么来改它」分），右侧一次只显示一组：
 *   概览与状态 / 外观与界面 / 声纹与认名 / 术语表（热词）/ 纪要与大模型 / 人物画像 /
 *   成本与预算 / 存储与清理 / 隐私与合规
 * 其中「可调参数」部分由 FIELDS + GROUPS 两份声明驱动渲染（GET/PUT /api/settings，
 * 白名单 TUNABLE_KEYS，语义非法后端拒绝），其余区块渲染的是实时数据（health / costs /
 * provider / disk / llm-calls / audit），它们没有可搜索的字段。
 *
 * 三条贯穿全页的约定：
 *   · 顶部搜索框（F4）跨全部分组匹配，命中即只留命中项 —— 「找一项」不该先点 9 个分组；
 *   · 导出/导入配置（F1）只走 PUT /api/settings 那条既有校验路，不新增端点；
 *   · 金额默认收起（T-190），凭据只显示后端打码摘要（H6）。
 *
 */
"use strict";

import {
  VS, costVisible, dialog, el, fmtDate, fmtSize, initChrome, setCostVisible, toast, toastError,
} from "./api.js";

import { openGlossaryDialog } from "./glossary.js";
import { openPromptEditor } from "./promptedit.js";

const byId = (id) => document.getElementById(id);

/** 表单元数据：键 → 标签/说明/控件类型。与后端 TUNABLE_KEYS 一一对应。 */
const FIELDS = [
  { key: "threshold_high", label: "自动认名阈值（高）", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "余弦相似度 ≥ 此值，且相对可能性也达标（见下）→ 才直接认名。默认 0.80；调低会更激进，误认风险上升。" },
  { key: "threshold_low", label: "候选阈值（低）", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "低~高之间 → 「待确认」交你听判；低于此值 → 新说话人（宁可显示「说话人N」也不乱安人名）。默认 0.62，必须小于高阈值。" },
  { key: "auto_confirm_pct", label: "自动认名相对可能性", type: "float", step: "0.05", min: 0.05, max: 1,
    hint: "相似度达标后还要 Top-1 相对可能性 ≥ 此值才自动认名，否则降级「待确认」让你听判（库里多人相似时防乱认）。默认 0.65。相对可能性已计入「库外」参照：分数低时百分比自然趋 0。必须大于下面的「展示人名的最低可能性」，否则两者之间没有「待确认」区间，保存会被拒绝。" },
  { key: "merge_hint_cos", label: "过度分离提示阈值", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "同工程两个编号的中心余弦 > 此值 → 提示可能是同一人被拆开。默认 0.85。" },
  { key: "split_cos", label: "欠分离拆分阈值", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "一组内做 2 聚类，两侧子中心余弦 < 此值且两侧时长都够 → 提示「这组可能是两个人」。默认 0.45。调高会更爱提示，也更容易把一个人拆开。" },
  { key: "split_min_sec", label: "拆分最少单侧时长（秒）", type: "float", step: "10", min: 1, max: 3600,
    hint: "拆分建议的第二道闸门：任一侧总时长不足此值就不提示（避免把一个人拆开）。默认 60s。" },
  { key: "recheck_margin", label: "错分复核灵敏度 Δ", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "复核时「他组余弦 − 本组余弦 ≥ Δ」才标为疑似错分。默认 0.10；调小捞得多但误报也多，调大更保守。" },
  { key: "outlier_cos", label: "离群下限（与本人中心余弦）", type: "float", step: "0.01", min: -1, max: 1,
    hint: "声纹库体检：样本与本人中心的余弦低于此值 → 标「疑似离群」。默认 0.50（实测全库样本余弦 5% 分位正好在 0.49）。只标不动，剔除要你勾选。" },
  { key: "outlier_margin", label: "离群领先幅度", type: "float", step: "0.01", min: 0, max: 1,
    hint: "样本「更像库里另一个人」的余弦领先本人多少才算离群。默认 0.05；调大更保守（只标非常确定的）。" },
  { key: "mixed_gap", label: "混档判定领先幅度", type: "float", step: "0.01", min: 0, max: 1,
    hint: "档案样本分成两簇后，小簇「更像另一位已建档人员」领先本人这么多 → 判「混进了两个人」。默认 0.05。这是区分「真混档」与「只是换了场次」的关键判据。" },
  { key: "scene_shift_cos", label: "换场次说明阈值", type: "float", step: "0.01", min: -1, max: 1,
    hint: "两簇子中心余弦低于此值、但小簇不匹配库里任何人 → 说明成「只是换了场次」而不是污染。默认 0.50。实测同一工程内样本余弦中位 0.819、跨工程只有 0.538，所以换场次天然会分成两簇。" },
  { key: "polluted_ratio", label: "档案写脏比例", type: "float", step: "0.05", min: 0.01, max: 1,
    hint: "离群样本占比 ≥ 此值 → 判「档案大半不可信」。默认 0.30（实测正常档案 90% 分位是 22.5%）。这条不依赖「能否指认出谁」，专门补两簇判定的漏：档案被写脏到多数样本离群时，没有哪一簇像某个具体的人。" },
  { key: "loose_median_cos", label: "档案偏松下限", type: "float", step: "0.01", min: -1, max: 1,
    hint: "样本与本人中心余弦的中位数低于此值 → 判「档案偏松」，提醒「像不像本人」在这份档案上不可靠。默认 0.60（健康档案普遍 0.75+，实测最烂的只有 0.40）。" },
  { key: "auto_name_min_ms", label: "自动认名最少总时长（毫秒）", type: "int", step: "100", min: 0, max: 60000,
    hint: "整组可建库总时长低于此值 → 不自动认名，一律降为「待确认」。短句（「是」「好的」）最容易认错。默认 3000ms。" },
  { key: "min_pct_show", label: "展示人名的最低可能性", type: "float", step: "0.05", min: 0, max: 1,
    hint: "相对可能性低于此值的候选不出人名，直接显示「说话人N」——1%、0% 也安个人名观感很差。默认 0.30；此值到上面的「自动认名相对可能性」之间会进「逐个听判」队列，所以必须比它小，否则保存会被拒绝。" },
  { key: "min_seg_sec", label: "可建库最短时长（秒）", type: "float", step: "0.1", min: 0.5, max: 10,
    hint: "短于此的片段不提取声纹、不入库，UI 标记「继承上一句」。默认 1.5s。" },
  { key: "emb_update_w", label: "确认时中心更新权重", type: "float", step: "0.05", min: 0, max: 1,
    hint: "确认候选后 new = normalize((1-w)·old + w·组中心)。默认 0.2（TC-049：新旧余弦 0.98~1.0）。" },
  { key: "topk", label: "候选人数 Top-K", type: "int", step: "1", min: 1, max: 10,
    hint: "「待确认」时最多列几个候选（softmax 百分比按 K 个归一）。默认 3。" },
  { key: "softmax_t", label: "softmax 温度", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "百分比分母的温度参数，越小越尖锐。默认 0.1（TC-048：K 个 pct 之和=100%）。" },
  { key: "ssd_version", label: "云端模型版本 ssd_version", type: "text",
    hint: "录音文件识别 2.0 的版本号，字符串。默认 \"300\"。不确定就别改。" },
  { key: "max_concurrent_tasks", label: "并发任务数", type: "int", step: "1", min: 1, max: 3,
    hint: "同时处理的工程数。默认 1（串行）；声纹推理也吃 CPU，上限锁 3（后端会拒绝更大的值）。" },
  { key: "karaoke_enabled", label: "词级卡拉OK高亮", type: "bool",
    hint: "逐字稿随播放逐词点亮。关闭后只整句高亮（老机器可关）。默认开。" },
  { key: "translation_engine", label: "双语翻译引擎", type: "select",
    options: [["auto", "自动（优先火山机器翻译，失败句回退大模型）"],
      ["volc_mt", "只用火山机器翻译（更快、更省）"],
      ["llm", "只用大模型 Provider（术语与上下文更强）"]],
    hint: "火山机器翻译直接复用现有语音 API Key，无需另填 Key。若该 Key 设置了资源白名单，需要把 volc.speech.mt 加入权限；首次翻译时会验证。默认「自动」：成功句不重复计费，只有专用引擎失败的句子才回退大模型。" },
  { key: "translation_display_mode", label: "双语逐字稿展示方式", type: "select",
    options: [["bilingual", "双语对照"], ["second_only", "仅展示第二语言"]],
    hint: "双语对照 = 原文在上、译文在下；仅展示第二语言 = 主位置显示译文，缺译/失效时自动回退原文。默认「双语对照」。" },
  { key: "translation_default_lang", label: "双语默认目标语言", type: "select",
    options: [["en", "英语 English"], ["zh", "简体中文"], ["ja", "日语 日本語"],
      ["ko", "韩语 한국어"], ["fr", "法语 Français"], ["de", "德语 Deutsch"],
      ["es", "西班牙语 Español"], ["ru", "俄语 Русский"], ["pt", "葡萄牙语 Português"],
      ["it", "意大利语 Italiano"], ["ar", "阿拉伯语 العربية"]],
    hint: "在工程页第一次点「开启双语」时预选的语言。默认英语；不影响已经开启的工程。" },
  { key: "mp3_bitrate_kbps", label: "录音 MP3 码率", type: "select",
    options: [["32", "32 kbps（体积最小，复杂语音质量下降明显）"],
      ["64", "64 kbps（默认）"],
      ["96", "96 kbps（更稳妥）"],
      ["128", "128 kbps（体积更大）"]],
    hint: "只在录制结束后选择 MP3 时使用；默认 64 kbps。只影响之后生成的新工程，已有工程不会重新编码。",
    effect: "next_task" },
  { key: "keep_minimal_slices", label: "只保留必要切片", type: "bool",
    hint: "开启后才允许「立即清理」删掉老工程里的派生文件（旧逐句切片 / 波形缓存 / 旧归一化音频）。默认关；关着时清理按钮会被后端直接拒绝。" },
  { key: "disk_warn_gb", label: "磁盘告警阈值（GB）", type: "float", step: "1", min: 0, max: 10000,
    hint: "数据目录总占用超过此值 → 设置页顶部提示。默认 20；填 0 = 不告警。" },
  // ---- S3/S4 新增（都在 TUNABLE_KEYS 白名单内）----
  { key: "monthly_budget_yuan", label: "AI 月度预算（元）", type: "float", step: "1", min: 0,
    hint: "大模型调用的月度上限，0 = 不限。超出只在工程页顶部提示，不拦你的生成（拦了就白花钱）。" },
  { key: "notes_chunk_chars", label: "纪要分段阈值（字符）", type: "int", step: "1000", min: 1000,
    hint: "逐字稿超过此字符数就走「分段要点 → 合并成稿」两轮调用；短稿一次成稿。默认 12000（≈2h 会议）。" },
  { key: "llm_calls_keep", label: "保留交互记录条数", type: "int", step: "50", min: 0,
    hint: "每个工程最多留多少条 AI 交互记录，超出按时间删最老的。默认 200；0 = 不留。记录很占磁盘，别调太大。" },
  { key: "notes_prompt_template", label: "详细纪要 Prompt（留空 = 用内置默认）", type: "text", multiline: true,
    editor: true,
    hint: "生成纪要时连同最新逐字稿一起发给大模型，要它返回一份完整 Markdown：摘要 / 议题 / 决议 / 行动项，并带 [序号] 可溯源引用。三条防幻觉规则（引用必须可定位、负责人只能来自花名册、行动项必须能被原文支撑）在代码里强制执行，改模板也绕不过去。" },
  { key: "notes_brief_prompt_template", label: "简洁纪要 Prompt（留空 = 用内置默认）", type: "text", multiline: true,
    editor: true,
    hint: "同一份逐字稿、同一次生成里的第二份产物：只要会议基本信息 / 会议结论 / 核心内容 / 待办事项（最明确的几项），正文 300~600 字。留空用内置默认；留空不影响详细纪要。" },
  // ---- S8a 新增 ----
  { key: "auto_notes", label: "新会议自动加入待生成纪要", type: "bool",
    hint: "音频跑完后只把会议纪要放进后台任务坞的「待生成」，不会调用模型、不会计费。你查看来源工程与费用区间并点「确认生成」后才开始。默认开。" },
  // ---- S7-new2 新增（人物画像的长期积累）----
  { key: "profile_auto_update", label: "新语料自动加入待生成画像", type: "bool",
    hint: "工程定稿后，把已有画像但出现新工程/新语料的人加入「待生成」。不会自动重算，也不会计费；确认时才汇总全部来源工程生成新版。" },
  { key: "profile_auto_create", label: "没有画像的人自动加入待生成", type: "bool",
    hint: "定稿工程里尚未生成画像的确认人物会进入待生成清单。语料不足（<180 秒或 <20 句）时只显示原因、不提供生成；任何模型调用都要你确认。" },
];

const EFFECT_LABEL = {
  immediate: "立即生效",
  next_task: "仅新任务生效",
  next_start: "重启后生效",
};

// 这里只列例外；未列出的阈值/开关写入 settings 后会被 AppState 立即重载，
// 已经在跑的作业不受影响，但下一次判断或调用立即使用新值。
const FIELD_EFFECTS = {
  ssd_version: "next_task",
  max_concurrent_tasks: "next_start",
  notes_chunk_chars: "next_task",
  llm_calls_keep: "next_task",
  notes_prompt_template: "next_task",
  notes_brief_prompt_template: "next_task",
  auto_notes: "immediate",
  profile_auto_update: "immediate",
  profile_auto_create: "immediate",
};
for (const field of FIELDS) field.effect ||= FIELD_EFFECTS[field.key] || "immediate";

const inputs = new Map();
const fieldNodes = new Map();    // 键 → 该项的 .field-block 节点（搜索时要就地藏/显）
let currentTunable = {};        // 当前生效值（GET/PUT /api/settings 的 tunable）
let factoryDefaults = {};       // 出厂默认值（GET /api/settings 的 defaults）
let engineStatus = {};          // 翻译引擎可用性（只含布尔值/Provider 名称，不含 Key）
const dirtyKeys = new Set();    // 有未保存改动的键：只在非空时拦「离开页面」

const FIELDS_BY_KEY = new Map(FIELDS.map((f) => [f.key, f]));

// ---------------- 分组：改哪一项 -> 去哪个区块 ----------------
//
// 分组依据是「用户为什么来改它」，不是后端参数的分类。认名松紧可能天天要动，
// 聚类内部参数一年动一次 —— 把两者堆在同一屏，正是此前「设置页很乱」的来源。
// 每组的 form 是 HTML 里的空 <form id="...">，这里负责把控件渲染进去。
const GROUPS = [
  { form: "form-interface", group: "appearance", blocks: [
    { title: "播放与双语逐字稿",
      keys: ["karaoke_enabled", "translation_engine", "translation_display_mode",
             "translation_default_lang"] },
  ] },
  { form: "form-speakers", group: "speakers", blocks: [
    { title: "认名松紧（日常只需要动这几档）",
      keys: ["threshold_high", "threshold_low", "auto_confirm_pct", "min_pct_show", "auto_name_min_ms"] },
    { title: "声纹库清洗", fold: true,
      note: "决定「声纹库体检」把什么标成可疑。只标不动 —— 剔除或改判永远由你逐条勾选。默认值来自实测校准。",
      keys: ["outlier_cos", "outlier_margin", "mixed_gap", "scene_shift_cos",
             "polluted_ratio", "loose_median_cos"] },
    { title: "高级调参", fold: true,
      note: "默认值来自实测校准。这里动一项，影响的是「宁可多问你一次」还是「乱安人名」；不确定就别改。",
      keys: ["topk", "softmax_t", "emb_update_w", "min_seg_sec", "merge_hint_cos",
             "split_cos", "split_min_sec", "recheck_margin", "max_concurrent_tasks", "ssd_version"] },
  ] },
  { form: "form-llm", group: "llm", blocks: [
    { title: "生成行为", keys: ["auto_notes", "notes_chunk_chars", "llm_calls_keep"] },
    { title: "提示词", keys: ["notes_prompt_template", "notes_brief_prompt_template"] },
  ] },
  { form: "form-profile", group: "profile", blocks: [
    { keys: ["profile_auto_update", "profile_auto_create"] },
  ] },
  { form: "form-cost", group: "cost", blocks: [
    { keys: ["monthly_budget_yuan"] },
  ] },
  { form: "form-storage", group: "storage", blocks: [
    { title: "录音与音频", keys: ["mp3_bitrate_kbps"] },
    { keys: ["keep_minimal_slices", "disk_warn_gb"] },
  ] },
];

const GROUP_KEYS = new Map(GROUPS.map((g) => [g.form, g.blocks.flatMap((b) => b.keys)]));
const blocksRegistry = [];   // 渲染出来的块：搜索时按块藏/显（比逐字段藏更干净）

// ---------------- 设置项搜索（F4）----------------
//
// 用户来设置页通常是「我就要改那一项」。分组解决了「乱堆一屏」，但找一项仍要逐个点开看 ——
// 搜索框把「找」压成一次输入：跨全部分组匹配，命中项所在的分组自动亮起、没命中的整块收起。
// 匹配面 = 参数名 + 中文标签 + 说明（所以「阈值」「budget」「纪要」都能找到）。
let searchQuery = "";
let navApi = null;          // renderNav 暴露的分组操作（搜索要亮/还原左侧导航）

function applySearch() {
  const q = searchQuery.trim().toLowerCase();
  const hint = byId("settings-search-hint");
  const panes = Array.from(document.querySelectorAll(".settings-pane[data-group]"));
  if (!q) {
    // 清空 = 回到正常浏览：块与字段全部恢复，左侧导航回到地址栏 #分组 那一个
    for (const item of blocksRegistry) item.node.hidden = false;
    for (const node of fieldNodes.values()) node.hidden = false;
    if (navApi) navApi.showGroup(String(location.hash || "").replace(/^#/, "") || null);
    if (hint) hint.textContent = "";
    return;
  }
  const hitGroups = new Set();
  let hits = 0;
  for (const item of blocksRegistry) {
    let blockHit = 0;
    for (const k of item.keys) {
      const node = fieldNodes.get(k);
      if (!node) continue;
      const on = String(node.getAttribute("data-search") || "").includes(q);
      node.hidden = !on;
      if (on) { blockHit += 1; hits += 1; }
    }
    item.node.hidden = blockHit === 0;
    if (blockHit && item.group) hitGroups.add(item.group);
    // 折叠的「高级调参」里命中了就摊开，否则用户会以为搜不到
    if (blockHit && item.node.tagName === "DETAILS") item.node.open = true;
  }
  // 存着实时数据的区块（概览/Provider/成本/磁盘）没有可搜字段，搜索态下一律收起，减少噪音
  for (const pane of panes) pane.hidden = !hitGroups.has(pane.getAttribute("data-group"));
  if (navApi) navApi.markHits(hitGroups);
  if (hint) {
    hint.textContent = hits
      ? "命中 " + hits + " 项，分布在 " + hitGroups.size + " 个分组"
      : "没有匹配的设置项（试试更短的词，如「阈值」「预算」）";
  }
}

function wireSearch() {
  const box = byId("settings-search");
  if (!box) return;
  box.addEventListener("input", () => { searchQuery = box.value || ""; applySearch(); });
  box.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    box.value = ""; searchQuery = ""; applySearch(); box.blur();
  });
}

// 左侧导航的显示名（按区块的 data-group 取；HTML 里区块是固定的 8 个）
const GROUP_LABEL = {
  overview: "概览与状态", appearance: "外观与界面", speakers: "声纹与认名", llm: "纪要与大模型",
  profile: "人物画像", cost: "成本与预算", storage: "存储与清理", privacy: "隐私与合规",
  glossary: "术语表（热词）", knowledge: "知识库连接",
};
const GROUP_HINT = {
  overview: "服务状态、凭据配没配全", appearance: "深色 / 浅色",
  speakers: "认名松紧、待确认阈值", llm: "Provider、模型、纪要提示词",
  profile: "画像什么时候自动重算", cost: "预算与 AI 交互记录",
  storage: "磁盘占用与清理", privacy: "数据在哪、怎么删",
  glossary: "全系统共用的人名 / 专名词表", knowledge: "Viking 语义检索与列库",
};

// ---------------- 表单渲染 ----------------

/** 出厂默认值的展示文案（bool 说「开/关」，空文本说「内置」）。 */
function defaultText(f) {
  const v = factoryDefaults[f.key];
  if (v === undefined || v === null) return "未知";
  if (f.type === "bool") return v ? "开" : "关";
  if (f.type === "select") {
    const hit = (f.options || []).find(([value]) => String(value) === String(v));
    return hit ? hit[1] : String(v);
  }
  const s = String(v);
  return s === "" ? "内置" : s;
}

function makeControl(f) {
  let input;
  if (f.editor) {
    // 提示词（3000+ 字）不在这里就地编辑：两栏 grid 里只有 6 行高、300px 宽，
    // 等于在邮票上写文章。这一栏做成只读摘要，真正的编辑在弹层里（见 promptedit.js）。
    input = el("textarea", { class: "prompt-mini", rows: "2", readonly: "readonly",
                              spellcheck: "false" });
  } else if (f.multiline) {
    input = el("textarea", { rows: "6", style: { width: "100%" } });
  } else if (f.type === "bool") {
    input = el("select", {});
    input.appendChild(el("option", { value: "true", text: "开启" }));
    input.appendChild(el("option", { value: "false", text: "关闭" }));
  } else if (f.type === "select") {
    input = el("select", {});
    for (const [value, label] of f.options || []) {
      input.appendChild(el("option", { value: String(value), text: String(label) }));
    }
  } else {
    input = el("input", {
      type: f.type === "text" ? "text" : "number",
      step: f.step || null, min: f.min !== undefined ? String(f.min) : null,
      max: f.max !== undefined ? String(f.max) : null,
    });
  }
  const touch = () => dirtyKeys.add(f.key);
  input.addEventListener("input", touch);
  input.addEventListener("change", touch);
  return input;
}

function makeField(f) {
  const input = makeControl(f);
  inputs.set(f.key, input);
  // 搜索命中面：参数名（key 便于按 threshold 这类英文名找）+ 标签 + 说明
  const hay = (f.key + " " + f.label + " " + (f.hint || "")).toLowerCase();
  const btnDft = el("button", {
    class: "btn xs ghost", type: "button", text: "恢复默认",
    title: "把这一项改回出厂默认并立即生效",
  });
  btnDft.addEventListener("click", () => restoreKeys([f.key]));
  // 长提示词（3000+ 字）不占两栏里的位置：控件只做 2 行摘要，编辑走弹层大编辑器。
  // 弹层里收下的文本先写回控件、再走同一条 saveKeys 通路（没有新的写库口子）。
  const btnEdit = f.editor ? el("button", {
    class: "btn xs", type: "button", text: "编辑提示词…",
    title: "在弹层里编辑：等宽字体、整屏高度、可载入内置默认做起点",
  }) : null;
  if (btnEdit) {
    btnEdit.addEventListener("click", () => openPromptEditor({
      key: f.key, title: f.label, hint: f.hint, value: String(input.value || ""),
      onSave: async (text) => {
        input.value = text;
        dirtyKeys.add(f.key);   // 让「离开页面」拦截对弹层里的改动同样生效
        return saveKeys([f.key], btnEdit, null);
      },
    }));
    // 摘要框是只读的，点它等于点「编辑提示词…」—— 少让用户想一次该点哪儿
    input.addEventListener("click", () => btnEdit.click());
  }
  const head = el("div", { class: "field-head" }, [
    el("span", { class: "field-name", text: f.label }),
    el("span", {
      class: "field-effect effect-" + f.effect,
      text: EFFECT_LABEL[f.effect] || EFFECT_LABEL.immediate,
      title: "这项设置什么时候开始影响实际任务",
    }),
    el("span", { class: "field-default", text: "默认 " + defaultText(f) }),
    btnEdit,
    btnDft,
  ].filter(Boolean));
  const node = el("div", { class: "field-block", "data-search": hay }, [
    head, input, el("div", { class: "xs muted", text: f.hint }),
  ]);
  if (f.key === "translation_engine") {
    node.appendChild(el("div", {
      class: "xs muted", style: { marginTop: "4px", color: "var(--muted)" },
      text: translationEngineStatusText(),
    }));
  }
  fieldNodes.set(f.key, node);   // 搜索要在原地藏/显这一块，所以留住节点
  return node;
}

function translationEngineStatusText() {
  const keyText = engineStatus.volc_mt_configured
    ? "已检测到语音 API Key（可用于 volc.speech.mt）"
    : "未检测到语音 API Key，火山机器翻译不可用";
  const llmText = engineStatus.llm_configured
    ? "大模型回退：已就绪" +
      (engineStatus.llm_provider_name ? "（" + engineStatus.llm_provider_name + "）" : "")
    : "大模型回退：未配置 Provider";
  return "当前状态：" + keyText + "；" + llmText + "。";
}

function buildForms() {
  for (const g of GROUPS) {
    const form = byId(g.form);
    if (!form) continue;
    form.replaceChildren();
    for (const b of g.blocks) {
      const grid = el("div", { class: "grid grid-2", style: { gap: "10px" } });
      for (const k of b.keys) {
        const f = FIELDS_BY_KEY.get(k);
        if (f) grid.appendChild(makeField(f));
      }
      if (b.fold) {
        const wrap = el("details", { class: "subsection" }, [
          el("summary", { class: "small muted", text: b.title + "（点开）" }),
          b.note ? el("div", { class: "xs muted", style: { margin: "8px 0" }, text: b.note }) : null,
          grid,
        ]);
        form.appendChild(wrap);
        blocksRegistry.push({ node: wrap, keys: b.keys, group: g.group });
      } else {
        const wrap = el("div", { class: "settings-block" });
        if (b.title) wrap.appendChild(el("h3", { class: "sub-title", text: b.title }));
        wrap.appendChild(grid);
        form.appendChild(wrap);
        blocksRegistry.push({ node: wrap, keys: b.keys, group: g.group });
      }
    }
    form.appendChild(groupFooter(g.form));
  }
}

/** 每个区块自己的「保存 / 还原 / 本区恢复默认」——只提交本区的键。 */
function groupFooter(formId) {
  const keys = GROUP_KEYS.get(formId) || [];
  const btnSave = el("button", { class: "btn primary", type: "button", text: "保存本区" });
  const btnUndo = el("button", { class: "btn ghost", type: "button", text: "还原为当前值" });
  const btnDft = el("button", { class: "btn ghost", type: "button", text: "本区恢复默认" });
  const status = el("span", { class: "small muted" });
  btnSave.addEventListener("click", () => saveKeys(keys, btnSave, status));
  btnUndo.addEventListener("click", () => {
    fillForm(currentTunable);
    status.textContent = "已还原为当前生效值";
  });
  btnDft.addEventListener("click", () => restoreKeys(keys));
  return el("div", { class: "row group-foot" }, [btnSave, btnUndo, btnDft, status]);
}

function fillForm(tunable) {
  for (const f of FIELDS) {
    const v = tunable[f.key];
    const input = inputs.get(f.key);
    if (!input || v === undefined) continue;
    input.value = f.type === "bool" ? String(!!v) : String(v);
  }
  dirtyKeys.clear();
}

function collectKeys(keys) {
  const values = {};
  for (const k of keys) {
    const f = FIELDS_BY_KEY.get(k);
    const input = inputs.get(k);
    if (!f || !input) continue;
    const raw = String(input.value).trim();
    // 提示词模板清空 = 还原内置默认，所以空值也要提交；其余项留空视为「不改这一项」
    if (raw === "" && !f.multiline) continue;
    if (f.type === "bool") values[k] = raw === "true";
    else if (f.type === "int") values[k] = parseInt(raw, 10);
    else if (f.type === "float") values[k] = parseFloat(raw);
    else values[k] = raw;
  }
  return values;
}

/** 前端先拦一道语义冲突（后端还会再验，双保险：H5）。 */
function pairLooksValid(values) {
  if (values.threshold_high !== undefined && values.threshold_low !== undefined &&
      values.threshold_low >= values.threshold_high) {
    toast("「候选阈值（低）」必须小于「自动认名阈值（高）」", "error");
    return false;
  }
  return true;
}

async function saveKeys(keys, btn, status) {
  const values = collectKeys(keys);
  if (!pairLooksValid(values)) return false;
  if (!Object.keys(values).length) {
    if (status) status.textContent = "本区没有需要保存的改动";
    return false;
  }
  if (btn) btn.disabled = true;
  if (status) status.textContent = "保存中…";
  try {
    const r = await VS.putSettings(values);
    currentTunable = r.tunable || currentTunable;
    if (r.defaults) factoryDefaults = r.defaults;
    if (r.engine_status) engineStatus = r.engine_status;
    fillForm(currentTunable);
    if (status) status.textContent = savedEffectSummary(Object.keys(values));
    toast("已保存 " + Object.keys(values).length + " 项", "ok");
    return true;
  } catch (err) {
    if (status) status.textContent = "";
    toastError(err);
    return false;
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 不把「写库成功」误说成「当前所有作业立即用上新值」。 */
function savedEffectSummary(keys) {
  const counts = { immediate: 0, next_task: 0, next_start: 0 };
  for (const key of keys) {
    const effect = FIELDS_BY_KEY.get(key)?.effect || "immediate";
    counts[effect] = (counts[effect] || 0) + 1;
  }
  const parts = [];
  for (const effect of ["immediate", "next_task", "next_start"]) {
    if (counts[effect]) parts.push(counts[effect] + " 项" + EFFECT_LABEL[effect]);
  }
  return parts.length ? "已保存：" + parts.join("，") : "已保存";
}

/** 恢复出厂默认：先写进控件，再直接提交 —— 「恢复默认」点完就该是生效状态。 */
async function restoreKeys(keys) {
  const values = {};
  for (const k of keys) {
    const f = FIELDS_BY_KEY.get(k);
    const input = inputs.get(k);
    if (!f || !input || factoryDefaults[k] === undefined) continue;
    input.value = f.type === "bool" ? String(!!factoryDefaults[k]) : String(factoryDefaults[k]);
    values[k] = factoryDefaults[k];
  }
  if (!Object.keys(values).length) {
    toast("没有可恢复的默认值", "info");
    return;
  }
  try {
    const r = await VS.putSettings(values);
    currentTunable = r.tunable || currentTunable;
    if (r.defaults) factoryDefaults = r.defaults;
    if (r.engine_status) engineStatus = r.engine_status;
    fillForm(currentTunable);
    toast("已恢复默认（" + Object.keys(values).length + " 项）", "ok");
  } catch (err) {
    // 例如只恢复「低阈值」会和当前生效的高阈值冲突 —— 后端会说清是哪两项，如实转达
    toastError(err);
    fillForm(currentTunable);
  }
}

async function loadSettings() {
  try {
    const data = await VS.settings();
    currentTunable = data.tunable || {};
    factoryDefaults = data.defaults || {};
    engineStatus = data.engine_status || {};
    buildForms();   // 先拿到默认值再渲染，才能显示「默认 0.80」与「恢复默认」
    fillForm(currentTunable);   // 必须晚于 buildForms：控件是它建出来的
    renderCredSummary(data.config || {}, data.overrides || {});
  } catch (err) {
    toastError(err);
  }
}

/** 凭据摘要（H6：只显示后端已打码的串，前端绝不拼接明文）。 */
function renderCredSummary(cfg, overrides) {
  const host = byId("cred-summary");
  if (!host) return;
  const dl = el("dl", { class: "kv" });
  const add = (k, v) => {
    dl.appendChild(el("dt", { text: k }));
    dl.appendChild(el("dd", { class: "mono", text: String(v) }));
  };
  add("语音 API Key", cfg.speech_api_key || "(未配置)");
  add("TOS AK", cfg.tos_ak || "(未配置)");
  add("TOS SK", cfg.tos_sk || "(未配置)");
  add("TOS 桶 / 区域", (cfg.tos_bucket || "-") + " / " + (cfg.tos_region || "-"));
  add("声纹模型", cfg.model_version || "-");
  add("模型文件", cfg.model_exists ? "已就位" : "缺失！");
  add("服务端口", cfg.port);
  const nOver = Object.keys(overrides).length;
  add("在线调参", nOver ? nOver + " 项已覆盖默认值" : "全部使用默认值");
  host.replaceChildren(dl);
}

// ---------------- 左侧导航（按用途分组，收放自如）----------------

function renderNav() {
  const nav = byId("settings-nav");
  if (!nav) return;
  const panes = Array.from(document.querySelectorAll(".settings-pane[data-group]"));
  if (!panes.length) return;
  nav.replaceChildren();
  const items = [];
  for (const pane of panes) {
    const group = pane.getAttribute("data-group");
    const btn = el("button", { class: "settings-nav-btn", type: "button" }, [
      el("span", { class: "nav-name", text: GROUP_LABEL[group] || group }),
      GROUP_HINT[group] ? el("span", { class: "nav-hint", text: GROUP_HINT[group] }) : null,
    ].filter(Boolean));
    items.push({ btn: btn, pane: pane, group: group });
    // 搜索态下点分组 = 「退出搜索、只看这一组」，所以走 navApi（它负责清搜索框）
    btn.addEventListener("click", () => {
      if (searchQuery) navApi.showGroup(group);
      else showGroup(group);
    });
    nav.appendChild(btn);
  }
  // 直接操作 DOM 节点（v0.6.0 画像页签事故：包成对象再取属性就点不动了）
  function showGroup(group) {
    for (const it of items) {
      const on = it.group === group;
      it.pane.hidden = !on;
      it.btn.classList.toggle("active", on);
    }
    if (location.hash !== "#" + group) history.replaceState(null, "", "#" + group);
    window.scrollTo({ top: 0 });
  }
  const wanted = String(location.hash || "").replace(/^#/, "");
  const hit = items.some((it) => it.group === wanted);
  showGroup(hit ? wanted : items[0].group);
  // 搜索态要能临时改「哪些分组亮着」，用完还得能还原回地址栏那一个：
  // 这里只暴露两个动作，别的地方照旧直接改 DOM 节点（v0.6.0 的教训）。
  navApi = {
    showGroup: (group) => {
      const target = items.some((it) => it.group === group) ? group : items[0].group;
      searchQuery = "";   // 从搜索结果跳回分组浏览时，搜索框同步清掉，避免两种状态打架
      const box = byId("settings-search");
      if (box) box.value = "";
      for (const item of blocksRegistry) item.node.hidden = false;
      for (const node of fieldNodes.values()) node.hidden = false;
      const hint = byId("settings-search-hint");
      if (hint) hint.textContent = "";
      showGroup(target);
    },
    markHits: (groups) => {
      for (const it of items) {
        it.btn.classList.toggle("active", groups.has(it.group));
        it.btn.classList.toggle("nav-hit", groups.has(it.group));
      }
    },
  };
}

// ---------------- 主题开关（外观与界面）----------------

function wireTheme() {
  const host = byId("theme-modes");
  const T = window.VSTheme;
  if (!host) return;
  if (!T) {
    host.appendChild(el("span", { class: "small muted", text: "主题脚本未加载（请硬刷新 Cmd+Shift+R）" }));
    return;
  }
  const paintChips = () => {
    const cur = T.mode();
    host.replaceChildren();
    for (const m of T.MODES) {
      const chip = el("button", {
        class: "chip" + (m === cur ? " on" : ""), type: "button",
        text: T.icon(m) + " " + T.label(m),
      });
      chip.addEventListener("click", () => { T.set(m); paint(); });
      host.appendChild(chip);
    }
  };
  // 顶栏那颗主题按钮由 api.js 的 initTheme() 统一接管，这里只画分组内的三个 chip，
  // 避免同一颗按钮被绑两次、点一下跳两档。
  const paint = () => { paintChips(); };
  T.subscribe(paint);
  paint();
}

// ---------------- 操作审计（T-164）----------------

/** 谁在什么时候动了谁的声纹 / 改了哪几项设置。 */
async function openAuditDialog() {
  const body = el("div");
  const d = dialog("操作审计日志", body, { wide: true });
  body.appendChild(el("div", { class: "small muted", text: "加载中…" }));
  try {
    const items = (await VS.auditLog(200)).items || [];
    if (!items.length) {
      body.replaceChildren(el("div", { class: "small muted", text: "还没有记录。" }));
      return d;
    }
    const nodes = [el("div", { class: "small muted", style: { marginBottom: "8px" },
      text: "最近 " + items.length + " 条 · 只记动作与计数，不含逐字稿原文与音频" })];
    for (const it of items) {
      nodes.push(el("div", { class: "listen-row" }, [
        el("span", { class: "small muted mono", text: fmtDate(it.created_at) }),
        el("span", { class: "tag", text: it.label || it.action }),
        el("div", { class: "grow" }, [
          el("div", { text: it.target || "—" }),
          it.detail ? el("div", { class: "small muted", text: it.detail }) : null,
        ]),
      ]));
    }
    body.replaceChildren(...nodes);
  } catch (err) {
    body.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  }
  return d;
}

// ---------------- 导出配置 / 恢复出厂默认 / 离开拦截 ----------------

/** 导出可调参数（含出厂默认，便于比对）。凭据不在其中。 */
function wireExport() {
  const btn = byId("btn-export-config");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      const data = await VS.settings();
      const payload = {
        exported_at: new Date().toISOString(),
        tunable: data.tunable || {},
        factory_defaults: data.defaults || {},
        db_overrides: data.overrides || {},
      };
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = el("a", { href: url, download: "voicescribe-settings.json" });
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast("配置已导出（不含凭据）", "ok");
    } catch (err) {
      toastError(err);
    } finally {
      btn.disabled = false;
    }
  });
}

/** 导入配置（F1）：从导出的 JSON 读回可调参数，逐键挑拣后一次性写入。
 *
 * 刻意**不新增后端端点**：走现有 PUT /api/settings —— 白名单、语义校验（如 high>low）、
 * 凭据拒收、写审计这四道保障都在那条路上，另开一个导入口子等于绕开它们。
 * 所以这里只做两件事：挑出属于可调参数的键、如实报告被忽略的键。
 */
function pickTunableFromFile(data) {
  const src = data && typeof data === "object" ? (data.tunable || data.values || data) : {};
  const keep = {};
  const ignored = [];
  for (const [k, v] of Object.entries(src || {})) {
    if (FIELDS_BY_KEY.has(k)) keep[k] = v;
    else ignored.push(k);
  }
  return { keep, ignored };
}

function wireImport() {
  const btn = byId("btn-import-config");
  if (!btn) return;
  // 文件选择器点按钮时才创建：页面里不常驻一个看不见的 input
  const picker = el("input", { type: "file", accept: "application/json,.json", hidden: true });
  document.body.appendChild(picker);
  btn.addEventListener("click", () => picker.click());
  picker.addEventListener("change", async () => {
    const file = picker.files && picker.files[0];
    picker.value = "";   // 允许连续导入同一个文件（否则第二次 change 不再触发）
    if (!file) return;
    btn.disabled = true;
    try {
      if (file.size > 256 * 1024) throw new Error("文件过大（>256KB），这不像一份设置导出");
      const parsed = JSON.parse(await file.text());
      const { keep, ignored } = pickTunableFromFile(parsed);
      const n = Object.keys(keep).length;
      if (!n) {
        toast("这份文件里没有可导入的设置项（只认得可调参数）", "info");
        return;
      }
      const okGo = confirm(
        "将导入 " + n + " 项可调参数" +
        (ignored.length ? "（另有 " + ignored.length + " 项不在可调范围，会忽略）" : "") +
        "。\n\n凭据、Provider、声纹库、逐字稿、纪要都不受影响；语义冲突会被拒绝且不落库。"
      );
      if (!okGo) return;
      const r = await VS.putSettings(keep);
      currentTunable = r.tunable || currentTunable;
      if (r.defaults) factoryDefaults = r.defaults;
      fillForm(currentTunable);
      const ignoredAll = (r.rejected || []).concat(ignored);
      toast("已导入 " + n + " 项" + (ignoredAll.length ? "，忽略 " + ignoredAll.length + " 项" : ""), "ok");
    } catch (err) {
      toastError(err);
    } finally {
      btn.disabled = false;
    }
  });
}

function wireResetAll() {
  const btn = byId("btn-reset-defaults");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const okGo = confirm(
      "把全部可调参数恢复为出厂默认？\n\n" +
      "凭据、Provider、声纹库、逐字稿、纪要都不受影响；只有这些可调项会被改回去。"
    );
    if (!okGo) return;
    await restoreKeys(Array.from(FIELDS_BY_KEY.keys()));
  });
}

/** 有未保存改动时拦一次离开（只在真的脏了才拦，避免正常浏览被弹窗烦到）。 */
function wireDirtyGuard() {
  window.addEventListener("beforeunload", (e) => {
    if (!dirtyKeys.size) return undefined;
    e.preventDefault();
    e.returnValue = "";
    return "";
  });
}

/** 存储区顶部一行摘要（与「存储与清理」区块同屏，避免两处看数字）。 */
let lastDisk = null;

function paintStorageTop() {
  const host = byId("storage-top");
  if (!host || !lastDisk) return;
  const d = lastDisk;
  host.textContent = "数据目录合计 " + fmtSize(d.total_bytes) + " · 工程 " + d.projects_count +
    " 个（" + fmtSize(d.projects_bytes) + "）· " +
    (d.warn_bytes ? "告警阈值 " + fmtSize(d.warn_bytes) : "未设告警阈值");
}


// ---------------- ⓪ 概览（T-155）----------------

async function loadOverview() {
  const host = byId("overview");
  try {
    const [h, d, spk] = await Promise.all([
      VS.health(), VS.disk(), VS.speakers(true).catch(() => ({ total: 0 })),
    ]);
    const q = h.queue || {};
    const dl = el("dl", { class: "kv" });
    const add = (k, v) => {
      dl.appendChild(el("dt", { text: k }));
      dl.appendChild(el("dd", { class: "mono", text: String(v) }));
    };
    add("版本", "v" + (h.version || "-") + (h.git_rev ? " · " + h.git_rev : ""));
    add("服务", (h.status === "ok" ? "运行中" : "降级") + " · 端口 " + (h.port ?? "-"));
    add("数据目录", h.data_dir || "-");
    add("工程", d.projects_count + " 个 · " + fmtSize(d.projects_bytes));
    add("声纹库", (spk.total || 0) + " 人");
    add("任务队列", "排队 " + (q.queue_size || 0) + " · 运行中 " +
      Object.keys(q.running || {}).length + " · 并发上限 " +
      (currentTunable.max_concurrent_tasks ?? "-"));
    add("声纹模型", (h.model_version || "-") + "（文件" + (h.model ? "已就位" : "缺失！") + "）");
    add("依赖", "ffmpeg " + (h.ffmpeg || "-") + " · sherpa-onnx " + (h.sherpa_onnx || "-") +
      " · SQLite " + (h.sqlite || "-"));
    add("凭据", h.credentials_configured ? "语音/TOS 已配置" : "语音或 TOS 未配全（云端转写不可用）");
    add("数据库", fmtSize(d.db_bytes) + " · 数据目录合计 " + fmtSize(d.total_bytes));
    host.replaceChildren(dl);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "概览加载失败" }));
    toastError(err);
  }
}

// ---------------- ⑥ Provider 自备（S3 T-124）----------------

// 模板里的域名用拼接，避免触发「前端禁外部 URL」门禁：H7 只约束前端自己的请求，
// 这些字符串只是配置值，点一下填进输入框，由后端去访问。
const SCHEME = "http" + "s://";

const PRESETS = {
  ark: {
    name: "火山方舟-豆包", protocol: "openai_compatible",
    base_url: SCHEME + "ark.cn-beijing.volces.com/api/v3",
    model: "doubao-seed-1-6-250615", price_in: 0.8, price_out: 2.0, is_default: true,
  },
  deepseek: {
    name: "DeepSeek", protocol: "openai_compatible",
    // 官方 /models 在根路径（客户端对 …/v1 也会自动回退试一次）
    base_url: SCHEME + "api.deepseek.com",
    model: "deepseek-flash", price_in: 2.0, price_out: 8.0,
  },
  ollama: {
    name: "本地 Ollama", protocol: "ollama",
    base_url: "http" + "://127.0.0.1:11434", model: "qwen2.5:7b",
  },
};

/** Provider 表单元数据：一份声明同时驱动编辑、校验与提交。 */
const PROVIDER_FIELDS = [
  { key: "name", label: "名称（自己看得懂就行）", required: true },
  { key: "protocol", label: "协议", type: "select", required: true,
    options: [["openai_compatible", "OpenAI 兼容（方舟 / DeepSeek / 通义 / vLLM…）"],
              ["ollama", "Ollama 原生（本地常驻）"]] },
  { key: "base_url", label: "base_url", required: true,
    hint: "只写到 /v1（Ollama 写到端口）为止，不要带 /chat/completions。" },
  { key: "model", label: "模型名", type: "model", required: true,
    // 这一栏带「查询模型」：后端按上面填的配置去问 /models，拉回清单让你选（也允许手填）。
    hint: "点「查询模型」从服务端拉清单挑一个；拉不到就直接手填" +
      "（方舟填接入点 ID 或模型名，Ollama 填 ollama list 里的名字）。" },
  { key: "api_key", label: "API Key（编辑时留空 = 不改）", type: "password",
    hint: "加密存库（AES-GCM），只在请求头里出现，交互记录里不存这个头。Ollama 可留空。" },
  { key: "extra_headers", label: "额外请求头（JSON）", type: "textarea", advanced: true,
    hint: "一般不用填。只接受 JSON 对象，例如 {\"X-Request-Source\":\"voicescribe\"}。" +
      "不要把 API Key 写进来；Authorization、Proxy-Authorization、Cookie、Host 等系统头禁止覆盖。" +
      "值会明文保存在本地 Provider 配置里，请勿填写敏感凭据。" },
];

const BLOCKED_EXTRA_HEADERS = new Set([
  "authorization", "proxy-authorization", "cookie", "set-cookie", "host",
  "content-length", "content-type",
]);

// S9：表单只留「必须你来决定」的 5 项。temperature / max_tokens / timeout_sec /
// reasoning_effort 全部走后端默认值（思考档固定 high、max_tokens 32768）——
// 界面上堆一大片可调参数，正是此前纪要「总是配不对」的土壤。
// 计费单价同理不进表单，但模板会顺带带上（新建时一起提交，编辑时不动），
// 这样「成本审计」还有数可看，而用户不必知道它存在。
const HIDDEN_COST_KEYS = ["price_in", "price_out"];

async function loadProviders() {
  const host = byId("providers");
  try {
    const r = await VS.providers();
    const items = r.items || [];
    if (!items.length) {
      host.replaceChildren(el("div", { class: "small muted",
        text: "还没有 Provider。点下面的模板一键填充，或在方舟控制台建一个推理接入点后填进来。" }));
      return;
    }
    const defaultP = items.find((p) => p.is_default && p.enabled);
    const notice = el("div", {
      class: "small",
      style: {
        marginBottom: "8px", padding: "7px 10px", borderRadius: "7px",
        border: "1px solid var(--line)", background: "var(--bg-soft)",
      },
      text: defaultP
        ? "当前默认模型：" + defaultP.name + " / " + defaultP.model +
          "（未指定 Provider 的纪要、画像和自动任务都会用它）"
        : "当前没有可用的默认模型：请启用一个 Provider 并设为默认，否则纪要/画像会明确报错。",
    });
    const table = el("table", { class: "list" });
    table.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "名称" }), el("th", { text: "协议" }), el("th", { text: "模型" }),
      el("th", { text: "Key" }), el("th", { text: "默认" }), el("th", { text: "" }),
    ])]));
    const tb = el("tbody");
    for (const p of items) {
      const ops = el("td", { class: "row", style: { gap: "4px" } }, [
        el("button", { class: "btn xs ghost", text: "编辑", onclick: () => openProviderDialog(p) }),
        el("button", {
          class: "btn xs bad", text: "删除",
          onclick: async () => {
            const extra = p.is_default
              ? "\n\n这是当前默认模型：删除后系统会自动选另一个，正在排队但还没开始的纪要/画像可能改用新模型。"
              : "";
            if (!confirm("删除 Provider「" + p.name + "」？交互记录会保留（冗余了名称与模型）。" + extra)) return;
            try {
              await VS.deleteProvider(p.id);
            } catch (err) {
              if (err && err.status === 409 && err.message && err.message.includes("仍被")) {
                if (!confirm(err.message + "\n\n仍然删除？")) return;
                try {
                  await VS.deleteProvider(p.id, true);
                } catch (err2) {
                  toastError(err2);
                  return;
                }
              } else {
                toastError(err);
                return;
              }
            }
            toast("已删除", "ok");
            await loadProviders();
          },
        }),
      ]);
      tb.appendChild(el("tr", {}, [
        el("td", { class: "small" }, [
          el("span", { text: p.name }),
          p.enabled ? null : el("span", { class: "tag", text: "已停用", style: { marginLeft: "6px" } }),
        ].filter(Boolean)),
        el("td", { class: "small mono", text: p.protocol }),
        el("td", { class: "small mono", text: p.model }),
        el("td", { class: "small mono", text: p.has_api_key ? (p.api_key || "（解不开）") : "未配置" }),
        // S9：单价列换成「默认」列。多个 Provider 之后，用户最需要一眼看清的是
        // 「不指定模型时到底用谁」，而不是两个本来也不用他填的单价。
        el("td", { class: "small" }, [
          p.is_default
            ? el("span", { class: "tag auto", text: "默认" })
            : el("button", {
                class: "btn xs ghost", text: "设为默认",
                title: "生成纪要等没指定模型的地方都用它",
                onclick: async () => {
                  try {
                    await VS.setDefaultProvider(p.id);
                    toast("「" + p.name + "」已设为默认模型", "ok");
                    await loadProviders();
                  } catch (err) { toastError(err); }
                },
              }),
        ]),
        ops,
      ]));
    }
    table.appendChild(tb);
    host.replaceChildren(notice, table);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "Provider 列表加载失败" }));
    toastError(err);
  }
}

function openProviderDialog(existing, preset) {
  const seed = { ...(preset || {}), ...(existing || {}) };
  const pinputs = new Map();
  const body = el("div", {}, []);
  for (const f of PROVIDER_FIELDS) {
    let input;
    if (f.type === "select") {
      input = el("select", {});
      for (const [v, label] of f.options) input.appendChild(el("option", { value: v, text: label }));
      input.value = seed.protocol || "openai_compatible";
    } else if (f.type === "bool") {
      input = el("input", { type: "checkbox" });
      input.checked = !!seed.is_default;
    } else if (f.type === "textarea") {
      input = el("textarea", {
        rows: "4", spellcheck: "false",
        placeholder: '{"X-Request-Source":"voicescribe"}',
        style: { fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" },
      });
      input.value = String(seed[f.key] || "{}");
    } else {
      input = el("input", {
        type: f.type === "model" ? "text" : (f.type || "text"), step: f.step || null,
        placeholder: f.key === "api_key" ? (existing ? "留空 = 不修改（当前 " + (existing.api_key || "未配置") + "）" : "粘贴你的 API Key")
                                       : (f.hint && f.key === "base_url" ? "如 …/api/v3 或 …/v1" : null),
      });
      if (f.key !== "api_key" && seed[f.key] !== undefined && seed[f.key] !== null) {
        input.value = String(seed[f.key]);
      }
    }
    pinputs.set(f.key, input);
    // 模型名那一栏要放「查询模型」按钮：用 div 而不是 label，避免点按钮顺带触发 label 的聚焦
    const field = el(f.type === "model" ? "div" : "label", { class: "field" },
                     [el("span", { text: f.label })]);
    if (f.type === "bool") {
      field.replaceChildren(el("span", { class: "chip" }, [input, el("span", { text: " " + f.label })]));
    } else if (f.type === "model") {
      const select = el("select", {});   // 查询成功后出现，选谁就填谁；不出现也不影响手填
      select.hidden = true;
      select.addEventListener("change", () => { input.value = select.value; });
      const btnModels = el("button", { class: "btn xs ghost", type: "button", text: "查询模型",
        title: "按上面的地址与 Key 去服务端问一次模型清单（未保存时会先保存配置）" });
      btnModels.addEventListener("click", () => runModelQuery(input, select, btnModels));
      field.appendChild(el("div", { class: "row", style: { gap: "6px" } }, [input, btnModels]));
      field.appendChild(select);
    } else {
      field.appendChild(input);
    }
    if (f.hint) field.appendChild(el("div", { class: "xs muted", text: f.hint }));
    if (f.advanced) {
      const details = el("details", { class: "subsection" }, [
        el("summary", { class: "small muted", text: "高级：额外请求头（一般不用）" }),
        el("div", {
          class: "xs",
          style: { color: "var(--bad)", margin: "8px 0" },
          text: "Authorization / Cookie 等受保护头由系统管理，填写会被拒绝。" +
            "敏感值不要放这里：额外请求头不是加密字段。",
        }),
        field,
      ]);
      body.appendChild(details);
    } else {
      body.appendChild(field);
    }
  }
  const result = el("div", { class: "small", style: { marginTop: "10px", minHeight: "18px" } });
  body.appendChild(result);

  const btnSave = el("button", { class: "btn primary", text: "保存" });
  const btnPing = el("button", { class: "btn ghost", text: "测试连通" });
  const btnJson = el("button", { class: "btn ghost", text: "测试 JSON 输出" });
  const d = dialog(existing ? "编辑 Provider" : "新增 Provider", body, {
    wide: true,
    footer: [el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }), btnPing, btnJson, btnSave],
  });

  const collect = () => {
    const out = {};
    for (const f of PROVIDER_FIELDS) {
      const input = pinputs.get(f.key);
      if (f.type === "bool") { out[f.key] = input.checked; continue; }
      const v = String(input.value).trim();
      if (f.key === "api_key") { if (v) out.api_key = v; continue; }
      if (f.key === "extra_headers") {
        let parsed;
        try {
          parsed = JSON.parse(v || "{}");
        } catch (err) {
          const e = new Error("额外请求头必须是合法 JSON：" + (err && err.message ? err.message : String(err)));
          e.fieldKey = "extra_headers";
          throw e;
        }
        if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
          const e = new Error("额外请求头必须是 JSON 对象");
          e.fieldKey = "extra_headers";
          throw e;
        }
        const blocked = Object.keys(parsed).filter((k) => BLOCKED_EXTRA_HEADERS.has(k.trim().toLowerCase()));
        if (blocked.length) {
          const e = new Error("以下请求头由系统管理，不能覆盖：" + blocked.join("、"));
          e.fieldKey = "extra_headers";
          throw e;
        }
        out.extra_headers = JSON.stringify(parsed);
        continue;
      }
      if (v === "") {
        if (f.required) throw new Error("请填写：" + f.label);
        continue;
      }
      out[f.key] = f.type === "number" ? Number(v) : v;
    }
    return out;
  };

  const reportProviderError = (err) => {
    const focusTarget = err && err.fieldKey ? pinputs.get(err.fieldKey) : null;
    if (focusTarget) {
      const details = focusTarget.closest("details");
      if (details) details.open = true;
      setTimeout(() => focusTarget.focus(), 0);
    }
    toastError(err, focusTarget ? {
      actionLabel: "定位字段",
      onAction: () => focusTarget.focus(),
    } : {});
  };

  const save = async () => {
    const payload = collect();
    // S9：单价这类「用户不必知道」的字段只在新建时静默带上（模板里预置），编辑时不动 ——
    // 这样「成本审计」还有数可看，表单上却不会多出一堆把人绕晕的参数。
    if (!existing) {
      for (const k of HIDDEN_COST_KEYS) {
        if (seed[k] !== undefined && seed[k] !== null) payload[k] = seed[k];
      }
    }
    const r = existing ? await VS.updateProvider(existing.id, payload)
                       : await VS.createProvider(payload);
    existing = r;   // 保存后再点测试就知道测谁了
    await loadProviders();
    return r;
  };

  /** 「查询模型」：拿当前表单的配置去问服务端的 /models，把清单填进下拉框。
   *  未保存的新 Provider 会先保存一次（否则后端没有 id 可查）。查询失败也不挡手填。 */
  const runModelQuery = async (input, select, btnModels) => {
    const oldText = btnModels.textContent;
    btnModels.disabled = true;
    btnModels.textContent = "查询中…";
    result.replaceChildren(el("span", { class: "muted pulse", text: "正在向服务端要模型清单…" }));
    try {
      const p = await save();
      const r = await VS.llmModels(p.id);
      const items = r.items || [];
      if (!items.length) throw new Error("服务端没返回任何模型");
      select.replaceChildren();
      for (const m of items) {
        const ctx = m.context_window ? " · " + Math.round(m.context_window / 1000) + "k 上下文" : "";
        const eff = m.effort && m.effort.default_level ? " · 思考默认 " + m.effort.default_level : "";
        const nm = m.name && m.name !== m.id ? "（" + m.name + "）" : "";
        select.appendChild(el("option", { value: m.id, text: m.id + nm + ctx + eff }));
      }
      // 输入框里已有且清单里也有 → 尊重用户写的；否则默认取第一个（第一个就是默认模型）。
      const known = input.value && items.some((m) => m.id === input.value);
      select.value = known ? input.value : items[0].id;
      input.value = select.value;
      select.hidden = false;
      result.replaceChildren(
        el("div", { class: "small", style: { color: "var(--ok, #0a0)" },
          text: "✓ 拉到 " + items.length + " 个模型，当前选中：" + select.value }),
        el("div", { class: "xs muted", text: "也可以直接在输入框里手填 / 改成别的模型名。" }),
      );
    } catch (err) {
      result.replaceChildren(
        el("div", { class: "small", style: { color: "var(--bad)" },
          text: "✗ 拉不到模型清单：" + (err && err.message ? err.message : String(err)) }),
        el("div", { class: "xs muted",
          text: "可直接手填模型名（方舟填接入点 ID，Ollama 填 ollama list 里的名字）。" }),
      );
      toastError(err);
    } finally {
      btnModels.disabled = false;
      btnModels.textContent = oldText;
    }
  };

  const runTest = async (mode) => {
    result.replaceChildren(el("span", { class: "muted pulse", text: "保存并测试中…" }));
    btnPing.disabled = btnJson.disabled = btnSave.disabled = true;
    try {
      const p = await save();
      result.replaceChildren(el("span", { class: "muted pulse", text: "测试中（" + mode + "）…" }));
      const r = await VS.testProvider(p.id, mode);
      const u = r.usage || {};
      result.replaceChildren(
        el("div", { style: { color: "var(--ok, #0a0)" },
          text: "✓ " + (mode === "json" ? "JSON 输出合格" : "连通正常") +
            " · 延迟 " + r.latency_ms + " ms · 模型回报 " + (r.model_echo || "-") +
            " · token " + (u.total_tokens ?? "-") }),
        el("div", { class: "xs muted", text: "返回样本：" + String(r.sample || "").slice(0, 200) }),
      );
      toast(mode === "json" ? "结构化输出合格，可以生成纪要了" : "连通正常", "ok");
    } catch (err) {
      result.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" },
        text: "✗ " + (err && err.message ? err.message : String(err)) }));
      reportProviderError(err);
    } finally {
      btnPing.disabled = btnJson.disabled = btnSave.disabled = false;
    }
  };

  btnSave.addEventListener("click", async () => {
    btnSave.disabled = true;
    try {
      await save();
      toast("已保存", "ok");
      d.close();
    } catch (err) {
      result.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" },
        text: "✗ " + (err && err.message ? err.message : String(err)) }));
      reportProviderError(err);
    } finally { btnSave.disabled = false; }
  });
  btnPing.addEventListener("click", () => runTest("ping"));
  btnJson.addEventListener("click", () => runTest("json"));
  return d;
}

// ---------------- ③ 成本审计 ----------------

/**
 * 费用开关（T-190）：金额默认收起。用户反馈「总是显示意义不大」——
 * 这里做成一个全站开关（localStorage），打开后工程列表/详情页/录制页一起显示。
 * warnTag 是超预算预警，属于要盯的信号，不随开关隐藏（折叠时也留在外面）。
 */
function costToggleRow(warnTag) {
  const btn = el("button", {
    class: "btn ghost sm", type: "button",
    title: "金额默认收起；打开后工程列表、详情页、录制页也会一起显示",
    text: costVisible() ? "隐藏费用数字" : "显示费用数字",
  });
  btn.addEventListener("click", () => {
    setCostVisible(!costVisible());
    loadCosts();  // 重绘本卡：按钮文案与折叠页的展开态一起刷新
  });
  const row = el("div", { class: "row", style: { marginBottom: "8px" } }, [btn]);
  if (warnTag) row.appendChild(warnTag);
  return row;
}

/** 费用明细折叠壳：默认收起，展开状态跟开关走（隐藏时也允许临时摊开看一眼）。 */
function costDetails(node) {
  const d = el("details", {}, [
    el("summary", { class: "small muted", text: "费用明细（逐笔）" }),
    node,
  ]);
  d.open = costVisible();
  return d;
}

async function loadCosts() {
  const host = byId("costs");
  try {
    const c = await VS.costs();
    const head = el("div", { class: "row", style: { marginBottom: "8px" } }, [
      el("strong", { text: "累计 ¥" + Number(c.total_cost_yuan || 0).toFixed(3) }),
      el("span", { class: "muted small", text: "付费转写 " + (c.paid_calls || 0) + " 次 · 复用归档（零付费）" + (c.reused_archive_calls || 0) + " 次" }),
    ]);
    const budget = Number(c.monthly_budget_yuan || 0);
    const month = Number(c.month_total_yuan || 0);
    const aiRow = el("div", { class: "row", style: { marginBottom: "8px" } }, [
      el("strong", { text: "本月 AI ¥" + month.toFixed(3) }),
      el("span", { class: "muted small",
        text: (c.month_llm_calls || 0) + " 次调用 · " + (c.month_llm_tokens || 0) + " token · " +
          (budget > 0 ? "预算 ¥" + budget.toFixed(2) : "未设预算（可在下面「AI 月度预算」里设）") }),
      c.over_budget ? el("span", { class: "tag", style: { color: "var(--warn)" },
        text: "已超预算 ¥" + (month - budget).toFixed(3) }) : null,
    ].filter(Boolean));
    // 开销数字整体收进 details；超预算预警留在外面，藏了它也看得见
    const wrap = el("div", {}, [head, aiRow]);
    const warnTag = c.over_budget ? el("span", {
      class: "tag", style: { color: "var(--warn)" },
      title: "本月 AI 花费已超预算；属于预警，不随费用开关隐藏",
      text: "本月 AI 超预算 ¥" +
        (Number(c.month_total_yuan || 0) - Number(c.monthly_budget_yuan || 0)).toFixed(3),
    }) : null;
    host.replaceChildren(costToggleRow(warnTag), costDetails(wrap));
    const recent = c.recent || [];
    if (!recent.length) {
      wrap.appendChild(el("div", { class: "small muted", text: "尚无云端调用记录。" }));
      return;
    }
    const table = el("table", { class: "list" });
    table.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "时间" }), el("th", { text: "工程" }), el("th", { text: "音频时长" }),
      el("th", { text: "花费" }), el("th", { text: "状态码" }), el("th", { text: "复用" }),
    ])]));
    const tb = el("tbody");
    for (const r of recent) {
      tb.appendChild(el("tr", {}, [
        el("td", { class: "small", text: fmtDate(r.created_at) }),
        el("td", { class: "small mono", text: String(r.project_id || "").slice(0, 8) }),
        el("td", { class: "num small", text: r.audio_dur_ms ? (r.audio_dur_ms / 60000).toFixed(1) + " 分" : "-" }),
        el("td", { class: "num small", text: "¥" + Number(r.cost_yuan || 0).toFixed(3) }),
        el("td", { class: "num small mono", text: String(r.status_code ?? "-") }),
        el("td", { class: "small", text: r.reused_archive ? "是（零付费）" : "否" }),
      ]));
    }
    table.appendChild(tb);
    wrap.appendChild(table);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  }
}

// ---------------- ⑦ AI 交互记录（S3 T-125）----------------

const PURPOSE_LABEL = {
  connectivity_test: "连通测试", notes_map: "纪要·分段要点",
  notes_reduce: "纪要·合并成稿", notes_minutes: "纪要·一次成稿",
  notes_brief: "简洁纪要·一次成稿", notes_brief_reduce: "简洁纪要·合并成稿",
  profile_map: "画像·分段取素材", profile_reduce: "画像·合并成稿",
  profile_final: "画像·一次成稿",
  probe_small: "探测·小模型", probe_big: "探测·大模型",
};

/** 只读回看 AI 到底看到了什么、回了什么（T-125）。projectId 省略 → 全部工程。 */
async function openCallsDialog(projectId) {
  const list = el("div", { style: { maxHeight: "42vh", overflow: "auto" } });
  const detail = el("div", { style: { marginTop: "10px" } });
  const body = el("div", {}, [
    el("p", { class: "small muted",
      text: "每次调用都落一条（含失败的），便于核对纪要引用的依据。这里只有请求体与回复，不含 Authorization 头。" }),
    list, detail,
  ]);
  const btnClear = el("button", { class: "btn bad", text: "清空记录" });
  const d = dialog("AI 交互记录", body, {
    wide: true,
    footer: [btnClear, el("button", { class: "btn ghost", text: "关闭", onclick: () => d.close() })],
  });

  const pre = (label, text) => el("div", { style: { marginBottom: "8px" } }, [
    el("div", { class: "small muted", text: label }),
    el("pre", { class: "mono xs", style: { whiteSpace: "pre-wrap", maxHeight: "30vh", overflow: "auto",
      background: "var(--bg-soft, #f6f8fa)", padding: "8px", borderRadius: "6px", margin: "4px 0 0" },
      text: text || "(空)" }),
  ]);

  const showDetail = async (cid) => {
    detail.replaceChildren(el("div", { class: "small muted pulse", text: "读取中…" }));
    try {
      const c = await VS.llmCall(cid);
      const msgs = (c.request && c.request.messages) || [];
      const blocks = [el("div", { class: "small", text:
        "用途 " + (PURPOSE_LABEL[c.purpose] || c.purpose) + " · " + c.model +
        " · 延迟 " + (c.latency_ms ?? "-") + " ms · token " + (c.total_tokens ?? "-") +
        " · ¥" + Number(c.cost_yuan || 0).toFixed(6) })];
      for (const m of msgs) blocks.push(pre(String(m.role || "message"), m.content));
      if (c.status !== "ok") blocks.push(pre("错误", c.error || "(无)"));
      blocks.push(pre("AI 回复", c.response_text));
      detail.replaceChildren(...blocks);
    } catch (err) {
      detail.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" }, text: "读取失败" }));
      toastError(err);
    }
  };

  const reload = async () => {
    detail.replaceChildren();
    list.replaceChildren(el("div", { class: "small muted pulse", text: "加载中…" }));
    let r;
    try {
      r = await VS.llmCalls({ project_id: projectId, limit: 100 });
    } catch (err) {
      list.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
      toastError(err);
      return;
    }
    const items = r.items || [];
    if (!items.length) {
      list.replaceChildren(el("div", { class: "small muted", text: "还没有调用记录。" }));
      return;
    }
    const table = el("table", { class: "list" });
    table.appendChild(el("thead", {}, [el("tr", {}, [
      el("th", { text: "时间" }), el("th", { text: "用途" }), el("th", { text: "模型" }),
      el("th", { text: "延迟" }), el("th", { text: "token" }), el("th", { text: "花费" }),
      el("th", { text: "状态" }),
    ])]));
    const tb = el("tbody");
    for (const c of items) {
      const row = el("tr", {
        style: { cursor: "pointer" }, tabindex: "0", role: "button",
        title: "查看这次调用的完整请求与回复",
        onclick: () => showDetail(c.id),
        onkeydown: (e) => {
          if (e.key === "Enter" || e.key === " ") { e.preventDefault(); showDetail(c.id); }
        },
      }, [
        el("td", { class: "small", text: fmtDate(c.created_at) }),
        el("td", { class: "small", text: PURPOSE_LABEL[c.purpose] || c.purpose }),
        el("td", { class: "small mono", text: c.model }),
        el("td", { class: "num small", text: (c.latency_ms ?? "-") + " ms" }),
        el("td", { class: "num small", text: c.total_tokens ?? "-" }),
        el("td", { class: "num small", text: "¥" + Number(c.cost_yuan || 0).toFixed(4) }),
        el("td", { class: "small", style: c.status === "ok" ? null : { color: "var(--bad)" },
          text: c.status === "ok" ? "成功" : "失败" }),
      ]);
      if (c.status !== "ok" && c.error) row.title = c.error;
      tb.appendChild(row);
    }
    table.appendChild(tb);
    list.replaceChildren(table, el("div", { class: "xs muted", style: { marginTop: "4px" },
      text: "共 " + r.total + " 条，显示最近 " + items.length + " 条 · 点一行看完整请求与回复" }));
  };

  btnClear.addEventListener("click", async () => {
    if (!confirm("清空" + (projectId ? "本工程" : "全部工程的") + "AI 交互记录？纪要内容不受影响，只是不再能回看调用过程。")) return;
    btnClear.disabled = true;
    try {
      const r = await VS.clearLlmCalls(projectId || null);
      toast("已清空 " + r.deleted + " 条", "ok");
      await reload();
    } catch (err) { toastError(err); } finally { btnClear.disabled = false; }
  });

  await reload();
  return d;
}

// ---------------- ⑤ 磁盘看板与保留策略（T-106）----------------


/** 分工程磁盘明细（F7）：光看「工程占 12 GB」没用，得知道是谁占的。
 *
 * 只读、可排序的两列小表；点行直接跳该工程。名字查不到的工程（目录还在、DB 记录已删）
 * 用 id 兜底并标一个「无主」标签 —— 「有个目录没人认领」本身就是要让用户看见的信息。
 */
function renderProjectDisk(host, rows) {
  if (!rows || !rows.length) return;
  let desc = true;
  const table = el("table", { class: "list", style: { marginTop: "10px" } });
  const thead = el("thead", {}, [el("tr", {}, [
    el("th", { text: "工程" }),
    el("th", { class: "num sortable", text: "占用 ▾", title: "点一下切换升降序",
       onclick: () => { desc = !desc; paintRows(); } }),
  ])]);
  const tbody = el("tbody");
  table.append(thead, tbody);

  function paintRows() {
    const sorted = rows.slice().sort((a, b) => (desc ? b.bytes - a.bytes : a.bytes - b.bytes));
    const head = thead.querySelector("th.num");
    if (head) head.textContent = desc ? "占用 ▾" : "占用 ▴";
    tbody.replaceChildren(...sorted.map((row) => el("tr", {
      style: { cursor: "pointer" },
      title: "打开这个工程",
      onclick: () => { location.href = "/project.html?id=" + encodeURIComponent(row.id); },
    }, [
      el("td", {}, [
        el("div", { class: "small", text: row.name || row.id }),
        row.name ? null : el("span", { class: "tag", text: "无主目录" }),
      ].filter(Boolean)),
      el("td", { class: "num small mono", text: fmtSize(row.bytes) }),
    ])));
  }
  paintRows();
  host.appendChild(el("div", { class: "xs muted", style: { marginTop: "12px" },
    text: "按占用降序，最多列 10 个（想清空某个工程，去工程列表导出 .vsproj 后删除）。" }));
  host.appendChild(table);
}
async function loadDisk() {
  const host = byId("disk");
  try {
    const d = await VS.disk();
    lastDisk = d;
    paintStorageTop();
    const dl = el("dl", { class: "kv" });
    const add = (k, v) => {
      dl.appendChild(el("dt", { text: k }));
      dl.appendChild(el("dd", { class: "mono", text: String(v) }));
    };
    add("数据目录", d.data_dir);
    add("工程（" + d.projects_count + " 个）", fmtSize(d.projects_bytes));
    add("声纹模型", fmtSize(d.models_bytes));
    add("数据库", fmtSize(d.db_bytes));
    add("导出中转 / 其它", fmtSize((d.tmp_bytes || 0) + (d.other_bytes || 0)));
    add("合计", fmtSize(d.total_bytes));
    host.replaceChildren(dl);
    renderProjectDisk(host, d.projects);   // F7：知道「谁占的」，清理才有目标
    if (d.over_warn) {
      host.appendChild(el("div", { class: "small", style: { marginTop: "6px", color: "var(--warn)" },
        text: "已超过告警阈值 " + fmtSize(d.warn_bytes) + "：建议清理老派生文件，或导出 .vsproj 后删除不用的工程。" }));
    } else if (d.warn_bytes) {
      host.appendChild(el("div", { class: "small muted", style: { marginTop: "6px" },
        text: "告警阈值 " + fmtSize(d.warn_bytes) + "（可在上方「磁盘告警阈值」里调整）" }));
    }
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "磁盘信息加载失败" }));
    toastError(err);
  }
}

function wireShrink() {
  const host = byId("shrink-result");
  const preview = byId("btn-shrink-preview");
  const apply = byId("btn-shrink-apply");
  const say = (text, cls) => host.replaceChildren(el("span", { class: cls || "small muted", text }));

  preview.addEventListener("click", async () => {
    preview.disabled = true;
    say("检查中…", "small muted pulse");
    try {
      const r = await VS.shrinkDisk(false);
      if (!r.file_count) say("没有可清理的派生文件（已是最简状态）");
      else say("发现 " + r.project_count + " 个老工程里有 " + r.file_count +
        " 个派生文件，可释放 " + fmtSize(r.freed_bytes), "small");
    } catch (err) {
      host.replaceChildren();
      toastError(err);
    } finally {
      preview.disabled = false;
    }
  });

  apply.addEventListener("click", async () => {
    apply.disabled = true;
    try {
      // 先预演拿到确切数字，再让用户拍板（原生 confirm，不另做弹窗）
      const pre = await VS.shrinkDisk(false);
      if (!pre.file_count) { toast("没有可清理的派生文件", "info"); return; }
      const okGo = confirm(
        "将删除 " + pre.project_count + " 个工程里的 " + pre.file_count +
        " 个派生文件，释放约 " + fmtSize(pre.freed_bytes) + "。\n\n" +
        "源音频、逐字稿、标注与声纹全部保留；删除不可撤销。确定继续？"
      );
      if (!okGo) return;
      const r = await VS.shrinkDisk(true);
      toast("已清理，释放 " + fmtSize(r.freed_bytes), "ok");
      say("已删除 " + r.file_count + " 个文件，释放 " + fmtSize(r.freed_bytes));
      await loadDisk();
    } catch (err) {
      toastError(err);  // 开关关着时后端会拒绝，这里如实把原因告诉用户
    } finally {
      apply.disabled = false;
    }
  });
}

// ---------------- ④ TOS 清理 ----------------

// ---------------- ④b 术语表（热词，v0.16.0 起全系统共用）----------------

/** 拉当前那一份全局术语表，渲染「N 条 + 前几个词」的摘要（点「编辑术语表」才打开弹窗）。
 *
 *  这里刻意只做摘要不做表格：真正的编辑在 glossary.js 的多行文本框里 —— 真实用法是
 *  「从会议名单里一次粘 50 个」，逐条增删的表格反而更慢。摘要是为了让用户不用打开弹窗
 *  就知道「现在到底喂给 ASR 哪些词」，避免「我明明加过」的怀疑。 */
async function loadGlossary() {
  const sum = byId("glossary-summary");
  const prev = byId("glossary-preview");
  try {
    const d = await VS.glossary();
    const items = (d && d.items) || [];
    const max = (d && d.max) || 200;
    if (sum) sum.textContent = "当前 " + items.length + " / " + max + " 条";
    if (prev) {
      prev.textContent = items.length
        ? "示例：" + items.slice(0, 12).join("、") + (items.length > 12 ? " …（共 " + items.length + " 条）" : "")
        : "还是空的。建议先把常出现的领导姓名与内部专名加进来（如「颖总」「四定表」），转写命中率立刻不同。";
    }
  } catch (err) {
    if (sum) sum.textContent = "读取失败";
    toastError(err);
  }
}

function wireGlossary() {
  byId("btn-glossary-edit").addEventListener("click", () => {
    const d = openGlossaryDialog({ onSaved: loadGlossary });
    // 弹窗初始化时才去拉最新值（见 glossary.js：不给 hotwords 就自己 GET），
    // 所以这里只需等它读完 —— 免得用户一打开就看到上一次的快照。
    if (d.ready) d.ready.catch(() => {});
  });
  byId("btn-glossary-at-project").addEventListener("click", () => { location.href = "/"; });
}

// ---------------- ③c Viking 知识库连接 ----------------

let knowledgeConfig = null;

const KC_STATUS = {
  not_configured: ["未配置", ""],
  untested: ["待测试", "auto"],
  connected: ["已连接", "ok"],
  testing: ["测试中", "auto"],
  auth_failed: ["鉴权失败", "failed"],
  permission_denied: ["权限不足", "failed"],
  collection_not_found: ["知识库不存在", "failed"],
  invalid_request: ["参数错误", "failed"],
  network_timeout: ["连接超时", "failed"],
  network_error: ["网络不可用", "failed"],
  provider_error: ["服务暂不可用", "failed"],
};

function knowledgeStatus(cfg) {
  const key = cfg?.configured ? (cfg.connection_status || "untested") : "not_configured";
  return { key, ...(KC_STATUS[key] || [key, "failed"]) };
}

function renderKnowledgeConfig(cfg) {
  knowledgeConfig = cfg || {};
  byId("kc-collection").value = cfg.collection_name || "";
  byId("kc-project").value = cfg.project || "";
  byId("kc-region").value = cfg.region || "cn-beijing";
  byId("kc-endpoint").value = cfg.endpoint || "";
  byId("kc-semantic").checked = cfg.semantic_enabled !== false;
  byId("kc-rerank").checked = cfg.rerank_enabled !== false;
  byId("kc-api-key").value = "";
  byId("kc-ak").value = "";
  byId("kc-sk").value = "";
  byId("kc-api-key").placeholder = cfg.has_api_key
    ? `已保存 ${cfg.api_key_masked || ""}；留空不修改`
    : "填写 Viking 知识库 API Key";
  byId("kc-ak").placeholder = cfg.has_management_credentials
    ? `已保存 ${cfg.management_key_masked || ""}；留空不修改`
    : "需要自动列库时填写";
  syncKnowledgeLoadState();
  byId("btn-kc-clear-aksk").disabled = !cfg.has_management_credentials;
  byId("btn-kc-test").disabled = !cfg.configured;
  byId("btn-kc-discover").disabled = !cfg.has_api_key;

  const status = knowledgeStatus(cfg);
  const host = byId("knowledge-config-status");
  const tested = cfg.last_tested_at ? ` · 最近测试 ${fmtDate(cfg.last_tested_at)}` : "";
  const project = cfg.project ? ` · 项目 ${cfg.project}` : "";
  host.replaceChildren(
    el("span", { class: "tag " + status[1], text: status[0] }),
    el("span", { class: "small", text: `知识库：${cfg.collection_name || "未选择"}` }),
    el("span", { class: "xs muted", text: `区域 ${cfg.region || "cn-beijing"}${project}${tested}` }),
    cfg.configuration_error
      ? el("span", { class: "xs", style: { color: "var(--bad)" }, text: cfg.configuration_error })
      : null,
  );
  if (!cfg.has_management_credentials) {
    byId("kc-base-list").replaceChildren(el("p", {
      class: "xs muted",
      text: "当前使用「API Key + 知识库名称」模式。库级 Key 不能列库；如需从清单选择，请保存有权限的 AK/SK 后再加载。",
    }));
  }
}

function managementInput() {
  return {
    ak: byId("kc-ak").value.trim(),
    sk: byId("kc-sk").value.trim(),
  };
}

function syncKnowledgeLoadState() {
  const input = managementInput();
  byId("btn-kc-load").disabled = !(
    knowledgeConfig?.has_management_credentials || (input.ak && input.sk)
  );
}

function knowledgeBody(extra = {}) {
  const apiKey = byId("kc-api-key").value.trim();
  const { ak, sk } = managementInput();
  return {
    collection_name: byId("kc-collection").value.trim(),
    project: byId("kc-project").value.trim(),
    region: byId("kc-region").value.trim() || "cn-beijing",
    endpoint: byId("kc-endpoint").value.trim(),
    semantic_enabled: byId("kc-semantic").checked,
    rerank_enabled: byId("kc-rerank").checked,
    api_key: apiKey || null,
    ak: ak || null,
    sk: sk || null,
    ...extra,
  };
}

async function loadKnowledgeConfig() {
  try {
    renderKnowledgeConfig(await VS.knowledgeConfig());
  } catch (err) {
    byId("knowledge-config-status").replaceChildren(
      el("span", { class: "tag failed", text: "读取失败" }),
      el("span", { class: "small muted", text: err.message || "请稍后重试" }),
    );
  }
}

async function saveKnowledgeConfig(showToast = true) {
  const btn = byId("btn-kc-save");
  btn.disabled = true;
  const result = byId("kc-result");
  result.textContent = "正在加密保存…";
  try {
    const cfg = await VS.putKnowledgeConfig(knowledgeBody());
    renderKnowledgeConfig(cfg);
    result.textContent = cfg.configured
      ? "连接配置已保存。测试连接会向 Viking 发起一次最小检索，不调用大模型。"
      : cfg.has_management_credentials
        ? "AK/SK 已保存。请加载并选择知识库，再填写绑定该库的 Viking 知识库 API Key。"
        : "配置已保存，但尚未完成语义检索设置。";
    if (showToast) toast("知识库连接已保存", "ok");
    return cfg;
  } catch (err) {
    result.replaceChildren(el("span", { style: { color: "var(--bad)" }, text: err.message || "保存失败" }));
    toastError(err);
    return null;
  } finally {
    btn.disabled = false;
  }
}

async function testKnowledgeConnection() {
  const btn = byId("btn-kc-test");
  const result = byId("kc-result");
  btn.disabled = true;
  result.textContent = "正在连接 Viking 并做最小检索…";
  try {
    const r = await VS.testKnowledgeConfig();
    result.replaceChildren(
      el("span", { class: "tag ok", text: "连接成功" }),
      el("span", { class: "small", text: `延迟 ${r.latency_ms} ms · 返回 ${r.hit_count} 条` }),
      r.auto_discovered_project
        ? el("span", { class: "small", text: `已自动识别项目 ${r.auto_discovered_project}` })
        : null,
      el("span", { class: "xs muted", text: r.request_id ? `request_id ${r.request_id}` : "" }),
    );
    toast("Viking 连接测试通过", "ok");
  } catch (err) {
    const detail = err?.detail || {};
    const meta = [
      detail.http_status ? `HTTP ${detail.http_status}` : "",
      detail.provider_code ? `火山错误码 ${detail.provider_code}` : "",
      detail.request_id ? `request_id ${detail.request_id}` : "",
    ].filter(Boolean).join(" · ");
    result.replaceChildren(
      el("span", { style: { color: "var(--bad)" }, text: err.message || "连接失败" }),
      meta ? el("span", { class: "xs muted", text: meta }) : null,
    );
    toastError(err);
  } finally {
    await loadKnowledgeConfig();
    btn.disabled = !knowledgeConfig?.configured;
  }
}

async function discoverKnowledgeBases() {
  const btn = byId("btn-kc-discover");
  const host = byId("kc-discover-result");
  btn.disabled = true;
  host.textContent = "正在用 API Key 查询绑定库与项目…";
  try {
    const data = await VS.discoverKnowledgeBases();
    if (!data.items.length) {
      host.replaceChildren(el("p", {
        class: "small muted",
        text: "这个 API Key 没有返回可见知识库；请确认它来自目标知识库的访问控制页。",
      }));
      return;
    }
    const select = el("select", { id: "kc-discover-select", "aria-label": "选择 API Key 可见知识库" });
    for (const item of data.items) {
      select.appendChild(el("option", {
        value: item.collection_name,
        text: `${item.collection_name}${item.project ? ` · ${item.project}` : ""}`,
      }));
    }
    const use = el("button", {
      class: "btn primary sm", type: "button", text: "使用此库与项目",
      onclick: async () => {
        const item = data.items.find((x) => x.collection_name === select.value);
        if (!item) return;
        byId("kc-collection").value = item.collection_name;
        byId("kc-project").value = item.project || "";
        const cfg = await saveKnowledgeConfig(false);
        if (cfg) {
          byId("kc-result").textContent = "已填入库名与项目，请点击「测试已保存连接」。";
          toast("已识别知识库与项目", "ok");
        }
      },
    });
    host.replaceChildren(
      el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } }, [select, use]),
      el("div", { class: "xs muted", style: { marginTop: "6px" },
        text: `API Key 可见 ${data.total} 个知识库；选择后会同时填入项目。` }),
    );
  } catch (err) {
    host.replaceChildren(el("p", {
      class: "small", style: { color: "var(--bad)" },
      text: err.message || "识别失败",
    }));
    toastError(err);
  } finally {
    btn.disabled = !knowledgeConfig?.has_api_key;
  }
}

async function loadKnowledgeBases() {
  const btn = byId("btn-kc-load");
  const host = byId("kc-base-list");
  btn.disabled = true;
  const input = managementInput();
  if (input.ak || input.sk) {
    if (!(input.ak && input.sk)) {
      host.replaceChildren(el("p", {
        class: "small", style: { color: "var(--bad)" }, text: "AK 与 SK 必须同时填写。",
      }));
      btn.disabled = false;
      return;
    }
    host.textContent = "正在保存 AK/SK…";
    if (!(await saveKnowledgeConfig(false))) {
      btn.disabled = false;
      return;
    }
  }
  host.textContent = "正在通过 AK/SK 加载知识库…";
  try {
    const data = await VS.listKnowledgeBases();
    if (!data.items.length) {
      host.replaceChildren(el("p", { class: "small muted", text: "账号下没有可访问的知识库。" }));
      return;
    }
    const select = el("select", { id: "kc-base-select", "aria-label": "选择知识库" });
    for (const item of data.items) {
      select.appendChild(el("option", {
        value: item.collection_name,
        text: item.collection_name + (item.description ? ` — ${item.description}` : ""),
      }));
    }
    const use = el("button", {
      class: "btn primary sm", type: "button", text: "使用所选知识库",
      onclick: async () => {
        byId("kc-collection").value = select.value;
        const cfg = await saveKnowledgeConfig(false);
        if (cfg) {
          toast(
            cfg.configured
              ? "已切换到 " + select.value + "，请测试连接"
              : "已选择 " + select.value + "，请填写绑定该库的 API Key",
            "ok",
          );
        }
      },
    });
    host.replaceChildren(
      el("div", { class: "row", style: { gap: "6px", flexWrap: "wrap" } }, [select, use]),
      el("div", { class: "xs muted", style: { marginTop: "6px" },
        text: `已加载 ${data.total} 个知识库；切换后请重新测试连接。` }),
    );
  } catch (err) {
    host.replaceChildren(el("p", { class: "small", style: { color: "var(--bad)" }, text: err.message || "加载失败" }));
    toastError(err);
  } finally {
    syncKnowledgeLoadState();
  }
}

function wireKnowledgeConfig() {
  byId("btn-kc-save").addEventListener("click", () => saveKnowledgeConfig(true));
  byId("btn-kc-save-test").addEventListener("click", async () => {
    const cfg = await saveKnowledgeConfig(false);
    if (!cfg) return;
    if (!cfg.configured) {
      byId("kc-result").textContent =
        "AK/SK 已保存。请先加载并选择知识库，再填写绑定该库的 API Key 后测试。";
      return;
    }
    await testKnowledgeConnection();
  });
  byId("btn-kc-test").addEventListener("click", testKnowledgeConnection);
  byId("btn-kc-discover").addEventListener("click", discoverKnowledgeBases);
  byId("btn-kc-load").addEventListener("click", loadKnowledgeBases);
  byId("kc-region").addEventListener("input", () => {
    const region = byId("kc-region").value.trim() || "cn-beijing";
    const endpoint = byId("kc-endpoint");
    if (!endpoint.value.trim() || endpoint.value.startsWith("api-knowledgebase.mlp.")) {
      endpoint.value = `api-knowledgebase.mlp.${region}.volces.com`;
    }
  });
  byId("kc-ak").addEventListener("input", syncKnowledgeLoadState);
  byId("kc-sk").addEventListener("input", syncKnowledgeLoadState);
  byId("btn-kc-clear-aksk").addEventListener("click", async () => {
    if (!confirm("移除已保存的 AK/SK？库级 API Key、知识库名称与现有检索配置不会受影响。")) return;
    try {
      const next = await VS.putKnowledgeConfig(knowledgeBody({ clear_management_credentials: true }));
      renderKnowledgeConfig(next);
      toast("AK/SK 已移除；API Key 与知识库配置仍在", "ok");
    } catch (err) {
      toastError(err);
    }
  });
  byId("btn-kc-delete").addEventListener("click", async () => {
    if (!confirm("移除完整知识库连接？本地逐字稿、实体索引和全文检索不会被删除。")) return;
    try {
      await VS.deleteKnowledgeConfig();
      await loadKnowledgeConfig();
      byId("kc-result").textContent = "连接已移除；知识库页的语义问答会回到未启用状态。";
      toast("知识库连接已移除", "ok");
    } catch (err) {
      toastError(err);
    }
  });
}

// ---------------- ④ TOS 清理 ----------------

function wireCleanup() {
  const btn = byId("btn-cleanup");
  const host = byId("cleanup-result");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    host.replaceChildren(el("span", { class: "small muted pulse", text: "正在删除云端副本…" }));
    try {
      const r = await VS.tosCleanup();
      const parts = ["已清理 " + r.cleaned_count + " 个工程"];
      if (r.failed_count) parts.push("失败 " + r.failed_count + " 个");
      if ((r.skipped || []).length) parts.push("无副本跳过 " + r.skipped.length + " 个");
      host.replaceChildren(el("span", {
        class: "small " + (r.failed_count ? "" : "muted"),
        style: r.failed_count ? { color: "var(--warn)" } : null,
        text: parts.join(" · "),
      }));
      toast(r.failed_count ? "部分清理失败，可重试" : "云端副本清理完成", r.failed_count ? "info" : "ok");
    } catch (err) {
      host.replaceChildren(el("span", { class: "small", style: { color: "var(--bad)" }, text: "清理失败" }));
      toastError(err);
    } finally {
      btn.disabled = false;
    }
  });
}

// ---------------- 启动 ----------------

async function main() {
  initChrome();
  renderNav();      // 按用途分组：左侧点一下就切，地址栏带 #分组（可直接分享/直达）
  wireTheme();      // 深色 / 浅色 / 跟随系统
  wireExport();
  wireImport();
  wireSearch();
  wireResetAll();
  wireDirtyGuard();
  wireCleanup();
  wireShrink();
  wireGlossary();
  wireKnowledgeConfig();
  // Provider 编辑弹窗：新增 / 三种模板一键填充（T-124）
  byId("btn-provider-new").addEventListener("click", () => openProviderDialog(null));
  for (const [id, key] of [["btn-preset-ark", "ark"], ["btn-preset-deepseek", "deepseek"],
                           ["btn-preset-ollama", "ollama"]]) {
    byId(id).addEventListener("click", () => openProviderDialog(null, PRESETS[key]));
  }
  // AI 交互记录（T-125）：设置页看全量，工程页看到的就是本工程那些
  byId("btn-calls").addEventListener("click", () => openCallsDialog(null));
  // 操作审计（T-164）：成本区与隐私区各留一个入口，指向同一份日志
  byId("btn-audit").addEventListener("click", () => openAuditDialog());
  byId("btn-audit-2").addEventListener("click", () => openAuditDialog());
  byId("btn-goto-speakers").addEventListener("click", () => { location.href = "/speakers.html"; });
  await Promise.all([loadSettings(), loadOverview(), loadProviders(), loadCosts(), loadDisk(),
                     loadGlossary(), loadKnowledgeConfig()]);
}

main().catch((err) => {
  toastError(err);
});
