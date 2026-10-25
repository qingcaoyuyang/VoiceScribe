/**
 * 图谱检索：把“找原话”和“问 AI”放在同一条清晰路径上。
 *
 * 关键词检索完全本地、免费；AI 问答使用本地 FTS 证据 + 已同步会议的 Viking
 * 语义召回，并强制回链到本地原句。云端索引只在用户明确确认后同步。
 */
"use strict";

import { VS, dialog, el, fmtClock, initChrome, qs, toast, toastError } from "./api.js";
import { createKnowledgeGraph } from "./graph.js";

const byId = (id) => document.getElementById(id);
const RESULT_PAGE_SIZE = 5;
const KIND_LABEL = {
  person: "人物",
  organization: "组织",
  date: "日期",
  number: "指标",
  topic: "主题",
};
const BUCKET_LABEL = {
  indexed: "已同步",
  needs_update: "待更新",
  not_indexed: "未同步",
  processing: "处理中",
  failed: "失败",
};
const BUCKET_ORDER = ["processing", "failed", "needs_update", "not_indexed", "indexed"];

const state = {
  view: "search",
  projects: [],
  projectsError: "",
  indexStatus: null,
  indexEstimate: null,
  indexLoading: false,
  indexOpen: false,
  indexFilter: "",
  selectedProjects: new Set(),
  indexInitialized: false,
  indexBusy: false,
  config: null,
  search: null,
  searchTerms: [],
  searchDirty: false,
  lastQuery: "",
  expandedProjects: new Set(),
  askLoading: false,
  entities: [],
  kind: "all",
  entityQuery: "",
  selectedEntity: null,
  graph: { nodes: [], edges: [], stats: {} },
  graphLoaded: false,
  graphLoading: null,
  coverageTimer: 0,
};

let graphView = null;

function jumpUrl(item) {
  return `/project.html?id=${encodeURIComponent(item.project_id)}`
    + `&utt=${encodeURIComponent(item.utterance_id || item.id || "")}`;
}

function appendHighlighted(host, text, terms) {
  const source = String(text || "");
  const unique = [...new Set((terms || []).filter((term) => term && term.length >= 2))]
    .sort((a, b) => b.length - a.length);
  if (!unique.length) {
    host.textContent = source;
    return;
  }
  const escaped = unique.map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp(`(${escaped.join("|")})`, "gi");
  let at = 0;
  for (const match of source.matchAll(re)) {
    if (match.index > at) host.append(document.createTextNode(source.slice(at, match.index)));
    host.append(el("mark", { text: match[0] }));
    at = match.index + match[0].length;
  }
  if (at < source.length) host.append(document.createTextNode(source.slice(at)));
}

function formatChars(value) {
  const n = Number(value) || 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M 字`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K 字`;
  return `${n} 字`;
}

