/** 知识库页：跨工程检索、带引用问答、实体与共现。 */
"use strict";

import { VS, dialog, el, fmtClock, initChrome, toast, toastError } from "./api.js";

const byId = (id) => document.getElementById(id);
const KIND_LABEL = {
  person: "人物",
  organization: "组织",
  date: "日期",
  number: "数字/指标",
  topic: "主题",
};
const state = {
  projects: [],
  entities: [],
  kind: "all",
  selectedEntity: null,
  searchTerms: [],
  knowledgeConfig: null,
};

function projectName(pid) {
  const p = state.projects.find((item) => item.id === pid);
  return p ? p.name : pid;
}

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

async function loadProjects() {
  const data = await VS.listProjects({ limit: 500 });
  state.projects = data.items || [];
  const sel = byId("knowledge-project");
  for (const p of state.projects) {
    sel.appendChild(el("option", { value: p.id, text: p.name }));
  }
}

async function runSearch() {
  const q = byId("knowledge-search").value.trim();
  const host = byId("search-results");
  if (!q) {
    state.searchTerms = [];
    host.replaceChildren();
    byId("knowledge-stats").textContent = "输入关键词，跨所有工程查找逐字稿证据。";
    return;
  }
  byId("knowledge-stats").textContent = "正在检索…";
  host.replaceChildren(el("div", { class: "skel" }));
  try {
    const data = await VS.search(q, 200, {
      projectId: byId("knowledge-project").value || undefined,
    });
    state.searchTerms = data.terms || [q];
    byId("knowledge-stats").textContent =
      `找到 ${data.total} 句，来自 ${data.projects} 个工程 · ${data.engine === "fts5" ? "FTS5 全文索引" : "短词 LIKE 回退"}`;
    if (!data.items.length) {
      host.replaceChildren(el("div", { class: "knowledge-empty" }, [
        el("strong", { text: "没有找到匹配的逐字稿" }),
        el("span", { class: "small muted", text: "试试更短的词，或切换到全部工程。" }),
      ]));
      return;
    }
    host.replaceChildren(...data.items.map((group) => el("section", {
      class: "search-project-group",
    }, [
      el("div", { class: "search-project-head" }, [
        el("strong", { text: group.project_name }),
        el("span", { class: "small muted", text: group.hits.length + " 句命中" }),
      ]),
      ...group.hits.map((hit) => {
        const text = el("div", { class: "search-hit-text" });
        appendHighlighted(text, hit.text, state.searchTerms);
        return el("a", {
          class: "search-hit",
          href: jumpUrl({ ...hit, project_id: group.project_id, utterance_id: hit.id }),
        }, [
          el("span", { class: "mono xs muted", text: "#" + (Number(hit.seq) + 1) }),
          text,
          el("span", { class: "search-hit-meta", text: fmtClock(hit.start_ms) + " · " + hit.speaker }),
        ]);
      }),
    ])));
  } catch (err) {
    byId("knowledge-stats").textContent = "检索失败";
    host.replaceChildren();
    toastError(err);
  }
}

function renderCitations(answer, citations) {
  const host = el("div", { class: "ask-answer" });
  const byIdMap = new Map(citations.map((c) => [c.evidence_id, c]));
  const parts = String(answer || "").split(/(\[E\d+\])/g);
  for (const part of parts) {
    const m = /^\[(E\d+)\]$/.exec(part);
    if (!m || !byIdMap.has(m[1])) {
      host.append(document.createTextNode(part));
      continue;
    }
    const c = byIdMap.get(m[1]);
    if (c.source_kind === "viking" || !c.project_id) {
      host.append(el("span", {
        class: "citation-marker", title: c.quote, text: `[${m[1]}]`,
      }));
    } else {
      host.append(el("a", {
        class: "citation-marker", href: jumpUrl(c), title: c.quote, text: `[${m[1]}]`,
      }));
    }
  }
  return host;
}

function citationCard(c) {
  const isViking = c.source_kind === "viking" || !c.project_id;
  const title = isViking
    ? `Viking 文档 · ${c.doc_name || c.project_name || "知识库切片"}`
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
  host.replaceChildren(
    el("span", { class: "tag", text: `本地证据 ${retrieval.local_count || 0} 条` }),
    el("span", { class: "tag " + meta[1], text: `${meta[0]} · ${retrieval.semantic_count || 0} 条` }),
    semantic.error_code
      ? el("span", { class: "xs muted", text: `原因：${semantic.error_code}` })
      : null,
  );
}

