"use strict";
const $ = (s) => document.querySelector(s),
  $$ = (s) => Array.from(document.querySelectorAll(s));

// Early Monterey WebKit treats <dialog> as an ordinary element.
function enableLegacyDialogs() {
  const dialogs = $$("dialog");
  if (typeof dialogs[0].showModal === "function") return;
  const shell = $(".shell");
  let active = null, opener = null;
  const controls = () => Array.from(active.querySelectorAll("button:enabled, input:enabled, select:enabled"))
    .filter((node) => node.getClientRects().length > 0);

  for (const dialog of dialogs) {
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.tabIndex = -1;
    if (!("open" in dialog)) {
      Object.defineProperty(dialog, "open", { get: () => dialog.hasAttribute("open") });
    }
    dialog.showModal = () => {
      if (active === dialog) return;
      if (active) active.close();
      opener = document.activeElement;
      active = dialog;
      dialog.setAttribute("open", "");
      document.body.classList.add("legacy-modal-open");
      (controls()[0] || dialog).focus();
      shell.setAttribute("aria-hidden", "true");
    };
    dialog.close = () => {
      if (active !== dialog) return;
      active = null;
      dialog.removeAttribute("open");
      document.body.classList.remove("legacy-modal-open");
      shell.removeAttribute("aria-hidden");
      if (opener && opener.isConnected) opener.focus();
      dialog.dispatchEvent(new Event("close"));
    };
  }
  document.addEventListener("focusin", (event) => {
    if (active && !active.contains(event.target)) (controls()[0] || active).focus();
  });
  document.addEventListener("keydown", (event) => {
    if (!active) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopImmediatePropagation();
      active.close();
    } else if (event.key === "Tab") {
      const buttons = controls();
      const first = buttons[0] || active, last = buttons[buttons.length - 1] || active;
      if (document.activeElement === (event.shiftKey ? first : last) || !buttons.includes(document.activeElement)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    }
  }, true);
}
const el = (tag, cls = "", value = "") => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  n.textContent = value;
  return n;
};
function icon(name) {
  const image = el("img", "icon");
  image.src = "icons/" + name + ".png";
  image.alt = "";
  return image;
}
const states = {
  get terminal() { return uiLabel("Открыт CLI"); },
  get ready() { return uiLabel("Готов"); },
  get running() { return uiLabel("Агент работает"); },
  get queued() { return uiLabel("В очереди"); },
  get permission() { return uiLabel("Нужно решение"); },
};
const labels = { claude: "Claude Code", agy: "Antigravity" },
  pending = new Map(),
  history = new Map(), drafts = new Map();
const modelLists = new Map(), modelSelections = new Map();
const refreshModelsValue = "\u0001refresh";
let serverName = "", chatLimit = 400,
  number = 0,
  all = [],
  id = null,
  task = null,
  tab = "chat",
  picking = null,
  picked = new Set(),
  review = null,
  capturing = false,
  snapshotSeq = null,
  selection = new Map(),
  focusFile = null,
  lastLimits = null,
  network = null,
  isTick = false,
  actionBusy = false;
const fmt = (n) =>
  n < 1024 ? n + uiLabel(" Б") : n < 1048576 ? Math.round(n / 1024) + uiLabel(" КБ") : (n / 1048576).toFixed(1) + uiLabel(" МБ");
