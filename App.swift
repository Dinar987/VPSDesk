import AppKit
import WebKit

final class Host: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate,
  NSWindowDelegate
{
  var window: NSWindow!
  var web: WKWebView!
  var backend: Process?
  var input: FileHandle?
  var output: FileHandle?
  let io = DispatchQueue(label: "desk.worker-input")
  var ready = false
  var buffer = Data()
  let testing = CommandLine.arguments.contains("--ui-test")
  func applicationDidFinishLaunching(_ note: Notification) {
    let config = WKWebViewConfiguration()
    config.websiteDataStore = .nonPersistent()
    config.userContentController.add(self, name: "desk")
    web = WKWebView(frame: .zero, configuration: config)
    web.navigationDelegate = self
    window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 1160, height: 755),
      styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false
    )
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
    let menubar = NSMenu()
    NSApp.mainMenu = menubar
    let appMenu = NSMenu()
    let item = NSMenuItem()
    item.submenu = appMenu
    menubar.addItem(item)
    appMenu.addItem(
      withTitle: "Завершить VPS Desk", action: #selector(NSApplication.terminate(_:)),
      keyEquivalent: "q")
    let edit = NSMenu(title: "Правка")
    let editItem = NSMenuItem()
    editItem.submenu = edit
    menubar.addItem(editItem)
    for (label, sel, key) in [
      ("Отменить", "undo:", "z"), ("Вырезать", "cut:", "x"), ("Копировать", "copy:", "c"),
      ("Вставить", "paste:", "v"), ("Выделить всё", "selectAll:", "a"),
    ] {
      edit.addItem(withTitle: label, action: Selector(sel), keyEquivalent: key)
    }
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
  func deliver(_ value: [String: Any]) {
    web.callAsyncJavaScript(
      "window.deskReceive(payload)", arguments: ["payload": value], in: nil, in: .page,
      completionHandler: nil)
  }
  func userContentController(
    _ controller: WKUserContentController, didReceive message: WKScriptMessage
  ) {
    guard message.frameInfo.isMainFrame, let q = message.body as? [String: Any],
      let req = q["req"] as? Int, let op = q["op"] as? String
    else { return }
    var payload = q["params"] as? [String: Any] ?? [:]
    var next = op
    if op == "pick" {
      let p = NSOpenPanel()
      p.canChooseFiles = false
      p.canChooseDirectories = true
      p.allowsMultipleSelection = false
      p.prompt = "Выбрать проект"
      p.message = "Дальше можно выбрать конкретные файлы для VPS."
      guard p.runModal() == .OK, let url = p.url else {
        deliver(["req": req, "ok": true, "value": NSNull()])
        return
      }
      payload = ["path": url.path]
      next = "preview"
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
               "error": "Не удалось открыть папку «Загрузки/VPS Desk» в Finder."])
      return
    } else if op == "pick-identity" {
      let panel = NSOpenPanel()
      panel.canChooseDirectories = false
      panel.canChooseFiles = true
      panel.showsHiddenFiles = true
      panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".ssh")
      panel.prompt = "Выбрать ключ"
      panel.message = "Выбери ключ для первого входа на VPS. Его прочитает системный клиент SSH."
      let value = panel.runModal() == .OK ? panel.url?.path ?? "" : ""
      deliver(["req": req, "ok": true, "value": value])
      return
    } else if ![
      "home", "create", "view", "tick", "send", "cancel", "permit", "snapshot", "changes", "detail",
      "apply", "grant", "revoke", "finish", "limits", "mcp", "retry", "desktop", "discard", "vnc",
      "setup-scan", "setup-begin", "setup-status", "clipboard-shortcuts", "models", "new-chat", "select-agent",
      "downloads-list", "downloads-save", "downloads-status",
    ].contains(op) {
      return
    }
    if ["apply", "finish", "grant", "discard"].contains(op) {
      let a = NSAlert()
      if op == "apply" {
        let paths = (payload["files"] as? [String: Any])?.keys.sorted() ?? []
        a.messageText = "Применить изменения на Mac?"
        a.informativeText =
          "Выбрано файлов: \(paths.count)\n" + paths.prefix(9).joined(separator: "\n")
          + "\n\nУдаления из принятых изменений тоже будут применены."
      } else if op == "grant" {
        a.messageText = "Разрешить агенту чтение логов?"
        a.informativeText =
          "Сервис \(payload["service"] as? String ?? ""). Доступ на один час для этой задачи, до 10 запросов и 300 строк. Логи получит агент на VPS. Перед передачей твой MCP должен удалить из логов секреты и персональные данные."
      } else if op == "discard" {
        a.messageText = "Отбросить рабочую копию на VPS?"
        a.informativeText =
          "Изменения после последнего полученного снимка будут потеряны. Исходная папка на Mac сохранится."
      } else {
        a.messageText = "Завершить сеанс на VPS?"
        a.informativeText =
          "Текущий результат будет сохранён для проверки на Mac, затем временная копия на VPS будет удалена."
      }
      a.addButton(
        withTitle: op == "apply"
          ? "Применить" : op == "grant" ? "Разрешить" : op == "discard" ? "Отбросить" : "Завершить")
      a.addButton(withTitle: "Отмена")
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
          "Локальный процесс недоступен. Закрой другие экземпляры VPS Desk и открой приложение заново.",
      ])
      return
    }
    io.async {
      do { try h.write(contentsOf: data + Data([10])) } catch {
        DispatchQueue.main.async {
          self.deliver(["req": req, "ok": false, "error": "Локальный процесс остановлен"])
        }
      }
    }
  }
  func webView(
    _ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
  ) {
    if let u = navigationAction.request.url, u.isFileURL,
      u.standardizedFileURL
        == Bundle.main.resourceURL!.appendingPathComponent("index.html").standardizedFileURL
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
        if(mode==="review"){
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
  func applicationWillTerminate(_ notification: Notification) { try? input?.close() }
}
let app = NSApplication.shared
let host = Host()
app.delegate = host
app.setActivationPolicy(.regular)
app.run()
