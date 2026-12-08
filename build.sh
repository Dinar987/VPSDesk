#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
out="${1:-$PWD/build}"
mkdir -p "$out" "$out/module-cache" "$out/AppIcon.iconset"
staging="$(mktemp -d "$out/.release.XXXXXXXX")"
trap 'rm -rf "$staging"' EXIT
app="$staging/VPS Desk.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
for arch in arm64 x86_64; do
  /usr/bin/swiftc -target "$arch-apple-macos12.0" -swift-version 5 -O -module-cache-path "$out/module-cache" -framework AppKit -framework WebKit App.swift TerminalBridge.swift -o "$out/VPSDesk-$arch"
done
/usr/bin/lipo -create "$out/VPSDesk-arm64" "$out/VPSDesk-x86_64" -output "$app/Contents/MacOS/VPSDesk"
/usr/bin/swiftc -swift-version 5 -module-cache-path "$out/module-cache" -framework AppKit Icon.swift -o "$out/make-icon"
mkdir -p "$app/Contents/Resources/icons"
"$out/make-icon" "$out/AppIcon.iconset" "$app/Contents/Resources/icons"
/usr/bin/iconutil -c icns "$out/AppIcon.iconset" -o "$app/Contents/Resources/VPSDesk.icns"
cp Info.plist "$app/Contents/"
cp index.html style.css brand.png ui.js setup-ui.js downloads-ui.js mcp-ui.js web-i18n.js system-messages.js system-messages.json fileset.py desk.py downloads.py download_source.py broker.py mcp_client.py chat_mcp.py project_mcp.py release deploy.py provision.py provision_guest.py clipboard_setup.py clipboard_key.py remote.py project_logs.py providers.py quota.py "$app/Contents/Resources/"
cp workspace_sync.py terminal_session.py terminal-ui.js terminal-screen.html terminal-screen.js terminal-pointer.js terminal-scroll.js "$app/Contents/Resources/"
mkdir -p "$app/Contents/Resources/vendor"
cp -R vendor/xterm "$app/Contents/Resources/vendor/"
cp -R ru.lproj en.lproj zh-Hans.lproj "$app/Contents/Resources/"
for arch in arm64 x86_64; do
  if [[ "$arch" = arm64 ]]; then
    runtime="${VPSDESK_PY_ARM64:-$HOME/.local/share/uv/python/cpython-3.12-macos-aarch64-none}"
  else
    runtime="${VPSDESK_PY_X86_64:-$HOME/.local/share/uv/python/cpython-3.12-macos-x86_64-none}"
  fi
  if [[ ! -x "$runtime/bin/python3.12" ]]; then
    echo "Missing standalone CPython 3.12 for $arch: $runtime" >&2
    exit 1
  fi
  dest="$app/Contents/Resources/runtime-$arch"
  mkdir -p "$dest/bin" "$dest/lib/python3.12"
  cp "$runtime/bin/python3.12" "$dest/bin/"
  cp "$runtime/lib/libpython3.12.dylib" "$dest/lib/"
  /usr/bin/rsync -a --exclude='__pycache__' --exclude='site-packages' --exclude='test' --exclude='tests' --exclude='idlelib' --exclude='tkinter' --exclude='_tkinter*' --exclude='ensurepip' "$runtime/lib/python3.12/" "$dest/lib/python3.12/"
  /usr/bin/python3 -B release_tools.py relocate-sysconfig "$dest/lib/python3.12"
  /usr/bin/install_name_tool -id '@rpath/libpython3.12.dylib' "$dest/lib/libpython3.12.dylib"
  /usr/bin/codesign --force --sign - "$dest/lib/libpython3.12.dylib"
done
/usr/bin/codesign --force --sign - "$app"
/usr/bin/codesign --verify --deep --strict "$app"

archive="VPSDesk-macOS-universal.zip"
/usr/bin/ditto -c -k --norsrc --noextattr --noqtn --keepParent "$app" "$staging/$archive"
/usr/bin/python3 -B release_tools.py check-zip "$staging/$archive"
(cd "$staging" && /usr/bin/shasum -a 256 "$archive" > SHA256SUMS.txt)
/usr/bin/rsync -a --delete "$app/" "$out/VPS Desk.app/"
mv "$staging/$archive" "$staging/SHA256SUMS.txt" "$out/"

