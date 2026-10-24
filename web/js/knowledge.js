/**
 * 会议知识页：AI 检索负责“找证据 → 决定是否问答”，知识图谱负责“沿实体探索”。
 * 两个视图共享工程范围，但各自保留结果和选中状态；切换页签不销毁工作现场。
 */
"use strict";

import { VS, dialog, el, fmtClock, initChrome, qs, toast, toastError } from "./api.js";
import { createKnowledgeGraph } from "./graph.js";

const byId = (id) => document.getElementById(id);
const KIND_LABEL = {
  person: "人物",
  organization: "组织",
  date: "日期",
  number: "数字/指标",
  topic: "主题",
};
const RESULT_PAGE_SIZE = 5;

const state = {
  view: "search",
  projects: [],
  entities: [],
  kind: "all",
  entityQuery: "",
  selectedEntity: null,
  search: null,
  searchTerms: [],
  searchDirty: false,
  lastQuery: "",
  expandedProjects: new Set(),
  askLoading: false,
  knowledgeConfig: null,
  graph: { nodes: [], edges: [], stats: {} },
  graphLoaded: false,
  graphLoading: null,
};

let graphView = null;

function jumpUrl(item) {
  return `/project.html?id=${encodeURIComponent(item.project_id)}`
    + `&utt=${encodeURIComponent(item.utterance_id || item.id || "")}`;
}

function appendHighlighted(host, text, terms) {
  const source = String(text || "");
  const unique = [...new Set((terms || []).filter((t) => t && t.length >= 2))]
    .sort((a, b) => b.length - a.length);
  if (!unique.length) {
    host.textContent = source;
    return;
  }
  const escaped = unique.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp(`(${escaped.join("|")})`, "gi");
  let at = 0;
  for (const match of source.matchAll(re)) {
    if (match.index > at) host.append(document.createTextNode(source.slice(at, match.index)));
    host.append(el("mark", { text: match[0] }));
    at = match.index + match[0].length;
  }
  if (at < source.length) host.append(document.createTextNode(source.slice(at)));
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
  const sel = byId("knowledge-project");
  for (const p of state.projects) {
    sel.appendChild(el("option", { value: p.id, text: p.name }));
  }
}

function emptySearchState() {
  return el("div", { class: "knowledge-empty knowledge-empty-start" }, [
    el("span", { class: "knowledge-empty-glyph", "aria-hidden": "true", text: "⌕" }),
    el("strong", { text: "先从一个关键词开始" }),
    el("span", {
      class: "small muted",
      text: "可搜索人名、组织、数字、原话片段，或你记得的结论。",
    }),
  ]);
}

function updateAskState() {
  const btn = byId("btn-ask");
  const jump = byId("btn-jump-ask");
  const note = byId("ask-prerequisite");
  const count = Number(state.search?.total) || 0;
  jump.hidden = !count || state.searchDirty;
  if (state.askLoading) {
    btn.disabled = true;
    btn.textContent = "正在回答…";
    note.textContent = `正在基于 ${count} 句证据归纳，每条结论都会附引用。`;
    return;
  }
  if (!count) {
    btn.disabled = true;
    btn.textContent = "用 AI 回答";
    note.textContent = "先在上方检索原话。找到证据后，才能让 AI 基于证据回答。";
    return;
  }
  if (state.searchDirty) {
    btn.disabled = true;
    btn.textContent = "用 AI 回答";
    note.textContent = "查询已修改。重新检索后，AI 才能使用与当前问题一致的证据。";
    return;
  }
  btn.disabled = false;
  btn.textContent = `用 AI 回答 ${count} 句证据`;
  note.textContent = `已找到 ${count} 句证据。只有点击下方按钮，才会调用一次模型。`;
}

