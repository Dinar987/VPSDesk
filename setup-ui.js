let setupToken = "", setupIdentity = "", setupTimer = null, setupBusy = false;
const setupLabels = new Map();
function setupLabel(node, render) {
  setupLabels.set(node, render);
  node.textContent = render();
}
function invalidateSetup() {
  setupToken = "";
  $("#setupConfirm").checked = false;
  $("#setupTrust").hidden = true;
  $("#setupInstall").disabled = true;
}
async function setupStatus() {
  const status = await call("setup-status");
  const running = ["queued", "running"].includes(status.state);
  const fields = ["#setupHost", "#setupPort", "#setupLogin", "#setupKey", "#setupScan", "#setupConfirm"];
  fields.forEach((s) => $(s).disabled = running);
  $("#setupInstall").disabled = running || !setupToken || !$("#setupConfirm").checked;
  const list = $("#setupSteps");
  list.replaceChildren();
  if (status.state !== "idle") {
    for (const [i, title] of status.steps.entries()) {
      const row = el("li", "", appMessage(title));
      row.dataset.stepTitle = title;
      row.dataset.state = status.state === "done" || i < status.step ? "done" : i === status.step ? "current" : "pending";
      list.append(row);
    }
    setupLabel($("#setupFeedback"), () => appMessage(status.message) ||
      (status.state === "queued" ? uiLabel("Открываю Terminal…") : uiLabel("Идёт настройка ") + status.host));
  }
  clearTimeout(setupTimer);
  if (running) setupTimer = setTimeout(() => setupStatus().catch((e) => note(e.message)), 2000);
  else if (status.state === "done") {
    const previous = serverName;
    await refresh();
    if (serverName !== previous) {
      renderQuota();
      call("limits").then((v) => {
        lastLimits = { ...v, at: Date.now() / 1000 };
        renderQuota();
        conn(true);
      }).catch(() => conn(false));
    }
  }
  return status;
}
let clipboardBusy = false;
function showClipboardSettings() {
  $("#clipboardSettings").hidden = !serverName;
  $("#clipboardServer").textContent = uiLabel("Рабочий стол · ") + serverName;
}
async function openSetup() {
  showClipboardSettings();
  if (!$("#setup").open) $("#setup").showModal();
  await setupStatus();
}
function bindSetup() {
  window.addEventListener("vpsdesk-languagechange", () => {
    for (const [node, render] of setupLabels) node.textContent = render();
    for (const row of $$("#setupSteps [data-step-title]")) row.textContent = appMessage(row.dataset.stepTitle);
  });
  $("#serverSetup").onclick = () => openSetup().catch((e) => note(e.message));
  $("#clipboardEnable").onclick = async () => {
    if (clipboardBusy || !serverName) return;
    const button = $("#clipboardEnable"), feedback = $("#clipboardFeedback");
    clipboardBusy = true;
    button.disabled = true;
    setupLabel(feedback, () => uiLabel("Настраиваю сочетания на ") + serverName + "…");
    try {
      const result = await call("clipboard-shortcuts", {server: serverName});
      setupLabel(feedback, () => appMessage(result.message));
    } catch (e) { setupLabel(feedback, () => appMessage(e.message)); }
    finally { clipboardBusy = false; button.disabled = false; }
  };
  $("#setupClose").onclick = () => $("#setup").close();
  for (const selector of ["#setupHost","#setupPort","#setupLogin"]) $(selector).oninput = invalidateSetup;
  $("#setupKey").onclick = async () => {
    try {
      setupIdentity = await call("pick-identity");
      setupLabel($("#setupKeyName"), () => setupIdentity.split("/").pop() || uiLabel("Пароль или стандартный SSH-ключ"));
      invalidateSetup();
    } catch (e) { setupLabel($("#setupFeedback"), () => appMessage(e.message)); }
  };
  $("#setupScan").onclick = async () => {
    if (setupBusy) return;
    setupBusy = true;
    invalidateSetup();
    $("#setupSteps").replaceChildren();
    setupLabel($("#setupFeedback"), () => uiLabel("Проверяю адрес SSH…"));
    try {
      const fields = () => [$("#setupHost").value, $("#setupPort").value, $("#setupLogin").value, setupIdentity];
      const values = fields();
      const [host,port,login,identity] = values;
      const result = await call("setup-scan", {host,port,login,identity});
      if (JSON.stringify(fields()) !== JSON.stringify(values)) throw new Error("Адрес изменился. Проверь SSH ещё раз.");
      setupToken = result.token;
      $("#setupFingerprint").textContent = result.fingerprint;
      $("#setupTrust").hidden = false;
      setupLabel($("#setupFeedback"), () => "");
    } catch (e) { setupLabel($("#setupFeedback"), () => appMessage(e.message)); }
    finally { setupBusy = false; }
  };
  $("#setupConfirm").onchange = () => $("#setupInstall").disabled = !setupToken || !$("#setupConfirm").checked;
  $("#setupInstall").onclick = async () => {
    if (setupBusy || !setupToken || !$("#setupConfirm").checked) return;
    setupBusy = true;
    $("#setupInstall").disabled = true;
    try {
      await call("setup-begin",{token:setupToken, language:window.vpsDeskLanguage});
      invalidateSetup();
      await setupStatus();
    } catch (e) { invalidateSetup(); setupLabel($("#setupFeedback"), () => appMessage(e.message)); }
    finally { setupBusy = false; }
  };
}