function formatSyncTime(timestamp) {
  const n = Number(timestamp);
  if (!n) return "尚未同步";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "尚未同步";
  return d.toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function hasActiveIndexes() {
  return Number(state.indexStatus?.indexed || 0) > 0;
}

function configuredForQa() {
  const status = state.indexStatus;
  return !!status?.configured
    && !["auth_failed", "permission_denied", "not_found"].includes(status.connection_status);
}

function updateCoverage() {
  const status = state.indexStatus;
  const host = byId("knowledge-coverage-text");
  const pill = byId("knowledge-coverage");
  if (!status) {
    host.textContent = "读取本地会议…";
    pill.classList.remove("ok", "warn", "bad");
    return;
  }
  const local = Number(status.local_total || 0);
  const indexed = Number(status.indexed || 0);
  const pending = Number(status.needs_update || 0)
    + Number(status.not_indexed || 0)
    + Number(status.failed || 0);
  const running = Number(status.processing || 0);
  host.textContent = `本地 ${local} 场 · 已索引 ${indexed} 场`
    + (pending ? ` · ${pending} 场待同步` : "")
    + (running ? ` · ${running} 场处理中` : "")
    + ` · ${formatSyncTime(status.last_synced_at)}`;
  pill.classList.toggle("ok", configuredForQa() && pending === 0);
  pill.classList.toggle("warn", configuredForQa() && pending > 0);
  pill.classList.toggle("bad", !!status.configured && !configuredForQa());
  pill.title = `${status.collection_name || "未配置知识库"} · 点击管理同步范围与隐私边界`;
}

function updateAskAvailability() {
  const configured = !!state.indexStatus?.configured;
  const reachable = configuredForQa();
  const active = hasActiveIndexes();
  const askButtons = [byId("btn-ask"), byId("btn-ask-direct")];
  const title = byId("knowledge-connector-title");
  const desc = byId("knowledge-connector-desc");
  const note = byId("ask-prerequisite");
  const action = byId("knowledge-gate-action");
  const configLink = byId("knowledge-config-link");
  configLink.textContent = configured ? "管理知识库" : "配置知识库";

  for (const button of askButtons) button.disabled = state.askLoading;
  action.replaceChildren();
  action.hidden = true;

  if (!configured) {
    title.textContent = "配置知识库后启用 AI 跨会议问答";
    desc.textContent = "关键词检索仍然可用；AI 语义召回需要先连接 Viking 知识库。";
    note.textContent = "完成配置后，再选择已稳定定稿的会议同步索引。";
    action.hidden = false;
    action.append(el("a", {
      class: "btn xs primary",
      href: "/settings.html#knowledge",
      text: "去设置连接知识库",
    }));
    for (const button of askButtons) button.disabled = true;
    return;
  }
  if (!reachable) {
    title.textContent = "知识库连接异常，AI 问答暂不可用";
    desc.textContent = "关键词检索不受影响；请先修复 API Key、知识库名称或区域配置。";
    note.textContent = "连接测试通过后，这里会自动恢复可用。";
    action.hidden = false;
    action.append(el("a", {
      class: "btn xs primary",
      href: "/settings.html#knowledge",
      text: "检查知识库连接",
    }));
    for (const button of askButtons) button.disabled = true;
    return;
  }
  if (!active) {
    title.textContent = "先同步稳定会议，AI 才能回答";
    desc.textContent = "知识库已连接，但当前范围内还没有可供语义检索的会议索引。";
    note.textContent = "同步只会上传逐字稿派生文本，不会上传音频；需要你明确确认。";
    action.hidden = false;
    action.append(el("button", {
      class: "btn xs primary",
      type: "button",
      text: "打开索引管理",
      onclick: openIndexDrawer,
    }));
    for (const button of askButtons) button.disabled = true;
    return;
  }

  title.textContent = `AI 语义检索已就绪 · ${state.indexStatus.collection_name || "Viking"}`;
  desc.textContent = `${state.indexStatus.indexed} 场会议已同步；回答会混合本地原句与语义召回。`;
  note.textContent = state.askLoading
    ? "正在检索证据并核对引用，请稍候…"
    : "输入任意跨会议问题。每次回答只调用一次模型，提交前会确认。";
  if (state.askLoading) {
    for (const button of askButtons) button.disabled = true;
  }
}

function setView(view, { focusTab = false, updateUrl = true, skipGraphLoad = false } = {}) {
  const next = view === "graph" ? "graph" : "search";
  state.view = next;
  const tabs = [byId("tab-search"), byId("tab-graph")];
  for (const tab of tabs) {
    const active = tab.dataset.view === next;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.tabIndex = active ? 0 : -1;
  }
  byId("panel-search").hidden = next !== "search";
  byId("panel-graph").hidden = next !== "graph";

  if (updateUrl) {
    const url = new URL(location.href);
    url.searchParams.set("view", next);
    if (next === "graph") {
      url.searchParams.delete("ask");
      url.searchParams.delete("index");
      url.hash = "graph";
    } else if (url.hash === "#graph") {
      url.hash = "search";
    }
    history.replaceState(null, "", url);
  }

  if (focusTab) byId(`tab-${next}`).focus();
  if (next === "graph" && !skipGraphLoad) {
    ensureGraphData().then(() => {
      requestAnimationFrame(() => graphView?.reset());
    });
  }
}

async function loadProjects() {
  const data = await VS.listProjects({ limit: 500 });
  state.projects = data.items || [];
  const select = byId("knowledge-project");
  for (const project of state.projects) {
    select.appendChild(el("option", { value: project.id, text: project.name }));
  }
}

function emptySearchState() {
  return el("div", { class: "knowledge-empty knowledge-empty-start" }, [
    el("span", { class: "knowledge-empty-glyph", "aria-hidden": "true", text: "⌕" }),
    el("strong", { text: "从关键词或一句原话开始" }),
    el("span", {
      class: "small muted",
      text: "搜索不调用模型；找到证据后再决定是否让 AI 回答。",
    }),
  ]);
}

function clearAnswer(message = "") {
  byId("ask-result").replaceChildren();
  if (message) {
    byId("ask-result").appendChild(el("div", {
      class: "knowledge-inline-note small muted",
      text: message,
    }));
  }
}

function renderSearchResults() {
  const host = byId("search-results");
  const data = state.search;
  if (!data) {
    host.replaceChildren(emptySearchState());
    byId("search-count").textContent = "等待检索";
    return;
  }
  if (!data.items?.length) {
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "没有找到匹配的逐字稿" }),
      el("span", {
        class: "small muted",
        text: "试试更短的词、减少筛选条件，或换一句你记得的原话。",
      }),
    ]));
    byId("search-count").textContent = "0 句";
    return;
  }

  byId("search-count").textContent = `${data.total} 句`;
  const groups = data.items.map((group) => {
    const expanded = state.expandedProjects.has(group.project_id);
    const visible = expanded ? group.hits : group.hits.slice(0, RESULT_PAGE_SIZE);
    const remaining = group.hits.length - visible.length;
    return el("section", { class: "search-project-group" }, [
      el("div", { class: "search-project-head" }, [
        el("strong", { text: group.project_name }),
        el("span", { class: "small muted", text: `${group.hits.length} 句命中` }),
        el("a", {
          class: "search-project-open",
          href: `/project.html?id=${encodeURIComponent(group.project_id)}`,
          text: "打开会议",
        }),
      ]),
      ...visible.map((hit) => {
        const text = el("div", { class: "search-hit-text" });
        appendHighlighted(text, hit.text, state.searchTerms);
        return el("a", {
          class: "search-hit",
          href: jumpUrl({ ...hit, project_id: group.project_id, utterance_id: hit.id }),
        }, [
          el("span", { class: "mono xs muted", text: `#${Number(hit.seq) + 1}` }),
          text,
          el("span", {
            class: "search-hit-meta",
            text: `${fmtClock(hit.start_ms)} · ${hit.speaker}`,
          }),
        ]);
      }),
      remaining > 0
        ? el("button", {
            class: "search-project-more",
            type: "button",
            "aria-expanded": "false",
            text: `展开其余 ${remaining} 句`,
            onclick: () => {
              state.expandedProjects.add(group.project_id);
              renderSearchResults();
            },
          })
        : expanded && group.hits.length > RESULT_PAGE_SIZE
          ? el("button", {
              class: "search-project-more",
              type: "button",
              "aria-expanded": "true",
              text: "收起",
              onclick: () => {
                state.expandedProjects.delete(group.project_id);
                renderSearchResults();
              },
            })
          : null,
    ].filter(Boolean));
  });
  host.replaceChildren(...groups);
}

