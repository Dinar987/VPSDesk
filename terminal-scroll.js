"use strict";

// tmux's alternate screen has no local history length. Page the CLI there;
// where xterm owns the history, the thumb maps directly to real buffer rows.
function terminalScroll(term, pointer, rail) {
  const track = rail.querySelector(".scroll-track"), thumb = rail.querySelector(".scroll-thumb");
  const controller = new AbortController(), options = {signal: controller.signal};
  let grabOffset = null, frame = 0;
  const local = () => term.buffer.active.type === "normal" && term.modes.mouseTrackingMode === "none";
  function move(action) {
    pointer.clear();
    if (local()) {
      if (action === "start") term.scrollToTop();
      else if (action === "end") term.scrollToBottom();
      else term.scrollPages(action === "up" ? -1 : 1);
    } else {
      const keys = {start: "\x1b[1;5H", end: "\x1b[1;5F", up: "\x1b[5~", down: "\x1b[6~"};
      term.input(keys[action]);
    }
  }
  function paint() {
    frame = 0;
    const absolute = local();
    rail.classList.toggle("cli-pages", !absolute);
    if (!absolute) {
      grabOffset = null;
      return;
    }
    const h = track.clientHeight, b = term.buffer.active;
    if (!h) return;
    const size = Math.min(h, Math.max(22, h * term.rows / (term.rows + b.baseY)));
    const pos = b.viewportY / Math.max(1, b.baseY);
    thumb.style.height = size + "px";
    thumb.style.top = (h - size) * pos + "px";
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(paint); };
  for (const button of rail.querySelectorAll("button[data-move]")) {
    button.addEventListener("click", () => { move(button.dataset.move); term.focus(); }, options);
  }
  function seek(y) {
    if (grabOffset === null || !local()) return;
    const travel = Math.max(1, track.clientHeight - thumb.offsetHeight);
    const pos = Math.min(1, Math.max(0, (y - track.getBoundingClientRect().top - grabOffset) / travel));
    term.scrollToLine(Math.round(pos * term.buffer.active.baseY));
    schedule();
  }
  track.addEventListener("pointerdown", e => {
    if (e.button !== 0 || !local()) return;
    pointer.clear();
    e.preventDefault();
    track.setPointerCapture(e.pointerId);
    const r = thumb.getBoundingClientRect(), onThumb = e.clientY >= r.top && e.clientY <= r.bottom;
    grabOffset = onThumb ? e.clientY - r.top : r.height / 2;
    seek(e.clientY);
  }, options);
  track.addEventListener("pointermove", e => seek(e.clientY), options);
  track.addEventListener("lostpointercapture", () => { grabOffset = null; schedule(); term.focus(); }, options);
  let lastWheel = -Infinity, wheelDelta = 0;
  function pageWheel(e) {
    if (!e.deltaY || e.ctrlKey || e.metaKey) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    const now = performance.now();
    const delta = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 80 : 1);
    if (now - lastWheel > 220 || Math.sign(delta) !== Math.sign(wheelDelta)) wheelDelta = 0;
    wheelDelta += delta;
    if (now-lastWheel >= 80 && (Math.abs(wheelDelta) >= 24 || now-lastWheel > 220)) {
      move(delta < 0 ? "up" : "down");
      lastWheel = now;
      wheelDelta = 0;
    }
  }
  rail.addEventListener("wheel", pageWheel, {passive:false, signal:controller.signal});
  term.element.addEventListener("wheel", e => {
    if (!local() && (e.shiftKey || term.modes.mouseTrackingMode === "none")) pageWheel(e);
  }, {capture:true, passive:false, signal:controller.signal});
  track.addEventListener("keydown", e => {
    const action = {Home:"start", End:"end", PageUp:"up", PageDown:"down", ArrowUp:"up", ArrowDown:"down"}[e.key];
    if (action) { e.preventDefault(); move(action); }
  }, options);
  term.onScroll(schedule);
  term.onRender(schedule);
  term.onWriteParsed(schedule);
  rail.hidden = false;
  schedule();
  return {dispose() {controller.abort(); cancelAnimationFrame(frame); rail.hidden = true;}};
}
