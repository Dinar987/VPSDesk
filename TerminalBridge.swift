import Foundation
import Darwin
import WebKit

// Each attachment has its own process and token. Stale input cannot reach another chat.
final class TerminalBridge {
  weak var web: WKWebView?
  private var token: String?
  private var process: Process?
  private var input: FileHandle?
  private let writer = DispatchQueue(label: "desk.terminal-input")

  func detach() {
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
