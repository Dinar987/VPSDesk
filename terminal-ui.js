"use strict";

const cliFrame = document.querySelector("#terminalScreen");
let cliLoaded = false, cli = null, cliStatus = "", cliSeq = 0;
const painted = new Map();
const cliPalette = document.querySelector("#terminalPalette");
cliPalette.value = window.vpsDeskTerminalPalette || "auto";
cliPalette.onchange = () => {
  sendFrame({term: "palette", value: cliPalette.value});
  call("set-terminal-palette", {value: cliPalette.value}).catch(error => note(error.message));
};
const sendFrame = msg => cliFrame.contentWindow.postMessage(msg, "*");
const scrollLabels = () => sendFrame({term: "scroll-labels",
  labels: ["В начало", "На страницу вверх", "Потяни для быстрой прокрутки", "На страницу вниз", "В конец"].map(label => uiLabel(label))});
const statusCLI = text => {
  cliStatus = text;
  document.querySelector("#terminalStatus").textContent = uiLabel(text);
};
function stopCLI() {
  if (!cli) return;
  const old = cli;
  cli = null;
  sendFrame({term: "stop", connection: old.connection});
  call("terminal-detach", {connection: old.connection}).catch(() => {});
  for (const done of painted.values()) done();
  painted.clear();
}
function renderCLI() {
  const available = task?.status === "open" && (task.phase === "terminal" || (task.phase === "ready" && !task.outbox));
  document.querySelector("#terminalStart").disabled = !!cli || !available;
  document.querySelector("#terminalStart").hidden = !!cli;
  document.querySelector("#terminalAgent").disabled = !!cli || !available;
  if (task?.mcp?.terminalRestart && task.phase === "terminal") {
    statusCLI("Чтобы подключить выбранные MCP, введи /exit и снова открой терминал.");
  } else if (cliStatus === "Чтобы подключить выбранные MCP, введи /exit и снова открой терминал.") {
    statusCLI("");
  }
  if (tab === "terminal" && !cli) {
    const waiting = "Дождись завершения ответа в чате.", closed = "Терминал доступен в открытом чате.";
    if (!available) statusCLI(task?.status === "open" ? waiting : closed);
    else if (cliStatus === waiting || cliStatus === closed) statusCLI("");
  }
}
function openCLI() {
  if (cli || !task || tab !== "terminal") return;
  const connection = crypto.randomUUID ? crypto.randomUUID() :
    "00000000-0000-4000-8000-" + uuid().slice(0, 12);
  cli = {connection, sid: id, agent: document.querySelector("#terminalAgent").value, greeting: ""};
  statusCLI("Подключение");
  renderCLI();
  if (cliLoaded) sendFrame({term: "start", connection});
}
window.addEventListener("message", async e => {
  if (e.source !== cliFrame.contentWindow || !e.data) return;
  const m = e.data;
  if (m.term === "loaded") {
    if (cliLoaded) return;
    cliLoaded = true;
    scrollLabels();
    sendFrame({term: "palette", value: cliPalette.value});
    if (cli) sendFrame({term: "start", connection: cli.connection});
    return;
  }
  if (!cli || m.connection !== cli.connection) return;
  const {connection, sid, agent} = cli;
  try {
    if (m.term === "started") {
      await call("terminal-open", {id: sid, connection, agent, cols: m.cols, rows: m.rows});
    } else if (m.term === "painted") {
      painted.get(m.seq)?.();
      painted.delete(m.seq);
    } else if (m.term === "size") {
      await call("terminal-resize", {connection, cols: m.cols, rows: m.rows});
    } else if (cli.ready && (m.term === "input" || m.term === "binary")) {
      const bytes = m.term === "input" ? new TextEncoder().encode(m.text) : Uint8Array.from(m.text, c => c.charCodeAt(0));
      for (let i = 0; i < bytes.length; i += 8192) {
        const input = btoa(String.fromCharCode(...bytes.subarray(i, i + 8192)));
        // Post every chunk in order before a subsequent key event can interleave with a paste.
        call("terminal-input", {connection, input}).catch(() => window.terminalEnded(connection, 1));
      }
    }
  } catch { window.terminalEnded(connection, 1); }
});
window.terminalOutput = (connection, b64) => {
  if (!cli || cli.connection !== connection) return;
  let bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
  if (!cli.ready) {
    const cut = bytes.indexOf(10);
    const head = bytes.subarray(0, cut < 0 ? bytes.length : cut);
    if (cli.greeting.length + head.length > 32) { window.terminalEnded(connection, 1); return; }
    cli.greeting += String.fromCharCode(...head);
    if (cut < 0) return;
    const match = /^VPSDESK-CLI (claude|agy)$/.exec(cli.greeting);
    if (!match) { window.terminalEnded(connection, 1); return; }
    cli.ready = true;
    sendFrame({term: "ready", connection});
    document.querySelector("#terminalAgent").value = match[1];
    statusCLI("");
    bytes = bytes.subarray(cut + 1);
  }
  if (bytes.length) return new Promise(resolve => {
    const seq = ++cliSeq;
    painted.set(seq, resolve);
    sendFrame({term: "output", connection, bytes, seq});
  });
};
window.terminalEnded = (connection, code) => {
  if (!cli || cli.connection !== connection) return;
  stopCLI();
  const messages = {0: "Терминал отключён.", 80: "На VPS нужен tmux. Установи его командой sudo apt install tmux.",
    81: "Дождись завершения ответа в чате.", 82: "Выбранный CLI не установлен на VPS.",
    83: "Этот чат создан прежней версией. Открой новый чат для терминала.",
    84: "Терминал доступен в открытом чате.",
    85: "Antigravity уже использует конфигурацию MCP проекта. Открой обычный чат для инструментов VPS Desk."};
  statusCLI(messages[code] || "Соединение прервано. Открой терминал ещё раз.");
  renderCLI();
};
document.querySelector("#terminalStart").onclick = openCLI;
window.addEventListener("vpsdesk-languagechange", () => { statusCLI(cliStatus); scrollLabels(); });

cliFrame.addEventListener("load", () => sendFrame({term: "probe"}));
sendFrame({term: "probe"});
