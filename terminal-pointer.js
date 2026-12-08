"use strict";

// Keep the displayed rows and their text together while the CLI repaints underneath.
function terminalPointer(term, host) {
  const screen = host.querySelector(".xterm-screen");
  const controller = new AbortController();
  const options = {capture: true, signal: controller.signal};
  let press = null, frozen = null;
  function clear() {
    press = null;
    frozen?.layer.remove();
    frozen = null;
  }
  function freeze() {
    const source = screen.querySelector(".xterm-rows");
    if (!source) return false;
    const layer = document.createElement("div");
    layer.className = "read-frame";
    layer.style.backgroundColor = term.options.theme.background;
    layer.append(source.cloneNode(true));
    const marks = document.createElement("div");
    layer.append(marks);
    const buffer = term.buffer.active, rows = [];
    const cell = buffer.getNullCell();
    for (let y = 0; y < term.rows; y++) {
      const line = buffer.getLine(buffer.viewportY + y), cells = [];
      for (let x = 0; x < term.cols; x++) {
        const c = line?.getCell(x, cell);
        cells.push(c?.getWidth() === 0 ? "" : c?.getChars() || " ");
      }
      rows.push({cells, wrapped: !!line?.isWrapped});
    }
    screen.append(layer);
    frozen = {layer, marks, rows, text: ""};
    return true;
  }
  const clamp = (n, max) => Math.min(max, Math.max(0, n));
  function point(x, y) {
    const r = screen.getBoundingClientRect();
    return {col: clamp(Math.round((x - r.left) * term.cols / r.width), term.cols),
            row: clamp(Math.floor((y - r.top) * term.rows / r.height), term.rows - 1)};
  }
  function select(a, b) {
    if (a.row > b.row || (a.row === b.row && a.col > b.col)) [a,b] = [b,a];
    let text = "";
    const marks = document.createDocumentFragment();
    for (let y = a.row; y <= b.row; y++) {
      const row = frozen.rows[y];
      let start = y === a.row ? a.col : 0, end = y === b.row ? b.col : term.cols;
      if (row.cells[start] === "") start--;
      if (row.cells[end] === "") end++;
      let part = row.cells.slice(start, end).join("");
      if (end === term.cols && !frozen.rows[y+1]?.wrapped) part = part.replace(/ +$/, "");
      if (y > a.row && !row.wrapped) text += "\n";
      text += part;
      if (end > start) {
        const mark = document.createElement("div");
        mark.className = "read-mark";
        Object.assign(mark.style, {left: 100*start/term.cols+"%", top: 100*y/term.rows+"%",
          width: 100*(end-start)/term.cols+"%", height: 100/term.rows+"%"});
        marks.append(mark);
      }
    }
    frozen.marks.replaceChildren(marks);
    frozen.text = text;
  }
  function forwardClick(event) {
    // xterm needs the press before the matching release reaches its document listener.
    screen.dispatchEvent(new MouseEvent("mousedown", {view: window, bubbles: true, cancelable: true,
      clientX: event.clientX, clientY: event.clientY, button: 0, buttons: 1, detail: event.detail}));
  }
  host.addEventListener("mousedown", e => {
    if (!e.isTrusted) return;
    clear();
    if (e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || !screen.contains(e.target)) return;
    press = {x: e.clientX, y: e.clientY};
    e.preventDefault();
    e.stopImmediatePropagation();
    term.focus();
    if (e.detail >= 2 && freeze()) {
      const p = point(e.clientX, e.clientY), cells = frozen.rows[p.row].cells;
      let first = Math.min(p.col, term.cols - 1), last = first + 1;
      if (e.detail >= 3) { first = 0; last = term.cols; }
      else {
        const kind = s => /[\p{L}\p{M}\p{N}_]/u.test(s) ? "word" : s.trim() ? "symbol" : "space";
        const group = kind(cells[first]);
        while (first && kind(cells[first-1]) === group) first--;
        while (last < term.cols && kind(cells[last]) === group) last++;
      }
      select({row:p.row,col:first},{row:p.row,col:last});
    }
  }, options);
  document.addEventListener("mousemove", e => {
    if (!press) return;
    if (!frozen && (Math.hypot(e.clientX-press.x, e.clientY-press.y) < 3 || !freeze())) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    select(point(press.x, press.y), point(e.clientX, e.clientY));
  }, options);
  document.addEventListener("mouseup", e => {
    if (!press || e.button !== 0) return;
    if (frozen) e.stopImmediatePropagation();
    else forwardClick(e);
    press = null;
  }, options);
  window.addEventListener("blur", () => { press = null; }, options);
  host.addEventListener("wheel", clear, options);
  document.addEventListener("keydown", e => {
    if (!e.metaKey && !["Meta","Shift","Control","Alt"].includes(e.key)) clear();
  }, options);
  term.onResize(clear);
  return {text: () => frozen?.text || term.getSelection(), clear,
    dispose() { clear(); controller.abort(); }};
}