function clearAnswer(message = "") {
  byId("ask-result").replaceChildren();
  if (message) {
    byId("ask-result").appendChild(el("div", {
      class: "knowledge-inline-note small muted",
      text: message,
    }));
  }
  updateAskState();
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
        text: "试试更短的词、减少条件，或切换到全部工程。",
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
      ]),
      ...visible.map((hit) => {
        const text = el("div", { class: "search-hit-text" });
        appendHighlighted(text, hit.text, state.searchTerms);
        return el("a", {
          class: "search-hit",
          href: jumpUrl({ ...hit, project_id: group.project_id, utterance_id: hit.id }),
        }, [
          el("span", { class: "mono xs muted", text: "#" + (Number(hit.seq) + 1) }),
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
  const q = byId("knowledge-search").value.trim();
  const host = byId("search-results");
  const btn = byId("btn-knowledge-search");
  if (!q) {
    state.search = null;
    state.searchTerms = [];
    state.searchDirty = false;
    state.lastQuery = "";
    host.replaceChildren(emptySearchState());
    byId("knowledge-stats").textContent = "输入关键词或问题，先跨工程查找逐字稿证据。";
    byId("search-count").textContent = "等待检索";
    clearAnswer();
    byId("knowledge-search").focus();
    return;
  }

  state.lastQuery = q;
  state.searchDirty = false;
  state.expandedProjects.clear();
  state.search = null;
  state.searchTerms = [];
  btn.disabled = true;
  btn.textContent = "检索中…";
  byId("knowledge-stats").textContent = "正在检索本地逐字稿…";
  byId("search-count").textContent = "检索中";
  host.replaceChildren(el("div", { class: "skel" }));
  clearAnswer("正在查找证据。检索完成前不会调用模型。");

  try {
    const data = await VS.search(q, 200, {
      projectId: byId("knowledge-project").value || undefined,
    });
    state.search = data;
    state.searchTerms = data.terms || [q];
    const capped = Number(data.total) >= 200 ? "（最多显示 200 句）" : "";
    byId("knowledge-stats").textContent =
      `找到 ${data.total} 句，来自 ${data.projects} 个工程${capped} · `
      + `${data.engine === "fts5" ? "FTS5 全文索引" : "短词 LIKE 回退"}`;
    renderSearchResults();
    clearAnswer();
  } catch (err) {
    state.search = null;
    byId("knowledge-stats").textContent = "检索失败";
    byId("search-count").textContent = "检索失败";
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "暂时无法检索" }),
      el("span", { class: "small muted", text: "请检查服务状态后再试。" }),
    ]));
    clearAnswer();
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = "查找原话";
    updateAskState();
  }
}

function renderCitations(answer, citations) {
  const host = el("div", { class: "ask-answer" });
  const citationMap = new Map(citations.map((c) => [c.evidence_id, c]));
  const parts = String(answer || "").split(/(\[E\d+\])/g);
  for (const part of parts) {
    const m = /^\[(E\d+)\]$/.exec(part);
    if (!m || !citationMap.has(m[1])) {
      host.append(document.createTextNode(part));
      continue;
    }
    const c = citationMap.get(m[1]);
    if (c.source_kind === "viking" || !c.project_id) {
      host.append(el("span", {
        class: "citation-marker",
        title: c.quote,
        text: `[${m[1]}]`,
      }));
    } else {
      host.append(el("a", {
        class: "citation-marker",
        href: jumpUrl(c),
        title: c.quote,
        text: `[${m[1]}]`,
      }));
    }
  }
  return host;
}

function citationCard(c) {
  const isViking = c.source_kind === "viking" || !c.project_id;
  const title = isViking
    ? `Viking 文档 · ${c.doc_name || c.project_name || "语义数据切片"}`
    : `《${c.project_name}》第 ${c.seq + 1} 句 · ${c.speaker} · ${fmtClock(c.start_ms)}`;
  const children = [
    el("span", { class: "tag auto", text: c.evidence_id }),
    el("div", {}, [
      el("div", { class: "small", text: title }),
      c.chunk_title ? el("div", { class: "xs muted", text: c.chunk_title }) : null,
      el("div", { class: "xs muted", text: "“" + c.quote + "”" }),
    ]),
  ].filter(Boolean);
  return isViking
    ? el("div", { class: "citation-card" }, children)
    : el("a", { class: "citation-card", href: jumpUrl(c) }, children);
}

function renderRetrieval(host, retrieval) {
  if (!host || !retrieval) return;
  const semantic = retrieval.semantic || {};
  const meta = {
    used: ["语义召回已使用", "ok"],
    disabled: ["语义召回已关闭", "auto"],
    not_configured: ["语义召回未配置", "failed"],
    degraded: ["语义召回降级，本次仅用本地证据", "failed"],
  }[semantic.status] || ["语义召回状态未知", ""];
  host.replaceChildren(...[
    el("span", { class: "tag", text: `本地证据 ${retrieval.local_count || 0} 条` }),
    el("span", {
      class: "tag " + meta[1],
      text: `${meta[0]} · ${retrieval.semantic_count || 0} 条`,
    }),
    semantic.error_code
      ? el("span", { class: "xs muted", text: `原因：${semantic.error_code}` })
      : null,
  ].filter(Boolean));
}

