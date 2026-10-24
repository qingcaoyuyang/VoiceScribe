/**
 * commandpalette.js —— 全站命令面板（Cmd/Ctrl+K）。
 *
 * 只复用现有同源 API 与页面能力，不引入第三方组件。设计目标不是“多一个搜索框”，
 * 而是把分散在页面里的高频动作收成一个键盘入口：跳页、找工程、找人、搜逐字稿、
 * 打开任务坞、切换主题。输入框始终保留原生编辑语义，方向键只在列表层接管。
 */
"use strict";

import { VS, dialog, el, toastError } from "./api.js";

const MAX_RESULTS = 28;
let mounted = false;

function normalize(text) {
  return String(text || "").trim().toLocaleLowerCase();
}

function includesQuery(command, query) {
  if (!query) return true;
  const haystack = [
    command.label,
    command.detail,
    command.group,
    ...(command.keywords || []),
  ].join(" ").toLocaleLowerCase();
  return haystack.includes(query);
}

function kbd(text) {
  return el("kbd", { class: "cmdk-key", text });
}

function pageCommands() {
  const current = location.pathname.replace(/\/+$/, "") || "/";
  return [
    {
      group: "页面",
      label: "工程列表",
      detail: "回到所有会议工程",
      icon: "▦",
      keywords: ["首页", "项目", "工程"],
      run: () => { location.href = "/"; },
    },
    {
      group: "页面",
      label: "实时录制",
      detail: "打开麦克风采集并保存为会议工程",
      icon: "●",
      keywords: ["录音", "麦克风", "会议", "录制"],
      run: () => { location.href = "/record.html"; },
    },
    {
      group: "页面",
      label: "声纹库与人物画像",
      detail: "管理人物、样本与跨工程画像",
      icon: "人",
      keywords: ["说话人", "声纹", "画像"],
      run: () => { location.href = "/speakers.html"; },
    },
    {
      group: "页面",
      label: "会议知识",
      detail: "跨工程查原话、AI 引用问答与关系图谱",
      icon: "证",
      keywords: ["搜索", "问答", "图谱", "实体"],
      run: () => { location.href = "/knowledge.html"; },
    },
    {
      group: "页面",
      label: "设置",
      detail: "模型、声纹、知识库连接与费用",
      icon: "⚙",
      keywords: ["配置", "Provider", "Viking"],
      run: () => { location.href = "/settings.html"; },
    },
  ].filter((item) => !(current === "/knowledge.html" && item.label === "会议知识"));
}

function staticActions() {
  const actions = [
    {
      group: "操作",
      label: "打开后台任务",
      detail: "查看所有工程正在运行与最近完成的任务",
      icon: "◉",
      keywords: ["进度", "队列", "翻译", "纪要", "章节"],
      run: () => {
        window.dispatchEvent(new Event("vs:open-taskdock"));
      },
    },
    {
      group: "操作",
      label: "切换主题",
      detail: "跟随系统 → 浅色 → 深色",
      icon: "◐",
      keywords: ["深色", "浅色", "外观"],
      run: () => {
        if (window.VSTheme) window.VSTheme.cycle();
      },
    },
  ];
  const q = document.getElementById("q");
  if (q) {
    actions.push({
      group: "当前工程",
      label: "搜索当前工程逐字稿",
      detail: "聚焦逐字稿搜索框；输入关键词后按 Enter",
      icon: "⌕",
      keywords: ["逐字稿", "搜索", "转写"],
      run: () => {
        q.focus();
        q.select();
        q.scrollIntoView({ block: "center", behavior: "smooth" });
      },
    });
  }
  return actions;
}

function installTrigger() {
  const topbar = document.querySelector(".topbar");
  if (!topbar || document.getElementById("cmdk-trigger")) return;
  const button = el("button", {
    class: "btn ghost sm cmdk-trigger",
    id: "cmdk-trigger",
    type: "button",
    title: "打开命令面板（Cmd/Ctrl + K）",
    "aria-keyshortcuts": "Meta+K Control+K",
  }, [
    el("span", { class: "cmdk-trigger-icon", text: "⌕" }),
    el("span", { class: "cmdk-trigger-label", text: "搜索与跳转" }),
    kbd("⌘ K"),
  ]);
  const dock = topbar.querySelector("#taskdock-toggle");
  const health = topbar.querySelector("#health");
  topbar.insertBefore(button, dock || health || null);
  button.addEventListener("click", () => open());
  return button;
}