async function runSearch() {
  const query = byId("knowledge-search").value.trim();
  const host = byId("search-results");
  const button = byId("btn-knowledge-search");
  if (!query) {
    state.search = null;
    state.searchTerms = [];
    state.searchDirty = false;
    state.lastQuery = "";
    host.replaceChildren(emptySearchState());
    byId("knowledge-stats").textContent =
      "关键词检索只读本地索引，不调用模型，也不产生费用。";
    byId("search-count").textContent = "等待检索";
    byId("btn-jump-ask").hidden = true;
    clearAnswer();
    byId("knowledge-search").focus();
    return;
  }

  state.lastQuery = query;
  state.searchDirty = false;
  state.expandedProjects.clear();
  state.search = null;
  state.searchTerms = [];
  button.disabled = true;
  button.textContent = "检索中…";
  byId("knowledge-stats").textContent = "正在检索本地逐字稿…";
  byId("search-count").textContent = "检索中";
  host.replaceChildren(el("div", { class: "skel" }));
  clearAnswer();

  try {
    const data = await VS.search(query, 200, {
      projectId: byId("knowledge-project").value || undefined,
    });
    state.search = data;
    state.searchTerms = data.terms || [query];
    const capped = Number(data.total) >= 200 ? "（最多展示 200 句）" : "";
    byId("knowledge-stats").textContent =
      `找到 ${data.total} 句，来自 ${data.projects} 个会议${capped} · `
      + `${data.engine === "fts5" ? "本地全文索引" : "短词匹配"}`;
    renderSearchResults();
    byId("btn-jump-ask").hidden = !Number(data.total);
  } catch (err) {
    state.search = null;
    byId("knowledge-stats").textContent = "检索失败";
    byId("search-count").textContent = "检索失败";
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "暂时无法检索" }),
      el("span", { class: "small muted", text: "请检查服务状态后再试。" }),
    ]));
    byId("btn-jump-ask").hidden = true;
    toastError(err);
  } finally {
    button.disabled = false;
    button.textContent = "定位原话";
  }
}

function renderCitations(answer, citations) {
  const host = el("div", { class: "ask-answer" });
  const citationMap = new Map(citations.map((citation) => [citation.evidence_id, citation]));
  const parts = String(answer || "").split(/(\[(?:E|V)\d+\])/g);
  for (const part of parts) {
    const match = /^\[((?:E|V)\d+)\]$/.exec(part);
    if (!match || !citationMap.has(match[1])) {
      host.append(document.createTextNode(part));
      continue;
    }
    const citation = citationMap.get(match[1]);
    if (!citation.project_id) {
      host.append(el("span", {
        class: "citation-marker",
        title: citation.quote,
        text: `[${match[1]}]`,
      }));
    } else {
      host.append(el("a", {
        class: "citation-marker",
        href: jumpUrl(citation),
        title: citation.quote,
        text: `[${match[1]}]`,
      }));
    }
  }
  return host;
}

function citationCard(citation) {
  const title = `《${citation.project_name}》第 ${citation.seq + 1} 句`
    + ` · ${citation.speaker} · ${fmtClock(citation.start_ms)}`;
  const children = [
    el("span", { class: `tag ${citation.source_kind === "viking" ? "auto" : "ok"}`, text: citation.evidence_id }),
    el("div", {}, [
      el("div", { class: "small", text: title }),
      el("div", { class: "xs muted", text: "“" + citation.quote + "”" }),
    ]),
  ];
  return citation.project_id
    ? el("a", { class: "citation-card", href: jumpUrl(citation) }, children)
    : el("div", { class: "citation-card" }, children);
}

function renderRetrieval(host, retrieval) {
  if (!host || !retrieval) return;
  const semantic = retrieval.semantic || {};
  const labels = {
    used: [`语义召回 ${retrieval.semantic_count || 0} 条`, "ok"],
    empty: ["当前范围尚无已同步会议", "warn"],
    empty_result: ["语义召回未命中，已回退本地证据", "auto"],
    degraded: ["语义召回降级，本次使用本地证据", "failed"],
    disabled: ["语义召回已关闭", "auto"],
    not_configured: ["知识库未配置", "auto"],
  };
  const meta = labels[semantic.status] || ["检索状态未知", ""];
  const children = [
    el("span", { class: "tag ok", text: `本地原句 ${retrieval.local_count || 0} 条` }),
    el("span", { class: `tag ${meta[1]}`, text: meta[0] }),
    Number(semantic.coverage?.indexed) > 0
      ? el("span", {
          class: "xs muted",
          text: `语义覆盖 ${semantic.coverage.indexed} 场`,
        })
      : null,
    semantic.error_code
      ? el("span", { class: "xs muted", text: `原因：${semantic.error_code}` })
      : null,
  ].filter(Boolean);
  host.replaceChildren(...children);
}

function showEvidenceThenAsk() {
  if (!configuredForQa()) {
    updateAskAvailability();
    byId("knowledge-gate-action").querySelector("a,button")?.focus();
    return;
  }
  if (!hasActiveIndexes()) {
    openIndexDrawer();
    return;
  }
  ask(false);
}

