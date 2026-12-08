"use strict";
let mcpEditor = null;
window.openMCPNotification = async (sid) => {
  if (!all.some(s => s.id === sid && s.status === "open")) return;
  const dialog = document.querySelector("dialog[open]");
  if (dialog) {
    dialog.addEventListener("close", () => window.openMCPNotification(sid), {once: true});
    return;
  }
  try {
    if (sid !== id) await openTask(sid);
    if (sid === id && task?.mcp?.request) $("#mcpAsk").scrollIntoView({block: "nearest"});
  } catch (error) { note(error.message); }
};
function renderChatMcp(v) {
  const grants = v.mcp?.grants || [], req = v.mcp?.request;
  $("#mcpOpen").hidden = v.status !== "open";
  $("#mcpOpen").textContent = grants.length ? "MCP · " + grants.length : "MCP";
  $("#mcpAsk").hidden = !req;
  if (req) {
    $("#mcpAskTitle").textContent = uiLabel("Запрос MCP") + " · " + req.tool;
    $("#mcpAskArgs").textContent = JSON.stringify(req.args, null, 2);
  }
}
function bindChatMcp() {
  const dialog = $("#mcpDialog"), source = $("#mcpSource"), fields = $("#mcpFields"), feedback = $("#mcpFeedback");
  function run(fn) {
    return action(async () => {
      try { feedback.textContent = ""; await fn(); }
      catch (err) { feedback.textContent = appMessage(err.message); throw err; }
    });
  }
  function reset() { mcpEditor = null; fields.hidden = true; $("#mcpTools").replaceChildren(); }
  function sources(list) {
    reset();
    source.replaceChildren(...list.map(s => {
      const option = new Option(s.name, s.id); option.title = s.source; return option;
    }));
    const defaultServer = list.find(s => s.name === "serv");
    if (defaultServer) source.value = defaultServer.id;
    $("#mcpLoad").disabled = !list.length;
    if (!list.length) feedback.textContent = uiLabel("Добавь файл MCP в формате JSON или TOML.");
  }
  async function refreshGrants(sid) {
    const v = await call("view", {id:sid, after:lastSeq(sid)});
    update(v);
    if (id !== sid) return;
    const box = $("#mcpGrants"); box.replaceChildren();
    for (const g of v.mcp.grants) {
      const row = el("div"), button = el("button", "link", uiLabel("Отозвать"));
      row.append(el("span", "", g.name + " · " + g.count), button);
      button.onclick = run(async () => {
        await call("mcp-remove", {id:sid, server:g.id}); reset(); await refreshGrants(sid);
      });
      box.append(row);
    }
  }
  $("#mcpOpen").onclick = run(async () => {
    const sid = id;
    sources(await call("mcp-sources")); await refreshGrants(sid);
    if (sid === id) dialog.showModal();
  });
  $("#mcpClose").onclick = () => dialog.close();
  source.onchange = reset;
  $("#mcpImport").onclick = run(async () => {
    const previous = new Set(Array.from(source.options, o => o.value));
    const list = await call("mcp-import");
    if (Array.isArray(list)) {
      sources(list);
      const added = list.find(s => !previous.has(s.id));
      if (added) source.value = added.id;
    }
  });
  $("#mcpLoad").onclick = run(async () => {
    reset();
    const sid = id, key = source.value, data = await call("mcp-tools", {id:sid, server:key});
    if (sid !== id || source.value !== key || !dialog.open) return;
    mcpEditor = {sid, key, token:data.token, rows:[]};
    for (const tool of data.tools) {
      const row = el("label"), label = el("span", "", tool.name), select = el("select");
      label.title = tool.description || ""; select.setAttribute("aria-label", tool.name);
      select.add(new Option(uiLabel("Выключен"), "off")); select.add(new Option(uiLabel("Спрашивать"), "ask"));
      if (tool.auto) select.add(new Option(uiLabel("Разрешён"), "auto"));
      select.value = tool.mode; row.append(label, select); $("#mcpTools").append(row);
      mcpEditor.rows.push({tool, select});
    }
    fields.hidden = false;
    $("#mcpAutoAll").hidden = !data.tools.some(t => t.auto);
    if (!data.tools.length) feedback.textContent = uiLabel("Нет доступных инструментов.");
  });
  $("#mcpAskAll").onclick = () => { for (const row of mcpEditor.rows) row.select.value = "ask"; };
  $("#mcpAutoAll").onclick = () => { for (const {tool, select} of mcpEditor.rows) if (tool.auto) select.value = "auto"; };
  $("#mcpSave").onclick = run(async () => {
    const e = mcpEditor; if (!e || e.sid !== id) return;
    const modes = Object.fromEntries(e.rows.filter(r => r.select.value !== "off").map(r => [r.tool.name,r.select.value]));
    await call("mcp-save", {id, server:e.key, label:source.selectedOptions[0].textContent, token:e.token, modes});
    dialog.close(); await refreshGrants(e.sid); note(task?.phase === "terminal" ? "Чтобы подключить выбранные MCP, введи /exit и снова открой терминал." : "Права MCP сохранены. Выбор доступен в следующем сообщении.");
  });
  for (const [selector, op] of [["#mcpYes","mcp-allow"], ["#mcpNo","mcp-deny"]]) {
    $(selector).onclick = action(async () => {
      const sid = id, q = task?.mcp?.request;
      if (!q) return;
      await call(op,{id:sid, request:q.id, server:q.server, tool:q.tool, args:q.args});
      update(await call("view",{id:sid, after:lastSeq(sid)}));
    });
  }
}
