let setupToken = "", setupIdentity = "", setupTimer = null, setupBusy = false;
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
      const row = el("li", "", title);
      row.dataset.state = status.state === "done" || i < status.step ? "done" : i === status.step ? "current" : "pending";
      list.append(row);
    }
    const progress = status.state === "queued" ? "Открываю Terminal…" : "Идёт настройка " + status.host;
    $("#setupFeedback").textContent = status.message || progress;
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
  $("#clipboardServer").textContent = "Рабочий стол · " + serverName;
}
async function openSetup() {
  showClipboardSettings();
  if (!$("#setup").open) $("#setup").showModal();
  await setupStatus();
}
function bindSetup() {
  $("#serverSetup").onclick = () => openSetup().catch((e) => note(e.message));
  $("#clipboardEnable").onclick = async () => {
    if (clipboardBusy || !serverName) return;
    const button = $("#clipboardEnable"), feedback = $("#clipboardFeedback");
    clipboardBusy = true;
    button.disabled = true;
    feedback.textContent = "Настраиваю сочетания на " + serverName + "…";
    try {
      const result = await call("clipboard-shortcuts", {server: serverName});
      feedback.textContent = result.message;
    } catch (e) { feedback.textContent = e.message; }
    finally { clipboardBusy = false; button.disabled = false; }
  };
  $("#setupClose").onclick = () => $("#setup").close();
  for (const selector of ["#setupHost","#setupPort","#setupLogin"]) $(selector).oninput = invalidateSetup;
  $("#setupKey").onclick = async () => {
    try {
      setupIdentity = await call("pick-identity");
      $("#setupKeyName").textContent = setupIdentity.split("/").pop() || "Пароль или стандартный SSH-ключ";
      invalidateSetup();
    } catch (e) { $("#setupFeedback").textContent = e.message; }
  };
  $("#setupScan").onclick = async () => {
    if (setupBusy) return;
    setupBusy = true;
    invalidateSetup();
    $("#setupSteps").replaceChildren();
    $("#setupFeedback").textContent = "Проверяю адрес SSH…";
    try {
      const fields = () => [$("#setupHost").value, $("#setupPort").value, $("#setupLogin").value, setupIdentity];
      const values = fields();
      const [host,port,login,identity] = values;
      const result = await call("setup-scan", {host,port,login,identity});
      if (JSON.stringify(fields()) !== JSON.stringify(values)) throw new Error("Адрес изменился. Проверь SSH ещё раз.");
      setupToken = result.token;
      $("#setupFingerprint").textContent = result.fingerprint;
      $("#setupTrust").hidden = false;
      $("#setupFeedback").textContent = "";
    } catch (e) { $("#setupFeedback").textContent = e.message; }
    finally { setupBusy = false; }
  };
  $("#setupConfirm").onchange = () => $("#setupInstall").disabled = !setupToken || !$("#setupConfirm").checked;
  $("#setupInstall").onclick = async () => {
    if (setupBusy || !setupToken || !$("#setupConfirm").checked) return;
    setupBusy = true;
    $("#setupInstall").disabled = true;
    try {
      await call("setup-begin",{token:setupToken});
      invalidateSetup();
      await setupStatus();
    } catch (e) { invalidateSetup(); $("#setupFeedback").textContent = e.message; }
    finally { setupBusy = false; }
  };
}
