/**
 * theme.js —— 全站主题（跟随系统 / 浅色 / 深色）。
 *
 * 为什么是普通脚本而不是 ES module：module 是**延迟**执行的，页面会先按深色画一帧再翻成
 * 浅色（用户看到闪一下）。普通脚本在 <head> 里同步跑完，第一帧就是对的主题。
 *
 * 单一事实源：<html data-theme="light|dark"> 决定外观，<html data-theme-mode> 记住用户选的是
 * 三态里的哪一态（system 会随系统变化）。存的键是 vs_theme，与费用开关同一种做法（localStorage）。
 */
(function () {
  "use strict";

  var KEY = "vs_theme";
  var MODES = ["system", "light", "dark"];
  var LABEL = { system: "跟随系统", light: "浅色", dark: "深色" };
  var ICON = { system: "◐", light: "☀", dark: "☾" };
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
  var listeners = [];

  function stored() {
    try {
      var v = localStorage.getItem(KEY);
      return MODES.indexOf(v) >= 0 ? v : "system";
    } catch (e) { return "system"; }
  }

  function resolve(mode) {
    if (mode === "light" || mode === "dark") return mode;
    return mq && mq.matches ? "light" : "dark";
  }

  /** 把 data-theme 写到 <html>；同时告诉浏览器原生控件（滚动条/下拉框）用哪套配色。 */
  function apply(mode) {
    var eff = resolve(mode);
    var root = document.documentElement;
    root.setAttribute("data-theme", eff);
    root.setAttribute("data-theme-mode", mode);
    root.style.colorScheme = eff;
    for (var i = 0; i < listeners.length; i++) {
      try { listeners[i](mode, eff); } catch (e) { /* 单个订阅者出错不影响主题 */ }
    }
  }

  function set(mode) {
    if (MODES.indexOf(mode) < 0) mode = "system";
    try { localStorage.setItem(KEY, mode); } catch (e) { /* 存不下就只在本次会话生效 */ }
    apply(mode);
  }

  /** 顶栏那个按钮：按 跟随系统 → 浅色 → 深色 循环，点一下就能看出效果。 */
  function cycle() {
    var next = MODES[(MODES.indexOf(stored()) + 1) % MODES.length];
    set(next);
    return next;
  }

  // 系统配色变了（用户在系统里切深/浅）→ 只有在「跟随系统」时才跟着变
  if (mq) {
    var onSys = function () { if (stored() === "system") apply("system"); };
    if (mq.addEventListener) mq.addEventListener("change", onSys);
    else if (mq.addListener) mq.addListener(onSys);
  }

  apply(stored());

  window.VSTheme = {
    KEY: KEY,
    MODES: MODES,
    label: function (m) { return LABEL[m] || LABEL.system; },
    icon: function (m) { return ICON[m] || ICON.system; },
    mode: stored,
    effective: function () { return resolve(stored()); },
    set: set,
    cycle: cycle,
    subscribe: function (fn) { listeners.push(fn); try { fn(stored(), resolve(stored())); } catch (e) {} },
  };
})();
