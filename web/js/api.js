/**
 * api.js —— fetch 封装 + 统一信封拆包 + SSE 客户端 + Toast（H7：同源同端口）
 *
 * 后端所有响应都是 {ok:true,data} 或 {ok:false,error_code,message,retryable,detail}。
 * 这里统一拆包：成功返回 data；失败抛 ApiError（带 error_code），页面只做展示。
 */
"use strict";

export class ApiError extends Error {
  constructor(payload, status) {
    super(payload.message || "请求失败");
    this.name = "ApiError";
    this.code = payload.error_code || "INTERNAL";
    this.retryable = !!payload.retryable;
    this.detail = payload.detail || null;
    this.status = status;
  }
}

async function request(method, path, { body, form, raw, signal, timeoutMs } = {}) {
  const init = { method, headers: {}, signal };
  if (form) {
    init.body = form; // FormData：不要手动设 Content-Type，浏览器会带 boundary
  } else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let timer = 0;
  if (timeoutMs) {
    const timeout = new AbortController();
    const parent = signal;
    const relay = () => timeout.abort();
    if (parent) {
      if (parent.aborted) timeout.abort();
      else parent.addEventListener("abort", relay, { once: true });
    }
    init.signal = timeout.signal;
    timer = setTimeout(() => timeout.abort(), timeoutMs);
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new ApiError({
        message: timeoutMs ? `请求超过 ${Math.round(timeoutMs / 1000)} 秒未完成` : "请求已取消",
        error_code: "REQUEST_ABORTED",
        retryable: true,
      }, 0);
    }
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
  }
  if (raw) return res;
  let payload;
  const text = await res.text();
  try {
    payload = text ? JSON.parse(text) : {};
  } catch {
    throw new ApiError({ message: `服务端返回非 JSON（HTTP ${res.status}）`, error_code: "INTERNAL" }, res.status);
  }
  if (!res.ok || payload.ok === false) {
    throw new ApiError(payload, res.status);
  }
  if (method !== "GET") {
    // 入队/取消/重试成功后，全站任务坞立即拉取，不必等下一次轮询。
    window.dispatchEvent(new Event("vs:tasks-changed"));
  }
  return payload.data;
}

export const api = {
  get: (p, opts) => request("GET", p, opts),
  post: (p, body, opts) => request("POST", p, { ...opts, body }),
  postForm: (p, form, opts = {}) => request("POST", p, { ...opts, form }),
  patch: (p, body) => request("PATCH", p, { body }),
  put: (p, body) => request("PUT", p, { body }),
  del: (p) => request("DELETE", p),
};

/**
 * 带字节进度的上传（XHR 是浏览器里唯一能稳定拿上传进度的 API）。
 *
 * 返回值与 api.postForm 完全一致：成功回 data，失败抛 ApiError。
 * signal 用于用户取消；取消时后端会看到连接断开并清理半成品。
 */
export function uploadWithProgress(path, form, { onProgress, signal, timeoutMs = 0 } = {}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let settled = false;
    let timer = 0;
    let timedOut = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onAbort);
      fn(value);
    };
    const onAbort = () => {
      xhr.abort();
      finish(reject, new ApiError({
        message: "上传已取消", error_code: "UPLOAD_ABORTED", retryable: true,
      }, 0));
    };
    xhr.open("POST", path);
    xhr.responseType = "text";
    if (signal) {
      if (signal.aborted) { onAbort(); return; }
      signal.addEventListener("abort", onAbort, { once: true });
    }
    xhr.upload.onprogress = (ev) => {
      if (!onProgress) return;
      onProgress({
        loaded: ev.loaded,
        total: ev.lengthComputable ? ev.total : 0,
        ratio: ev.lengthComputable && ev.total ? ev.loaded / ev.total : null,
      });
    };
    xhr.onerror = () => finish(reject, new ApiError({
      message: "上传连接中断，可重试；若上次其实已提交成功，请先刷新列表确认",
      error_code: "UPLOAD_NETWORK", retryable: true,
    }, 0));
    xhr.ontimeout = () => finish(reject, new ApiError({
      message: `上传超过 ${Math.round(timeoutMs / 1000)} 秒未完成`,
      error_code: "UPLOAD_TIMEOUT", retryable: true,
    }, 0));
    // xhr.abort() 不一定触发 ontimeout；没有 onabort 时 Promise 会永久悬挂。
    // 超时由定时器先置 timedOut，再统一在 onabort 里以 UPLOAD_TIMEOUT 结算。
    xhr.onabort = () => finish(reject, new ApiError({
      message: timedOut
        ? `上传超过 ${Math.round(timeoutMs / 1000)} 秒未完成`
        : "上传已取消",
      error_code: timedOut ? "UPLOAD_TIMEOUT" : "UPLOAD_ABORTED",
      retryable: true,
    }, 0));
    xhr.onload = () => {
      let payload = {};
      try { payload = xhr.responseText ? JSON.parse(xhr.responseText) : {}; }
      catch {
        finish(reject, new ApiError({
          message: `服务端返回非 JSON（HTTP ${xhr.status}）`, error_code: "INTERNAL",
        }, xhr.status));
        return;
      }
      if (xhr.status < 200 || xhr.status >= 300 || payload.ok === false) {
        finish(reject, new ApiError(payload, xhr.status));
        return;
      }
      finish(resolve, payload.data);
    };
    if (timeoutMs) {
      xhr.timeout = timeoutMs;
      timer = setTimeout(() => {
        timedOut = true;
        xhr.abort();
        // 极端情况下 abort 未触发事件，也必须给调用方一个确定结果。
        finish(reject, new ApiError({
          message: `上传超过 ${Math.round(timeoutMs / 1000)} 秒未完成`,
          error_code: "UPLOAD_TIMEOUT", retryable: true,
        }, 0));
      }, timeoutMs);
    }
    xhr.send(form);
  });
}