function applyKnowledgeConfig(cfg) {
  state.knowledgeConfig = cfg || null;
  const configured = !!cfg?.configured;
  const gate = byId("knowledge-ask-gate");
  // 本地 FTS5、实体和引用问答不依赖 Viking；未配置只表示“少一层可选语义召回”，
  // 不能把整个问答区灰掉，否则用户会误以为必须先有一个外部知识库才能使用。
  gate.classList.remove("locked");
  const badge = byId("knowledge-connector-state");
  badge.classList.toggle("on", configured);
  if (!configured) {
    badge.textContent = "仅本地知识";
  } else if (cfg.connection_status === "connected") {
    badge.textContent = "Viking 已连接";
  } else if (cfg.connection_status === "auth_failed" || cfg.connection_status === "permission_denied") {
    badge.textContent = "Viking 连接异常";
  } else {
    badge.textContent = "Viking 已配置";
  }
  byId("knowledge-connector-title").textContent = configured
    ? `语义增强 · ${cfg.collection_name || "知识库"}`
    : "本地检索与引用问答已可用";
  byId("knowledge-connector-desc").textContent = configured
    ? "Viking 只补充语义召回，不会自动上传本机逐字稿；回答仍要回到本地原文或知识库切片做引用校验。"
    : "Viking 是可选增强项，不配置也能使用本地全文检索、实体和引用问答；它不会自动上传逐字稿。";
  byId("knowledge-config-link").textContent = configured
    ? "管理语义增强 →"
    : "配置 Viking 语义增强（可选）→";
}

async function loadKnowledgeConfig() {
  try {
    applyKnowledgeConfig(await VS.knowledgeConfig());
  } catch (err) {
    applyKnowledgeConfig(null);
    byId("knowledge-connector-title").textContent = "知识库连接状态读取失败";
    byId("knowledge-connector-desc").textContent = err.message || "请检查服务状态后重试";
  }
}

async function ask(confirmNow = false) {
  const question = byId("ask-input").value.trim();
  if (!question) { toast("请先输入问题", "error"); byId("ask-input").focus(); return; }
  const projectId = byId("knowledge-project").value;
  if (!confirmNow) {
    const confirmCheck = el("input", {
      type: "checkbox", style: { marginRight: "6px" },
    });
    const body = el("div", {}, [
      el("p", { text: "引用问答会先检索本地逐字稿；配置 Viking 时会额外尝试语义召回，然后调用一次大模型归纳。" }),
      el("p", { class: "small muted",
        text: "模型只能看到检索到的证据；每条结论必须附原文引用。引用无效时整次回答会被拒绝。未配置 Viking 也可以直接使用。" }),
      el("label", { class: "chip", style: { marginTop: "10px" } }, [
        confirmCheck,
        document.createTextNode("我确认会产生一次模型调用"),
      ]),
    ]);
    const d = dialog("确认引用问答", body, {
      footer: [
        el("button", { class: "btn ghost", text: "取消", onclick: () => d.close() }),
        el("button", { class: "btn primary", text: "开始回答", onclick: async () => {
          if (!confirmCheck.checked) { toast("请先勾选确认", "error"); return; }
          d.close();
          await ask(true);
        } }),
      ],
    });
    return;
  }
  const host = byId("ask-result");
  const btn = byId("btn-ask");
  btn.disabled = true;
  host.replaceChildren(el("div", { class: "ask-loading" }, [
    el("div", { class: "progress" }, [el("i", { style: { width: "38%" } })]),
    el("span", { class: "small muted", text: "正在检索证据并归纳…" }),
  ]));
  try {
    const data = await VS.askKnowledge({
      question,
      project_ids: projectId ? [projectId] : [],
      confirm: true,
    });
    if (data.refused) {
      host.replaceChildren(el("div", { class: "ask-refused" }, [
        el("span", { class: "tag failed", text: "已拒答" }),
        el("p", { text: data.answer }),
        data.invalid?.length ? el("div", { class: "xs muted", text: "校验问题：" + data.invalid.join("；") }) : null,
      ]));
      const trace = el("div", { class: "semantic-trace" });
      renderRetrieval(trace, data.retrieval);
      host.appendChild(trace);
      return;
    }
    const trace = el("div", { class: "semantic-trace" });
    host.replaceChildren(
      renderCitations(data.answer, data.citations || []),
      el("div", { class: "citation-list" }, [
        el("div", { class: "small muted", style: { marginBottom: "6px" }, text: "引用来源" }),
        ...(data.citations || []).map(citationCard),
      ]),
      trace,
    );
    renderRetrieval(trace, data.retrieval);
  } catch (err) {
    host.replaceChildren();
    toastError(err);
  } finally {
    btn.disabled = false;
  }
}