async function ask(confirmNow = false) {
  const question = byId("knowledge-search").value.trim();
  if (!configuredForQa()) {
    updateAskAvailability();
    byId("knowledge-gate-action").querySelector("a,button")?.focus();
    return;
  }
  if (!hasActiveIndexes()) {
    openIndexDrawer();
    return;
  }
  if (!question) {
    toast("请先输入要问的问题", "error");
    byId("knowledge-search").focus();
    return;
  }

  if (!confirmNow) {
    const confirmCheck = el("input", { type: "checkbox" });
    const body = el("div", { class: "knowledge-ask-confirm" }, [
      el("p", { text: `问题：${question}` }),
      el("p", {
        class: "small muted",
        text: `将在 ${state.indexStatus.indexed} 场已同步会议中做语义召回，并结合本地原句回答；`
          + "本次会调用一次大模型并产生费用。",
      }),
      el("p", {
        class: "small muted",
        text: "模型只能依据检索到的证据回答，每条结论都要通过原文引用校验。",
      }),
      el("label", { class: "index-confirm-check" }, [
        confirmCheck,
        el("span", { text: "我确认发起本次 AI 问答与模型调用" }),
      ]),
    ]);
    const d = dialog("确认 AI 问答", body, {
      footer: [
        el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
        el("button", {
          class: "btn primary",
          text: "开始回答",
          onclick: async () => {
            if (!confirmCheck.checked) {
              toast("请先勾选确认", "error");
              return;
            }
            d.close();
            await ask(true);
          },
        }),
      ],
    });
    return;
  }

  const host = byId("ask-result");
  state.askLoading = true;
  updateAskAvailability();
  host.replaceChildren(el("div", { class: "ask-loading" }, [
    el("div", { class: "progress" }, [el("i", { style: { width: "44%" } })]),
    el("span", { class: "small muted", text: "正在定位本地原句、检索语义证据并核对引用…" }),
  ]));

  try {
    const projectId = byId("knowledge-project").value;
    const data = await VS.askKnowledge({
      question,
      project_ids: projectId ? [projectId] : [],
      confirm: true,
    });
    if (data.refused) {
      const trace = el("div", { class: "semantic-trace" });
      renderRetrieval(trace, data.retrieval);
      host.replaceChildren(
        el("div", { class: "ask-refused" }, [
          el("span", { class: "tag failed", text: "本次没有给出答案" }),
          el("p", { text: data.answer }),
          data.invalid?.length
            ? el("div", { class: "xs muted", text: "校验问题：" + data.invalid.join("；") })
            : null,
        ].filter(Boolean)),
        trace,
      );
      return;
    }
    const trace = el("div", { class: "semantic-trace" });
    host.replaceChildren(
      el("div", { class: "answer-context", text: "基于已核验的会议证据" }),
      renderCitations(data.answer, data.citations || []),
      el("div", { class: "citation-list" }, [
        el("div", { class: "small muted citation-title", text: "引用来源" }),
        ...(data.citations || []).map(citationCard),
      ]),
      trace,
    );
    renderRetrieval(trace, data.retrieval);
  } catch (err) {
    host.replaceChildren(el("div", { class: "knowledge-inline-error" }, [
      el("strong", { text: "这次回答没有完成" }),
      el("span", { class: "small muted", text: "原话证据仍保留，可稍后重试。" }),
    ]));
    toastError(err);
  } finally {
    state.askLoading = false;
    updateAskAvailability();
  }
}

function statusBadge(bucket) {
  return el("span", {
    class: `index-bucket index-bucket-${bucket}`,
    text: BUCKET_LABEL[bucket] || bucket,
  });
}

function renderIndexBuckets() {
  const host = byId("index-buckets");
  const status = state.indexStatus;
  if (!status) {
    host.replaceChildren();
    return;
  }
  host.replaceChildren(...BUCKET_ORDER
    .filter((bucket) => Number(status[bucket] || 0) > 0 || bucket === "indexed")
    .map((bucket) => el("button", {
      class: "index-bucket-stat",
      type: "button",
      onclick: () => {
        state.indexFilter = BUCKET_LABEL[bucket];
        byId("index-project-filter").value = state.indexFilter;
        renderIndexProjectList();
      },
    }, [
      statusBadge(bucket),
      el("strong", { text: String(status[bucket] || 0) }),
    ])));
}

function filteredIndexProjects() {
  const needle = state.indexFilter.trim().toLocaleLowerCase();
  if (!needle) return state.indexStatus?.items || [];
  return (state.indexStatus?.items || []).filter((item) => {
    const haystack = [
      item.project_name,
      BUCKET_LABEL[item.bucket],
      item.error,
      item.project_status,
    ].join(" ").toLocaleLowerCase();
    return haystack.includes(needle);
  });
}

function syncMode() {
  return byId("index-sync-mode").value;
}

function updateIndexSyncState() {
  const status = state.indexStatus;
  const configured = !!status?.configured;
  const reachable = configuredForQa();
  const mode = syncMode();
  const selected = state.selectedProjects.size;
  const recent = Math.max(1, Math.min(200, Number(byId("index-recent").value) || 20));
  let targetCount = 0;
  if (mode === "all") targetCount = Number(status?.local_total || 0);
  else if (mode === "recent") targetCount = Math.min(recent, Number(status?.local_total || 0));
  else targetCount = selected;
  const confirmed = byId("index-confirm").checked;
  byId("btn-index-sync").disabled = state.indexBusy || !configured || !reachable
    || targetCount <= 0 || !confirmed;
  byId("btn-index-sync").textContent = state.indexBusy
    ? "正在创建同步任务…"
    : `确认同步 ${targetCount || 0} 场会议`;
  byId("btn-index-select-missing").disabled = state.indexBusy || mode !== "selected";
  byId("index-recent-wrap").hidden = mode !== "recent";
  byId("index-project-list").classList.toggle("selection-disabled", mode !== "selected");
  byId("index-sync-status").textContent = !configured
    ? "请先在设置中连接 Viking 知识库。"
    : !reachable
      ? "知识库连接异常，请先重新测试连接。"
      : targetCount
        ? `本次将处理 ${targetCount} 场会议。`
        : "请选择要同步的会议。";
  byId("index-estimate").textContent = status
    ? `稳定会议 ${status.local_total} 场 · 逐字稿 ${status.total_sentences} 句 · `
      + `${formatChars(status.total_chars)}；已同步 ${status.indexed} 场。`
    : "读取同步量预估…";
}

