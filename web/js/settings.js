/**
 * settings.js —— 设置页（T-053/T-066，H5：阈值在线调参的唯一入口）
 *
 * 五个区块：
 *   ① 阈值表单（GET/PUT /api/settings，白名单 TUNABLE_KEYS，语义非法后端拒绝）
 *   ② 运行与健康（/api/health 裸字典：模型/ffmpeg/依赖版本、队列状态）
 *   ③ 云端成本审计（/api/settings/costs：总花费、付费次数、最近明细）
 *   ④ TOS 中转副本手动清理（/api/settings/tos-cleanup，R8）
 *   ⑤ 磁盘占用与保留策略（/api/settings/disk + /api/settings/shrink，T-106）
 *
 * H6：凭据只显示后端已打码的摘要，这里绝不拼接明文。
 */
"use strict";

import { VS, el, fmtDate, fmtSize, initChrome, toast, toastError } from "./api.js";

const byId = (id) => document.getElementById(id);

/** 表单元数据：键 → 标签/说明/控件类型。与后端 TUNABLE_KEYS 一一对应。 */
const FIELDS = [
  { key: "threshold_high", label: "自动认名阈值（高）", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "余弦相似度 ≥ 此值，且相对可能性也达标（见下）→ 才直接认名。默认 0.80；调低会更激进，误认风险上升。" },
  { key: "threshold_low", label: "候选阈值（低）", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "低~高之间 → 「待确认」交你听判；低于此值 → 新说话人（宁可显示「说话人N」也不乱安人名）。默认 0.62，必须小于高阈值。" },
  { key: "auto_confirm_pct", label: "自动认名相对可能性", type: "float", step: "0.05", min: 0.05, max: 1,
    hint: "相似度达标后还要 Top-1 相对可能性 ≥ 此值才自动认名，否则降级「待确认」让你听判（库里多人相似时防乱认）。默认 0.60。相对可能性已计入「库外」参照：分数低时百分比自然趋 0，低于 30% 弹窗不会替你预选。" },
  { key: "merge_hint_cos", label: "过度分离提示阈值", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "同工程两个编号的中心余弦 > 此值 → 提示可能是同一人被拆开。默认 0.85。" },
  { key: "split_cos", label: "欠分离拆分阈值", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "一组内做 2 聚类，两侧子中心余弦 < 此值且两侧时长都够 → 提示「这组可能是两个人」。默认 0.45。调高会更爱提示，也更容易把一个人拆开。" },
  { key: "split_min_sec", label: "拆分最少单侧时长（秒）", type: "float", step: "10", min: 1, max: 3600,
    hint: "拆分建议的第二道闸门：任一侧总时长不足此值就不提示（避免把一个人拆开）。默认 60s。" },
  { key: "recheck_margin", label: "错分复核灵敏度 Δ", type: "float", step: "0.01", min: 0.01, max: 1,
    hint: "复核时「他组余弦 − 本组余弦 ≥ Δ」才标为疑似错分。默认 0.10；调小捞得多但误报也多，调大更保守。" },
  { key: "auto_name_min_ms", label: "自动认名最少总时长（毫秒）", type: "int", step: "100", min: 0, max: 60000,
    hint: "整组可建库总时长低于此值 → 不自动认名，一律降为「待确认」。短句（「是」「好的」）最容易认错。默认 1500ms。" },
  { key: "min_pct_show", label: "展示人名的最低可能性", type: "float", step: "0.05", min: 0, max: 1,
    hint: "相对可能性低于此值的候选不出人名，直接显示「说话人N」——1%、0% 也安个人名观感很差。默认 0.30；0.30~0.60 之间会进「逐个听判」队列。" },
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
  { key: "max_concurrent_tasks", label: "并发任务数", type: "int", step: "1", min: 1, max: 4,
    hint: "同时处理的工程数。默认 1（串行）；CAM++ 在 M 系芯片上很快，2 也稳。" },
  { key: "karaoke_enabled", label: "词级卡拉OK高亮", type: "bool",
    hint: "逐字稿随播放逐词点亮。关闭后只整句高亮（老机器可关）。默认开。" },
  { key: "keep_minimal_slices", label: "只保留必要切片", type: "bool",
    hint: "开启后才允许「立即清理」删掉老工程里的派生文件（旧逐句切片 / 波形缓存 / 旧归一化音频）。默认关；关着时清理按钮会被后端直接拒绝。" },
  { key: "disk_warn_gb", label: "磁盘告警阈值（GB）", type: "float", step: "1", min: 0, max: 10000,
    hint: "数据目录总占用超过此值 → 设置页顶部提示。默认 20；填 0 = 不告警。" },
];

const inputs = new Map();
let currentTunable = {};

// ---------------- ① 阈值表单 ----------------

