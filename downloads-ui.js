"use strict";

function bindDownloads() {
  const dialog = $("#downloadsDialog"), rows = $("#downloadRows"), save = $("#downloadsSave");
  const selected = new Set();
  const date = () => new Intl.DateTimeFormat(window.vpsDeskLanguage, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  let state = { phase: "idle", catalog: "", saved: {} }, files = [], request = false, timer;
  let lastServer, resumeOnOpen = false;
  const working = () => state.phase === "listing" || state.phase === "saving";
  const bytes = (n) => n < 1073741824 ? fmt(n) : (n / 1073741824).toFixed(1) + uiLabel(" ГБ");

  function controls() {
    const saved = Object.keys(state.saved).length;
    $("#downloadsRefresh").disabled = request || working();
    save.disabled = request || working() || !selected.size;
    save.textContent = selected.size ? uiLabel("Скачать на Mac (") + selected.size + ")" : uiLabel("Скачать на Mac");
    $("#downloadProgress").hidden = state.phase !== "saving";
    if (state.phase === "saving") {
      $("#downloadCurrent").textContent = [files[state.current]?.name, bytes(state.received) + uiLabel(" из ") + bytes(state.total)].filter(Boolean).join(" · ");
      $("#downloadMeter").value = state.total ? state.received / state.total : 0;
    }
    let message = "";
    if (state.phase === "done") message = uiLabel("Сохранено на Mac: ") + saved + ".";
    if (state.phase === "error") {
      const current = files[state.current]?.name;
      message = (current ? current + " — " : "") + appMessage(state.error) + (saved ? uiLabel(" Уже сохранено: ") + saved + "." : "");
    }
    if (state.phase === "ready" && selected.size) {
      const size = [...selected].reduce((sum, i) => sum + files[i].size, 0);
      message = uiLabel("Выбрано: ") + selected.size + " · " + bytes(size);
    }
    $("#downloadStatus").textContent = message;
  }

  function renderRows() {
    const fragment = document.createDocumentFragment();
    if (!files.length) {
      const empty = state.phase === "listing" || state.phase === "idle" ? uiLabel("Получаю список с VPS…")
        : state.phase === "error" ? uiLabel("Список файлов недоступен.")
        : uiLabel("Пока нет файлов. Скачай ролик в Firefox на VPS, затем нажми «Обновить».");
      fragment.append(el("div", "empty", empty));
    }
    files.forEach((file, i) => {
      const row = el("label", "downloadRow"), check = el("input");
      const saved = state.saved[i];
      check.type = "checkbox";
      check.checked = selected.has(i);
      check.disabled = !!saved || working();
      check.onchange = () => {
        if (check.checked) selected.add(i);
        else selected.delete(i);
        controls();
      };
      if (saved) row.dataset.saved = "";
      const title = el("span", "", file.name);
      title.dir = "auto";
      const details = el("small", "", saved ? uiLabel("Сохранено") : bytes(file.size) + "\n" + date().format(file.modified * 1000));
      if (saved) {
        title.textContent = saved;
        if (saved !== file.name) title.title = uiLabel("На VPS: ") + file.name;
      }
      row.append(check, title, details);
      fragment.append(row);
    });
    rows.replaceChildren(fragment);
  }

  function receive(next) {
    const changed = next.catalog !== state.catalog;
    const redraw = changed || next.phase !== state.phase || !!next.files ||
      Object.keys(next.saved).length !== Object.keys(state.saved).length;
    if (changed) {
      selected.clear();
      files = [];
    }
    if (next.files) files = next.files;
    Object.keys(next.saved).forEach((i) => selected.delete(Number(i)));
    state = next;
    if (redraw) renderRows();
    controls();
  }

  async function run(op, params) {
    if (request) return;
    clearTimeout(timer);
    request = true;
    controls();
    try {
      receive(await call(op, params));
    } catch (e) {
      state = { ...state, phase: "error", error: e.message };
      renderRows();
    } finally {
      request = false;
      controls();
      if (working() && dialog.open) timer = setTimeout(poll, 500);
    }
  }

  window.addEventListener("vpsdesk-languagechange", () => { renderRows(); controls(); });
  const poll = () => run("downloads-status", { known: state.catalog });
  const refresh = () => run("downloads-list");
  $("#downloads").onclick = async () => {
    if (dialog.open) return;
    dialog.showModal();
    if (lastServer !== serverName) resumeOnOpen = false;
    lastServer = serverName;
    if (resumeOnOpen || working()) await poll();
    else await refresh();
  };
  dialog.addEventListener("close", () => {
    clearTimeout(timer);
    resumeOnOpen = working() || request;
  });
  $("#downloadsClose").onclick = () => dialog.close();
  $("#downloadsRefresh").onclick = refresh;
  save.onclick = () => run("downloads-save", { catalog: state.catalog, indexes: [...selected] });
  $("#downloadsFinder").onclick = () => call("downloads-finder").catch((e) => {
    $("#downloadStatus").textContent = appMessage(e.message);
  });
}
