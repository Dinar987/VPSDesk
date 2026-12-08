"use strict";

// Only the terminal frame permits the dynamic CSS required by xterm. No external URLs open.
let surface, observer, pointer, scrolling;
const rail = document.querySelector("#scrollRail");
const host = document.querySelector("#screen");
const appearance = matchMedia("(prefers-color-scheme: dark)");
let basePalette = "auto";
function palette() {
  const dark = basePalette === "auto" ? appearance.matches : basePalette === "dark";
  return dark ? {background: "#101216", foreground: "#e5e7eb", cursor: "#e5e7eb", selectionBackground:"#49699c"} :
    {background: "#ffffff", foreground: "#24262a", cursor: "#24262a", selectionBackground:"#92b9f4"};
}
function applyPalette() {
  host.style.background = palette().background;
  document.body.style.backgroundColor = palette().background;
  document.body.style.color = palette().foreground;
  if (surface) surface.options.theme = palette();
}
appearance.addEventListener("change", applyPalette);
function fit() {
  const box = host.querySelector(".xterm-screen");
  if (!surface || !box || !host.clientWidth || !box.clientWidth || !box.clientHeight) return;
  const cellWidth = box.clientWidth / surface.cols, cellHeight = box.clientHeight / surface.rows;
  const cols = Math.max(2, Math.min(600, Math.floor((host.clientWidth - 14) / cellWidth)));
  const rows = Math.max(1, Math.min(250, Math.floor(host.clientHeight / cellHeight)));
  if (cols !== surface.cols || rows !== surface.rows) surface.resize(cols, rows);
}
function start() {
  stop();
  surface = new Terminal({ fontFamily: 'Menlo, Monaco, monospace', fontSize: 13,
    scrollback: 5000, macOptionClickForcesSelection: true, linkHandler: { activate() {} },
    theme: palette() });
  surface.open(host);
  pointer = terminalPointer(surface, host);
  scrolling = terminalScroll(surface, pointer, rail);
  fit();
  surface.onData(text => parent.postMessage({term: "input", connection, text}, "*"));
  surface.onBinary(binary => parent.postMessage({term: "binary", connection, text: binary}, "*"));
  surface.onResize(({cols, rows}) => parent.postMessage({term: "size", connection, cols, rows}, "*"));
  observer = new ResizeObserver(fit);
  observer.observe(host);
  surface.focus();
  parent.postMessage({term: "started", connection, cols: surface.cols, rows: surface.rows}, "*");
}
function stop() {
  scrolling?.dispose();
  pointer?.dispose();
  pointer = scrolling = null;
  observer?.disconnect();
  surface?.dispose();
  surface = null;
}
let connection = null;
function reportClipboardFocus() {
  if (connection) window.webkit.messageHandlers.desk.postMessage({op: "terminal-focus", connection,
    focused: !!surface && document.hasFocus() && host.contains(document.activeElement)});
}
window.addEventListener("focus", reportClipboardFocus);
window.addEventListener("blur", reportClipboardFocus);
document.addEventListener("focusin", reportClipboardFocus);
document.addEventListener("focusout", () => queueMicrotask(reportClipboardFocus));
window.addEventListener("message", e => {
  if (e.source !== parent || !e.data) return;
  const msg = e.data;
  if (msg.term === "palette" && ["auto", "dark", "light"].includes(msg.value)) {
    basePalette = msg.value; applyPalette(); return;
  }
  if (msg.term === "scroll-labels" && Array.isArray(msg.labels) && msg.labels.length === 5) {
    const items = rail.querySelectorAll("button[data-move], .scroll-track");
    items.forEach((item, i) => { item.title = msg.labels[i]; item.setAttribute("aria-label", msg.labels[i]); });
    return;
  }
  if (msg.term === "probe") { parent.postMessage({term: "loaded"}, "*"); return; }
  if (msg.term === "start") { connection = msg.connection; start(); return; }
  if (msg.connection !== connection) return;
  if (msg.term === "ready") reportClipboardFocus();
  if (msg.term === "stop") { stop(); connection = null; }
  if (msg.term === "output" && surface)
    surface.write(msg.bytes, () => parent.postMessage({term: "painted", seq: msg.seq, connection}, "*"));
});
parent.postMessage({term: "loaded"}, "*");