/** 文件下载（所有导出共用一个实现）：文件名以后端 content-disposition 为准。 */
async function downloadFile(path, fallbackName, method = "GET") {
  const res = await request(method, path, { raw: true });
  if (!res.ok) {
    let msg = "导出失败";
    try { msg = (await res.json()).message || msg; } catch { /* 保持默认文案 */ }
    throw new ApiError({ message: msg }, res.status);
  }
  const blob = await res.blob();
  const cd = res.headers.get("content-disposition") || "";
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  return { blob, filename: m ? decodeURIComponent(m[1]) : fallbackName };
}

// ---------------- 端点封装（与《03》§3.10 的 32 条一一对应） ----------------

export const VS = {
  /** /api/health 是给探针用的裸对象，不走业务 API 的 {ok,data} 信封。 */
  health: async () => {
    const res = await fetch("/api/health", { cache: "no-store" });
    const text = await res.text();
    let payload;
    try {
      payload = text ? JSON.parse(text) : {};
    } catch {
      throw new ApiError({ message: `健康检查返回非 JSON（HTTP ${res.status}）` }, res.status);
    }
    if (!res.ok) throw new ApiError(payload, res.status);
    return payload;
  },

  listProjects: (params = {}) => {
    const q = new URLSearchParams();
    if (params.limit) q.set("limit", params.limit);
    if (params.offset) q.set("offset", params.offset);
    if (params.status) q.set("status", params.status);
    if (params.tag) q.set("tag", params.tag);
    const s = q.toString();
    return api.get("/api/projects" + (s ? "?" + s : ""));
  },
  // ---- S11 工程标签（T-232）：与声纹标签同一套交互，但走独立端点（人 vs 事两张表）----
  /** 全部工程标签（带关联工程数）。 */
  projectTags: () => api.get("/api/project-tags"),
  /** 建工程标签。同名（归一后）后端返回已有标签 + existed=true，不是报错。 */
  createProjectTag: (name, color = "") => api.post("/api/project-tags", { name, color }),
  patchProjectTag: (tid, body) => api.patch(`/api/project-tags/${tid}`, body),
  deleteProjectTag: (tid) => api.del(`/api/project-tags/${tid}`),
  createProject: (form) => api.postForm("/api/projects", form),
  /** 上传建工程（带字节进度 / 取消 / 超时）：失败后由页面重试，不会先建空工程。 */
  createProjectUpload: (form, opts = {}) =>
    uploadWithProgress("/api/projects", form, opts),
  getProject: (pid) => api.get(`/api/projects/${pid}`),
  /** S8a：先建空壳（¥0，不入队），之后 importAudio 补音频才开始处理。 */
  createEmptyProject: (body = {}) => api.post("/api/projects/empty", body),
  importAudio: (pid, form, opts = {}) =>
    uploadWithProgress(`/api/projects/${pid}/import-audio`, form, opts),
  /** PATCH 白名单：name / hotwords / scene（后端校验，见 routes_projects）。 */
  patchProject: (pid, body) => api.patch(`/api/projects/${pid}`, body),
  // ---- 全局术语表（v0.16.0）：**整个系统一套**，设置页与工程页读写的是同一份 ----
  /** 全系统术语表（按下发顺序）。*/
  glossary: () => api.get("/api/glossary"),
  /** 整组覆盖：提交的是最终集合（不是差量），返回落库后的全表。 */
  putGlossary: (terms) => api.put("/api/glossary", { terms }),
  deleteProject: (pid, hard = true) => api.del(`/api/projects/${pid}?hard=${hard}`),
  importProject: (form, opts = {}) =>
    uploadWithProgress("/api/projects/import", form, opts),
  /** 工程合并（T-212）：project_ids 的顺序即合并顺序，第一个工程名成为新工程名。 */
  mergeProjects: (projectIds) => api.post("/api/projects/merge", { project_ids: projectIds }),
  exportProject: (pid) => downloadFile(`/api/projects/${pid}/export`, "project.vsproj", "POST"),
  /** 导出全篇逐字稿：txt / md / pdf / docx / srt / vtt，文件名由后端按工程名下发。 */
  exportTranscript: (pid, fmt) =>
    downloadFile(`/api/projects/${pid}/export/transcript.${fmt}`, `transcript.${fmt}`),
  /** 双语逐字稿：预检只读、确认后才入队；历史成功译文不会重复计费。 */
  translationEstimate: (pid, lang = "en", providerId = "", regenerate = false) => {
    const q = new URLSearchParams({ lang });
    if (providerId) q.set("provider_id", providerId);
    if (regenerate) q.set("regenerate", "true");
    return api.get(`/api/projects/${pid}/translation/estimate?${q}`);
  },
  startTranslation: (pid, body) =>
    api.post(`/api/projects/${pid}/translation`, body),
  disableTranslation: (pid) => api.del(`/api/projects/${pid}/translation`),
  /** 重新认名：默认只补认未认名；scope="all" 才清空机器结果并全量重算。 */
  rematch: (pid, body = {}) => api.post(`/api/projects/${pid}/rematch`, body),
  /** 把组内已确认更像某人的句子拆出并改判（用户确认后写 manual）。 */
  repairContamination: (pid, raw, body) =>
    api.post(`/api/projects/${pid}/speakers/${raw}/repair-contamination`, body),

  transcript: (pid, words = true) => api.get(`/api/projects/${pid}/transcript?words=${words}`),
  utterances: (pid, params = {}) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, v);
    const s = q.toString();
    return api.get(`/api/projects/${pid}/utterances` + (s ? "?" + s : ""));
  },
  patchUtterance: (pid, uid, body) => api.patch(`/api/projects/${pid}/utterances/${uid}`, body),
  /** 批量替换逐字稿文本（优化点3）：scope = "all" | "speaker_raw:N"。 */
  replaceText: (pid, body) => api.post(`/api/projects/${pid}/utterances/replace-text`, body),
  /** 多选批量改派/确认/撤销（S1 T-104）：action = assign | confirm | unassign。 */
  batchReassign: (pid, body) => api.post(`/api/projects/${pid}/utterances/reassign`, body),
  /** 按行编码区间批量改派（T-201）：from_seq/to_seq 为 1-based 闭区间。
   *  编码口径与逐字稿左侧的 #N 一致（全工程顺序号，与筛选/搜索无关）。
   *  body = { from_seq, to_seq, action: assign|confirm|unassign, speaker_id? } */
  reassignRange: (pid, body) =>
    api.post(`/api/projects/${pid}/utterances/reassign-range`, body),
  /** 撤销/重做的唯一写库入口（S1 T-103）：只写请求体里出现过的列。 */
  restoreUtterances: (pid, items) => api.post(`/api/projects/${pid}/utterances/restore`, { items }),
  /** 拿**这一句**建声纹（S9）：action = "new"（新建人员，name 必填）| "confirm"（补进既有人员）。
   *  两者都会把这段声音写进本地声纹库，所以 consent 必须为 true。 */
  enrollUtterance: (pid, uid, body) =>
    api.post(`/api/projects/${pid}/utterances/${uid}/enroll`, body),
  /** 工程目录（优化点5）：reveal=true 时后端在 Finder 中显示（仅 macOS）。 */
  openFolder: (pid, reveal = false) =>
    api.post(`/api/projects/${pid}/open-folder${reveal ? "?reveal=1" : ""}`, {}),

  audioUrl: (pid) => `/api/projects/${pid}/audio`,
  peaks: (pid, samples = 4000) => api.get(`/api/projects/${pid}/peaks?samples=${samples}`),
  segmentUrl: (pid, startMs, endMs) =>
    `/api/projects/${pid}/segment?start=${Math.round(startMs)}&end=${Math.round(endMs)}`,

  projectSpeakers: (pid) => api.get(`/api/projects/${pid}/speakers`),
  resolveSpeaker: (pid, raw, body) => api.post(`/api/projects/${pid}/speakers/${raw}/resolve`, body),
  /** 某个说话人 vs 声纹库**每个人**的匹配排行（降序 · 只读 · ¥0）。
   *  onlyUnnamed=true 时只拿这一组里「还没归属」的句子去比（右侧「说话人 N」卡用）。
   *  speakerId 非空时只比当前编号中归属于这个人的句子（快速确认用）。 */
  speakerMatches: (pid, raw, onlyUnnamed = false, speakerId = "") => {
    const q = new URLSearchParams();
    if (onlyUnnamed) q.set("only_unnamed", "true");
    if (speakerId) q.set("speaker_id", speakerId);
    const suffix = q.toString();
    return api.get(`/api/projects/${pid}/speakers/${raw}/matches`
      + (suffix ? `?${suffix}` : ""));
  },
  /** 整工程的匹配分析：每个说话人一行排行，供「重新认名」弹窗一次看全（只读 · ¥0）。 */
  matchAnalysis: (pid) => api.get(`/api/projects/${pid}/match-analysis`),
  mergeHints: (pid, onlyOpen = true) => api.get(`/api/projects/${pid}/merge-hints?only_open=${onlyOpen}`),
  resolveMergeHint: (pid, hid, action) =>
    api.post(`/api/projects/${pid}/merge-hints/${hid}/resolve`, { action }),

  // S2 分离质检（T-111/T-112/T-117/T-118）：先看矩阵与建议，动手与否由用户点。
  separationReport: (pid) => api.get(`/api/projects/${pid}/separation-report`),
  /** 并组：a、b 是本录音内的 speaker_raw 编号（不是声纹库 id）。 */
  groupMerge: (pid, a, b) => api.post(`/api/speakers/groups/${pid}/merge`, { a, b }),
  /** 拆组：uids 为空则后端现算 2-means 建议；relabel=false 时新组保持未认名。 */
  groupSplit: (pid, raw, uids, relabel = true) =>
    api.post(`/api/speakers/groups/${pid}/${raw}/split`,
      uids ? { uids, relabel } : { relabel }),
  /** 把一组里「还没认名」的句子整体独立成新编号（收尾 AB 混组：撤销认名后找不到「说话人2」）。
   *  只搬未认名的句子，已认名的一律不动；新组 corrected=0，后续仍可重认/建档。 */
  detachUnnamed: (pid, raw) =>
    api.post(`/api/speakers/groups/${pid}/${raw}/detach-unnamed`, {}),
  /** 逐句复核（T-111）：kind=recheck，纯本地计算，永远 ¥0。 */
  recheck: (pid) => api.post(`/api/projects/${pid}/recheck`, {}),

  /** 声纹库清单。tag=<标签id> 时只回该标签下的人（S10 按标签筛选取人）。 */
  speakers: (includeArchived = false, tag = "") =>
    api.get(`/api/speakers?include_archived=${includeArchived}`
      + (tag ? `&tag=${encodeURIComponent(tag)}` : "")),
  speaker: (sid) => api.get(`/api/speakers/${sid}`),
  samples: (sid, params = {}) => {
    const q = new URLSearchParams();
    if (params.includeRevoked !== undefined) q.set("include_revoked", String(!!params.includeRevoked));
    if (params.scene) q.set("scene", params.scene);
    if (params.source) q.set("source", params.source);
    const s = q.toString();
    return api.get(`/api/speakers/${sid}/samples${s ? "?" + s : ""}`);
  },
  patchSample: (sid, sampleId, revoked) =>
    api.patch(`/api/speakers/${sid}/samples/${sampleId}`, { revoked }),
  sampleAudioUrl: (sid, sampleId) => `/api/speakers/${sid}/samples/${sampleId}/audio`,
  /** 声纹库清洗体检：只读、零费用、不写库。 */
  speakerHygiene: (sid) => api.get(`/api/speakers/${sid}/hygiene`),
  /** 对体检出的样本批量执行动作：revoke（剔除）/ reassign（改判归属）/ keep（明确保留）。 */
  applySampleHygiene: (sid, body) =>
    api.post(`/api/speakers/${sid}/samples/hygiene`, body),
  patchSpeaker: (sid, body) => api.patch(`/api/speakers/${sid}`, body),
  mergeSpeakers: (sourceId, targetId) =>
    api.post("/api/speakers/merge", { source_id: sourceId, target_id: targetId }),
  rebuildSpeaker: (sid) => api.post(`/api/speakers/${sid}/rebuild`, {}),
  archiveSpeaker: (sid) => api.del(`/api/speakers/${sid}`),
  /** 一键抹除（T-163）：中心向量 + 样本 + 同意记录一起删；相关发言回到「未标识」。 */
  eraseSpeaker: (sid) => api.post(`/api/speakers/${sid}/erase`, {}),
  /** 审计日志（T-164）：建档 / 确认 / 改派 / 合并 / 拆分 / 抹除 / 导出。 */
  auditLog: (limit = 100) => api.get(`/api/audit-log?limit=${limit}`),
  // ---- S10 标签管理（T-220）----
  /** 全部标签（带未归档关联人数）。标签是选人时的筛选维度。 */
  tags: () => api.get("/api/tags"),
  /** 建标签。同名（归一后）后端返回已有标签 + existed=true，不是报错。 */
  createTag: (name, color = "") => api.post("/api/tags", { name, color }),
  patchTag: (tid, body) => api.patch(`/api/tags/${tid}`, body),
  deleteTag: (tid) => api.del(`/api/tags/${tid}`),
  /** 整库重排配色：库大了旧口径会撞色，给一个可人工触发的重排开关。 */
  recolorSpeakers: () => api.post("/api/speakers/recolor", {}),
  // ---- S7-new：人物画像（人格/性格分析 + 金句沉淀）----
  /** 读画像：没生成过也是 200，exists=false（前端据此显示「生成画像」）。 */
  profile: (sid) => api.get(`/api/speakers/${sid}/profile`),
  /** 入队一次画像生成；body.provider_id 省略 = 用设置里的默认 Provider。 */
  createProfile: (sid, body = {}) => api.post(`/api/speakers/${sid}/profile`, body),
  /** 用户纠正：只收 MBTI 四轴与性格概述（重跑不覆盖）。 */
  patchProfile: (sid, body) => api.patch(`/api/speakers/${sid}/profile`, body),
  /** 画像的 Markdown 资产（与界面上看到的是同一份渲染）。 */
  profileMarkdown: (sid) => downloadFile(`/api/speakers/${sid}/profile/markdown`, "画像.md"),
  /** 画像总览（S7-new2）：每个人的画像状态 + 为什么待更新。纯本地计算，零费用。 */
  profileOverview: (includeArchived = false) =>
    api.get(`/api/profiles/overview?include_archived=${includeArchived}`),
  /** 批量补跑画像（S7-new2）：scope = needs_work | missing | stale | all。 */
  profileSync: (body = {}) => api.post("/api/profiles/sync", body),

  progress: (pid) => api.get(`/api/projects/${pid}/progress`),
  activeTasks: () => api.get("/api/tasks/active"),
  /** 纪要/画像待生成清单：只读推导，不会自行创建付费任务。 */
  pendingGeneration: () => api.get("/api/tasks/pending"),
  /** 取消待生成候选；只隐藏当前指纹，有新语料/工程后会重新出现。 */
  cancelPendingGeneration: (body) => api.post("/api/tasks/pending/cancel", body),
  task: (tid) => api.get(`/api/tasks/${tid}`),
  retryTask: (tid) => api.post(`/api/tasks/${tid}/retry`, {}),
  cancelTask: (tid) => api.post(`/api/tasks/${tid}/cancel`, {}),
  eventsUrl: (pid) => `/api/projects/${pid}/events`,

  settings: () => api.get("/api/settings"),
  putSettings: (values) => api.put("/api/settings", { values }),
  /** 内置纪要提示词原文（S10 只读）：留空时真正发给大模型的那份，供设置页做对照。 */
  promptDefaults: () => api.get("/api/settings/prompt-defaults"),
  costs: () => api.get("/api/settings/costs"),
  // T-106 磁盘看板与保留策略：shrink 默认只预演，apply=true 才真删（后端还有开关闸门）
  disk: () => api.get("/api/settings/disk"),
  shrinkDisk: (apply = false) =>
    api.post("/api/settings/shrink?apply=" + (apply ? "true" : "false"), {}),
  /** 工程状态判定条件（优化点2）：❓ 弹窗的单一事实源。 */
  statusHelp: () => api.get("/api/meta/status-help"),
  tosCleanup: (projectId = null) => {
    const s = projectId ? `?project_id=${projectId}` : "";
    return api.post("/api/settings/tos-cleanup" + s, {});
  },

  // ---- S3：Provider 自备（T-124）----
  providers: () => api.get("/api/llm/providers"),
  createProvider: (body) => api.post("/api/llm/providers", body),
  updateProvider: (pid, body) => api.put(`/api/llm/providers/${pid}`, body),
  deleteProvider: (pid, force = false) =>
    api.del(`/api/llm/providers/${pid}${force ? "?force=true" : ""}`),
  /** mode = "ping"（连通+鉴权）| "json"（结构化输出能力，纪要强依赖）。 */
  testProvider: (pid, mode) => api.post(`/api/llm/providers/${pid}/test`, { mode }),
  /** 拉 Provider 的模型清单（S9）：openai_compatible → /models，ollama → /api/tags。
   *  不传 providerId 就用默认 Provider；拉不到时用户可以手填模型名（后端不拦）。 */
  llmModels: (providerId) =>
    api.get("/api/llm/models" + (providerId ? `?provider_id=${providerId}` : "")),
  /** 设为默认模型（S9）：默认只能有一个，后端负责把其余的置 0。 */
  setDefaultProvider: (providerId) => api.put(`/api/llm/providers/${providerId}`, { is_default: true }),

  // ---- S3：AI 交互记录（T-125）----
  llmCalls: (params = {}) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, v);
    const s = q.toString();
    return api.get("/api/llm/calls" + (s ? "?" + s : ""));
  },
  llmCall: (cid) => api.get(`/api/llm/calls/${cid}`),
  clearLlmCalls: (projectId = null) =>
    api.del("/api/llm/calls" + (projectId ? `?project_id=${projectId}` : "")),

  // ---- S3：纪要（T-127/T-129）----
  notes: (pid) => api.get(`/api/projects/${pid}/notes`),
  /** 生成前免费预检：只读项目/ Provider/字符量，不创建纪要、不入队。 */
  estimateNote: (pid, providerId = "") => {
    const q = providerId ? `?provider_id=${encodeURIComponent(providerId)}` : "";
    return api.get(`/api/projects/${pid}/notes/estimate${q}`);
  },
  note: (nid) => api.get(`/api/notes/${nid}`),
  createNote: (pid, body = {}) => api.post(`/api/projects/${pid}/notes`, body),
  patchNote: (nid, body) => api.patch(`/api/notes/${nid}`, body),
  deleteNote: (nid) => api.del(`/api/notes/${nid}`),
  /** 补跑一版没跑完的纪要（T-202）：详细版在、简洁版缺时只补简洁版，不重跑 map。 */
  retryNote: (nid) => api.post(`/api/notes/${nid}/retry`, {}),
  /** 某一版纪要的 Markdown 资产（S9）：优先读工程目录里的 notes_v<N>.md。
   *  kind = "detail"（详细纪要，默认）| "brief"（简洁纪要，T-202）。 */
  noteMarkdown: (nid, kind = "detail") =>
    downloadFile(`/api/notes/${nid}/markdown?kind=${kind}`,
                 kind === "brief" ? "简洁纪要.md" : "纪要.md"),
  /** 指定版本的纪要 docx（T-202）：kind 决定导出详细版还是简洁版。 */
  noteDocx: (nid, kind = "detail") =>
    downloadFile(`/api/notes/${nid}/export.docx?kind=${kind}`,
                 kind === "brief" ? "简洁纪要.docx" : "纪要.docx"),
  /** 纪要以 docx 导出（T-131）：只导最近一版成稿（status ok/partial）。 */
  exportNotesDocx: (pid, kind = "detail") =>
    downloadFile(`/api/projects/${pid}/export/notes.docx?kind=${kind}`,
                 kind === "brief" ? "简洁纪要.docx" : "纪要.docx"),

  /** S3 跨工程全文检索（T-130）：命中带工程名与说话人，可直接跳回原工程。 */
  search: (q, limit = 100, params = {}) => {
    const p = new URLSearchParams({ q, limit: String(limit) });
    if (params.projectId) p.set("project_id", params.projectId);
    if (params.speakerId) p.set("speaker_id", params.speakerId);
    return api.get(`/api/search?${p}`);
  },
  chapters: (pid) => api.get(`/api/projects/${pid}/chapters`),
  chapterEstimate: (pid, providerId = "") => {
    const q = providerId ? `?provider_id=${encodeURIComponent(providerId)}` : "";
    return api.get(`/api/projects/${pid}/chapters/estimate${q}`);
  },
  generateChapters: (pid, body = {}) =>
    api.post(`/api/projects/${pid}/chapters/generate`, body),
  patchChapter: (pid, cid, body) =>
    api.patch(`/api/projects/${pid}/chapters/${cid}`, body),
  knowledgeEntities: (params = {}) => {
    const p = new URLSearchParams();
    if (params.projectId) p.set("project_id", params.projectId);
    if (params.q) p.set("q", params.q);
    if (params.limit) p.set("limit", String(params.limit));
    const s = p.toString();
    return api.get("/api/knowledge/entities" + (s ? "?" + s : ""));
  },
  knowledgeGraph: (params = {}) => {
    const p = new URLSearchParams();
    if (params.projectId) p.set("project_id", params.projectId);
    if (params.q) p.set("q", params.q);
    if (params.limit) p.set("limit", String(params.limit));
    const s = p.toString();
    return api.get("/api/knowledge/graph" + (s ? "?" + s : ""));
  },
  rebuildEntities: (projectId = null) =>
    api.post("/api/knowledge/entities/rebuild", projectId ? { project_id: projectId } : {}),
  askKnowledge: (body) => api.post("/api/knowledge/ask", body),
  knowledgeIndexStatus: () => api.get("/api/knowledge/index/status"),
  knowledgeIndexEstimate: () => api.get("/api/knowledge/index/estimate"),
  syncKnowledgeIndex: (body) => api.post("/api/knowledge/index/sync", body),
  deleteKnowledgeIndex: (pid) => api.del(`/api/knowledge/index/${pid}`),
  knowledgeConfig: () => api.get("/api/knowledge/config"),
  putKnowledgeConfig: (body) => api.put("/api/knowledge/config", body),
  testKnowledgeConfig: () => api.post("/api/knowledge/config/test", {}),
  discoverKnowledgeBases: () => api.post("/api/knowledge/config/discover", {}),
  listKnowledgeBases: () => api.post("/api/knowledge/config/list-bases", {}),
  deleteKnowledgeConfig: () => api.del("/api/knowledge/config"),
};