function renderIndexProjectList() {
  const host = byId("index-project-list");
  const status = state.indexStatus;
  if (!status) {
    host.replaceChildren(el("div", { class: "skel" }));
    return;
  }
  const rows = filteredIndexProjects();
  if (!rows.length) {
    host.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", {
        class: "small muted",
        text: status.local_total
          ? "没有符合筛选条件的会议。"
          : "还没有已完成说话人确认或定稿的稳定会议。",
      }),
    ]));
    updateIndexSyncState();
    return;
  }
  const mode = syncMode();
  host.replaceChildren(...rows.map((item) => {
    const checked = state.selectedProjects.has(item.project_id);
    const checkbox = el("input", {
      type: "checkbox",
      checked,
      disabled: mode !== "selected" || item.bucket === "processing" || state.indexBusy,
      "aria-label": `选择 ${item.project_name}`,
      onchange: (event) => {
        if (event.target.checked) state.selectedProjects.add(item.project_id);
        else state.selectedProjects.delete(item.project_id);
        updateIndexSyncState();
      },
    });
    const progressText = item.bucket === "processing"
      ? ` · ${Math.round(Number(item.progress || 0) * 100)}%`
      : "";
    const details = [
      `${item.sentences} 句`,
      formatChars(item.chars),
      item.last_synced_at ? `上次 ${formatSyncTime(item.last_synced_at)}` : "从未同步",
    ].join(" · ");
    const actions = [];
    if (item.active_doc_id && item.bucket !== "processing") {
      actions.push(el("button", {
        class: "index-row-action",
        type: "button",
        text: "移出云端索引",
        disabled: state.indexBusy,
        onclick: () => deleteIndex(item),
      }));
    }
    if (item.task_id && item.task_status === "running") {
      actions.push(el("button", {
        class: "index-row-action",
        type: "button",
        text: "查看任务进度",
        onclick: () => window.dispatchEvent(new Event("vs:open-taskdock")),
      }));
    }
    return el("div", {
      class: "index-project-row" + (checked ? " selected" : ""),
      "data-bucket": item.bucket,
    }, [
      checkbox,
      el("div", { class: "index-project-main" }, [
        el("div", { class: "index-project-title" }, [
          el("strong", { text: item.project_name }),
          statusBadge(item.bucket),
          item.bucket === "processing"
            ? el("span", { class: "mono xs muted", text: `${Math.round(Number(item.progress || 0) * 100)}%` })
            : null,
        ].filter(Boolean)),
        el("span", { class: "xs muted", text: details + progressText }),
        item.error
          ? el("span", { class: "index-row-error", text: item.error })
          : null,
      ].filter(Boolean)),
      el("div", { class: "index-row-actions" }, actions),
    ]);
  }));
  updateIndexSyncState();
}

function renderIndexDrawer() {
  const status = state.indexStatus;
  const summary = byId("index-summary");
  if (!status) {
    summary.textContent = "正在读取索引覆盖…";
    byId("index-buckets").replaceChildren();
    renderIndexProjectList();
    return;
  }
  summary.replaceChildren(...[
    el("div", { class: "index-summary-main" }, [
      el("span", { class: `knowledge-coverage-dot ${configuredForQa() ? "ok" : "bad"}` }),
      el("div", {}, [
        el("strong", {
          text: status.configured
            ? `知识库：${status.collection_name || "已配置"}`
            : "尚未配置 Viking 知识库",
        }),
        el("span", {
          class: "small muted",
          text: status.configured
            ? `${status.region || "区域未填写"} · ${status.connection_status || "状态未知"}`
            : "关键词检索可用；AI 语义问答与云端索引需要先完成连接。",
        }),
      ]),
    ]),
    status.configured
      ? null
      : el("a", {
          class: "btn xs primary",
          href: "/settings.html#knowledge",
          text: "去设置连接知识库",
        }),
  ].filter(Boolean));
  renderIndexBuckets();
  if (!state.indexInitialized) {
    state.indexInitialized = true;
    for (const item of status.items || []) {
      if (["needs_update", "not_indexed", "failed"].includes(item.bucket)) {
        state.selectedProjects.add(item.project_id);
      }
    }
  }
  renderIndexProjectList();
  byId("index-privacy-note").textContent = status.privacy_note || byId("index-privacy-note").textContent;
}

async function loadIndexStatus({ quiet = false } = {}) {
  if (state.indexLoading) return state.indexStatus;
  state.indexLoading = true;
  if (!quiet && state.indexOpen) byId("index-summary").textContent = "正在刷新索引状态…";
  try {
    state.indexStatus = await VS.knowledgeIndexStatus();
    updateCoverage();
    updateAskAvailability();
    if (state.indexOpen) renderIndexDrawer();
    return state.indexStatus;
  } catch (err) {
    if (!quiet) toastError(err);
    byId("knowledge-coverage-text").textContent = "索引状态读取失败";
    return null;
  } finally {
    state.indexLoading = false;
  }
}

async function loadEstimate() {
  try {
    state.indexEstimate = await VS.knowledgeIndexEstimate();
    if (state.indexOpen) {
      const estimate = state.indexEstimate;
      byId("index-estimate").textContent =
        `稳定会议 ${estimate.documents} 场 · ${estimate.sentences} 句 · `
        + `${formatChars(estimate.chars)}；已同步 ${estimate.already_indexed} 场。`
        + (estimate.billing_note ? ` ${estimate.billing_note}` : "");
    }
  } catch {
    // 状态接口本身已提供可操作信息，预估失败不阻断同步。
  }
}

function openIndexDrawer() {
  const mask = byId("knowledge-index-drawer");
  mask.hidden = false;
  state.indexOpen = true;
  byId("knowledge-coverage").setAttribute("aria-expanded", "true");
  document.body.classList.add("drawer-open");
  requestAnimationFrame(() => mask.classList.add("open"));
  byId("btn-index-close").focus({ preventScroll: true });
  loadIndexStatus();
  loadEstimate();
}

function closeIndexDrawer() {
  const mask = byId("knowledge-index-drawer");
  state.indexOpen = false;
  mask.classList.remove("open");
  byId("knowledge-coverage").setAttribute("aria-expanded", "false");
  document.body.classList.remove("drawer-open");
  setTimeout(() => {
    if (!state.indexOpen) mask.hidden = true;
  }, 180);
  byId("knowledge-coverage").focus({ preventScroll: true });
}

async function deleteIndex(item) {
  const check = el("input", { type: "checkbox" });
  const body = el("div", {}, [
    el("p", { text: `将从 Viking 知识库移除《${item.project_name}》的当前索引文档。` }),
    el("p", {
      class: "small muted",
      text: "本地逐字稿、章节和图谱不会被删除；之后仍可重新同步。",
    }),
    el("label", { class: "index-confirm-check" }, [
      check,
      el("span", { text: "我确认移除云端索引" }),
    ]),
  ]);
  const d = dialog("移出云端索引", body, {
    footer: [
      el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
      el("button", {
        class: "btn danger",
        text: "确认移除",
        onclick: async () => {
          if (!check.checked) {
            toast("请先勾选确认", "error");
            return;
          }
          d.close();
          state.indexBusy = true;
          renderIndexProjectList();
          try {
            await VS.deleteKnowledgeIndex(item.project_id);
            state.selectedProjects.delete(item.project_id);
            toast("已移除云端索引，本地逐字稿不受影响", "ok");
            await loadIndexStatus();
          } catch (err) {
            toastError(err);
          } finally {
            state.indexBusy = false;
            renderIndexProjectList();
          }
        },
      }),
    ],
  });
}