function applyKnowledgeConfig(cfg) {
  state.knowledgeConfig = cfg || null;
  const configured = !!cfg?.configured;
  const badge = byId("knowledge-connector-state");
  badge.classList.toggle("on", configured && cfg?.connection_status === "connected");
  if (!configured) {
    badge.textContent = "本地证据";
  } else if (cfg.connection_status === "connected") {
    badge.textContent = "语义增强已连接";
  } else if (cfg.connection_status === "auth_failed" || cfg.connection_status === "permission_denied") {
    badge.textContent = "语义增强异常";
  } else {
    badge.textContent = "语义增强已配置";
  }
  const failed = cfg && ["auth_failed", "permission_denied", "not_found"].includes(cfg.connection_status);
  byId("knowledge-connector-title").textContent = configured
    ? `语义增强 · ${cfg.collection_name || "已配置"}`
    : "本地检索与引用问答可用";
  byId("knowledge-connector-desc").textContent = !configured
    ? "不配置外部知识库，也能检索全部本地逐字稿并生成带引用回答。"
    : failed
      ? "外部语义增强连接异常，本次仍可只使用本地证据检索与回答。"
      : "本地证据为主；Viking 只补充语义召回，不会自动上传逐字稿。";
  byId("knowledge-config-link").textContent = configured
    ? "管理语义增强"
    : "配置语义增强";
}

async function loadKnowledgeConfig() {
  try {
    applyKnowledgeConfig(await VS.knowledgeConfig());
  } catch (err) {
    applyKnowledgeConfig(null);
    byId("knowledge-connector-title").textContent = "语义数据源状态读取失败";
    byId("knowledge-connector-desc").textContent = err.message || "请检查服务状态后重试";
  }
}