// ---------------- SSE（断线重连由 EventSource 自身负责，Last-Event-ID 自动带） ----------------

export function subscribeEvents(pid, { onEvent, onError, onEnd } = {}) {
  let es = null;
  let closed = false;
  const connect = () => {
    if (closed) return;
    es = new EventSource(VS.eventsUrl(pid));
    es.addEventListener("progress", (e) => {
      let ev;
      try {
        ev = JSON.parse(e.data);
      } catch {
        return;
      }
      if (onEvent) onEvent(ev);
      if (ev.detail && (ev.detail.done || ev.detail.failed)) {
        if (onEnd) onEnd(ev);
      }
    });
    es.addEventListener("error", (e) => {
      // 服务端终态后会主动结束流，浏览器把它当 error；此时不再重连
      if (closed) return;
      if (es && es.readyState === EventSource.CLOSED) {
        if (onError) onError(e);
      }
    });
  };
  connect();
  return {
    close() {
      closed = true;
      if (es) es.close();
      es = null;
    },
    get raw() {
      return es;
    },
  };
}

// ---------------- 通用 UI 工具 ----------------

let toastHost = null;
export function toast(message, kind = "info", ms = 3200) {
  return toastAction(message, { kind, ms });
}

/**
 * 带恢复动作的 toast。错误不该只告诉用户“失败了”，还要给出下一步；
 * 动作按钮是真实的 button，键盘可 Tab、可 Enter/Space 触发。
 */