function renderEntityDetail() {
  const host = byId("entity-detail");
  const e = state.selectedEntity;
  if (!e) {
    host.replaceChildren(el("div", { class: "knowledge-empty" }, [
      el("strong", { text: "点一个实体查看证据" }),
      el("span", { class: "small muted", text: "证据会保留工程、句号与时间点，可一键回到原声。" }),
    ]));
    return;
  }
  host.replaceChildren(
    el("div", { class: "entity-detail-head" }, [
      el("span", { class: "tag", text: KIND_LABEL[e.kind] || e.kind }),
      el("h3", { text: e.name }),
      el("span", { class: "small muted", text: `${e.mention_count} 次出现 · ${e.project_count} 个工程` }),
    ]),
    el("div", { class: "entity-mentions" }, (e.mentions || []).map((m) => {
      const text = el("div", { class: "entity-mention-text" });
      appendHighlighted(text, m.text, [e.name]);
      return el("a", { class: "entity-mention", href: jumpUrl(m) }, [
        el("span", { class: "small muted", text: `《${m.project_name}》#${m.seq + 1} · ${fmtClock(m.start_ms)}` }),
        text,
      ]);
    })),
  );
}

function renderEntities() {
  const list = byId("entity-list");
  const filters = byId("entity-filters");
  const kinds = ["all", "person", "organization", "date", "number", "topic"];
  filters.replaceChildren(...kinds.map((kind) => el("button", {
    class: "chip" + (state.kind === kind ? " active" : ""),
    type: "button",
    text: kind === "all" ? "全部" : KIND_LABEL[kind],
    onclick: () => { state.kind = kind; renderEntities(); },
  })));
  const rows = state.entities.filter((e) => state.kind === "all" || e.kind === state.kind);
  if (!rows.length) {
    list.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", { class: "small muted", text: "还没有实体索引。选择工程后会自动重建，或点右上角「重建索引」。" }),
    ]));
    return;
  }
  list.replaceChildren(...rows.map((e) => el("button", {
    class: "entity-row" + (state.selectedEntity?.id === e.id ? " active" : ""),
    type: "button",
    onclick: () => { state.selectedEntity = e; renderEntities(); renderEntityDetail(); },
  }, [
    el("span", { class: "entity-kind " + e.kind, text: KIND_LABEL[e.kind] || e.kind }),
    el("span", { class: "entity-name", text: e.name }),
    el("span", { class: "mono xs muted", text: e.mention_count }),
  ])));
}

function renderCooccurrences(rows) {
  const host = byId("cooccurrence-list");
  if (!rows?.length) {
    host.replaceChildren(el("div", { class: "knowledge-empty compact" }, [
      el("span", { class: "small muted", text: "同一句里暂未发现实体共现。" }),
    ]));
    return;
  }
  host.replaceChildren(
    el("div", { class: "small muted", style: { marginBottom: "8px" }, text: "同一句共现最多" }),
    ...rows.map((r) => el("div", { class: "cooccurrence-row" }, [
      el("span", { text: r.a_name }),
      el("span", { class: "muted", text: "↔" }),
      el("span", { text: r.b_name }),
      el("span", { class: "spacer", style: { flex: "1" } }),
      el("span", { class: "mono xs muted", text: r.count + " 次" }),
    ])),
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
      || state.entities[0] || null;
    renderEntities();
    renderEntityDetail();
    renderCooccurrences(data.cooccurrences || []);
  } catch (err) {
    host.replaceChildren(el("div", { class: "small muted", text: "实体索引暂不可用。" }));
    toastError(err);
  }
}

async function rebuildEntities() {
  const btn = byId("btn-rebuild-entities");
  btn.disabled = true;
  try {
    const pid = byId("knowledge-project").value || null;
    const r = await VS.rebuildEntities(pid);
    toast(`已重建 ${r.projects} 个工程 · ${r.entities} 个实体 · ${r.mentions} 条证据`, "ok", 4200);
    await loadEntities({ autoRebuild: false });
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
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
  byId("btn-knowledge-search").addEventListener("click", runSearch);
  byId("knowledge-search").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
  });
  byId("knowledge-project").addEventListener("change", () => {
    state.selectedEntity = null;
    loadEntities();
    if (byId("knowledge-search").value.trim()) runSearch();
  });
  byId("btn-ask").addEventListener("click", () => ask(false));
  byId("ask-input").addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") ask(false);
  });
  byId("btn-rebuild-entities").addEventListener("click", rebuildEntities);
  await loadEntities();
}

main();