async function ask(confirmNow = false) {
  const question = byId("knowledge-search").value.trim();
  if (!question) {
    toast("请先输入问题", "error");
    byId("knowledge-search").focus();
    return;
  }
  const count = Number(state.search?.total) || 0;
  if (!count || state.searchDirty) {
    toast("请先检索原话，AI 只能基于本次证据回答", "error");
    byId("knowledge-search").focus();
    return;
  }

  if (!confirmNow) {
    const confirmCheck = el("input", {
      type: "checkbox",
      style: { marginRight: "6px" },
    });
    const body = el("div", {}, [
      el("p", {
        text: `将基于本次找到的 ${count} 句证据回答；配置 Viking 时会额外尝试语义召回，然后调用一次大模型归纳。`,
      }),
      el("p", {
        class: "small muted",
        text: "模型只能看到检索到的证据；每条结论必须附原文引用。引用无效时整次回答会被拒绝。未配置 Viking 也可以直接使用。",
      }),
      el("label", { class: "chip", style: { marginTop: "10px" } }, [
        confirmCheck,
        document.createTextNode("我确认会产生一次模型调用"),
      ]),
    ]);
    const d = dialog("确认 AI 回答", body, {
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
  updateAskState();
  host.replaceChildren(el("div", { class: "ask-loading" }, [
    el("div", { class: "progress" }, [el("i", { style: { width: "38%" } })]),
    el("span", {
      class: "small muted",
      text: `正在核对 ${count} 句证据并归纳…`,
    }),
  ]));

  try {
    const projectId = byId("knowledge-project").value;
    const data = await VS.askKnowledge({
      question,
      project_ids: projectId ? [projectId] : [],
      confirm: true,
    });
    if (data.refused) {
      const refused = el("div", { class: "ask-refused" }, [
        el("span", { class: "tag failed", text: "已拒答" }),
        el("p", { text: data.answer }),
        data.invalid?.length
          ? el("div", { class: "xs muted", text: "校验问题：" + data.invalid.join("；") })
          : null,
      ].filter(Boolean));
      const trace = el("div", { class: "semantic-trace" });
      renderRetrieval(trace, data.retrieval);
      host.replaceChildren(refused, trace);
      return;
    }
    const trace = el("div", { class: "semantic-trace" });
    host.replaceChildren(
      el("div", { class: "answer-context small muted", text: `基于 ${count} 句本地证据` }),
      renderCitations(data.answer, data.citations || []),
      el("div", { class: "citation-list" }, [
        el("div", { class: "small muted", style: { marginBottom: "6px" }, text: "引用来源" }),
        ...(data.citations || []).map(citationCard),
      ]),
      trace,
    );
    renderRetrieval(trace, data.retrieval);
  } catch (err) {
    host.replaceChildren(el("div", { class: "knowledge-inline-error" }, [
      el("strong", { text: "这次回答没有完成" }),
      el("span", { class: "small muted", text: "证据仍保留在左侧，可稍后再次点击回答。" }),
    ]));
    toastError(err);
  } finally {
    state.askLoading = false;
    updateAskState();
  }
}

function renderEntityDetail() {
  const host = byId("entity-detail");
  const e = state.selectedEntity;
  if (!e) {
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "点图谱节点或左侧实体" }),
      el("span", {
        class: "small muted",
        text: "会展开原句证据、关联对象与所在章节；点击原句可直接回到录音位置。",
      }),
    ]));
    return;
  }
  const graphNode = (state.graph.nodes || []).find((node) => node.id === e.id);
  host.replaceChildren(...[
    el("div", { class: "entity-detail-head" }, [
      el("span", { class: "tag", text: KIND_LABEL[e.kind] || e.kind }),
      el("h3", { text: e.name }),
      el("span", {
        class: "small muted",
        text: `${e.mention_count} 次出现 · ${e.project_count} 个工程`
          + (graphNode ? ` · ${graphNode.degree} 条关系` : ""),
      }),
    ]),
    graphNode?.project_names?.length
      ? el("div", {
          class: "entity-project-line",
          text: graphNode.project_names.slice(0, 4).join(" / "),
        })
      : null,
    el("div", { class: "entity-mentions" }, (e.mentions || []).map((m) => {
      const text = el("div", { class: "entity-mention-text" });
      appendHighlighted(text, m.text, [e.name]);
      return el("a", { class: "entity-mention", href: jumpUrl(m) }, [
        el("span", {
          class: "small muted",
          text: `《${m.project_name}》#${m.seq + 1} · ${fmtClock(m.start_ms)}`,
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
  const rows = state.entities.filter((e) =>
    (state.kind === "all" || e.kind === state.kind)
    && (!query || e.name.toLocaleLowerCase().includes(query))
  );
  if (!rows.length) {
    list.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", {
        class: "small muted",
        text: state.entityQuery || state.kind !== "all"
          ? "没有符合当前筛选条件的实体。"
          : "还没有实体索引。选择工程后会自动重建，或点右上角「重建索引」。",
      }),
    ]));
    return;
  }
  list.replaceChildren(...rows.map((e) => el("button", {
    class: "entity-row" + (state.selectedEntity?.id === e.id ? " active" : ""),
    type: "button",
    onclick: () => {
      state.selectedEntity = e;
      renderEntities();
      renderEntityDetail();
      renderCooccurrences();
      if (graphView) graphView.select(e.id);
    },
  }, [
    el("span", { class: "entity-kind " + e.kind, text: KIND_LABEL[e.kind] || e.kind }),
    el("span", { class: "entity-name", text: e.name }),
    el("span", { class: "mono xs muted", text: e.mention_count }),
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
        text: "点击一条连线，查看这两个实体为什么相关。",
      }),
    ]));
    return;
  }
  const names = edgeEndpoints(edge);
  const evidence = edge.evidence || {};
  const sourceText = edge.scope === "same_sentence"
    ? `${edge.sentence_count} 句原话中共同出现`
    : `${edge.chapter_count} 个章节中共同出现`;
  const evidenceBlock = evidence.utterance_id
    ? el("a", { class: "relation-evidence", href: jumpUrl(evidence) }, [
        el("span", { class: "tag ok", text: "原句证据" }),
        el("blockquote", { text: `“${evidence.text}”` }),
        el("span", {
          class: "small muted",
          text: `《${evidence.project_name}》#${evidence.seq + 1} · ${evidence.speaker} · ${fmtClock(evidence.start_ms)}`,
        }),
      ])
    : evidence.chapter_title
      ? el("div", { class: "relation-evidence" }, [
          el("span", { class: "tag warn", text: "章节依据" }),
          el("strong", { text: evidence.chapter_title }),
          el("span", {
            class: "small muted",
            text: `第 ${Number(evidence.chapter_idx || 0) + 1} 章 · ${fmtClock(evidence.start_ms)}–${fmtClock(evidence.end_ms)}`,
          }),
        ])
      : null;
  host.replaceChildren(...[
    el("div", { class: "relation-head" }, [
      el("span", { class: "tag", text: edge.label }),
      el("strong", { text: `${names.sourceName} ↔ ${names.targetName}` }),
      el("span", { class: "small muted", text: sourceText }),
    ]),
    (edge.projects || []).length
      ? el("div", { class: "xs muted", text: `工程：${edge.projects.join(" / ")}` })
      : null,
    evidenceBlock,
  ].filter(Boolean));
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
          ? "当前实体还没有可展示的关系。"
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
        el("span", { class: "muted", text: "↔" }),
        el("span", { text: names.targetName }),
        el("span", { class: "tag auto", text: edge.label }),
        el("span", { class: "spacer", style: { flex: "1" } }),
        el("span", { class: "mono xs muted", text: edge.strength + " 分" }),
      ]);
    }),
  );
}