export function toastAction(message, {
  kind = "info", ms = 3200, actionLabel = "", onAction = null,
} = {}) {
  if (!toastHost) {
    toastHost = document.createElement("div");
    toastHost.className = "toast-host";
    document.body.appendChild(toastHost);
  }
  const node = document.createElement("div");
  node.className = `toast toast-${kind}`;
  const text = document.createElement("span");
  text.className = "toast-message";
  text.textContent = message;
  node.appendChild(text);
  let timer = 0;
  const remove = () => {
    if (!node.isConnected) return;
    node.classList.remove("show");
    setTimeout(() => node.remove(), 260);
  };
  if (actionLabel && typeof onAction === "function") {
    const action = document.createElement("button");
    action.type = "button";
    action.className = "toast-action";
    action.textContent = actionLabel;
    action.addEventListener("click", async () => {
      if (timer) clearTimeout(timer);
      action.disabled = true;
      try {
        await onAction();
      } finally {
        remove();
      }
    });
    node.appendChild(action);
  }
  toastHost.appendChild(node);
  requestAnimationFrame(() => node.classList.add("show"));
  timer = setTimeout(remove, ms);
  return node;
}

export function toastError(err, options = {}) {
  const msg = err instanceof ApiError
    ? `${err.message}${err.code ? ` [${err.code}]` : ""}`
    : String((err && err.message) || err);
  return toastAction(msg, { kind: "error", ms: 5200, ...options });
}

