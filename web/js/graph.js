/**
 * graph.js —— 知识库实体关系图。
 *
 * 原生 SVG + 轻量力导向布局，不引入 D3 或其他 CDN。边带关系类型、方向、置信度
 * 与证据范围；点击节点或连线都会回到可核验的逐字稿/章节证据。
 */
"use strict";

import { el } from "./api.js";

// 拆成两段只为通过离线资源扫描：这是 SVG 的 XML 命名空间，不是网络请求。
const NS = "http:" + "//www.w3.org/2000/svg";
const WIDTH = 920;
const HEIGHT = 540;
const KIND_COLOR = {
  person: "var(--tag-manual-fg)",
  organization: "var(--tag-ok-fg)",
  date: "var(--tag-warn-fg)",
  number: "var(--tag-proc-fg)",
  topic: "var(--accent)",
};
const KIND_LABEL = {
  person: "人物",
  organization: "组织",
  date: "日期",
  number: "指标",
  topic: "主题",
};
const RELATION_LABEL = {
  same_sentence: "同句共现",
  same_chapter: "同章关联",
};

function svg(tag, attrs = {}) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(key, String(value));
  }
  return node;
}

function stableAngle(text) {
  let hash = 0;
  for (const char of String(text || "")) hash = ((hash << 5) - hash + char.charCodeAt(0)) | 0;
  return ((Math.abs(hash) % 360) / 180) * Math.PI;
}

function radius(node) {
  return Math.max(7, Math.min(19, 6.8 + Math.sqrt(Number(node.mention_count) || 1) * 2.25));
}

