import AppKit
import CoreGraphics

let output = CommandLine.arguments[1]
let assets = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
let logo = NSImage(contentsOfFile: "brand.png")!

func bitmap(_ side: Int, draw: (CGRect) -> Void) -> Data {
  let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: side, pixelsHigh: side,
    bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
    bytesPerRow: 0, bitsPerPixel: 0)!
  NSGraphicsContext.saveGraphicsState()
  NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
  NSGraphicsContext.current?.imageInterpolation = .high
  draw(CGRect(x: 0, y: 0, width: side, height: side))
  NSGraphicsContext.restoreGraphicsState()
  return rep.representation(using: .png, properties: [:])!
}

for name in ["plus", "trash", "folder", "bubble.left", "desktopcomputer", "gearshape", "chevron.right", "chevron.down",
             "arrow.up.right", "arrow.down.to.line", "ellipsis", "paperplane", "person", "chevron.left.forwardslash.chevron.right", "doc"] {
  guard let symbol = NSImage(systemSymbolName: name, accessibilityDescription: nil) else {
    fatalError("Missing system symbol: \(name)")
  }
  let image = symbol.withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 64, weight: .regular)) ?? symbol
  let data = bitmap(72) { bounds in
    let scale = min(68 / image.size.width, 68 / image.size.height)
    let size = NSSize(width: image.size.width * scale, height: image.size.height * scale)
    let box = CGRect(x: (bounds.width - size.width) / 2, y: (bounds.height - size.height) / 2,
                     width: size.width, height: size.height)
    image.draw(in: box)
  }
  try data.write(to: assets.appendingPathComponent(name + ".png"))
}
for base in [16, 32, 128, 256, 512] {
  for scale in [1, 2] {
    let side = base * scale
    let data = bitmap(side) { bounds in
      let box = bounds.insetBy(dx: bounds.width * 0.065, dy: bounds.height * 0.065)
      NSBezierPath(roundedRect: box, xRadius: box.width * 0.22, yRadius: box.height * 0.22).addClip()
      logo.draw(in: box)
    }
    let suffix = scale == 2 ? "@2x" : ""
    let file = URL(fileURLWithPath: output).appendingPathComponent(
      "icon_\(base)x\(base)\(suffix).png")
    try data.write(to: file)
  }
}