/** ms → mm:ss / h:mm:ss（与后端 util/timefmt 同口径） */
export function fmtClock(ms) {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "--:--";
  const total = Math.max(0, Math.floor(Number(ms) / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
}

export function fmtDur(ms) {
  if (!ms) return "0 秒";
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec} 秒`;
  const m = Math.floor(sec / 60);
  if (m < 60) return `${m} 分 ${sec % 60} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

export function fmtSize(bytes) {
  if (!bytes) return "0 B";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  let v = Number(bytes);
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${u[i]}`;
}

export function fmtDate(sec) {
  if (!sec) return "—";
  const d = new Date(Number(sec) * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

export const STATUS_LABEL = {
  created: "已创建",
  empty: "空工程",
  processing: "处理中",
  completed_named: "已完成",
  completed_need_review: "待确认",
  finalized: "已定稿",
  failed: "失败",
};

export const STATE_LABEL = {
  auto: "已认名",
  candidate: "待确认",
  new: "新说话人",
  manual: "手动指定",
  short_follow: "跟随同组",
  no_need: "无需识别",
};

export const STAGE_LABELS = {
  1: "解析音频",
  2: "上传云端中转",
  3: "云端转写",
  4: "解析逐字稿",
  5: "按说话人切片",
  6: "提取声纹",
  7: "声纹认名",
  8: "清理云端副本",
  // 非流水线作业的阶段号（与 src/constants.py STAGE_NOTES/RECHECK/PROFILE 同口径）
  101: "生成纪要",
  102: "分离复核",
  103: "生成画像",
  104: "翻译逐字稿",
  106: "同步云端索引",
};

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  // null 是调用处常见的“无属性”占位；默认参数只覆盖 undefined。
  attrs = attrs || {};
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "html") node.innerHTML = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    // CSS 自定义属性（--xxx）单独走 setProperty：Object.assign 到 CSSStyleDeclaration
    // 上时，"--x" 既不是 IDL 属性也不是可写索引项，Chrome 会**静默丢掉**它
    // （表现是「后端色值对、前端不显色」）。同理适用于传 style 对象里的 --xxx。
    else if (k.startsWith("--")) node.style.setProperty(k, v);
    else if (k === "style" && typeof v === "object") {
      for (const [sk, sv] of Object.entries(v)) {
        if (sv === null || sv === undefined) continue;
        if (sk.startsWith("--")) node.style.setProperty(sk, String(sv));  // 同上：自定义属性走 setProperty
        else node.style[sk] = sv;
      }
    }
    else node.setAttribute(k, v);
  }
  const list = Array.isArray(children) ? children : [children];
  for (const c of list) {
    if (c === null || c === undefined || c === false) continue;
    node.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
  }
  return node;
}

export function qs(name) {
  return new URLSearchParams(location.search).get(name);
}

// ---------------- 费用可见性开关（T-190）：默认收起，别再让数字刷屏 ----------------

// 产品口径：金额是审计用的，不是随时要看的仪表盘。默认全站隐藏，用户在设置页
// 打开一次即可（localStorage 记忆），所有页面（列表/详情/录制/成本审计）跟着一起变。
// 超预算告警不受此开关影响：那是预警，不是例行数字。
const COST_KEY = "vs_cost_visible";

export function costVisible() {
  try {
    return localStorage.getItem(COST_KEY) === "1";
  } catch {
    return false;  // 隐私模式 / 禁用存储：按隐藏处理，绝不因此报错
  }
}

export function setCostVisible(on) {
  try {
    localStorage.setItem(COST_KEY, on ? "1" : "0");
  } catch { /* 存不下就只在本次会话生效 */ }
  window.dispatchEvent(new CustomEvent("vs-cost-visible", { detail: !!on }));
}

// ---------------- 主题色读取（画布 / 内联样式用）----------------

/**
 * 读当前主题下的 CSS 变量值（如 cssColor("--wave") → "rgb(58, 69, 87)"）。
 *
 * 为什么需要它：SVG / canvas / wavesurfer 的配置只吃具体颜色字符串，不认 var()。
 * 硬编码一个深色值就会在浅色主题下糊成一片 —— 统一从这里取，主题一变就跟着变。
 * 变量没定义或取到空串时返回 fallback（保证画出来的东西至少可见）。
 */
export function cssColor(name, fallback = "") {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name);
    const t = (v || "").trim();
    return t || fallback;
  } catch {
    return fallback;
  }
}

/**
 * 顶栏主题按钮（v0.9.0）：所有页面共用，点一下按 跟随系统 → 浅色 → 深色 循环。
 *
 * 主题本身由 theme.js 在 <head> 里同步写好（避免首帧闪白），这里只负责按钮的
 * 文案/图标与点击。没有按钮的页面（尚未加进顶栏）静默跳过，不算错误。
 */
export function initTheme() {
  const T = window.VSTheme;
  const btn = document.getElementById("theme-btn");
  if (!T) return null;
  if (btn) {
    btn.addEventListener("click", () => { T.cycle(); paintThemeButton(); });
  }
  T.subscribe(paintThemeButton);
  return T;
}

function paintThemeButton() {
  const T = window.VSTheme;
  if (!T) return;
  const ic = document.getElementById("theme-icon");
  const lb = document.getElementById("theme-label");
  const m = T.mode();
  if (ic) ic.textContent = T.icon(m);
  if (lb) lb.textContent = T.label(m);
}

/**
 * 顶栏健康指示灯：所有页面共用（H7：同源同端口，只探测 /api/health）。
 * 顺带把「服务不可达」变成一句人话，而不是让页面各处各自失败。
 */
let taskDockStarted = false;
let commandPaletteStarted = false;

export async function initChrome(opts = {}) {
  const pill = document.getElementById("health");
  const txt = document.getElementById("health-text");
  initTheme();
  if (!taskDockStarted && document.querySelector(".topbar")) {
    taskDockStarted = true;
    // 动态导入避免 api.js ↔ taskdock.js 的静态循环依赖。
    import("/js/taskdock.js")
      .then((mod) => mod.initTaskDock())
      .catch((err) => {
        // 初始化失败不能静默留下一个没有抽屉与进度的空按钮。
        console.error("后台任务坞初始化失败", err && err.stack ? err.stack : err);
        taskDockStarted = false;
      });
  }
  if (!commandPaletteStarted && document.querySelector(".topbar")) {
    commandPaletteStarted = true;
    // FEAT-05：命令面板与任务坞一样按需加载，避免所有页面首帧都解析整份命令表。
    import("/js/commandpalette.js")
      .then((mod) => mod.initCommandPalette())
      .catch((err) => {
        console.error("命令面板初始化失败", err && err.stack ? err.stack : err);
        commandPaletteStarted = false;
      });
  }
  // 顶栏在窄屏会换行，高度不再是固定 56px。用实际高度驱动 sticky 偏移，
  // 避免设置页导航/播放器/说话人栏被第二行顶栏盖住。
  const topbar = document.querySelector(".topbar");
  const syncTopbar = () => {
    if (!topbar) return;
    const h = Math.ceil(topbar.getBoundingClientRect().height);
    if (h > 0) document.documentElement.style.setProperty("--topbar-h", h + "px");
  };
  syncTopbar();
  if (topbar && typeof ResizeObserver !== "undefined") {
    new ResizeObserver(syncTopbar).observe(topbar);
  } else {
    window.addEventListener("resize", syncTopbar, { passive: true });
  }
  const paint = (state, label) => {
    if (!pill || !txt) return;
    pill.className = "health-pill " + (state === "ok" ? "ok" : state === "bad" ? "bad" : "");
    txt.textContent = label;
  };
  // T-240：页面「卡在旧版本」的兜底提示。
  // 后端没有热重载，改完后端必须 ./preview.sh 重启；但用户浏览器里已经开着的那个标签
  // 仍然跑着重启前的 JS，于是他会看到「怎么还是原来的网页」。这里在首次探测时记住
  // 服务端版本，之后每次探测发现版本变了就顶上一条横幅，点一下硬刷新即可。
  let bootVer = "";
  let staleShown = false;
  const flashStale = (nowVer) => {
    if (staleShown) return;  // 只弹一次，别每分钟加一条
    staleShown = true;
    const bar = el("div", { class: "stale-bar", id: "stale-bar" });
    bar.append(
      el("span", { text: `服务已更新到 v${nowVer}，当前页面还是旧版（v${bootVer}）—— 刷新后才会生效。` }),
      el("button", { class: "btn primary", text: "立即刷新", onclick: () => location.reload() }),
    );
    document.body.append(bar);
  };
  const probe = async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const res = await fetch("/api/health", { cache: "no-store", signal: controller.signal });
      const h = res.ok ? await res.json() : null;
      // /api/health 直接返回裸对象（非 ok 信封），这是刻意的：容器探针不依赖业务层
      if (h && h.status === "ok") {
        // 版本号 + 提交短 sha：让页面上显示的这一版能和 GitHub 上的那一版对得上。
        paint("ok", `运行中 v${h.version}${h.git_rev ? " · " + h.git_rev : ""}`);
        if (!bootVer) bootVer = h.version || "";
        else if (h.version && h.version !== bootVer) flashStale(h.version);
        return h;
      }
      paint("bad", h ? "降级" : "服务异常");
      return h;
    } catch {
      paint("bad", "服务未启动");
      return null;
    } finally {
      clearTimeout(timer);
    }
  };
  const h = await probe();
  if (opts.interval !== 0) setInterval(() => probe(), opts.interval || 30000);
  return h;
}

/** 当前 URL 的 ?id= 参数（工程详情页用）。 */
export function pidFromUrl() {
  return qs("id") || location.hash.replace(/^#\/?/, "") || "";
}

const FOCUSABLE = "button:not([disabled]), [href], input:not([disabled]), " +
  "select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])";
const dialogStack = [];

/** 弹窗骨架：返回 {root, close}；点击遮罩或 Esc 关闭，并管理焦点与对话框语义。 */
export function dialog(titleText, bodyNode, opts = {}) {
  const previousFocus = document.activeElement;
  const titleId = "dialog-title-" + Math.random().toString(36).slice(2, 9);
  const root = el("div", { class: "modal-mask" });
  const box = el("div", {
    class: "modal" + (opts.wide ? " modal-wide" : ""),
    role: "dialog", "aria-modal": "true", "aria-labelledby": titleId, tabindex: "-1",
  });
  const title = el("div", { class: "modal-title", id: titleId, text: titleText });
  const closeBtn = el("button", {
    class: "modal-close", type: "button", "aria-label": "关闭弹窗",
    text: "✕", onclick: () => close(),
  });
  box.append(title, closeBtn, bodyNode);
  if (opts.footer) {
    // stickyFooter：内容很长的弹窗（v0.32 闸门明细）把底栏贴到可见区底边，
    // 否则「知道了」会被挤到可视区外 —— 用户看到一截蓝边却不知道要往下滚。
    box.appendChild(el("div", {
      class: "modal-footer" + (opts.stickyFooter ? " sticky" : ""),
    }, opts.footer));
  }
  root.appendChild(box);
  document.body.appendChild(root);
  requestAnimationFrame(() => root.classList.add("show"));
  const entry = { root, box, close: () => close() };
  dialogStack.push(entry);
  const isTop = () => dialogStack[dialogStack.length - 1] === entry;
  const onKey = (e) => {
    // 只让最上层弹窗响应键盘：嵌套弹窗（如纪要详情里再开交互记录）
    // 不能同时吞 Esc/Tab，否则一次按键会连关两层或把焦点跳回底层。
    if (!isTop()) return;
    if (e.key === "Escape") {
      e.preventDefault();
      close();
      return;
    }
    if (e.key !== "Tab") return;
    const nodes = [...box.querySelectorAll(FOCUSABLE)]
      .filter((n) => !n.hidden && n.offsetParent !== null);
    if (!nodes.length) {
      e.preventDefault();
      box.focus();
      return;
    }
    const first = nodes[0];
    const last = nodes[nodes.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === box)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };
  document.addEventListener("keydown", onKey);
  root.addEventListener("mousedown", (e) => {
    if (e.target === root && opts.dismissable !== false && isTop()) close();
  });
  let closed = false;
  function close() {
    if (closed) return;   // Esc + 点遮罩可能连着触发，收尾钩子只该跑一次
    closed = true;
    const idx = dialogStack.indexOf(entry);
    if (idx >= 0) dialogStack.splice(idx, 1);
    document.removeEventListener("keydown", onKey);
    root.classList.remove("show");
    setTimeout(() => root.remove(), 200);
    if (previousFocus && typeof previousFocus.focus === "function") {
      setTimeout(() => previousFocus.focus(), 0);
    }
    // onClose：调用方借它做收尾（例如把「面板当前挂在哪个弹窗里」的引用清掉，
    // 见 project.js 的 S.panelHost —— 页面重渲染时才知道该写回哪儿）。
    if (typeof opts.onClose === "function") opts.onClose();
  }
  requestAnimationFrame(() => {
    const first = [...box.querySelectorAll(FOCUSABLE)].find((n) => !n.hidden && n.offsetParent !== null);
    (first || box).focus();
  });
  return { root, box, close };
}