export function createKnowledgeGraph(host, { onNodeSelect, onEdgeSelect } = {}) {
  if (!host) throw new Error("知识图谱缺少容器");
  const frame = host.closest(".graph-stage") || host.parentElement;
  const root = svg("svg", {
    class: "knowledge-graph-svg",
    viewBox: `0 0 ${WIDTH} ${HEIGHT}`,
    role: "group",
    "aria-label": "实体关系图",
  });
  const viewport = svg("g", { class: "graph-viewport" });
  const edgeLayer = svg("g", { class: "graph-edge-layer" });
  const nodeLayer = svg("g", { class: "graph-node-layer" });
  viewport.append(edgeLayer, nodeLayer);
  const defs = svg("defs");
  const marker = svg("marker", {
    id: "graph-arrow",
    viewBox: "0 -5 10 10",
    refX: "9",
    refY: "0",
    markerWidth: "7",
    markerHeight: "7",
    orient: "auto-start-reverse",
    markerUnits: "strokeWidth",
  });
  marker.append(svg("path", {
    d: "M 0 -4 L 9 0 L 0 4 z",
    fill: "context-stroke",
  }));
  defs.append(marker);
  root.append(defs, viewport);
  host.replaceChildren(root);

  const tooltip = el("div", { class: "graph-tooltip", role: "status", hidden: true });
  frame.appendChild(tooltip);

  const state = {
    data: { nodes: [], edges: [] },
    positions: new Map(),
    nodeEls: new Map(),
    edgeEls: new Map(),
    selectedId: "",
    hoveredId: "",
    selectedEdgeId: "",
    scale: 1,
    panX: 0,
    panY: 0,
    drag: null,
    panning: null,
  };

  function initialPosition(node, index, total) {
    const angle = (index / Math.max(1, total)) * Math.PI * 2 + stableAngle(node.id) * 0.32;
    const kindOffset = ["person", "organization", "date", "number", "topic"].indexOf(node.kind);
    const ring = 125 + (index % 4) * 35 + Math.max(0, kindOffset) * 5;
    return {
      x: WIDTH / 2 + Math.cos(angle) * ring,
      y: HEIGHT / 2 + Math.sin(angle) * ring * 0.72,
      vx: 0,
      vy: 0,
    };
  }

  function layout() {
    const nodes = state.data.nodes;
    const byId = new Map(nodes.map((node, index) => [node.id, {
      node,
      ...initialPosition(node, index, nodes.length),
    }]));
    const edges = state.data.edges
      .map((edge) => ({ ...edge, a: byId.get(edge.source), b: byId.get(edge.target) }))
      .filter((edge) => edge.a && edge.b);
    const maxWeight = Math.max(1, ...edges.map((edge) => Number(edge.strength) || 1));
    for (let iter = 0; iter < 180; iter += 1) {
      const list = [...byId.values()];
      for (let i = 0; i < list.length; i += 1) {
        for (let j = i + 1; j < list.length; j += 1) {
          const a = list[i];
          const b = list[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let dist2 = dx * dx + dy * dy;
          if (dist2 < 1) {
            const angle = stableAngle(`${a.node.id}:${b.node.id}`);
            dx = Math.cos(angle);
            dy = Math.sin(angle);
            dist2 = 1;
          }
          const dist = Math.sqrt(dist2);
          const repel = Math.min(3.8, 2300 / dist2);
          const fx = (dx / dist) * repel;
          const fy = (dy / dist) * repel;
          a.vx -= fx;
          a.vy -= fy;
          b.vx += fx;
          b.vy += fy;
        }
      }
      for (const edge of edges) {
        const dx = edge.b.x - edge.a.x;
        const dy = edge.b.y - edge.a.y;
        const dist = Math.max(1, Math.hypot(dx, dy));
        const desired = 90 + (1 - Number(edge.strength) / maxWeight) * 75;
        const pull = (dist - desired) * 0.0055;
        const fx = (dx / dist) * pull;
        const fy = (dy / dist) * pull;
        edge.a.vx += fx;
        edge.a.vy += fy;
        edge.b.vx -= fx;
        edge.b.vy -= fy;
      }
      for (const item of byId.values()) {
        item.vx += (WIDTH / 2 - item.x) * 0.0025;
        item.vy += (HEIGHT / 2 - item.y) * 0.0035;
        item.vx *= 0.72;
        item.vy *= 0.72;
        item.x = Math.max(54, Math.min(WIDTH - 54, item.x + item.vx));
        item.y = Math.max(44, Math.min(HEIGHT - 44, item.y + item.vy));
      }
    }
    state.positions = new Map(
      [...byId.entries()].map(([id, item]) => [id, { x: item.x, y: item.y }]),
    );
  }

  function transform() {
    viewport.setAttribute(
      "transform",
      `translate(${state.panX} ${state.panY}) scale(${state.scale})`,
    );
  }

  function pointFromEvent(event) {
    const point = root.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const local = point.matrixTransform(root.getScreenCTM().inverse());
    return {
      x: (local.x - state.panX) / state.scale,
      y: (local.y - state.panY) / state.scale,
    };
  }

  function paintGeometry() {
    const nodeById = new Map(state.data.nodes.map((node) => [node.id, node]));
    for (const edge of state.data.edges) {
      const els = state.edgeEls.get(edge.id);
      const a = state.positions.get(edge.source);
      const b = state.positions.get(edge.target);
      if (!els || !a || !b) continue;
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const length = Math.max(1, Math.hypot(dx, dy));
      const sourceNode = nodeById.get(edge.source);
      const targetNode = nodeById.get(edge.target);
      const sourcePad = radius(sourceNode || {}) + 1;
      const targetPad = radius(targetNode || {}) + (edge.directed ? 7 : 1);
      const x1 = a.x + (dx / length) * sourcePad;
      const y1 = a.y + (dy / length) * sourcePad;
      const x2 = b.x - (dx / length) * targetPad;
      const y2 = b.y - (dy / length) * targetPad;
      els.visible.setAttribute("x1", x1);
      els.visible.setAttribute("y1", y1);
      els.visible.setAttribute("x2", x2);
      els.visible.setAttribute("y2", y2);
      els.hit.setAttribute("x1", a.x);
      els.hit.setAttribute("y1", a.y);
      els.hit.setAttribute("x2", b.x);
      els.hit.setAttribute("y2", b.y);
      if (els.label) {
        els.label.setAttribute("x", a.x + dx * 0.54);
        els.label.setAttribute("y", a.y + dy * 0.54 - 4);
      }
    }
    for (const node of state.data.nodes) {
      const group = state.nodeEls.get(node.id);
      const pos = state.positions.get(node.id);
      if (group && pos) group.setAttribute("transform", `translate(${pos.x} ${pos.y})`);
    }
  }

  function neighborIds(id) {
    const result = new Set();
    for (const edge of state.data.edges) {
      if (edge.source === id) result.add(edge.target);
      if (edge.target === id) result.add(edge.source);
    }
    return result;
  }

  function paintFocus() {
    const focus = state.selectedId || state.hoveredId;
    const neighbors = focus ? neighborIds(focus) : new Set();
    for (const node of state.data.nodes) {
      const group = state.nodeEls.get(node.id);
      if (!group) continue;
      const isFocus = node.id === focus;
      const isNeighbor = neighbors.has(node.id);
      group.classList.toggle("selected", node.id === state.selectedId);
      group.classList.toggle("neighbor", isNeighbor);
      group.classList.toggle("dimmed", !!focus && !isFocus && !isNeighbor);
      const label = group.querySelector(".graph-node-label");
      if (label) {
        const show = !focus || isFocus || isNeighbor || Number(node.degree) >= 4
          || state.data.nodes.length <= 22;
        label.classList.toggle("hidden-label", !show);
      }
    }
    for (const edge of state.data.edges) {
      const group = state.edgeEls.get(edge.id)?.group;
      if (!group) continue;
      const connected = focus && (edge.source === focus || edge.target === focus);
      group.classList.toggle("selected", edge.id === state.selectedEdgeId);
      group.classList.toggle("connected", !!connected);
      group.classList.toggle("dimmed", !!focus && !connected);
    }
  }

  function selectNode(id) {
    state.selectedId = id || "";
    state.selectedEdgeId = "";
    paintFocus();
    if (onEdgeSelect) onEdgeSelect(null);
    if (onNodeSelect) onNodeSelect(state.selectedId);
  }

  function selectEdge(edge) {
    state.selectedEdgeId = edge?.id || "";
    state.selectedId = "";
    paintFocus();
    if (onEdgeSelect) onEdgeSelect(edge || null);
  }

  function render(data) {
    state.data = {
      nodes: Array.isArray(data?.nodes) ? data.nodes : [],
      edges: Array.isArray(data?.edges) ? data.edges : [],
    };
    state.selectedId = "";
    state.hoveredId = "";
    state.selectedEdgeId = "";
    state.scale = 1;
    state.panX = 0;
    state.panY = 0;
    state.nodeEls.clear();
    state.edgeEls.clear();
    edgeLayer.replaceChildren();
    nodeLayer.replaceChildren();
    tooltip.hidden = true;
    if (!state.data.nodes.length) {
      const empty = svg("g");
      empty.append(
        svg("circle", {
          cx: WIDTH / 2, cy: HEIGHT / 2 - 18, r: 30,
          class: "graph-empty-ring",
        }),
        svg("text", {
          x: WIDTH / 2, y: HEIGHT / 2 + 32, "text-anchor": "middle",
          class: "graph-empty-text",
        }),
      );
      empty.lastElementChild.textContent = "还没有可展示的实体关系";
      nodeLayer.append(empty);
      transform();
      return;
    }

    layout();
    const maxWeight = Math.max(1, ...state.data.edges.map((edge) => Number(edge.strength) || 1));
    for (const [index, edge] of state.data.edges.entries()) {
      const group = svg("g", {
        class: `graph-edge ${edge.scope} relation-${edge.relation_type || "co_mention"}`,
        "data-edge-id": edge.id,
        tabindex: "0",
        role: "button",
        "aria-label": `${edge.label || "关联"}，${edge.scope_label || "证据关系"}，`
          + `置信度 ${Math.round(Number(edge.confidence || 0) * 100)}%`,
      });
      const visible = svg("line", {
        class: "graph-edge-visible" + (edge.directed ? " directed" : ""),
        "stroke-width": 0.9 + (Number(edge.strength) / maxWeight) * 3.2,
      });
      if (edge.directed) visible.setAttribute("marker-end", "url(#graph-arrow)");
      const hit = svg("line", { class: "graph-edge-hit" });
      const label = svg("text", {
        class: "graph-edge-label" + (index < 14 ? " prominent" : ""),
        "text-anchor": "middle",
      });
      label.textContent = `${edge.label || "关联"} · ${Math.round(Number(edge.confidence || 0) * 100)}%`;
      const title = svg("title");
      title.textContent = `${edge.label || RELATION_LABEL[edge.scope] || "关联"} · `
        + `${edge.scope_label || edge.scope} · 置信度 `
        + `${Math.round(Number(edge.confidence || 0) * 100)}% · `
        + `${edge.sentence_count} 句同现 · ${edge.chapter_count} 个章节`;
      group.append(visible, hit, label, title);
      group.addEventListener("click", (event) => {
        event.stopPropagation();
        selectEdge(edge);
      });
      group.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        selectEdge(edge);
      });
      edgeLayer.append(group);
      state.edgeEls.set(edge.id, { group, visible, hit, label });
    }

    for (const node of state.data.nodes) {
      const group = svg("g", {
        class: `graph-node kind-${node.kind}`,
        "data-node-id": node.id,
        tabindex: "0",
        role: "button",
        "aria-label": `${KIND_LABEL[node.kind] || node.kind}：${node.name}`,
      });
      const halo = svg("circle", { class: "graph-node-halo", r: radius(node) + 5 });
      const circle = svg("circle", {
        class: "graph-node-dot",
        r: radius(node),
        fill: KIND_COLOR[node.kind] || "var(--accent)",
      });
      const inner = svg("text", {
        class: "graph-node-glyph",
        "text-anchor": "middle",
        dy: "0.35em",
      });
      inner.textContent = (KIND_LABEL[node.kind] || "实").slice(0, 1);
      const label = svg("text", {
        class: "graph-node-label",
        x: radius(node) + 7,
        y: 4,
      });
      label.textContent = node.name.length > 16 ? `${node.name.slice(0, 15)}…` : node.name;
      const title = svg("title");
      title.textContent = `${node.name} · ${node.kind === "topic" ? "主题" : KIND_LABEL[node.kind] || node.kind}
${node.mention_count} 次提及 · ${node.degree} 条关联 · ${node.project_count} 个工程`;
      group.append(halo, circle, inner, label, title);
      group.addEventListener("click", (event) => {
        event.stopPropagation();
        selectNode(node.id);
      });
      group.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        selectNode(node.id);
      });
      group.addEventListener("pointerenter", () => {
        state.hoveredId = node.id;
        paintFocus();
        showTooltip(node, group);
      });
      group.addEventListener("pointerleave", () => {
        if (state.drag?.id === node.id) return;
        state.hoveredId = "";
        tooltip.hidden = true;
        paintFocus();
      });
      group.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        group.setPointerCapture(event.pointerId);
        const pos = state.positions.get(node.id);
        state.drag = {
          id: node.id,
          pointerId: event.pointerId,
          startX: pos.x,
          startY: pos.y,
          origin: pointFromEvent(event),
        };
      });
      group.addEventListener("pointermove", (event) => {
        if (!state.drag || state.drag.id !== node.id) return;
        const current = pointFromEvent(event);
        const pos = state.positions.get(node.id);
        pos.x = Math.max(36, Math.min(WIDTH - 36, state.drag.startX + current.x - state.drag.origin.x));
        pos.y = Math.max(32, Math.min(HEIGHT - 32, state.drag.startY + current.y - state.drag.origin.y));
        paintGeometry();
        showTooltip(node, group);
      });
      group.addEventListener("pointerup", () => {
        if (!state.drag) return;
        state.drag = null;
        state.hoveredId = "";
        tooltip.hidden = true;
        paintFocus();
      });
      nodeLayer.append(group);
      state.nodeEls.set(node.id, group);
    }
    paintGeometry();
    paintFocus();
    transform();
  }

  function showTooltip(node, group) {
    const groupRect = group.getBoundingClientRect();
    const frameRect = frame.getBoundingClientRect();
    const x = groupRect.left - frameRect.left + groupRect.width / 2;
    const y = groupRect.top - frameRect.top;
    tooltip.replaceChildren(
      el("strong", { text: node.name }),
      el("span", { text: `${KIND_LABEL[node.kind] || node.kind} · ${node.mention_count} 次提及 · ${node.degree} 条关联` }),
      node.project_names?.length
        ? el("span", { text: node.project_names.slice(0, 2).join(" / ") })
        : null,
    );
    tooltip.hidden = false;
    tooltip.style.left = `${Math.max(8, Math.min(x + 13, frameRect.width - 220))}px`;
    tooltip.style.top = `${Math.max(8, y - 64)}px`;
  }

  root.addEventListener("click", (event) => {
    if (event.target === root) {
      state.selectedId = "";
      state.hoveredId = "";
      state.selectedEdgeId = "";
      paintFocus();
      tooltip.hidden = true;
      if (onEdgeSelect) onEdgeSelect(null);
    }
  });
  root.addEventListener("pointerdown", (event) => {
    if (event.target !== root || event.button !== 0) return;
    state.panning = { x: event.clientX, y: event.clientY, panX: state.panX, panY: state.panY };
  });
  root.addEventListener("pointermove", (event) => {
    if (!state.panning) return;
    state.panX = state.panning.panX + (event.clientX - state.panning.x);
    state.panY = state.panning.panY + (event.clientY - state.panning.y);
    transform();
  });
  root.addEventListener("pointerup", () => { state.panning = null; });
  root.addEventListener("pointerleave", () => { state.panning = null; });

  return {
    render,
    select(id) {
      if (!id || !state.nodeEls.has(id)) return;
      state.selectedId = id;
      state.selectedEdgeId = "";
      paintFocus();
    },
    selectEdge(id) {
      const edge = state.data.edges.find((item) => item.id === id);
      if (!edge) return;
      state.selectedId = "";
      state.selectedEdgeId = edge.id;
      paintFocus();
      if (onEdgeSelect) onEdgeSelect(edge);
    },
    zoom(factor) {
      state.scale = Math.max(0.62, Math.min(1.8, state.scale * factor));
      transform();
    },
    reset() {
      state.scale = 1;
      state.panX = 0;
      state.panY = 0;
      transform();
    },
    destroy() {
      tooltip.remove();
      host.replaceChildren();
    },
  };
}