const timeLabel = (t) => new Date(t * 1000).toLocaleTimeString(window.vpsDeskLanguage, { hour: "2-digit", minute: "2-digit" });
const uuid = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
function call(op, params = {}, onProgress = null) {
  return new Promise((resolve, reject) => {
    const req = ++number;
    pending.set(req, { resolve, reject, onProgress });
    window.webkit.messageHandlers.desk.postMessage({ req, op, params });
  });
}
window.deskReceive = (p) => {
  const c = pending.get(p.req);
  if (!c) return;
  if (p.progress) { c.onProgress?.(p.progress); return; }
  pending.delete(p.req);
  p.ok ? c.resolve(p.value) : c.reject(new Error(p.error || "Ошибка"));
};
window.deskStopped = () => {
  for (const t of pending.values()) t.reject(new Error("Локальная служба завершилась"));
  pending.clear();
  note("Локальная служба завершилась. Открой приложение заново.");
};
let currentNotice = "";
function note(t) {
  currentNotice = t;
  const n = $("#notice");
  n.hidden = !t;
  n.textContent = typeof t === "function" ? t() : appMessage(t);
}
function conn(ok) {
  network = ok;
  $("#conn").textContent = ok ? uiLabel("SSH подключён") : uiLabel("Нет связи с VPS");
  $("#connectionText").textContent = ok ? serverName : uiLabel("Переподключение автоматически");
}
function action(fn) {
  return async () => {
    if (actionBusy) return;
    actionBusy = true;
    try {
      note("");
      await fn();
    } catch (e) {
      if (e.message !== "Отменено") note(e.message);
    } finally {
      actionBusy = false;
    }
  };
}
async function refresh() {
  const home = await call("home");
  all = home.sessions;
  const changed = serverName !== home.server;
  serverName = home.server;
  if (changed) {
    network = null;
    lastLimits = null;
    setupLabel($("#clipboardFeedback"), () => "");
    showClipboardSettings();
  }
  if (!serverName || changed) {
    $("#conn").textContent = serverName || uiLabel("VPS не подключён");
    $("#connectionText").textContent = serverName ? uiLabel("Подключение по ключу") : uiLabel("Открой мастер настройки");
  }
  $("#homeNew").textContent = serverName ? uiLabel("Выбрать папку…") : uiLabel("Подключить VPS…");
  $("#vnc").disabled = $("#flow").disabled = $("#downloads").disabled = !serverName;
  $$(".limits").forEach((b) => b.disabled = !serverName);
  drawSide();
  return home.lastChat;
}
const sessionDate = (s) => new Date(s.created * 1000).toLocaleString(window.vpsDeskLanguage, {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
});
let sidebarFingerprint = "";
const chatTitle = (s) => s?.title || (s?.number ? uiLabel("Чат ") + s.number : uiLabel("Новый чат"));
function drawSide() {
  const key = JSON.stringify([id, all.map((s) => [s.id, s.path, s.title, s.status, s.phase])]);
  if (key === sidebarFingerprint) return;
  sidebarFingerprint = key;
  const projects = $("#projects"), sessions = $("#sessions");
  projects.replaceChildren();
  sessions.replaceChildren();
  $("#sideNav").hidden = !all.length;
  const active = all.find((s) => s.id === id) || all[0];
  const paths = new Set();
  function sideButton(list, name, label, title, selected, target, activity = "") {
    const b = el("button", "sideItem");
    b.append(icon(name), el("span", "", label));
    if (activity) b.append(el("small", "", activity));
    b.title = title;
    if (selected) b.setAttribute("aria-current", "true");
    b.onclick = action(() => target !== id && openTask(target));
    list.append(b);
  }
  for (const s of all) {
    if (!paths.has(s.path)) {
      paths.add(s.path);
      const row = el("div", "projectRow");
      projects.append(row);
      sideButton(row, "folder", s.name, s.path, active.path === s.path,
        s.path === active.path ? active.id : s.id);
      const remove = el("button", "removeProject");
      remove.append(icon("trash"));
      remove.title = t("Удалить проект", "Delete project", "删除项目") + " · " + s.name;
      remove.setAttribute("aria-label", remove.title);
      remove.onclick = action(() => removeProject(s));
      row.append(remove);
    }
    if (s.path !== active.path) continue;
    const label = chatTitle(s);
    const status = { missing: uiLabel("Копия на VPS утрачена"), closed: uiLabel("Завершён"), upload: uiLabel("Ожидает отправки") }[s.status];
    const activity = s.status === "open" && s.id !== id && s.phase !== "ready" ? states[s.phase] : "";
    sideButton(sessions, "bubble.left", label, [label, sessionDate(s), status || states[s.phase]].join(" · "),
      s.id === id, s.id, activity);
  }
}
async function removeProject(project) {
  const plan = await call("project-removal", {id: project.id});
  note(() => t("Удаление проекта…", "Deleting project…", "正在删除项目…"));
  try {
    await call("delete-project", {id: project.id, plan});
  } catch (error) {
    note("");
    await refresh();
    throw error;
  }
  for (const sid of plan.chats) {
    history.delete(sid);
    drafts.delete(sid);
    for (const agent of ["claude", "agy"]) modelSelections.delete(sid + "/" + agent);
  }
  const removedActive = plan.chats.includes(id);
  if (removedActive) {
    stopCLI();
    id = task = review = currentDetail = focusFile = snapshotSeq = null;
    selection.clear();
    $("#prompt").value = "";
    $("#messages").replaceChildren();
    $("#diffpane").replaceChildren();
    $("#chatFiles").replaceChildren();
  }
  await refresh();
  if (removedActive && all.length) await openTask(all[0].id);
  if (!all.length) {
    $("#workspace").hidden = $("#crumbSession").hidden = $("#quotaBtn").hidden = true;
    $("#chatQuota").hidden = true;
    $("#home").hidden = false;
    $("#location").textContent = uiLabel("Проекты");
    $("#location").title = "";
  }
  note(() => t("Проект удалён", "Project deleted", "项目已删除") + " · " + project.name);
}
async function openTask(sid) {
  stopCLI();
  $("#returnToChat").hidden = true;
  statusCLI("");
  if (id) drafts.set(id, $("#prompt").value);
  id = sid;
  const current = all.find((s) => s.id === sid);
  $("#prompt").value = drafts.get(sid) || "";
  $("#agent").value = $("#terminalAgent").value = current?.agent || "claude";
  $("#model").replaceChildren(new Option(uiLabel("Модель сеанса"), ""));
  delete $("#model").dataset.key;
  $("#model").disabled = true;
  chatLimit = 400;
  $("#discard").hidden = true;
  task = null;
  $("#workspaceSync").hidden = true;
  $("#logApproval").hidden = true;
  $("#mcpOpen").hidden = $("#mcpAsk").hidden = true;
  review = null;
  snapshotSeq = null;
  focusFile = null;
  selection.clear();
  $("#filter").value = "";
  drawFiles();
  $("#chatQuota").hidden = true;
  $("#quotaBtn").setAttribute("aria-expanded", "false");
  $("#sessionActions").open = false;
  $("#chatReview").hidden = $("#changeBadge").hidden = $("#snapshotCaption").hidden = true;
  $("#chatFiles").replaceChildren();
  $("#messages").replaceChildren();
  chatFingerprint = "";
  $("#workspace").hidden = $("#quotaBtn").hidden = false;
  $("#home").hidden = true;
  $("#diffpane").replaceChildren(el("div", "empty", uiLabel("Выбери файл для сравнения.")));
  $("#projectTitle").textContent = chatTitle(current);
  $("#location").textContent = current?.name || uiLabel("Проект");
  $("#location").title = current?.path || "";
  $("#crumbSession").hidden = false;
  setTab("chat");
  sizePrompt();
  drawSide();
  let v = await call("view", { id: sid, after: lastSeq(sid), opened: true });
  if (id !== sid) return;
  update(v);
  while (v.events.length === 250) {
    v = await call("view", { id: sid, after: lastSeq(sid) });
    if (id !== sid) return;
    update(v);
  }
  if (v.review) {
    try { await loadChanges(false); } catch (e) { if (id === sid) note(e.message); }
  }
  if (id !== sid) return;
  setTab(v.status === "closed" || v.status === "missing" ? "review" : "chat");
  if (v.status === "missing")
    note("Временная копия на VPS завершена. На Mac доступен последний полученный снимок.");
  if (v.status === "upload") note("Снимок подготовлен на Mac. Нажми «Повторить отправку».");
}
function update(v) {
  const existing = history.get(v.id) || [];
  let last = existing.length ? existing[existing.length - 1].seq : 0;
  for (const e of v.events || [])
    if (e.seq > last) {
      existing.push(e);
      last = e.seq;
    }
  history.set(v.id, existing);
  const s = all.find((x) => x.id === v.id);
  if (s) {
    s.phase = v.phase;
    s.status = v.status;
    if (!s.title) {
      const first = existing.find((e) => e.kind === "user");
      if (typeof first?.body?.text === "string") s.title = first.body.text.trim().split("\n")[0].slice(0, 120);
    }
  }
  if (id !== v.id) {
    drawSide();
    return;
  }
  task = v;
  renderWorkspaceSync(v);
  $("#projectTitle").textContent = chatTitle(s);
  $("#location").textContent = v.name;
  $("#location").title = v.path;
  $("#phase").textContent =
    v.status === "missing"
      ? uiLabel("Копия завершена на VPS")
      : v.status === "closed"
        ? uiLabel("Завершён")
        : v.outbox
          ? uiLabel("Ждёт отправки")
          : states[v.phase] || v.phase;
  $("#finish").hidden = v.status === "closed";
  $("#sessionActions").hidden = v.status === "closed";
  $("#phase").hidden = v.status === "open" && v.phase === "ready" && !v.outbox;
  $("#stop").hidden =
    v.status !== "open" || (!v.outbox && !["running", "queued", "permission"].includes(v.phase));
  $("#send").disabled =
    !!v.outbox || ["closed", "missing"].includes(v.status) || (v.status === "open" && v.phase !== "ready");
  const retry = v.status === "upload";
  $("#sendLabel").hidden = !retry;
  $("#send img").hidden = retry;
  $("#send").setAttribute("aria-label", retry ? uiLabel("Повторить отправку") : uiLabel("Отправить сообщение"));
  $("#send").title = retry ? uiLabel("Повторить отправку") : uiLabel("Отправить (⌘ Enter)");
  $("#returnToChat").hidden = !v.terminalInstance || v.phase !== "terminal";
  if (v.phase === "terminal") $("#send").title = uiLabel("Сначала выйди из CLI в терминале этой задачи.");
  $("#agent").disabled = v.status !== "open" || v.phase !== "ready" || !!v.outbox;
  updateModels();
  renderReviewControls();
  renderCLI();
  $("#grant").disabled = v.status !== "open";
  $("#prompt").disabled = v.status !== "open";
  renderMessages();
  renderGrant();
  renderChatMcp(v);
  renderQuota();
  drawSide();
}
let chatFingerprint = "";
function updateModels() {
  const agent = $("#agent").value, key = id + "/" + agent, select = $("#model");
  const blocked = !task || $("#agent").disabled;
  let list = modelLists.get(key);
  if (!list && !blocked) {
    list = { loading: true };
    modelLists.set(key, list);
    call("models", { id, agent })
      .then((r) => {
        modelLists.set(key, { choices: r.models || [], legacy: r.legacy });
        const previous = modelSelections.get(key);
        if (previous && !r.models?.some((m) => m.id === previous)) {
          modelSelections.delete(key);
          if (key === id + "/" + $("#agent").value) note("Выбранная модель исчезла из списка. Проверь модель перед отправкой.");
        }
      })
      .catch(() => modelLists.set(key, { choices: [], failed: true }))
      .finally(() => {
        if (key === id + "/" + $("#agent").value) updateModels();
      });
  }
  const choices = list?.choices || [];
  const chosen = modelSelections.get(key) || "";
  // Polling runs while a native select menu may be open.
  if (select.dataset.key !== key || select.renderedList !== list || select.dataset.chosen !== chosen) {
    const options = [new Option(list?.loading ? uiLabel("Загрузка моделей…") : uiLabel("Модель сеанса"), "")];
    for (const m of choices) options.push(new Option(m.name, m.id));
    if (chosen && !choices.some((m) => m.id === chosen)) options.push(new Option(chosen, chosen));
    if (list && !list.loading && !list.legacy)
      options.push(new Option(choices.length ? uiLabel("Обновить список…") : uiLabel("Повторить загрузку…"), refreshModelsValue));
    select.replaceChildren(...options);
    select.value = chosen;
    select.dataset.key = key;
    select.dataset.chosen = chosen;
    select.renderedList = list;
  }
  select.disabled = blocked || !list || !!list.loading || !!list.legacy;
  select.title = list?.legacy ? uiLabel("Сеанс открыт прежней версией. Выбор модели доступен в новом сеансе.")
    : list?.failed ? uiLabel("Не удалось получить модели с VPS. Открой список для повторной загрузки.")
    : uiLabel("Модель для следующего сообщения");
}
$("#agent").onchange = () => {
  const sid = id, agent = $("#agent").value;
  const current = all.find((s) => s.id === sid);
  if (!current) return;
  current.agent = agent;
  call("select-agent", { id: sid, agent }).catch(() => {
    if (id === sid) note("Не удалось сохранить выбранного агента на Mac.");
  });
  updateModels();
};
$("#model").onchange = () => {
  const key = id + "/" + $("#agent").value;
  if ($("#model").value === refreshModelsValue) modelLists.delete(key);
  else modelSelections.set(key, $("#model").value);
  updateModels();
};
function renderMessages() {
  if (!task) return;
  const es = history.get(id) || [],
    fp = id + "-" + es.length + "-" + task.phase + "-" + chatLimit;
  if (fp !== chatFingerprint) {
    chatFingerprint = fp;
    const area = $("#messages"), thread = $("#chatThread"),
      near = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 70;
    area.replaceChildren();
    const shown = es.slice(-chatLimit);
    if (es.length > chatLimit) {
      const previous = el("button", "link", uiLabel("Ещё сообщения выше · ") + (es.length - chatLimit));
      previous.onclick = () => {
        chatLimit += 400;
        renderMessages();
      };
      area.append(previous);
    }
    let previous = null;
    for (const e of shown) {
      if (e.kind === "end" || e.kind === "permission") continue;
      const b = e.body || {};
      if (e.kind === "delta" && previous && previous.kind === "delta" && previous.turn === b.turn) {
        previous.node.textContent += b.text;
        continue;
      }
      const type = e.kind === "delta" ? "assistant" : e.kind;
      const n = el("div", "msg " + type),
        who = el(
          "div",
          "who",
          type === "user"
            ? uiLabel("Ты")
            : type === "assistant"
              ? labels[b.agent] || uiLabel("Агент")
              : type === "tool"
                ? uiLabel("Инструмент")
                : type === "error"
                  ? uiLabel("Сообщение CLI")
                  : type === "log_request"
                    ? uiLabel("Запрос логов")
                    : uiLabel("Сеанс"),
        );
      const body = el(
        "div",
        "body",
        (["notice", "system", "status", "error"].includes(type) ? appMessage(b.text) : b.text) ||
          (type === "log_request" ? (b.service || uiLabel("Разрешённый сервис")) + " · " + b.minutes + uiLabel(" мин") : ""),
      );
      if (type === "user" || type === "assistant") {
        const stamp = el("time", "stamp");
        const date = new Date(e.ts * 1000);
        if (e.ts && Number.isFinite(date.getTime())) {
          stamp.dateTime = date.toISOString();
          const day = date.toDateString() === new Date().toDateString()
            ? uiLabel("Сегодня") : date.toLocaleDateString(window.vpsDeskLanguage, { day: "numeric", month: "short" });
          stamp.textContent = day + ", " + timeLabel(e.ts);
        }
        const avatar = el("span", "avatar");
        avatar.append(icon(type === "user" ? "person" : "chevron.left.forwardslash.chevron.right"));
        n.append(avatar);
        if (type === "assistant") {
          who.append(stamp);
          n.append(who, body);
        } else {
          n.setAttribute("aria-label", uiLabel("Твоё сообщение"));
          n.append(body, stamp);
        }
      } else n.append(who, body);
      area.append(n);
      previous = { kind: e.kind, turn: b.turn, node: body };
    }
    if (!shown.length)
      area.append(
        el(
          "div",
          "empty",
          task.status === "open"
            ? uiLabel("Выбери агента и отправь первое сообщение.")
            : uiLabel("В этом сеансе нет сообщений."),
        ),
      );
    if (near || es.length < 4) thread.scrollTop = thread.scrollHeight;
  }
  $("#chatReview").hidden = !review && !(task.status === "open" && task.phase === "ready" &&
    es.some((e) => e.kind === "end" || e.kind === "delta"));
  const box = $("#permissions"),
    p = task.permission;
  box.hidden = !p;
  if (p) {
    box.replaceChildren(el("strong", "", uiLabel("Разрешить ") + p.title + "?"), el("pre", "", p.details));
    for (const yes of [false, true]) {
      const b = el("button", yes ? "primary" : "outline", yes ? uiLabel("Разрешить один раз") : uiLabel("Отклонить"));
      b.onclick = action(async () => {
        await call("permit", { id, request: p.id, allow: yes });
        box.hidden = true;
      });
      box.append(b);
    }
  }
}
function setTab(t, path = null) {
  if (tab === "terminal" && t !== tab) { stopCLI(); statusCLI(""); }
  tab = t;
  $$(".tab").forEach((x) => {
    const active = x.dataset.tab === t;
    x.classList.toggle("on", active);
    x.setAttribute("aria-pressed", String(active));
  });
  for (const k of ["chat", "terminal", "review", "logs"]) $("#" + k).hidden = k !== t;
  if (task) renderWorkspaceSync(task);
  if (t === "terminal") renderCLI();
  $("#sessionActions").open = false;
  if (t !== "review" || capturing) return;
  if (review?.files.length && (path || !focusFile)) {
    showFile(path || review.files[0].path).catch((e) => note(e.message));
  } else if (task?.review && !review) loadChanges(false).catch((e) => note(e.message));
}
$$(".tab").forEach((b) => (b.onclick = () => setTab(b.dataset.tab)));
document.addEventListener("click", (e) => {
  if (!e.target.closest("#sessionActions")) $("#sessionActions").open = false;
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("#sessionActions").open) {
    $("#sessionActions").open = false;
    $("#sessionActions summary").focus();
  }
});
function renderWorkspaceSync(v) {
  const sync = v.workspace;
  $("#workspaceSync").hidden = v.status !== "open" || (!sync && tab !== "review");
  if ($("#workspaceSync").hidden) return;
  $("#syncEnabled").checked = !!sync?.enabled;
  $("#syncFolder").textContent = sync?.folder ? "~/" + sync.folder :
    t("Рабочая копия этого чата", "This chat’s working copy", "此聊天的工作副本");
  const labels = {
    conflict: t("Конфликт с версией на VPS", "Conflicts with the VPS version", "与 VPS 版本冲突"),
    missing: t("Удалён на Mac, сохранён на VPS", "Removed on Mac, kept on VPS", "已在 Mac 删除，VPS 版本保留"),
    sensitive: t("Пропущен при проверке на секреты", "Skipped by the secret check", "因敏感信息已跳过"),
    unreadable: t("Не удалось прочитать файл", "Could not read the file", "无法读取文件"),
  };
  const lines = Object.entries(sync?.problems || {}).map(([n, issue]) => labels[issue] + " · " + n);
  if (sync?.error) lines.unshift(sync.error);
  if (!lines.length && sync?.enabled && sync.lastCheck)
    lines.push(t("Проверено", "Checked", "已检查") + " · " + timeLabel(sync.lastCheck));
  const text = lines.join("\n");
  if ($("#syncStatus").textContent !== text) $("#syncStatus").textContent = text;
}
$("#syncEnabled").onchange = async (e) => {
  const box = e.target, sid = id;
  box.disabled = true;
  try {
    const v = await call("sync-toggle", {id: sid, enabled: box.checked});
    if (sid === id) update(v);
  } catch (error) {
    if (sid === id && task) renderWorkspaceSync(task);
    note(error.message);
  } finally { box.disabled = false; }
};
$("#linkWorkspace").onchange = () => {
  $("#folderOptions").hidden = !$("#linkWorkspace").checked;
  pickCount();
};
$("#remoteFolder").oninput = pickCount;
function showProjectProgress(title, event) {
  const panel = $("#projectProgress");
  const stages = {
    scan: t("Читаем список файлов на Mac…", "Reading the file list on your Mac…", "正在读取 Mac 上的文件列表…"),
    prepare: t("Проверяем файлы и собираем снимок на Mac…", "Checking files and preparing the snapshot on your Mac…", "正在检查文件并在 Mac 上创建快照…"),
    upload: t("Передаём снимок и создаём рабочую копию на VPS…", "Sending the snapshot and creating the VPS working copy…", "正在传输快照并在 VPS 上创建工作副本…"),
    open: t("Открываем чат…", "Opening the chat…", "正在打开聊天…"),
  };
  $("#projectProgressTitle").textContent = title;
  let detail = stages[event.stage];
  if (event.files !== undefined) detail += " · " + t("Файлов", "Files", "文件数") + ": " + event.files;
  if (event.bytes !== undefined) detail += " · " + t("Архив", "Archive", "压缩包") + ": " + fmt(event.bytes);
  $("#projectProgressStep").textContent = detail;
  panel.hidden = false;
}