async function submitIndexSync() {
  if (!byId("index-confirm").checked) {
    toast("请先确认数据边界与费用", "error");
    return;
  }
  const mode = syncMode();
  let projectIds = [];
  if (mode === "selected") {
    projectIds = [...state.selectedProjects];
    if (!projectIds.length) {
      toast("请至少选择一场会议", "error");
      return;
    }
  }
  state.indexBusy = true;
  updateIndexSyncState();
  try {
    const recent = Math.max(1, Math.min(200, Number(byId("index-recent").value) || 20));
    const result = await VS.syncKnowledgeIndex({
      scope: mode,
      project_ids: projectIds,
      recent,
      force: false,
      confirm: true,
    });
    const queued = Number(result.queued || 0);
    const skipped = result.skipped?.length || 0;
    byId("index-sync-status").textContent =
      `已创建 ${queued} 个同步任务${skipped ? `，${skipped} 场因已是最新或正在处理而跳过` : ""}。`;
    toast(`已创建 ${queued} 个索引任务，可在顶部后台任务查看进度`, "ok", 4200);
    byId("index-confirm").checked = false;
    state.selectedProjects.clear();
    await loadIndexStatus({ quiet: true });
    window.dispatchEvent(new Event("vs:tasks-changed"));
  } catch (err) {
    toastError(err);
  } finally {
    state.indexBusy = false;
    updateIndexSyncState();
  }
}

function renderEntityDetail() {
  const host = byId("entity-detail");
  const entity = state.selectedEntity;
  if (!entity) {
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "点节点或左侧实体" }),
      el("span", {
        class: "small muted",
        text: "查看原句证据、参与会议与关联对象。",
      }),
    ]));
    return;
  }
  const graphNode = (state.graph.nodes || []).find((node) => node.id === entity.id);
  host.replaceChildren(...[
    el("div", { class: "entity-detail-head" }, [
      el("span", { class: "tag", text: KIND_LABEL[entity.kind] || entity.kind }),
      el("h3", { text: entity.name }),
      el("span", {
        class: "small muted",
        text: `${entity.mention_count} 次出现 · ${entity.project_count} 个会议`
          + (graphNode ? ` · ${graphNode.degree} 条关系` : ""),
      }),
    ]),
    graphNode?.project_names?.length
      ? el("div", {
          class: "entity-project-line",
          text: graphNode.project_names.slice(0, 4).join(" / "),
        })
      : null,
    el("div", { class: "entity-mentions" }, (entity.mentions || []).map((mention) => {
      const text = el("div", { class: "entity-mention-text" });
      appendHighlighted(text, mention.text, [entity.name]);
      return el("a", { class: "entity-mention", href: jumpUrl(mention) }, [
        el("span", {
          class: "small muted",
          text: `《${mention.project_name}》#${mention.seq + 1} · ${fmtClock(mention.start_ms)}`,
        }),
        text,
      ]);
    })),
  ].filter(Boolean));
}

function renderEntities() {
  const list = byId("entity-list");
  const filters = byId("entity-filters");
  const kinds = ["all", "person", "organization", "date", "number", "topic"];
  filters.replaceChildren(...kinds.map((kind) => el("button", {
    class: "chip" + (state.kind === kind ? " active" : ""),
    type: "button",
    text: kind === "all" ? "全部" : KIND_LABEL[kind],
    onclick: () => {
      state.kind = kind;
      renderEntities();
    },
  })));
  const query = state.entityQuery.toLocaleLowerCase();
  const rows = state.entities.filter((entity) =>
    (state.kind === "all" || entity.kind === state.kind)
    && (!query || entity.name.toLocaleLowerCase().includes(query))
  );
  if (!rows.length) {
    list.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", {
        class: "small muted",
        text: state.entityQuery || state.kind !== "all"
          ? "没有符合当前筛选条件的实体。"
          : "还没有实体索引。完成章节与逐字稿后点击“重建实体索引”。",
      }),
    ]));
    return;
  }
  list.replaceChildren(...rows.map((entity) => el("button", {
    class: "entity-row" + (state.selectedEntity?.id === entity.id ? " active" : ""),
    type: "button",
    onclick: () => {
      state.selectedEntity = entity;
      renderEntities();
      renderEntityDetail();
      renderCooccurrences();
      graphView?.select(entity.id);
    },
  }, [
    el("span", { class: "entity-kind " + entity.kind, text: KIND_LABEL[entity.kind] || entity.kind }),
    el("span", { class: "entity-name", text: entity.name }),
    el("span", { class: "mono xs muted", text: entity.mention_count }),
  ])));
}

function graphNode(entityId) {
  return (state.graph.nodes || []).find((node) => node.id === entityId) || null;
}

function edgeEndpoints(edge) {
  const source = graphNode(edge.source);
  const target = graphNode(edge.target);
  return {
    source,
    target,
    sourceName: source?.name || edge.source,
    targetName: target?.name || edge.target,
  };
}

