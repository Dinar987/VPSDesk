import AppKit
import Darwin
import WebKit

// Each attachment has its own process and token. Stale input cannot reach another chat.
final class TerminalBridge: NSObject {
  private let pasteboard: NSPasteboard

  init(pasteboard: NSPasteboard = .general) {
    self.pasteboard = pasteboard
  }
  private weak var copyItem: NSMenuItem?
  private weak var pasteItem: NSMenuItem?
  private var clipboardFrame: WKFrameInfo? {
    didSet { updateClipboardMenu() }
  }

  func bindClipboardMenu(_ menu: NSMenu) {
    copyItem = menu.items.first { $0.action == #selector(copySelection(_:)) }
    pasteItem = menu.items.first { $0.action == #selector(pasteText(_:)) }
    updateClipboardMenu()
  }

  private func updateClipboardMenu() {
    let target: TerminalBridge? = clipboardFrame == nil ? nil : self
    copyItem?.target = target
    pasteItem?.target = target
  }

  func updateClipboardFocus(_ message: WKScriptMessage) {
    guard !message.frameInfo.isMainFrame, message.webView === web,
      let resources = Bundle.main.resourceURL,
      message.frameInfo.request.url?.standardizedFileURL == resources.appendingPathComponent("terminal-screen.html").standardizedFileURL,
      let payload = message.body as? [String: Any], payload["op"] as? String == "terminal-focus",
      let key = payload["connection"] as? String, key == token, let focused = payload["focused"] as? Bool
    else { return }
    clipboardFrame = focused ? message.frameInfo : nil
  }

  @objc(copy:) func copySelection(_ sender: Any?) {
    guard let frame = clipboardFrame, let key = token, let web = web else { return }
    guard web.window?.isKeyWindow == true else {
      NSApp.sendAction(#selector(copySelection(_:)), to: nil, from: sender)
      return
    }
    web.callAsyncJavaScript("return connection === key && document.hasFocus() ? (pointer?.text() || window.getSelection()?.toString()) : null",
      arguments: ["key": key], in: frame, in: .page) { [weak self] result in
      guard let self = self, self.token == key, self.clipboardFrame != nil,
        case .success(let value) = result, let text = value as? String, !text.isEmpty else { return }
      self.pasteboard.clearContents()
      self.pasteboard.setString(text, forType: .string)
    }
  }

  @objc(paste:) func pasteText(_ sender: Any?) {
    guard let frame = clipboardFrame, let key = token, let web = web else { return }
    guard web.window?.isKeyWindow == true else {
      NSApp.sendAction(#selector(pasteText(_:)), to: nil, from: sender)
      return
    }
    guard let text = pasteboard.string(forType: .string), !text.isEmpty else { return }
    web.callAsyncJavaScript("if (connection === key && document.hasFocus()) { pointer?.clear(); surface?.paste(text) }",
      arguments: ["key": key, "text": text], in: frame, in: .page, completionHandler: nil)
  }

  func performClipboardShortcut(_ event: NSEvent) -> Bool {
    let modifiers = event.modifierFlags.intersection([.command, .control, .option, .shift])
    guard modifiers == .command, clipboardFrame != nil, web?.window?.isKeyWindow == true else { return false }
    switch event.charactersIgnoringModifiers?.lowercased() {
    case "c", "с": copySelection(nil)
    case "v", "м": pasteText(nil)
    default: return false
    }
    return true
  }

  weak var web: WKWebView?
  private var token: String?
  private var process: Process?
  private var input: FileHandle?
  private let writer = DispatchQueue(label: "desk.terminal-input")

  func detach() {
    clipboardFrame = nil
    token = nil
    if let child = process, child.isRunning { child.terminate() }
    let old = input
    input = nil
    writer.async { try? old?.close() }
    process = nil
  }

  func handle(_ op: String, _ p: [String: Any], python: URL, resources: URL) throws -> Bool {
    guard let key = p["connection"] as? String, UUID(uuidString: key) != nil else { return false }
    if op == "terminal-open" {
      guard let sid = p["id"] as? String, sid.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
        let agent = p["agent"] as? String, ["claude", "agy"].contains(agent),
        let cols = p["cols"] as? Int, (2...600).contains(cols),
        let rows = p["rows"] as? Int, (1...250).contains(rows)
      else { return false }
      detach()
      let child = Process(), upstream = Pipe(), downstream = Pipe()
      child.executableURL = python
      child.arguments = ["-E", "-s", "-B", "-u", resources.appendingPathComponent("desk.py").path,
                         "--terminal", sid, agent, String(cols), String(rows)]
      child.standardInput = upstream
      child.standardOutput = downstream
      child.standardError = FileHandle.nullDevice
      try child.run()
      token = key
      process = child
      input = upstream.fileHandleForWriting
      _ = fcntl(upstream.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
      let reader = downstream.fileHandleForReading
      DispatchQueue.global(qos: .userInitiated).async { [weak self] in
        var bytes = [UInt8](repeating: 0, count: 16384)
        while true {
          // A single read returns the available keystroke echo without waiting to fill the buffer.
          let n = bytes.withUnsafeMutableBytes { Darwin.read(reader.fileDescriptor, $0.baseAddress, $0.count) }
          if n < 0 && errno == EINTR { continue }
          guard n > 0 else { break }
          let chunk = Data(bytes.prefix(n))
          // Bound pending display work even when a remote program floods the terminal.
          let done = DispatchSemaphore(value: 0)
          DispatchQueue.main.async {
            guard let self = self, self.token == key, let web = self.web else { done.signal(); return }
            web.callAsyncJavaScript("return await window.terminalOutput(key, bytes)",
              arguments: ["key": key, "bytes": chunk.base64EncodedString()], in: nil, in: .page) { _ in done.signal() }
          }
          done.wait()
        }
        try? reader.close()
        child.waitUntilExit()
        DispatchQueue.main.async {
          guard let self = self, self.token == key else { return }
          self.detach()
          self.web?.callAsyncJavaScript("window.terminalEnded(key, code)",
            arguments: ["key": key, "code": Int(child.terminationStatus)], in: nil, in: .page, completionHandler: nil)
        }
      }
      return true
    }
    guard token == key else { return true }
    if op == "terminal-detach" { detach(); return true }
    guard let pipe = input else { return false }
    let frame: [String: Any]
    if op == "terminal-input", let data = p["input"] as? String, data.utf8.count <= 48000 {
      frame = ["input": data]
    } else if op == "terminal-resize", let cols = p["cols"] as? Int, (2...600).contains(cols),
              let rows = p["rows"] as? Int, (1...250).contains(rows) {
      frame = ["size": [cols, rows]]
    } else { return false }
    let bytes = try JSONSerialization.data(withJSONObject: frame) + Data([10])
    writer.async { try? pipe.write(contentsOf: bytes) }
    return true
  }
}

final class TerminalWindow: NSWindow {
  weak var terminal: TerminalBridge?

  override func performKeyEquivalent(with event: NSEvent) -> Bool {
    if terminal?.performClipboardShortcut(event) == true { return true }
    return super.performKeyEquivalent(with: event)
  }
}
