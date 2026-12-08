import AppKit
import UserNotifications
import UniformTypeIdentifiers
import WebKit

final class Host: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate,
  NSWindowDelegate, UNUserNotificationCenterDelegate
{
  var window: NSWindow!
  var web: WKWebView!
  let terminal = TerminalBridge()
  var backend: Process?
  var input: FileHandle?
  var output: FileHandle?
  let io = DispatchQueue(label: "desk.worker-input")
  var ready = false
  var selectedChat: String?
  var notificationChat: String?
  var announcedMCPRequests = [String: String]()
  var buffer = Data()
  let testing = CommandLine.arguments.contains("--ui-test")
  static let supportedLanguages = ["ru", "en", "zh-Hans"]
  lazy var language: String = {
    if testing { return "ru" }
    if let saved = UserDefaults.standard.string(forKey: "VPSDeskLanguage"),
       Host.supportedLanguages.contains(saved) { return saved }
    for tag in Locale.preferredLanguages {
      switch tag.lowercased().components(separatedBy: CharacterSet(charactersIn: "-_")).first {
      case "ru": return "ru"
      case "en": return "en"
      case "zh": return "zh-Hans"
      default: continue
      }
    }
    return "en"
  }()
  func localized(_ key: String) -> String {
    guard let url = Bundle.main.url(forResource: language, withExtension: "lproj"),
      let bundle = Bundle(url: url) else { return key }
    return bundle.localizedString(forKey: key, value: key, table: nil)
  }
  lazy var messageCatalog: String = {
    guard let url = Bundle.main.url(forResource: "system-messages", withExtension: "json"),
      let json = try? String(contentsOf: url, encoding: .utf8) else { return "{}" }
    return json
  }()
  func injectLanguage(_ controller: WKUserContentController) {
    controller.removeAllUserScripts()
    let saved = UserDefaults.standard.string(forKey: "VPSDeskTerminalPalette") ?? "auto"
    let palette = ["dark", "light"].contains(saved) ? saved : "auto"
    let source = "window.vpsDeskTerminalPalette = '\(palette)'; window.vpsDeskLanguage = '\(language)'; window.vpsDeskMessages = \(messageCatalog);"
    controller.addUserScript(WKUserScript(source: source, injectionTime: .atDocumentStart, forMainFrameOnly: true))
  }
  func buildMenus() {
    let menubar = NSMenu()
    NSApp.mainMenu = menubar
    let appMenu = NSMenu()
    let item = NSMenuItem()
    item.submenu = appMenu
    menubar.addItem(item)
    appMenu.addItem(
      withTitle: localized("Завершить VPS Desk"), action: #selector(NSApplication.terminate(_:)),
      keyEquivalent: "q")
    let edit = NSMenu(title: localized("Правка"))
    let editItem = NSMenuItem()
    editItem.submenu = edit
    menubar.addItem(editItem)
    for (label, sel, key) in [
      (localized("Отменить"), "undo:", "z"), (localized("Вырезать"), "cut:", "x"), (localized("Копировать"), "copy:", "c"),
      (localized("Вставить"), "paste:", "v"), (localized("Выделить всё"), "selectAll:", "a"),
    ] {
      edit.addItem(withTitle: label, action: Selector(sel), keyEquivalent: key)
    }
    terminal.bindClipboardMenu(edit)
  }
  func applicationDidFinishLaunching(_ note: Notification) {
    if !testing { UNUserNotificationCenter.current().delegate = self }
    let config = WKWebViewConfiguration()
    config.websiteDataStore = .nonPersistent()
    config.userContentController.add(self, name: "desk")
    injectLanguage(config.userContentController)
    web = WKWebView(frame: .zero, configuration: config)
    terminal.web = web
    web.navigationDelegate = self
    let terminalWindow = TerminalWindow(
      contentRect: NSRect(x: 0, y: 0, width: 1160, height: 755),
      styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false
    )
    terminalWindow.terminal = terminal
    window = terminalWindow
    window.title = "VPS Desk"
    window.appearance = NSAppearance(named: .aqua)
    window.minSize = NSSize(width: 850, height: 565)
    window.contentView = web
    window.delegate = self
    window.center()
    window.setFrameAutosaveName(testing ? "Test" : "VPSDeskMain")
    if testing {
      let compact = ["compact", "downloads"].contains(ProcessInfo.processInfo.environment["VPSDESK_UI_MODE"] ?? "")
      window.setContentSize(NSSize(width: compact ? 850 : 1160, height: compact ? 540 : 773))
    }
    buildMenus()
    let resources = Bundle.main.resourceURL!
    startBackend(resources)
    web.loadFileURL(resources.appendingPathComponent("index.html"), allowingReadAccessTo: resources)
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
  }
  func startBackend(_ res: URL) {
    #if arch(arm64)
      let architecture = "arm64"
    #else
      let architecture = "x86_64"
    #endif
    let exe = res.appendingPathComponent("runtime-" + architecture + "/bin/python3.12").path
    guard FileManager.default.isExecutableFile(atPath: exe) else { return }
    let p = Process()
    let a = Pipe()
    let b = Pipe()
    p.executableURL = URL(fileURLWithPath: exe)
    p.arguments = ["-E", "-s", "-B", "-u", res.appendingPathComponent("desk.py").path]
    p.currentDirectoryURL = res
    p.standardInput = a
    p.standardOutput = b
    p.standardError = FileHandle.nullDevice
    // The helper inherits the graphical user's SSH/keychain environment. It never inherits Python import overrides.
    do { try p.run() } catch { return }
    backend = p
    input = a.fileHandleForWriting
    output = b.fileHandleForReading
    output?.readabilityHandler = { [weak self] handle in
      let d = handle.availableData
      if d.isEmpty {
        handle.readabilityHandler = nil
        DispatchQueue.main.async {
          self?.web.evaluateJavaScript("window.deskStopped?.()", completionHandler: nil)
        }
        return
      }
      DispatchQueue.main.async { self?.consume(d) }
    }
  }
  func consume(_ data: Data) {
    buffer.append(data)
    while let end = buffer.firstIndex(of: 10) {
      let packet = Data(buffer[..<end])
      buffer.removeSubrange(...end)
      if let obj = (try? JSONSerialization.jsonObject(with: packet)) as? [String: Any] {
        deliver(obj)
      }
    }
  }
  func clearMCPNotice(chat: String) {
    guard let request = announcedMCPRequests.removeValue(forKey: chat) else { return }
    let center = UNUserNotificationCenter.current()
    center.removePendingNotificationRequests(withIdentifiers: [request])
    center.removeDeliveredNotifications(withIdentifiers: [request])
  }
  func isViewingChat(_ chat: String) -> Bool {
    selectedChat == chat && NSApp.isActive && window.isVisible && !window.isMiniaturized
  }
  func updateMCPNotice(_ view: [String: Any]) {
    guard !testing, let chat = view["id"] as? String, let mcp = view["mcp"] as? [String: Any] else { return }
    guard view["status"] as? String == "open", let project = view["name"] as? String,
      let prompt = mcp["request"] as? [String: Any], let request = prompt["id"] as? String,
      let tool = prompt["tool"] as? String, let expires = prompt["expires"] as? TimeInterval,
      expires > Date().timeIntervalSince1970 else {
      clearMCPNotice(chat: chat)
      return
    }
    guard announcedMCPRequests[chat] != request else { return }
    clearMCPNotice(chat: chat)
    guard !isViewingChat(chat) else { return }
    announcedMCPRequests[chat] = request
    let center = UNUserNotificationCenter.current()
    let deadline = Date(timeIntervalSince1970: expires)
    DispatchQueue.main.asyncAfter(deadline: .now() + deadline.timeIntervalSinceNow) {
      if self.announcedMCPRequests[chat] == request { self.clearMCPNotice(chat: chat) }
    }
    center.requestAuthorization(options: [.alert]) { granted, _ in
      DispatchQueue.main.async {
        guard granted, self.announcedMCPRequests[chat] == request, deadline.timeIntervalSinceNow > 0 else { return }
        guard !self.isViewingChat(chat) else {
          self.clearMCPNotice(chat: chat)
          return
        }
        let content = UNMutableNotificationContent()
        content.title = self.localized("Агент ждёт подтверждения MCP")
        content.body = project + " · " + tool
        content.userInfo = ["chat": chat]
        center.add(UNNotificationRequest(identifier: request, content: content, trigger: nil))
      }
    }
  }
  func revealNotificationChat() {
    guard ready, let chat = notificationChat else { return }
    notificationChat = nil
    window.deminiaturize(nil)
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
    web.callAsyncJavaScript("await window.openMCPNotification(chat)", arguments: ["chat": chat],
                            in: nil, in: .page, completionHandler: nil)
  }
  func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                              withCompletionHandler completion: @escaping (UNNotificationPresentationOptions) -> Void) {
    completion([.banner, .list])
  }
  func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                              withCompletionHandler completion: @escaping () -> Void) {
    guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
      let chat = response.notification.request.content.userInfo["chat"] as? String else { completion(); return }
    DispatchQueue.main.async {
      self.notificationChat = chat
      self.revealNotificationChat()
      completion()
    }
  }
  func deliver(_ value: [String: Any]) {
    if let view = value["value"] as? [String: Any] { updateMCPNotice(view) }
    web.callAsyncJavaScript(
      "window.deskReceive(payload)", arguments: ["payload": value], in: nil, in: .page,
      completionHandler: nil)
  }
  func userContentController(
    _ controller: WKUserContentController, didReceive message: WKScriptMessage
  ) {
    if !message.frameInfo.isMainFrame {
      terminal.updateClipboardFocus(message)
      return
    }
    guard let q = message.body as? [String: Any],
      let req = q["req"] as? Int, let op = q["op"] as? String
    else { return }
    var payload = q["params"] as? [String: Any] ?? [:]
    var next = op
    if op == "view", payload["opened"] as? Bool == true { selectedChat = payload["id"] as? String }
    if op == "notifications-ready" {
      ready = true
      revealNotificationChat()
      deliver(["req": req, "ok": true, "value": true])
      return
    }
    if ["terminal-open", "terminal-input", "terminal-resize", "terminal-detach"].contains(op) {
      do {
        guard let python = backend?.executableURL, let resources = Bundle.main.resourceURL else {
          throw CocoaError(.fileNoSuchFile)
        }
        let ok = try terminal.handle(op, payload, python: python, resources: resources)
        deliver(["req": req, "ok": ok, "value": ok])
      } catch {
        deliver(["req": req, "ok": false, "error": localized("Локальная служба завершилась")])
      }
      return
    }
    if op == "set-terminal-palette" {
      guard let palette = payload["value"] as? String, ["auto", "light", "dark"].contains(palette) else {
        deliver(["req": req, "ok": false]); return
      }
      if !testing { UserDefaults.standard.set(palette, forKey: "VPSDeskTerminalPalette") }
      deliver(["req": req, "ok": true, "value": palette])
      return
    }
    if op == "set-language" {
      guard let selected = payload["language"] as? String, Host.supportedLanguages.contains(selected) else {
        deliver(["req": req, "ok": false, "error": localized("Неподдерживаемый язык")])
        return
      }
      language = selected
      if !testing { UserDefaults.standard.set(selected, forKey: "VPSDeskLanguage") }
      injectLanguage(controller)
      buildMenus()
      deliver(["req": req, "ok": true, "value": selected])
      return
    }
    if op == "pick" {
      let p = NSOpenPanel()
      p.canChooseFiles = false
      p.canChooseDirectories = true
      p.allowsMultipleSelection = false
      p.prompt = localized("Выбрать проект")
      p.message = localized("Дальше можно выбрать конкретные файлы для VPS.")
      guard p.runModal() == .OK, let url = p.url else {
        deliver(["req": req, "ok": true, "value": NSNull()])
        return
      }
      payload = ["path": url.path]
      next = "preview"
    } else if op == "mcp-import" {
      let panel = NSOpenPanel()
      panel.canChooseDirectories = false
      panel.allowedContentTypes = [.json, UTType(filenameExtension: "toml") ?? .plainText]
      panel.message = localized("Выбери доверенную конфигурацию MCP. При открытии списка инструментов программы из файла запустятся на этом Mac.")
      guard panel.runModal() == .OK, let url = panel.url else {
        deliver(["req": req, "ok": true, "value": NSNull()])
        return
      }
      next = "mcp-import-file"
      payload = ["path": url.path]
    } else if op == "downloads-finder" {
      let folder = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Downloads/VPS Desk", isDirectory: true)
      let opened: Bool
      do {
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        opened = NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: folder.path)
      } catch {
        opened = false
      }
      deliver(["req": req, "ok": opened, "value": opened,
               "error": localized("Не удалось открыть папку «Загрузки/VPS Desk» в Finder.")])
      return
    } else if op == "pick-identity" {
      let panel = NSOpenPanel()
      panel.canChooseDirectories = false
      panel.canChooseFiles = true
      panel.showsHiddenFiles = true
      panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".ssh")
      panel.prompt = localized("Выбрать ключ")
      panel.message = localized("Выбери ключ для первого входа на VPS. Его прочитает системный клиент SSH.")
      let value = panel.runModal() == .OK ? panel.url?.path ?? "" : ""
      deliver(["req": req, "ok": true, "value": value])
      return
    } else if ![
      "home", "create", "view", "project-removal", "delete-project", "tick", "send", "cancel", "permit", "snapshot", "changes", "detail",
      "apply", "grant", "revoke", "finish", "limits", "mcp", "retry", "desktop", "discard", "vnc",
      "sync-toggle", "setup-scan", "setup-begin", "setup-status", "clipboard-shortcuts", "models", "new-chat", "select-agent", "confirm-files",
      "downloads-list", "downloads-save", "downloads-status", "decline-log", "end-cli",
      "mcp-sources", "mcp-tools", "mcp-save", "mcp-remove", "mcp-allow", "mcp-deny",
    ].contains(op) {
      return
    }
    if op == "delete-project" {
      guard let plan = payload["plan"] as? [String: Any], let root = plan["root"] as? String,
            let chats = plan["chats"] as? [String], let folders = plan["folders"] as? [String: [String]] else {
        deliver(["req": req, "ok": false, "error": localized("Список чатов изменился.")])
        return
      }
      let alert = NSAlert()
      alert.alertStyle = .warning
      alert.messageText = String(format: localized("Удалить проект «%@»?"), (root as NSString).lastPathComponent)
      alert.informativeText = root + "\n\n" + String(format: localized("Чатов в проекте: %ld."), chats.count)
        + " " + localized("Агенты во всех чатах проекта остановятся, сообщения в очереди будут отменены. Терминалы проекта закроются вместе с запущенными в них командами.")
        + " " + localized("Удалятся история чатов, снимки VPS Desk и временные рабочие копии на VPS, включая непринятые правки. Исходная папка на Mac сохранится.")
      let paths = Set(folders.values.compactMap { parts in
        parts.count == 2 ? parts[0] + " · ~/" + parts[1] : nil
      })
      if !paths.isEmpty {
        alert.informativeText += "\n\n" + localized("Постоянные папки на VPS") + "\n" + paths.sorted().joined(separator: "\n")
        alert.showsSuppressionButton = true
        alert.suppressionButton?.title = localized("Также удалить эти папки целиком, включая Git и все файлы")
        alert.suppressionButton?.state = .off
      }
      alert.addButton(withTitle: localized("Отмена"))
      alert.addButton(withTitle: localized("Удалить проект"))
      alert.buttons[0].keyEquivalent = "\r"
      alert.buttons[1].hasDestructiveAction = true
      guard alert.runModal() == .alertSecondButtonReturn else {
        deliver(["req": req, "ok": false, "error": "Отменено"])
        return
      }
      payload["deleteFolders"] = alert.suppressionButton?.state == .on
    }
    if ["apply", "finish", "grant", "discard", "end-cli", "mcp-save", "mcp-allow"].contains(op) {
      let a = NSAlert()
      if op == "apply" {
        let paths = (payload["files"] as? [String: Any])?.keys.sorted() ?? []
        a.messageText = localized("Применить изменения на Mac?")
        a.informativeText =
          String(format: localized("Выбрано файлов: %ld"), paths.count) + "\n" + paths.prefix(9).joined(separator: "\n")
          + "\n\n" + localized("Удаления из принятых изменений тоже будут применены.")
      } else if op == "mcp-save" {
        let modes = payload["modes"] as? [String:String] ?? [:]
        a.messageText = localized("Сохранить права MCP для этого чата?")
        let auto = modes.filter { $0.value == "auto" }.keys.sorted().joined(separator: ", ")
        let ask = modes.filter { $0.value == "ask" }.keys.sorted().joined(separator: ", ")
        a.informativeText = (payload["label"] as? String ?? "") + "\n" + localized("Агент и его провайдер смогут получить результаты, включая данные рабочей БД. Доступ действует до отзыва или закрытия чата.")
          + "\n" + localized("Тот, у кого есть доступ к системной учётной записи чата на VPS, сможет читать её данные.")
          + "\n\n" + localized("Без повторного запроса") + " · " + (auto.isEmpty ? "—" : auto)
          + "\n" + localized("С подтверждением") + " · " + (ask.isEmpty ? "—" : ask)
      } else if op == "mcp-allow" {
        a.messageText = localized("Разрешить один вызов на Mac?")
        let args = payload["args"] as? [String:Any] ?? [:]
        let raw = (try? JSONSerialization.data(withJSONObject: args, options: [.sortedKeys, .prettyPrinted])) ?? Data()
        a.informativeText = (payload["server"] as? String ?? "") + " / " + (payload["tool"] as? String ?? "")
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 400, height: 110))
        scroll.hasVerticalScroller = true
        let details = NSTextView(frame: scroll.contentView.bounds)
        details.isEditable = false
        details.string = String(data: raw, encoding: .utf8) ?? ""
        scroll.documentView = details
        a.accessoryView = scroll
      } else if op == "grant" {
        a.messageText = localized("Разрешить агенту чтение логов?")
        a.informativeText =
          String(format: localized("Сервис %@. Доступ на один час для этой задачи, до 10 запросов и 300 строк. Логи получит агент на VPS. Перед передачей твой MCP должен удалить из логов секреты и персональные данные."), payload["service"] as? String ?? "")
      } else if op == "end-cli" {
        a.messageText = localized("Завершить CLI этой задачи?")
        a.informativeText = localized("Текущая команда остановится. Записанные на VPS файлы останутся в рабочей копии.")
      } else if op == "discard" {
        a.messageText = localized("Отбросить рабочую копию на VPS?")
        a.informativeText =
          localized("Изменения после последнего полученного снимка будут потеряны. Исходная папка на Mac сохранится.")
      } else {
        a.messageText = localized("Завершить сеанс на VPS?")
        a.informativeText =
          localized("Текущий результат будет сохранён для проверки на Mac, затем временная копия на VPS будет удалена.")
      }
      a.addButton(
        withTitle: op == "apply"
          ? localized("Применить") : ["grant", "mcp-save", "mcp-allow"].contains(op) ? localized("Разрешить") : op == "discard" ? localized("Отбросить") : localized("Завершить"))
      a.addButton(withTitle: localized("Отмена"))
      a.buttons[1].keyEquivalent = "\u{1b}"
      guard a.runModal() == .alertFirstButtonReturn else {
        deliver(["req": req, "ok": false, "error": "Отменено"])
        return
      }
    }
    guard let h = input, backend?.isRunning == true,
      let data = try? JSONSerialization.data(withJSONObject: [
        "req": req, "op": next, "params": payload,
      ])
    else {
      deliver([
        "req": req, "ok": false,
        "error":
          localized("Локальный процесс недоступен. Закрой другие экземпляры VPS Desk и открой приложение заново."),
      ])
      return
    }
    io.async {
      do { try h.write(contentsOf: data + Data([10])) } catch {
        DispatchQueue.main.async {
          self.deliver(["req": req, "ok": false, "error": self.localized("Локальный процесс остановлен")])
        }
      }
    }
  }
  func webView(
    _ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
  ) {
    let allowedFile = navigationAction.targetFrame?.isMainFrame == false ? "terminal-screen.html" : "index.html"
    if let u = navigationAction.request.url, u.isFileURL,
      u.standardizedFileURL
        == Bundle.main.resourceURL!.appendingPathComponent(allowedFile).standardizedFileURL
    {
      decisionHandler(.allow)
    } else {
      decisionHandler(.cancel)
    }
  }
  func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
    if testing {
      let mode = ProcessInfo.processInfo.environment["VPSDESK_UI_MODE"] ?? "home"
      let test = """
        const until=Date.now()+15000;
        const wait=async(f)=>{while(!f()){if(Date.now()>until)throw new Error('UI timeout');await new Promise(r=>setTimeout(r,80))}};
        await wait(()=>document.readyState==="complete" && document.body.dataset.ready==="yes");
        const nativeHome=await call("home");
        if(!Array.isArray(nativeHome.sessions))throw new Error("Missing backend");
        if(mode==="terminal"){
            const q=s=>document.querySelector(s), fixture="0".repeat(32);
            if(id!==fixture)throw new Error('Isolated terminal fixture required');
            let output="", delivered=0;
            const receive=window.terminalOutput;
            window.terminalOutput=async(key,bytes)=>{
                output+=atob(bytes);
                await receive(key,bytes);
                delivered++;
            };
            const attach=async()=>{
                q('[data-tab=terminal]').click();
                await wait(()=>!q('#terminalStart').disabled);
                q('#terminalStart').click();
                await wait(()=>cli?.ready && output.includes('FIXTURE-READY') && delivered>0);
            };
            await attach();
            const first=cli.connection;
            await call('terminal-input',{connection:first,input:btoa('persist'+String.fromCharCode(13))});
            await wait(()=>output.includes('FIXTURE-SAVED'));
            q('[data-tab=chat]').click();
            if(cli || q('#chat').hidden)throw new Error('Chat switch failed');
            output=""; delivered=0;
            await attach();
            if(cli.connection===first || !output.includes('FIXTURE-SAVED'))throw new Error('Reattach failed');
        }else if(mode==="review"){
            await wait(()=>!document.querySelector('#workspace').hidden);
            document.querySelector('[data-tab=review]').click();
            await wait(()=>document.querySelectorAll('.hunkhead').length>0);
            const before=document.querySelectorAll('.code').length,more=document.querySelector('#diffpane .more');
            if(!more)throw new Error('No expansion control');more.click();
            if(document.querySelectorAll('.code').length<=before)throw new Error('Diff expansion failed');
            document.querySelector('.file input').click();
            if(document.querySelector('#apply').disabled)throw new Error('Selection failed');
        }else if(mode==="chat" || mode==="compact"){
            const q=(s)=>document.querySelector(s);
            await wait(()=>!q('#workspace').hidden);
            q('[data-tab=chat]').click();
            await wait(()=>q('.msg.assistant .body') && q('#chatFiles button'));
            if(!q('#projects [aria-current]') || !q('#sessions [aria-current]'))throw new Error('Sidebar selection missing');
            if(q('#changeBadge').textContent!=='2')throw new Error('Snapshot count missing');
            q('#quotaBtn').click();
            if(q('#chatQuota').hidden)throw new Error('Quota panel failed');
            q('#quotaBtn').click();
            q('#reviewFromChat').click();
            await wait(()=>!q('#review').hidden && q('.hunkhead'));
            q('[data-tab=chat]').click();
            const file=document.querySelectorAll('.chatFile')[1];
            file.click();
            await wait(()=>q('.diffhead')?.textContent===file.querySelector('.fileName').textContent);
            q('[data-tab=logs]').click();
            if(q('#logs').hidden)throw new Error('Logs tab failed');
            q('[data-tab=chat]').click();
            const composer=q('.composer').getBoundingClientRect();
            if(composer.bottom>innerHeight || q('#send').getBoundingClientRect().right>innerWidth ||
                document.documentElement.scrollWidth>innerWidth)throw new Error('Controls overflow');
            if(mode==="compact" && q('#reviewFromChat').getBoundingClientRect().bottom>
                q('#chatThread').getBoundingClientRect().bottom)throw new Error('Chat review action clipped');
            await Promise.all(Array.from(document.images, img=>img.decode()));
        }else if(mode==="downloads"){
            const q=(s)=>document.querySelector(s), qa=(s)=>Array.from(document.querySelectorAll(s));
            const button=q('#downloads'), dialog=q('#downloadsDialog');
            if(button.disabled || button.getBoundingClientRect().right>innerWidth)throw new Error('Downloads unavailable');
            button.click();
            await wait(()=>dialog.open && qa('.downloadRow').length===2);
            if(!q('#downloadsSave').disabled)throw new Error('Empty selection accepted');
            q('#downloadsRefresh').click();
            await wait(()=>qa('.downloadRow input:enabled').length===2 && !q('#downloadsRefresh').disabled);
            qa('.downloadRow input').forEach(box=>box.click());
            if(q('#downloadsSave').disabled)throw new Error('Selection failed');
            q('#downloadsSave').click();
            await wait(()=>!q('#downloadProgress').hidden);
            q('#downloadsClose').click();
            if(dialog.open)throw new Error('Dialog did not close');
            button.click();
            await wait(()=>qa('.downloadRow[data-saved]').length===2);
            if(!q('#downloadsSave').disabled || q('#downloadsFinder').hidden ||
               !q('#downloadStatus').textContent.includes('2'))throw new Error('Download results missing');
            if(!qa('.downloadRow span').some(label=>label.textContent.includes(' (2).')))
              throw new Error('Renamed result missing');
            if(q('#downloadsSave').getBoundingClientRect().bottom>innerHeight ||
               document.documentElement.scrollWidth>innerWidth)throw new Error('Downloads clipped');
        }else if(mode==="file-review-languages"){
            const q=(s)=>document.querySelector(s), qa=(s)=>Array.from(document.querySelectorAll(s));
            await wait(()=>!q('#workspace').hidden);
            const language=async(code)=>{
                q('#serverSetup').click();
                await wait(()=>q('#setup').open);
                const select=q('#interfaceLanguage');
                select.value=code;
                select.dispatchEvent(new Event('change'));
                await wait(()=>document.documentElement.lang===code && !select.disabled);
                q('#setupClose').click();
            };
            const showReview=async(title)=>{
                q('#newChat').click();
                await wait(()=>q('#sensitiveReview').open);
                if(q('#sensitiveTitle').textContent!==title)throw new Error('Review title language mismatch');
                const rows=qa('#sensitiveFiles label');
                if(rows.map(row=>row.textContent).join(',')!=='one.txt,two.txt' ||
                   rows.some(row=>row.querySelector('input').checked))throw new Error('Review selection mismatch');
            };
            await language('en');
            await showReview('Review files before copying');
            q('#sensitiveCancel').click();
            await wait(()=>!actionBusy);
            if((await call('home')).sessions.length!==nativeHome.sessions.length)throw new Error('Cancel created a chat');
            await language('zh-Hans');
            await showReview('复制前检查文件');
            q('#sensitiveFiles input').click();
            q('#sensitiveCopy').click();
            await wait(()=>!actionBusy && !q('#sensitiveReview').open);
            if((await call('home')).sessions.length!==nativeHome.sessions.length+1)throw new Error('Copy failed');
        }else if(mode==="setup"){
            document.querySelector('#serverSetup').click();
            await wait(()=>document.querySelector('#setup').open);
            if(document.querySelector('#clipboardSettings').hidden===Boolean(nativeHome.server))
                throw new Error('Clipboard settings visibility');
            if(nativeHome.server && !document.querySelector('#clipboardServer').textContent.includes(nativeHome.server))
                throw new Error('Clipboard settings target');
            if(!document.querySelector('#setupInstall').disabled)throw new Error('Unconfirmed server');
            document.querySelector('#setupHost').value='-unsafe';
            document.querySelector('#setupScan').click();
            await wait(()=>document.querySelector('#setupFeedback').textContent.includes('IP'));
            if(!document.querySelector('#setupInstall').disabled)throw new Error('Invalid server accepted');
        }else{await wait(()=>!document.querySelector('#home').hidden)}
        const state={title:document.title,home:!document.querySelector('#home').hidden,bridge:!!window.webkit.messageHandlers.desk,
            width:document.querySelector('aside').getBoundingClientRect().width,files:document.querySelectorAll('.file').length,
            hunks:document.querySelectorAll('.hunkhead').length,more:document.querySelectorAll('#diffpane .more').length};
        return JSON.stringify(state);
        """
      web.callAsyncJavaScript(test, arguments: ["mode": mode], in: nil, in: .page) { result in
        switch result {
        case .success(let value): print(value)
        case .failure(let error):
          print(
            "UI TEST ERROR: \((error as NSError).userInfo["WKJavaScriptExceptionMessage"] ?? error.localizedDescription)"
          )
        }
        fflush(stdout)
        if let file = ProcessInfo.processInfo.environment["VPSDESK_UI_CAPTURE"] {
          self.web.takeSnapshot(with: nil) { img, _ in
            if let d = img?.tiffRepresentation, let rep = NSBitmapImageRep(data: d),
              let png = rep.representation(using: .png, properties: [:])
            {
              try? png.write(to: URL(fileURLWithPath: file))
            }
            NSApp.terminate(nil)
          }
        } else {
          NSApp.terminate(nil)
        }
      }
    }
  }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
  func applicationWillTerminate(_ notification: Notification) { terminal.detach(); try? input?.close() }
}
@main
struct VPSDeskApplication {
  static func main() {
    let app = NSApplication.shared
    let host = Host()
    app.delegate = host
    app.setActivationPolicy(.regular)
    withExtendedLifetime(host) { app.run() }
  }
}