async function pick() {
  let p;
  try {
    p = await call("pick", {}, event => showProjectProgress(t("Открываем папку проекта", "Opening the project folder", "正在打开项目文件夹"), event));
  } finally { $("#projectProgress").hidden = true; }
  if (!p) return;
  picking = p;
  $("#linkWorkspace").checked = false;
  $("#folderOptions").hidden = true;
  $("#remoteFolder").value = "projects/" + p.name;
  picked = new Set(p.files.filter((f) => f.selected).map((f) => f.path));
  $("#pickTitle").textContent = p.name;
  $("#pickPath").textContent = p.path + uiLabel(" · отметь файлы для рабочей копии");
  $("#pickFilter").value = "";
  drawPick();
  $("#picker").showModal();
}
function visiblePick() {
  const q = $("#pickFilter").value.toLowerCase();
  return picking.files.filter((f) => f.path.toLowerCase().includes(q));
}
let pickCap = 350;
function drawPick() {
  if (!picking) return;
  const data = visiblePick(),
    box = $("#pickFiles");
  box.replaceChildren();
  for (const f of data.slice(0, pickCap)) {
    const l = el("label", "pickrow"),
      c = el("input");
    c.type = "checkbox";
    c.checked = picked.has(f.path);
    c.onchange = () => {
      if (c.checked) picked.add(f.path);
      else picked.delete(f.path);
      pickCount();
    };
    l.append(c, el("span", "", f.path), el("small", "", fmt(f.size)));
    box.append(l);
  }
  if (data.length > pickCap) {
    const b = el("button", "more", uiLabel("Показать ещё"));
    b.onclick = () => {
      pickCap += 350;
      drawPick();
    };
    box.append(b);
  }
  pickCount();
}
function pickCount() {
  const size = picking.files.reduce((s, f) => s + (picked.has(f.path) ? f.size : 0), 0);
  $("#pickCount").textContent = picked.size + uiLabel(" файлов · ") + fmt(size);
  const linked = $("#linkWorkspace").checked;
  $("#start").disabled = !picked.size || size > 240 * 1024 * 1024 || (linked && !$("#remoteFolder").value.trim());
  $("#start").textContent = linked ? t("Подключить папку", "Connect folder", "连接文件夹") : uiLabel("Создать копию на VPS");
}
$("#new").onclick = $("#homeNew").onclick = action(() => serverName ? pick() : openSetup());
function chooseFlaggedFiles(review) {
  const dialog = $("#sensitiveReview"), list = $("#sensitiveFiles"), selected = new Set();
  const safe = review.total - review.paths.length;
  const update = () => {
    const count = safe + selected.size;
    $("#sensitiveCount").textContent = t(
      `Без предупреждений: ${safe}. Всего к копированию: ${count}.`,
      `Files without warnings: ${safe}. Total to copy: ${count}.`,
      `未触发警告的文件：${safe}。共复制 ${count} 个文件。`);
    $("#sensitiveCopy").disabled = !count;
  };
  $("#sensitiveHost").textContent = t("Сервер", "Server", "服务器") + " · " + review.host;
  list.replaceChildren();
  for (const path of review.paths) {
    const label = el("label", "pickrow"), box = document.createElement("input");
    box.type = "checkbox";
    box.onchange = () => {
      if (box.checked) selected.add(path);
      else selected.delete(path);
      update();
    };
    label.append(box, el("span", "", path));
    list.append(label);
  }
  update();
  return new Promise(resolve => {
    let decision = null;
    $("#sensitiveCancel").onclick = () => dialog.close();
    $("#sensitiveCopy").onclick = () => { decision = Array.from(selected); dialog.close(); };
    dialog.addEventListener("close", () => resolve(decision), {once: true});
    dialog.showModal();
  });
}
async function createAndOpen(op, params, name) {
  const title = (op === "new-chat" ? t("Создаём чат", "Creating a chat", "正在创建聊天")
    : t("Создаём проект", "Creating project", "正在创建项目")) + " · " + name;
  const report = event => showProjectProgress(title, event);
  report({stage: op === "retry" ? "upload" : "prepare", files: params.files?.length});
  try {
    let result = await call(op, params, report);
    while (result.fileReview) {
      $("#projectProgress").hidden = true;
      const {token} = result.fileReview;
      const include = await chooseFlaggedFiles(result.fileReview);
      if (include !== null) report({stage: "prepare"});
      result = await call("confirm-files", {token, include}, report);
      if (include === null) return false;
    }
    report({stage: "open"});
    await refresh();
    await openTask(result.id || params.id);
    note(result.warning || (() => t("Рабочая копия готова на VPS", "Working copy ready on the VPS", "VPS 工作副本已就绪") + " · " + name));
    return true;
  } finally { $("#projectProgress").hidden = true; }
}
$("#newChat").onclick = action(async () => {
  if (id && await createAndOpen("new-chat", {id}, all.find(s => s.id === id).name)) $("#prompt").focus();
});
$("#dismiss").onclick = () => $("#picker").close();
$("#pickFilter").oninput = () => {
  pickCap = 350;
  drawPick();
};
$("#pickAll").onclick = () => {
  visiblePick().forEach((x) => picked.add(x.path));
  drawPick();
};
$("#pickNone").onclick = () => {
  visiblePick().forEach((x) => picked.delete(x.path));
  drawPick();
};
$("#start").onclick = action(async () => {
  const v = picking;
  $("#picker").close();
  const created = await createAndOpen("create", {token: v.token, files: Array.from(picked),
    workspace: $("#linkWorkspace").checked ? $("#remoteFolder").value.trim() : ""}, v.name);
  if (!created) $("#picker").showModal();
});
async function openScreen() {
  const result = await call("vnc");
  if (result.warning) note(result.warning);
}
$("#vnc").onclick = action(openScreen);
async function openDesktop(target) {
  await call("desktop", { target });
  await openScreen();
}
$("#flow").onclick = action(() => openDesktop("flow"));
$("#send").onclick = action(async () => {
  if (!task) return;
  if (task.status === "upload") {
    return createAndOpen("retry", {id}, all.find(s => s.id === id).name);
  }
  const t = $("#prompt").value.trim();
  if (!t) { $("#prompt").focus(); return; }
  const agent = $("#agent").value;
  const r = await call("send", { id, text: t, agent, model: modelSelections.get(id + "/" + agent) || "", messageId: uuid() });
  $("#prompt").value = "";
  sizePrompt();
  if (r.queued) update(await call("view", { id, after: lastSeq(id) }));
  if (r.queued) note("Сообщение в очереди на Mac. Оно отправится после восстановления SSH.");
  await tick();
});
function sizePrompt() {
  const prompt = $("#prompt");
  prompt.style.height = "auto";
  prompt.style.height = Math.min(prompt.scrollHeight, 100) + "px";
}
$("#prompt").oninput = sizePrompt;
$("#prompt").onkeydown = (e) => {
  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
    e.preventDefault();
    $("#send").click();
  }
};
$("#stop").onclick = action(async () => {
  const r = await call("cancel", { id });
  if (r.localOnly) note("Сообщение снято из локальной очереди. Остановка на VPS пока не подтверждена.");
  await tick();
});
$("#endCLI").onclick = action(async () => {
  const sid = id, instance = task?.terminalInstance;
  if (!instance) return;
  await call("end-cli", {id: sid, instance});
  const v = await call("tick", {id: sid, after: lastSeq(sid)});
  update(v);
  if (sid === id) $("#prompt").focus();
});
$("#finish").onclick = action(async () => {
  $("#sessionActions").open = false;
  try {
    await call("finish", { id });
  } catch (e) {
    if (e.message !== "Отменено") $("#discard").hidden = false;
    throw e;
  }
  await refresh();
  await openTask(id);
  setTab("review");
  note("Результат сохранён на Mac. Временная копия на VPS закрыта.");
});
$("#discard").onclick = action(async () => {
  $("#sessionActions").open = false;
  await call("discard", { id });
  await refresh();
  await openTask(id);
  note("Рабочая копия на VPS удалена.");
});
function claudeWindows(q) {
  if (!q) return [];
  const windows = [];
  for (const [key, period] of [["five_hour", "5 ч"], ["seven_day", "7 д"]]) {
    const event = q.rateLimitType === key;
    if (!q[key] && !event) continue;
    const used = q[key]?.used_percentage ?? (event && Number.isFinite(q.utilization) ? 100 * q.utilization : null);
    windows.push({ name: "Claude · " + uiLabel(period), remaining: Number.isFinite(used) ? 100 - used : null,
      reset: q[key]?.resets_at ?? q.resetsAt, status: event ? q.status : null });
  }
  if (!windows.length && q.rateLimitType)
    windows.push({ name: "Claude · " + q.rateLimitType, remaining: Number.isFinite(q.utilization) ? 100 * (1 - q.utilization) : null,
      reset: q.resetsAt, status: q.status });
  return windows;
}
function agyWindows(value) {
  const rows = [];
  function walk(node, label, depth) {
    if (!node || typeof node !== "object" || depth > 8) return;
    if (Array.isArray(node)) {
      node.forEach((v) => walk(v, label, depth + 1));
      return;
    }
    const name = node.displayName || node.display_name || node.label || node.model || node.name || label;
    const fields = Object.entries(node), remaining = fields.find(
      ([k, v]) => Number.isFinite(v) && /remaining.?fraction|remaining.?percent|percent.?remaining/i.test(k));
    if (remaining) {
      const [k, v] = remaining;
      rows.push({ name: String(name || "Antigravity"), remaining: /fraction/i.test(k) ? v * 100 : v,
        reset: node.resetTime || node.reset_time || node.resetsAt || node.resetAt });
    }
    for (const [k, v] of fields)
      if (v && typeof v === "object") walk(v, typeof name === "string" && name ? name : k, depth + 1);
  }
  walk(value, "", 0);
  return rows;
}
function displayWindow(row) {
  const raw = row.reset;
  const reset = raw ? new Date(typeof raw === "number" && raw < 1e12 ? raw * 1000 : raw) : null;
  const expired = reset && reset.getTime() <= Date.now();
  const remaining = !expired && Number.isFinite(row.remaining) && row.remaining >= 0 && row.remaining <= 100
    ? row.remaining : null;
  const pct = remaining === null ? "—" : remaining.toLocaleString(window.vpsDeskLanguage, { maximumFractionDigits: 1 }) + "%";
  let detail = row.name;
  if (remaining !== null) detail += uiLabel(" · осталось ") + pct;
  else if (expired) detail += " · " + uiLabel("Период завершён");
  else detail += " · " + uiLabel("Процент недоступен");
  if (row.status && !expired) {
    const statuses = { allowed: "Доступен", allowed_warning: "Близко к лимиту", rejected: "Лимит исчерпан" };
    detail += " · " + uiLabel(statuses[row.status] || row.status);
  }
  if (reset && Number.isFinite(reset.getTime()))
    detail += uiLabel(" · сброс ") + reset.toLocaleString(window.vpsDeskLanguage);
  return { name: row.name, remaining, pct, detail };
}
function quotaMeter(row, label) {
  const meter = el("span", "quotaMeter");
  const ring = el("span", "quotaRing");
  ring.setAttribute("aria-hidden", "true");
  if (row?.remaining != null) ring.style.setProperty("--remaining", row.remaining + "%");
  else ring.classList.add("unknown");
  const name = label || row.name;
  meter.title = row?.detail || name + " · " + uiLabel("Процент недоступен");
  meter.append(ring, el("span", "meterName", name), el("strong", "", row?.pct || "—"));
  return meter;
}
function renderQuota() {
  const meters = $("#quotaMeters");
  meters.replaceChildren();
  if (!serverName) {
    $$(".quotaDetails").forEach((box) => box.textContent = uiLabel("Для запроса лимитов подключи VPS."));
    $$(".loginActions").forEach((box) => box.replaceChildren());
    return;
  }
  const q = lastLimits?.claudeQuota;
  const claude = claudeWindows(q).map(displayWindow);
  const agy = agyWindows(lastLimits?.agy).map(displayWindow);
  if (claude.length) meters.append(...claude.map(row => quotaMeter(row)));
  else meters.append(quotaMeter(null, "Claude"));
  // The tightest Antigravity window goes in the sidebar. Details list all models and windows.
  const tightest = agy.reduce((best, row) =>
    row.remaining != null && (!best || row.remaining < best.remaining) ? row : best, null);
  meters.append(quotaMeter(tightest || agy[0], "Antigravity"));
  const rows = claude.map(row => row.detail);
  if (claude.length && claude.every(row => row.remaining === null))
    rows.push(uiLabel("Текущий лимит можно проверить командой /usage в Claude."));
  if (lastLimits?.claudeCached && q?.observed)
    rows.push(uiLabel("Данные сеанса от ") + new Date(q.observed * 1000).toLocaleString(window.vpsDeskLanguage));
  if (!claude.length)
    rows.push(lastLimits?.claudeLogin === false ? uiLabel("Claude Code · для входа выполни claude auth login на VPS")
      : lastLimits ? uiLabel("Claude · процент недоступен. Подробнее в /usage.") : uiLabel("Получаю данные от CLI…"));
  if (agy.length) rows.push(...agy.map(row => /antigravity/i.test(row.name) ? row.detail : "Antigravity · " + row.detail));
  else if (lastLimits?.agy) rows.push("Antigravity · " + uiLabel("Процент недоступен") + "\n" + JSON.stringify(lastLimits.agy, null, 2).slice(0, 3500));
  else rows.push(appMessage(lastLimits?.agyError) || uiLabel("Antigravity · обнови квоту"));
  for (const box of $$(".loginActions")) {
    box.replaceChildren();
    for (const [target, label, show] of [
      ["claude-login", uiLabel("Войти в Claude Code на VPS"), lastLimits?.claudeLogin === false],
      ["agy-login", uiLabel("Войти в Antigravity на VPS"), !!lastLimits?.agyError],
    ])
      if (show) {
        const b = el("button", "link", label);
        b.onclick = action(() => openDesktop(target));
        box.append(b);
      }
  }
  if (lastLimits?.at) rows.push(uiLabel("Обновлено ") + timeLabel(lastLimits.at));
  $$(".quotaDetails").forEach((n) => (n.textContent = rows.join("\n")));
}
async function refreshLimits() {
  const server = serverName;
  const result = await call("limits");
  if (server !== serverName) return;
  lastLimits = { ...result, at: Date.now() / 1000 };
  renderQuota();
}
$$(".limits").forEach((button) => button.onclick = action(refreshLimits));
$("#quotaBtn").onclick = () => {
  $("#chatQuota").hidden = !$("#chatQuota").hidden;
  $("#quotaBtn").setAttribute("aria-expanded", String(!$("#chatQuota").hidden));
};
function renderChatFiles() {
  const files = review?.files || [], badge = $("#changeBadge"), list = $("#chatFiles");
  badge.textContent = String(files.length);
  badge.hidden = !files.length;
  list.replaceChildren();
  if (!review) return;
  $("#chatReview").hidden = false;
  $("#snapshotCaption").hidden = !files.length;
  list.setAttribute("aria-label", uiLabel("Файлы последнего снимка"));
  if (!files.length) {
    list.append(el("small", "snapshotNote", uiLabel("В последнем снимке нет изменений.")));
    return;
  }
  for (const f of files.slice(0, 3)) {
    const b = el("button", "chatFile");
    const change = { add: uiLabel("Добавлен"), delete: uiLabel("Удалён"), edit: uiLabel("Изменён") }[f.kind] || uiLabel("Изменён");
    b.append(icon("doc"), el("span", "fileName", f.path),
      el("span", "changeKind", { add: "+", delete: "−", edit: "+ −" }[f.kind] || ""));
    b.title = change + " · " + f.path + uiLabel(" · последний снимок");
    b.setAttribute("aria-label", change + " · " + f.path + uiLabel(". Открыть сравнение"));
    b.onclick = () => setTab("review", f.path);
    list.append(b);
  }
  if (files.length > 3) {
    const more = el("button", "extraFiles", uiLabel("Ещё файлов · ") + (files.length - 3));
    more.onclick = () => setTab("review");
    list.append(more);
  }
}
$("#reviewFromChat").onclick = action(async () => {
  const canCapture = task?.status === "open" && task.phase === "ready" && !task.outbox;
  if (canCapture && !selection.size && (!review || (network !== false && snapshotSeq !== lastSeq(id)))) {
    try { await fetchChanges(); }
    catch (e) {
      if (!review) throw e;
      note(() => uiLabel("Открыт сохранённый снимок. Обновить его не удалось. ") + appMessage(e.message));
    }
  }
  setTab("review");
});
let reviewRequest = 0;
async function loadChanges(fresh) {
  if (!fresh && capturing) return;
  const sid = id, request = ++reviewRequest, seq = lastSeq(id);
  const r = await call(fresh ? "snapshot" : "changes", { id: sid });
  if (id !== sid || request !== reviewRequest) return;
  const changed = !review || review.rev !== r.rev;
  if (changed) {
    focusFile = null;
    selection.clear();
  } else {
    const available = new Set(r.files.filter((f) => f.status === "available").map((f) => f.path));
    for (const path of selection.keys()) if (!available.has(path)) selection.delete(path);
  }
  review = r;
  if (fresh) snapshotSeq = seq;
  drawFiles();
  renderChatFiles();
  $("#diffpane").replaceChildren(
    el(
      "div",
      "empty",
      r.files.length ? uiLabel("Выбери файл для сравнения.") : uiLabel("Снимок совпадает с исходным проектом."),
    ),
  );
  if (tab === "review" && r.files.length) await showFile(focusFile || r.files[0].path);
}
async function fetchChanges() {
  capturing = true;
  renderReviewControls();
  try {
    await loadChanges(true);
  } finally {
    capturing = false;
    renderReviewControls();
  }
}
$("#capture").onclick = action(fetchChanges);
$("#filter").oninput = drawFiles;
function drawFiles() {
  const list = $("#changedFiles");
  list.replaceChildren();
  const files = review?.files || [];
  let q = $("#filter").value.toLowerCase();
  for (const group of ["Код", "Тесты", "Сгенерированные"]) {
    const fs = files.filter((f) => f.group === group && f.path.toLowerCase().includes(q));
    if (!fs.length) continue;
    const section = el("details");
    section.open = group !== "Сгенерированные" || !!q;
    section.append(el("summary", "group", uiLabel(group) + " · " + fs.length));
    for (const f of fs) {
      const row = el("div", "file" + (focusFile === f.path ? " sel" : "")),
        ck = el("input");
      ck.type = "checkbox";
      ck.checked = selection.has(f.path);
      ck.indeterminate = Array.isArray(selection.get(f.path));
      ck.disabled = f.status !== "available";
      ck.title = uiLabel("Принять весь файл");
      ck.setAttribute("aria-label", uiLabel("Принять весь файл ") + f.path);
      ck.onchange = () => {
        if (ck.checked) selection.set(f.path, null);
        else selection.delete(f.path);
        drawFiles();
        if (focusFile === f.path) showFile(f.path).catch((e) => note(e.message));
      };
      const b = el("button", "", f.path);
      b.title = f.path;
      b.onclick = action(() => showFile(f.path));
      row.append(
        ck,
        el(
          "span",
          "kind",
          f.status === "conflict"
            ? "⚠"
            : f.status === "done"
              ? "✓"
              : { add: "+", delete: "−", edit: "~" }[f.kind],
        ),
        b,
      );
      section.append(row);
    }
    list.append(section);
  }
  renderReviewControls();
}
function renderReviewControls() {
  $("#review").classList.toggle("capturing", capturing);
  $("#capture").disabled = capturing || task?.status !== "open" || !["ready", "terminal"].includes(task.phase);
  $("#reviewFromChat").disabled = capturing;
  $("#reviewFromChat").textContent = uiLabel(capturing ? "Получаю изменения…" : "Проверить изменения");
  const count = $("#reviewCount");
  let status = review ? review.files.length + uiLabel(" изменённых файлов") : "";
  if (capturing) status = uiLabel("Получаю изменения…");
  if (count.textContent !== status) count.textContent = status;
  const applying = !capturing && selection.size > 0;
  $("#apply").disabled = !applying;
  $("#apply").className = applying ? "primary" : "outline";
  $("#capture").className = applying ? "outline" : "primary";
  $("#apply").textContent = applying ? uiLabel("Применить на Mac · ") + selection.size : uiLabel("Применить на Mac");
}
async function showFile(n) {
  const sid = id, revision = review?.rev;
  focusFile = n;
  drawFiles();
  const d = await call("detail", { id: sid, path: n });
  if (id !== sid || focusFile !== n || review?.rev !== revision) return;
  currentDetail = { sid, revision, path: n, data: d };
  renderDetail(n, d);
}
let currentDetail = null;
function renderDetail(n, d) {
  const pane = $("#diffpane"),
    f = review.files.find((f) => f.path === n);
  pane.replaceChildren(el("div", "diffhead", n));
  if (f.status === "conflict")
    pane.append(
      el(
        "div",
        "scrollnote conflict",
        review.rootAvailable === false
          ? uiLabel("Исходная папка на Mac недоступна. Сравнение сохранено.")
          : uiLabel("Конфликт. Файл на Mac изменён после создания или принятия снимка. Автоприменение заблокировано."),
      ),
    );
  if (f.status === "done") pane.append(el("div", "scrollnote", uiLabel("Эти изменения уже есть на Mac.")));
  if (d.modeChanged) pane.append(el("div", "scrollnote", uiLabel("Изменился признак исполняемого файла.")));
  if (d.binary) {
    pane.append(el("div", "scrollnote", uiLabel("Двоичный или крупный файл. Приёмка возможна целиком.")));
    for (const [label, v] of [
      [uiLabel("Было"), d.before],
      [uiLabel("Стало"), d.after],
    ])
      if (v) pane.append(el("div", "scrollnote", label + " · " + fmt(v[2]) + " · SHA-256 " + v[0]));
    return;
  }
  if (!d.hunks.length) pane.append(el("div", "scrollnote", uiLabel("Изменились свойства или наличие пустого файла.")));
  const fragments = document.createDocumentFragment();
  d.hunks.forEach((h, idx) => {
    const section = el("details", "hunkgroup"),
      head = el("summary", "hunkhead");
    section.open = idx < 8;
    if (d.partial && f.status === "available") {
      const ck = el("input");
      ck.type = "checkbox";
      ck.setAttribute("aria-label", uiLabel("Принять фрагмент ") + (idx + 1));
      ck.checked = selection.has(n) && (selection.get(n) === null || selection.get(n).includes(idx));
      ck.onclick = (e) => e.stopPropagation();
      ck.onchange = () => {
        const set = new Set(selection.get(n) === null ? d.hunks.map((_, i) => i) : selection.get(n) || []);
        ck.checked ? set.add(idx) : set.delete(idx);
        if (set.size) selection.set(n, [...set]);
        else selection.delete(n);
        drawFiles();
      };
      head.append(ck);
    }
    const plus = h.lines.filter((l) => l[0] === "+").length,
      minus = h.lines.filter((l) => l[0] === "-").length;
    head.append(
      el("strong", "", h.at + uiLabel(" · фрагмент ") + (idx + 1)),
      el("span", "", "+" + plus + "  −" + minus),
    );
    section.append(head);
    let rendered = false;
    function populate() {
      if (rendered || !section.open) return;
      rendered = true;
      const body = el("div");
      let a = h.oldStart || 1,
        b = h.newStart || 1;
      const numbers = h.lines.map((l) => [l[0] === "+" ? "" : a++, l[0] === "-" ? "" : b++]);
      function chunk(from, to) {
        const frag = document.createDocumentFragment();
        for (let i = from; i < to; i++) {
          const l = h.lines[i],
            line = el("div", "code " + (l[0] === "+" ? "plus" : l[0] === "-" ? "minus" : ""));
          line.append(
            el("span", "num", numbers[i][0]),
            el("span", "num", numbers[i][1]),
            document.createTextNode(l),
          );
          frag.append(line);
        }
        return frag;
      }
      let start = 0;
      while (start < h.lines.length) {
        let end = start + 1;
        while (end < h.lines.length && h.lines[end][0] === h.lines[start][0]) end++;
        if (end - start <= 100) body.append(chunk(start, end));
        else {
          let shown = start + 36;
          const tail = end - 3;
          body.append(chunk(start, shown));
          const more = el("button", "more", uiLabel("Показать ещё строки · ") + (tail - shown));
          more.onclick = () => {
            const next = Math.min(shown + 250, tail);
            more.before(chunk(shown, next));
            shown = next;
            if (shown === tail) more.remove();
            else more.textContent = uiLabel("Показать ещё строки · ") + (tail - shown);
          };
          body.append(more, chunk(tail, end));
        }
        start = end;
      }
      section.append(body);
    }
    section.ontoggle = populate;
    populate();
    fragments.append(section);
  });
  pane.append(fragments);
}
$("#apply").onclick = action(async () => {
  const r = await call("apply", { id, rev: review.rev, files: Object.fromEntries(selection) });
  review = r;
  selection.clear();
  drawFiles();
  renderChatFiles();
  if (focusFile) await showFile(focusFile);
  note("Выбранные изменения применены на Mac.");
});
function renderGrant() {
  const g = task?.grant,
    active = g && g.end > Date.now() / 1000;
  $("#grantState").textContent = active
    ? g.service + uiLabel(" · до ") + timeLabel(g.end) + " · " + g.calls + uiLabel("/10 запросов · ") + g.lines + uiLabel("/300 строк")
    : uiLabel("Доступ закрыт");
  $("#revoke").disabled = !active;
  const request = task?.logRequest, panel = $("#logApproval");
  const tool = $("#logTool"), context = id + "/" + (g?.id || "");
  if (tool.dataset.context !== context) {
    tool.value = g?.tool || "loki_tail_logs";
    tool.dataset.context = context;
  }
  panel.hidden = !request;
  if (request) {
    $("#logApprovalTitle").textContent = uiLabel("Агент запрашивает логи") + " · " + request.service;
    $("#logApprovalDetails").textContent = uiLabel("За последние {minutes} мин · до {lines} строк. Логи получит агент на VPS.")
      .replace("{minutes}", request.minutes).replace("{lines}", request.lines);
    if (panel.dataset.request !== request.id) $("#logApprovalTool").value = tool.value;
  }
  panel.dataset.request = request?.id || "";
  const box = $("#audit");
  box.replaceChildren();
  const requests = new Map((history.get(id) || []).filter(e => e.kind === "log_request").map(e => [e.body.id, e.body.service]));
  const offered = new Set();
  for (const e of task?.audit || []) {
    const service = requests.get(e.id);
    const denied = e.note === "Другой сервис не разрешён" || e.note.startsWith("Разрешение отсутствует или истекло")
      || e.note.startsWith("Запрос устарел");
    const named = typeof service === "string" && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/.test(service);
    const line = el("div", "", timeLabel(e.ts) + " · " + (named && (denied || e.state === "waiting") ? service + " · " : "") + appMessage(e.note));
    if (task.status === "open" && e.state === "sent" && denied && named && !offered.has(service) && !(active && g.service === service)) {
      const b = el("button", "link", uiLabel("Разрешить {service}…").replace("{service}", service));
      b.title = uiLabel("Разрешить следующие запросы к этому сервису");
      b.onclick = action(() => grantLogs(service, $("#logTool").value));
      line.append(b);
      offered.add(service);
    }
    box.append(line);
  }
  if (!box.childNodes.length) box.append(el("div", "empty", uiLabel("Запросов ещё не было.")));
}
async function grantLogs(service, tool, request) {
  const sid = id;
  await call("grant", { id: sid, service, tool, ...(request ? { request } : {}) });
  update(await call("view", { id: sid, after: lastSeq(sid) }));
}
$("#grant").onclick = action(() => grantLogs($("#logService").value, $("#logTool").value));
$("#approveLog").onclick = action(() => {
  const request = task?.logRequest;
  if (request) return grantLogs(request.service, $("#logApprovalTool").value, request.id);
});
$("#declineLog").onclick = action(async () => {
  const sid = id, request = task?.logRequest;
  if (!request) return;
  await call("decline-log", { id: sid, request: request.id });
  update(await call("view", { id: sid, after: lastSeq(sid) }));
});
$("#revoke").onclick = action(async () => {
  await call("revoke", { id });
  update(await call("view", { id, after: lastSeq(id) }));
});
$("#checkMcp").onclick = action(async () => {
  const r = await call("mcp");
  const dat = $("#serviceNames");
  dat.replaceChildren(
    ...r.services.map((s) => {
      const o = el("option");
      o.value = s;
      return o;
    }),
  );
  note(() => uiLabel("MCP на Mac доступен · ") + r.available.join(", "));
});
function lastSeq(sid) {
  const ar = history.get(sid) || [];
  return ar.length ? ar[ar.length - 1].seq : 0;
}
async function tick() {
  if (isTick || !all.length) return;
  isTick = true;
  try {
    const jobs = all.filter((x) => x.status === "open").sort((a, b) => (b.id === id) - (a.id === id));
    for (const j of jobs) {
      try {
        const v = await call("tick", { id: j.id, after: lastSeq(j.id) });
        conn(true);
        update(v);
      } catch (e) {
        if (e.message.includes("Сеанс на VPS отсутствует")) {
          if (id === j.id) note(e.message);
        } else {
          conn(false);
          continue;
        }
      }
    }
  } finally {
    isTick = false;
  }
}
function renderInterfaceLanguage() {
  sidebarFingerprint = chatFingerprint = "";
  delete $("#model").dataset.key;
  if (network !== null) conn(network);
  else {
    $("#conn").textContent = serverName || uiLabel("VPS не подключён");
    $("#connectionText").textContent = uiLabel(serverName ? "Подключение по ключу" : "Открой мастер настройки");
  }
  $("#homeNew").textContent = uiLabel(serverName ? "Выбрать папку…" : "Подключить VPS…");
  if (task) update(task);
  else { renderQuota(); drawSide(); }
  drawFiles();
  renderChatFiles();
  if (currentDetail && currentDetail.sid === id && currentDetail.revision === review?.rev && currentDetail.path === focusFile)
    renderDetail(focusFile, currentDetail.data);
  else $("#diffpane").replaceChildren(el("div", "empty",
    uiLabel(review && !review.files.length ? "Снимок совпадает с исходным проектом." : "Выбери файл для сравнения.")));
  if (picking) {
    $("#pickPath").textContent = picking.path + uiLabel(" · отметь файлы для рабочей копии");
    drawPick();
  }
  showClipboardSettings();
  note(currentNotice);
}
async function init() {
  enableLegacyDialogs();
  $("#interfaceLanguage").onchange = async (e) => {
    const select = e.target, language = select.value;
    select.disabled = true;
    try {
      await call("set-language", { language });
      applyInterfaceLanguage(language);
      window.dispatchEvent(new Event("vpsdesk-languagechange"));
    } catch (error) {
      select.value = window.vpsDeskLanguage;
      note(error.message);
    } finally { select.disabled = false; }
  };
  window.addEventListener("vpsdesk-languagechange", renderInterfaceLanguage);
  bindSetup();
  bindChatMcp();
  bindDownloads();
  const lastChat = await refresh();
  $("#home").hidden = false;
  if (all.length) await openTask(all.find(s => s.id === lastChat)?.id || all[0].id);
  renderQuota();
  tick();
  const quotas = () => serverName && refreshLimits().then(() => conn(true)).catch(() => conn(false));
  quotas();
  if (!serverName && !all.length) await openSetup();
  setInterval(() => {
    if (!actionBusy) quotas();
  }, 300000);
  async function pollChats() {
    try { if (!actionBusy) await tick(); }
    finally {
      const activeMcp = task?.mcp?.grants?.length && ["running", "queued"].includes(task.phase);
      setTimeout(pollChats, activeMcp ? 850 : 3500);
    }
  }
  setTimeout(pollChats, 3500);
}
init()
  .then(() => {
    document.body.dataset.ready = "yes";
    return call("notifications-ready");
  })
  .catch((e) => note(e.message));