async function loadEntities({ autoRebuild = true } = {}) {
  const pid = byId("knowledge-project").value || null;
  const host = byId("entity-list");
  host.replaceChildren(el("div", { class: "skel" }));
  try {
    let data = await VS.knowledgeEntities({ projectId: pid, limit: 200 });
    if (!data.items.length && autoRebuild && pid) {
      await VS.rebuildEntities(pid);
      data = await VS.knowledgeEntities({ projectId: pid, limit: 200 });
    }
    state.entities = data.items || [];
    state.selectedEntity = state.entities.find((e) => e.id === state.selectedEntity?.id)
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
  const pid = byId("knowledge-project").value || null;
  try {
    const graph = await VS.knowledgeGraph({ projectId: pid, limit: 80 });
    state.graph = graph || { nodes: [], edges: [], stats: {} };
    if (graphView) {
      graphView.render(state.graph);
      if (state.selectedEntity?.id) graphView.select(state.selectedEntity.id);
    }
    const stats = state.graph.stats || {};
    byId("graph-stats").textContent =
      `${stats.entities || 0} 实体 · ${stats.relations || 0} 关系 · ${stats.projects || 0} 工程`;
    renderCooccurrences();
    const selectedEdges = (state.graph.edges || []).filter((edge) =>
      !state.selectedEntity?.id
      || edge.source === state.selectedEntity.id
      || edge.target === state.selectedEntity.id
    );
    renderRelationship(selectedEdges[0] || null);
  } catch (err) {
    byId("graph-stats").textContent = "关系图加载失败";
    if (graphView) graphView.render({ nodes: [], edges: [] });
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
  const btn = byId("btn-rebuild-entities");
  btn.disabled = true;
  btn.textContent = "重建中…";
  try {
    const pid = byId("knowledge-project").value || null;
    const r = await VS.rebuildEntities(pid);
    toast(
      `已重建 ${r.projects} 个工程 · ${r.entities} 个实体 · ${r.mentions} 条证据`,
      "ok",
      4200,
    );
    state.graphLoaded = true;
    await loadEntities({ autoRebuild: false });
    await loadGraph();
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = "重建索引";
  }
}

async function onScopeChange() {
  state.selectedEntity = null;
  state.graphLoaded = false;
  if (state.view === "graph") {
    await ensureGraphData();
  } else {
    byId("graph-stats").textContent = "打开图谱后加载";
  }
  if (byId("knowledge-search").value.trim()) await runSearch();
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

async function main() {
  initChrome();
  await loadKnowledgeConfig();
  try {
    await loadProjects();
  } catch (err) {
    toastError(err);
    return;
  }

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
    onEdgeSelect: (edge) => {
      renderRelationship(edge);
    },
  });

  wireTabs();
  byId("knowledge-query-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runSearch();
  });
  byId("knowledge-search").addEventListener("input", () => {
    const dirty = !!state.search
      && byId("knowledge-search").value.trim() !== state.lastQuery;
    if (dirty !== state.searchDirty) {
      state.searchDirty = dirty;
      updateAskState();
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
  byId("btn-jump-ask").addEventListener("click", () => {
    byId("ask").scrollIntoView({ behavior: "smooth", block: "start" });
    requestAnimationFrame(() => byId("btn-ask").focus());
  });
  byId("btn-rebuild-entities").addEventListener("click", rebuildEntities);
  byId("graph-zoom-in").addEventListener("click", () => graphView.zoom(1.18));
  byId("graph-zoom-out").addEventListener("click", () => graphView.zoom(0.84));
  byId("graph-reset").addEventListener("click", () => graphView.reset());

  state.search = null;
  updateAskState();
  const initialQuery = qs("q") || qs("ask");
  const graphHash = location.hash === "#graph";
  const wantsGraph = !initialQuery && (qs("view") === "graph" || graphHash);
  setView(wantsGraph ? "graph" : "search", {
    updateUrl: false,
    skipGraphLoad: true,
  });
  if (wantsGraph) await ensureGraphData();
  if (initialQuery) {
    byId("knowledge-search").value = initialQuery;
    await runSearch();
    byId("knowledge-search").focus();
  }
}

main();