function renderRelationship(edge) {
  const host = byId("relationship-detail");
  if (!edge) {
    host.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", {
        class: "small muted",
        text: "点击一条连线，查看关系类型、方向和原文依据。",
      }),
    ]));
    return;
  }
  const names = edgeEndpoints(edge);
  const evidence = edge.evidence || {};
  const relation = edge.directed
    ? `${names.sourceName} → ${names.targetName}`
    : `${names.sourceName} ↔ ${names.targetName}`;
  const evidenceBlock = evidence.utterance_id
    ? el("a", { class: "relation-evidence", href: jumpUrl(evidence) }, [
        el("span", { class: "tag ok", text: edge.scope_label || "原句证据" }),
        el("blockquote", { text: `“${evidence.text}”` }),
        el("span", {
          class: "small muted",
          text: `《${evidence.project_name}》#${evidence.seq + 1} · `
            + `${evidence.speaker} · ${fmtClock(evidence.start_ms)}`,
        }),
      ])
    : evidence.chapter_title
      ? el("div", { class: "relation-evidence" }, [
          el("span", { class: "tag warn", text: edge.scope_label || "章节线索" }),
          el("strong", { text: evidence.chapter_title }),
          el("span", {
            class: "small muted",
            text: `第 ${Number(evidence.chapter_idx || 0) + 1} 章 · `
              + `${fmtClock(evidence.start_ms)}–${fmtClock(evidence.end_ms)}`,
          }),
        ])
      : null;
  host.replaceChildren(...[
    el("div", { class: "relation-head" }, [
      el("span", { class: "tag", text: edge.label || "关联" }),
      el("strong", { text: relation }),
      el("span", {
        class: "relation-confidence",
        text: `置信度 ${Math.round(Number(edge.confidence || 0) * 100)}%`,
      }),
    ]),
    el("div", {
      class: "xs muted",
      text: `${edge.sentence_count || 0} 句共同提及 · ${edge.chapter_count || 0} 个章节线索`,
    }),
    (edge.projects || []).length
      ? el("div", { class: "xs muted", text: `会议：${edge.projects.join(" / ")}` })
      : null,
    evidenceBlock,
  ].filter(Boolean));
}

function renderRelationLegend() {
  const host = byId("graph-relation-legend");
  const rows = state.graph.stats?.relation_types || [];
  if (!rows.length) {
    host.replaceChildren(el("span", { class: "xs muted", text: "暂无关系类型" }));
    return;
  }
  host.replaceChildren(...rows.slice(0, 6).map(([label, count]) =>
    el("span", { class: "relation-chip", title: `${label}：${count} 条` }, [
      el("i", { "aria-hidden": "true" }),
      document.createTextNode(label),
    ])
  ));
}

function renderCooccurrences() {
  const host = byId("cooccurrence-list");
  const selectedId = state.selectedEntity?.id || "";
  const rows = (state.graph.edges || [])
    .filter((edge) => !selectedId || edge.source === selectedId || edge.target === selectedId)
    .slice(0, 10);
  if (!rows.length) {
    host.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", {
        class: "small muted",
        text: state.graph.nodes.length
          ? "当前实体没有可展示的关系。"
          : "还没有可展示的关系图谱。",
      }),
    ]));
    return;
  }
  host.replaceChildren(
    el("div", {
      class: "small muted",
      style: { marginBottom: "8px" },
      text: selectedId ? "这个实体最强的关联" : "图谱中最强的关联",
    }),
    ...rows.map((edge) => {
      const names = edgeEndpoints(edge);
      return el("button", {
        class: "cooccurrence-row",
        type: "button",
        onclick: () => {
          renderRelationship(edge);
          graphView?.selectEdge(edge.id);
        },
      }, [
        el("span", { text: names.sourceName }),
        el("span", { class: "muted", text: edge.directed ? "→" : "↔" }),
        el("span", { text: names.targetName }),
        el("span", { class: "tag auto", text: edge.label }),
        el("span", { class: "spacer", style: { flex: "1" } }),
        el("span", {
          class: "mono xs muted",
          text: `${Math.round(Number(edge.confidence || 0) * 100)}%`,
        }),
      ]);
    }),
  );
}

async function loadEntities({ autoRebuild = true } = {}) {
  const projectId = byId("knowledge-project").value || null;
  const host = byId("entity-list");
  host.replaceChildren(el("div", { class: "skel" }));
  try {
    let data = await VS.knowledgeEntities({ projectId, limit: 200 });
    if (!data.items.length && autoRebuild && projectId) {
      await VS.rebuildEntities(projectId);
      data = await VS.knowledgeEntities({ projectId, limit: 200 });
    }
    state.entities = data.items || [];
    state.selectedEntity = state.entities.find((entity) => entity.id === state.selectedEntity?.id)
      || state.entities[0]
      || null;
    renderEntities();
    renderEntityDetail();
    renderCooccurrences();
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "实体索引暂不可用。" }));
    toastError(err);
  }
}

async function loadGraph() {
  const projectId = byId("knowledge-project").value || null;
  try {
    const graph = await VS.knowledgeGraph({ projectId, limit: 80 });
    state.graph = graph || { nodes: [], edges: [], stats: {} };
    graphView?.render(state.graph);
    if (state.selectedEntity?.id) graphView?.select(state.selectedEntity.id);
    const stats = state.graph.stats || {};
    byId("graph-stats").textContent =
      `${stats.entities || 0} 实体 · ${stats.relations || 0} 关系 · ${stats.projects || 0} 会议`;
    renderRelationLegend();
    renderCooccurrences();
    const selectedEdges = (state.graph.edges || []).filter((edge) =>
      !state.selectedEntity?.id
      || edge.source === state.selectedEntity.id
      || edge.target === state.selectedEntity.id
    );
    renderRelationship(selectedEdges[0] || null);
  } catch (err) {
    byId("graph-stats").textContent = "关系图加载失败";
    graphView?.render({ nodes: [], edges: [] });
    renderRelationLegend();
    renderRelationship(null);
    toastError(err);
  }
}

async function ensureGraphData() {
  if (state.graphLoaded) return;
  if (state.graphLoading) return state.graphLoading;
  byId("graph-stats").textContent = "正在加载图谱…";
  state.graphLoading = (async () => {
    await loadEntities();
    await loadGraph();
    state.graphLoaded = true;
  })().finally(() => {
    state.graphLoading = null;
  });
  return state.graphLoading;
}