function buildForm() {
  const form = byId("form-thresholds");
  form.replaceChildren();
  const grid = el("div", { class: "grid grid-2", style: { gap: "10px" } });
  for (const f of FIELDS) {
    const wrap = el("label", { class: "field" }, [
      el("span", { text: f.label }),
    ]);
    let input;
    if (f.type === "bool") {
      input = el("select", {});
      input.appendChild(el("option", { value: "true", text: "开启" }));
      input.appendChild(el("option", { value: "false", text: "关闭" }));
    } else {
      input = el("input", {
        type: f.type === "text" ? "text" : "number",
        step: f.step || null, min: f.min !== undefined ? String(f.min) : null,
        max: f.max !== undefined ? String(f.max) : null,
      });
    }
    inputs.set(f.key, input);
    wrap.appendChild(input);
    wrap.appendChild(el("div", { class: "xs muted", text: f.hint }));
    grid.appendChild(wrap);
  }
  form.appendChild(grid);

  const foot = el("div", { class: "row", style: { marginTop: "14px" } });
  const btnSave = el("button", { class: "btn primary", type: "button", text: "保存并生效" });
  const btnReset = el("button", { class: "btn ghost", type: "button", text: "还原为当前值" });
  const status = el("span", { class: "small muted" });
  foot.append(btnSave, btnReset, status);
  form.appendChild(foot);

  btnSave.addEventListener("click", async () => {
    const values = {};
    for (const f of FIELDS) {
      const raw = String(inputs.get(f.key).value).trim();
      if (raw === "") continue;
      if (f.type === "bool") values[f.key] = raw === "true";
      else if (f.type === "int") values[f.key] = parseInt(raw, 10);
      else if (f.type === "float") values[f.key] = parseFloat(raw);
      else values[f.key] = raw;
    }
    // 前端先拦一道语义冲突（后端还会再验，双保险，H5）
    if (values.threshold_high !== undefined && values.threshold_low !== undefined &&
        values.threshold_low >= values.threshold_high) {
      toast("低阈值必须小于高阈值", "error");
      return;
    }
    btnSave.disabled = true;
    status.textContent = "保存中…";
    try {
      const r = await VS.putSettings(values);
      currentTunable = r.tunable;
      fillForm(currentTunable);
      status.textContent = "已生效（写库，重启不丢）";
      toast("设置已保存", "ok");
    } catch (err) {
      status.textContent = "";
      toastError(err);
    } finally {
      btnSave.disabled = false;
    }
  });
  btnReset.addEventListener("click", () => { fillForm(currentTunable); status.textContent = ""; });
}

function fillForm(tunable) {
  for (const f of FIELDS) {
    const v = tunable[f.key];
    const input = inputs.get(f.key);
    if (!input || v === undefined) continue;
    input.value = f.type === "bool" ? String(!!v) : String(v);
  }
}

async function loadSettings() {
  try {
    const data = await VS.settings();
    currentTunable = data.tunable || {};
    fillForm(currentTunable);
    renderConfigSummary(data.config || {}, data.overrides || {});
  } catch (err) {
    toastError(err);
  }
}

function renderConfigSummary(cfg, overrides) {
  const host = byId("health-detail");
  const dl = el("dl", { class: "kv" });
  const add = (k, v) => { dl.appendChild(el("dt", { text: k })); dl.appendChild(el("dd", { class: "mono", text: String(v) })); };
  add("语音 API Key", cfg.speech_api_key || "(未配置)");
  add("TOS AK", cfg.tos_ak || "(未配置)");
  add("TOS SK", cfg.tos_sk || "(未配置)");
  add("TOS 桶 / 区域", (cfg.tos_bucket || "-") + " / " + (cfg.tos_region || "-"));
  add("声纹模型", cfg.model_version || "-");
  add("模型文件", cfg.model_exists ? "已就位" : "缺失！");
  add("服务端口", cfg.port);
  const nOver = Object.keys(overrides).length;
  add("在线调参", nOver ? nOver + " 项已覆盖 .env 默认值" : "全部使用 .env 默认值");
  host.replaceChildren(dl);
  // 异步补 /api/health 的运行态（裸字典，不走信封）
  VS.health().then((h) => {
    const dl2 = el("dl", { class: "kv", style: { marginTop: "10px" } });
    const add2 = (k, v) => { dl2.appendChild(el("dt", { text: k })); dl2.appendChild(el("dd", { class: "mono", text: String(v) })); };
    add2("状态", h.status === "ok" ? "ok" : "异常");
    add2("ffmpeg", h.ffmpeg || "-");
    add2("Python", h.python || "-");
    add2("sherpa-onnx", h.sherpa_onnx || "-");
    add2("numpy", h.numpy || "-");
    add2("SQLite", h.sqlite || "-");
    add2("平台", h.platform || "-");
    add2("数据目录", h.data_dir || "-");
    const q = h.queue || {};
    add2("任务队列", "排队 " + (q.queue_size || 0) + " · 运行中 " + Object.keys(q.running || {}).length);
    host.appendChild(dl2);
  }).catch(() => { /* 顶栏指示灯已提示服务不可达 */ });
}

// ---------------- ③ 成本审计 ----------------

async function loadCosts() {
  const host = byId("costs");
  try {
    const c = await VS.costs();
    const head = el("div", { class: "row", style: { marginBottom: "8px" } }, [
      el("strong", { text: "累计 ¥" + Number(c.total_cost_yuan || 0).toFixed(3) }),
      el("span", { class: "muted small", text: "付费转写 " + (c.paid_calls || 0) + " 次 · 复用归档（零付费）" + (c.reused_archive_calls || 0) + " 次" }),
    ]);
    host.replaceChildren(head);
    const recent = c.recent || [];
    if (!recent.length) {
      host.appendChild(el("div", { class: "small muted", text: "尚无云端调用记录。" }));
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
    host.appendChild(table);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "加载失败" }));
    toastError(err);
  }
}

// ---------------- ⑤ 磁盘看板与保留策略（T-106）----------------

async function loadDisk() {
  const host = byId("disk");
  try {
    const d = await VS.disk();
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
  await initChrome();
  buildForm();
  wireCleanup();
  wireShrink();
  await Promise.all([loadSettings(), loadCosts(), loadDisk()]);
}

main().catch((err) => {
  toastError(err);
});