let opening = false;

function open() {
  if (opening || document.querySelector(".cmdk-mask.show")) return;
  opening = true;
  const input = el("input", {
    id: "cmdk-input",
    class: "cmdk-input",
    type: "search",
    placeholder: "输入工程、人物、页面或动作…",
    autocomplete: "off",
    spellcheck: "false",
    "aria-label": "命令面板搜索",
    role: "combobox",
    "aria-autocomplete": "list",
    "aria-controls": "cmdk-results",
    "aria-expanded": "true",
  });
  const resultHost = el("div", {
    class: "cmdk-results",
    id: "cmdk-results",
    role: "listbox",
    "aria-label": "命令与搜索结果",
  });
  const count = el("span", { class: "cmdk-count", text: "准备中…" });
  const body = el("div", { class: "cmdk-body" }, [
    el("div", { class: "cmdk-searchbox" }, [
      el("span", { class: "cmdk-search-icon", text: "⌕", "aria-hidden": "true" }),
      input,
      kbd("Esc"),
    ]),
    resultHost,
    el("div", { class: "cmdk-footer" }, [
      el("span", { class: "cmdk-hints" }, [
        kbd("↑"), kbd("↓"), el("span", { text: "选择" }),
        kbd("↵"), el("span", { text: "执行" }),
      ]),
      count,
    ]),
  ]);
  const d = dialog("命令面板", body, {
    wide: true,
    onClose: () => { opening = false; },
  });
  d.root.classList.add("cmdk-mask");
  d.box.classList.add("cmdk-dialog");

  const state = {
    query: "",
    commands: [...staticActions(), ...pageCommands()],
    baseDynamic: [],
    dynamic: [],
    items: [],
    active: 0,
    loading: true,
  };

  function run(item) {
    if (!item) return;
    d.close();
    requestAnimationFrame(() => {
      try {
        item.run();
      } catch (err) {
        toastError(err);
      }
    });
  }

  function render() {
    const q = normalize(state.query);
    const base = state.commands.filter((item) => includesQuery(item, q));
    const dynamic = state.baseDynamic.filter((item) => includesQuery(item, q));
    const queryActions = state.dynamic.filter((item) => includesQuery(item, q));
    const all = [...base, ...queryActions, ...dynamic];
    state.items = all.slice(0, MAX_RESULTS);
    state.active = Math.min(state.active, Math.max(0, state.items.length - 1));
    resultHost.replaceChildren();
    if (!state.items.length) {
      resultHost.append(el("div", { class: "cmdk-empty" }, [
        el("strong", { text: state.loading ? "正在加载工程与人物…" : "没有匹配项" }),
        el("span", { class: "small muted", text: state.loading
          ? "页面动作现在就可以使用。"
          : "试试更短的词，或直接搜索全部逐字稿。" }),
      ]));
      count.textContent = state.loading ? "加载中" : "0 项";
      input.removeAttribute("aria-activedescendant");
      return;
    }
    let lastGroup = "";
    state.items.forEach((item, index) => {
      if (item.group !== lastGroup) {
        lastGroup = item.group;
        resultHost.append(el("div", { class: "cmdk-group-label", text: lastGroup }));
      }
      const option = el("button", {
        class: "cmdk-option" + (index === state.active ? " active" : ""),
        id: `cmdk-option-${index}`,
        type: "button",
        role: "option",
        "aria-selected": index === state.active ? "true" : "false",
        "data-index": String(index),
      }, [
        el("span", { class: "cmdk-option-icon", text: item.icon || "›" }),
        el("span", { class: "cmdk-option-copy" }, [
          el("strong", { text: item.label }),
          el("span", { text: item.detail || "" }),
        ]),
        item.shortcut ? kbd(item.shortcut) : el("span", { class: "cmdk-enter-mark", text: "↵" }),
      ]);
      option.addEventListener("pointermove", () => {
        if (state.active === index) return;
        state.active = index;
        paintActive();
      });
      option.addEventListener("click", () => run(item));
      resultHost.append(option);
    });
    count.textContent = `${state.items.length} 项`;
    input.setAttribute("aria-activedescendant", `cmdk-option-${state.active}`);
    requestAnimationFrame(() => {
      const active = resultHost.querySelector(".cmdk-option.active");
      if (active) active.scrollIntoView({ block: "nearest" });
    });
  }

  function paintActive() {
    resultHost.querySelectorAll(".cmdk-option").forEach((node, index) => {
      const on = index === state.active;
      node.classList.toggle("active", on);
      node.setAttribute("aria-selected", on ? "true" : "false");
    });
    input.setAttribute("aria-activedescendant", `cmdk-option-${state.active}`);
    const active = resultHost.querySelector(".cmdk-option.active");
    if (active) active.scrollIntoView({ block: "nearest" });
  }

  function addQueryActions(q) {
    if (!q) return;
    state.dynamic.push(
      {
        group: "搜索",
        label: `在全部逐字稿中搜索“${q}”`,
        detail: "打开图谱检索，定位工程、句子与播放时间",
        icon: "⌕",
        keywords: [q],
        run: () => {
          location.href = `/knowledge.html?view=search&q=${encodeURIComponent(q)}#search`;
        },
      },
      {
        group: "搜索",
        label: `就“${q}”发起引用问答`,
        detail: "只基于逐字稿证据回答，并要求给出可核验引用",
        icon: "?",
        keywords: [q, "问答"],
        run: () => {
          location.href = `/knowledge.html?view=search&ask=${encodeURIComponent(q)}#ask`;
        },
      },
    );
  }

  input.addEventListener("input", () => {
    state.query = input.value.trim();
    state.dynamic = [];
    addQueryActions(state.query);
    state.active = 0;
    render();
  });

  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      state.active = Math.min(state.items.length - 1, state.active + 1);
      paintActive();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      state.active = Math.max(0, state.active - 1);
      paintActive();
    } else if (event.key === "Home") {
      event.preventDefault();
      state.active = 0;
      paintActive();
    } else if (event.key === "End") {
      event.preventDefault();
      state.active = Math.max(0, state.items.length - 1);
      paintActive();
    } else if (event.key === "Enter") {
      event.preventDefault();
      run(state.items[state.active]);
    }
  });

  render();
  setTimeout(() => input.focus(), 30);

  (async () => {
    try {
      const [projects, speakers] = await Promise.all([
        VS.listProjects({ limit: 200 }),
        VS.speakers(false),
      ]);
      const dynamic = [];
      for (const project of projects.items || []) {
        dynamic.push({
          group: "工程",
          label: project.name,
          detail: [project.status, project.duration_ms ? "可回听" : ""].filter(Boolean).join(" · "),
          icon: "▦",
          keywords: [project.id, project.name, "工程", "会议"],
          run: () => {
            location.href = `/project.html?id=${encodeURIComponent(project.id)}`;
          },
        });
      }
      for (const speaker of speakers.items || []) {
        dynamic.push({
          group: "人物",
          label: speaker.name,
          detail: "打开声纹档案与人物画像",
          icon: "人",
          keywords: [speaker.name, "声纹", "画像", "人物"],
          run: () => {
            location.href = `/speakers.html?profile=${encodeURIComponent(speaker.id)}`;
          },
        });
      }
      state.baseDynamic = dynamic;
      state.loading = false;
      render();
    } catch (err) {
      state.loading = false;
      render();
      console.error("命令面板动态数据加载失败", err);
    }
  })();
}

export function initCommandPalette() {
  if (mounted) return;
  mounted = true;
  installTrigger();
  document.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    const isOpen = (event.metaKey || event.ctrlKey) && !event.altKey
      && String(event.key).toLowerCase() === "k";
    if (!isOpen) return;
    event.preventDefault();
    open();
  });
}