async function rebuildEntities() {
  const button = byId("btn-rebuild-entities");
  button.disabled = true;
  button.textContent = "重建中…";
  try {
    const projectId = byId("knowledge-project").value || null;
    const result = await VS.rebuildEntities(projectId);
    toast(
      `已重建 ${result.projects} 个会议 · ${result.entities} 个实体 · ${result.mentions} 条证据`,
      "ok",
      4200,
    );
    state.graphLoaded = true;
    await loadEntities({ autoRebuild: false });
    await loadGraph();
  } catch (err) {
    toastError(err);
  } finally {
    button.disabled = false;
    button.textContent = "重建实体索引";
  }
}

async function onScopeChange() {
  state.selectedEntity = null;
  state.graphLoaded = false;
  if (state.view === "graph") await ensureGraphData();
  else byId("graph-stats").textContent = "打开图谱后加载";
  if (byId("knowledge-search").value.trim()) await runSearch();
  await loadIndexStatus({ quiet: true });
}

function wireTabs() {
  const tabs = [byId("tab-search"), byId("tab-graph")];
  for (const tab of tabs) {
    tab.addEventListener("click", () => setView(tab.dataset.view));
    tab.addEventListener("keydown", (event) => {
      const index = tabs.indexOf(tab);
      let nextIndex = -1;
      if (event.key === "ArrowRight") nextIndex = (index + 1) % tabs.length;
      if (event.key === "ArrowLeft") nextIndex = (index - 1 + tabs.length) % tabs.length;
      if (event.key === "Home") nextIndex = 0;
      if (event.key === "End") nextIndex = tabs.length - 1;
      if (nextIndex < 0) return;
      event.preventDefault();
      setView(tabs[nextIndex].dataset.view, { focusTab: true });
    });
  }
}

function wireIndexDrawer() {
  byId("knowledge-coverage").addEventListener("click", openIndexDrawer);
  byId("btn-index-close").addEventListener("click", closeIndexDrawer);
  byId("knowledge-index-drawer").addEventListener("mousedown", (event) => {
    if (event.target === byId("knowledge-index-drawer")) closeIndexDrawer();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.indexOpen) closeIndexDrawer();
  });
  byId("index-sync-mode").addEventListener("change", () => {
    renderIndexProjectList();
    updateIndexSyncState();
  });
  byId("index-recent").addEventListener("input", updateIndexSyncState);
  byId("index-confirm").addEventListener("change", updateIndexSyncState);
  byId("btn-index-refresh").addEventListener("click", () => {
    loadIndexStatus();
    loadEstimate();
  });
  byId("btn-index-select-missing").addEventListener("click", () => {
    state.selectedProjects.clear();
    for (const item of state.indexStatus?.items || []) {
      if (["needs_update", "not_indexed", "failed"].includes(item.bucket)) {
        state.selectedProjects.add(item.project_id);
      }
    }
    renderIndexProjectList();
  });
  byId("index-project-filter").addEventListener("input", (event) => {
    state.indexFilter = event.target.value.trim();
    renderIndexProjectList();
  });
  byId("btn-index-sync").addEventListener("click", submitIndexSync);
  window.addEventListener("vs:tasks-changed", () => loadIndexStatus({ quiet: true }));
}

async function main() {
  initChrome();
  graphView = createKnowledgeGraph(byId("knowledge-graph"), {
    onNodeSelect: (id) => {
      const entity = state.entities.find((item) => item.id === id);
      if (!entity) return;
      state.selectedEntity = entity;
      renderEntities();
      renderEntityDetail();
      renderCooccurrences();
      const first = (state.graph.edges || []).find((edge) =>
        edge.source === id || edge.target === id
      );
      renderRelationship(first || null);
    },
    onEdgeSelect: renderRelationship,
  });

  wireTabs();
  wireIndexDrawer();
  byId("knowledge-query-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runSearch();
  });
  byId("knowledge-search").addEventListener("input", () => {
    const dirty = !!state.search
      && byId("knowledge-search").value.trim() !== state.lastQuery;
    if (dirty !== state.searchDirty) {
      state.searchDirty = dirty;
      byId("btn-jump-ask").hidden = dirty || !Number(state.search?.total);
    }
  });
  byId("knowledge-search").addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      ask(false);
    }
  });
  byId("knowledge-project").addEventListener("change", onScopeChange);
  byId("entity-search").addEventListener("input", (event) => {
    state.entityQuery = event.target.value.trim();
    renderEntities();
  });
  byId("btn-ask").addEventListener("click", () => ask(false));
  byId("btn-ask-direct").addEventListener("click", () => ask(false));
  byId("btn-jump-ask").addEventListener("click", showEvidenceThenAsk);
  byId("btn-rebuild-entities").addEventListener("click", rebuildEntities);
  byId("graph-zoom-in").addEventListener("click", () => graphView.zoom(1.18));
  byId("graph-zoom-out").addEventListener("click", () => graphView.zoom(0.84));
  byId("graph-reset").addEventListener("click", () => graphView.reset());

  try {
    await loadProjects();
  } catch (err) {
    state.projectsError = err.message || "会议列表读取失败";
    toastError(err);
  }
  await loadIndexStatus({ quiet: true });
  updateAskAvailability();
  renderIndexDrawer();

  const initialQuery = qs("q") || qs("ask");
  const wantsGraph = !initialQuery && (qs("view") === "graph" || location.hash === "#graph");
  setView(wantsGraph ? "graph" : "search", {
    updateUrl: false,
    skipGraphLoad: true,
  });
  if (wantsGraph) await ensureGraphData();
  if (initialQuery) {
    byId("knowledge-search").value = initialQuery;
    if (qs("ask")) await ask(false);
    else {
      await runSearch();
      byId("knowledge-search").focus();
    }
  }
  if (qs("index") === "1") openIndexDrawer();
  state.coverageTimer = setInterval(() => {
    if (!document.hidden && (state.indexStatus?.processing || state.indexOpen)) {
      loadIndexStatus({ quiet: true });
    }
  }, 4000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) loadIndexStatus({ quiet: true });
  });
}

main();
