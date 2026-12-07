#!/usr/bin/python3 -I
"""Translate an XFCE clipboard shortcut after X11 releases the triggering key."""

import ctypes
import fcntl
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def prepare_keymap():
    # x0vncserver needs empty keycodes to translate symbols outside the active
    # layout. Only change slots unused by the configured XKB keyboard.
    rules = subprocess.check_output(["setxkbmap", "-print"])
    layout = subprocess.check_output(["xkbcomp", "-w0", "-xkb", "-", "-"], input=rules).decode()
    names = {int(code): name for name, code in re.findall(r"^\s*<([^>]+)>\s*=\s*(\d+);", layout, re.M)}
    assigned = set(re.findall(r"\bkey\s+<([^>]+)>\s*\{", layout))
    aliases = dict(re.findall(
        r"\bkey\s+<([^>]+)>\s*\{\s*\[\s*NoSymbol,\s*((?:Alt|Meta|Super|Hyper)_[LR])\s*\]\s*\}", layout))
    lines = subprocess.check_output(["xmodmap", "-pke"], text=True).splitlines()
    current = {int(line.split()[1]): line.partition("=")[2].split() for line in lines}
    mods = subprocess.check_output(["xmodmap", "-pm"], text=True)
    modifiers = {int(code, 16) for code in re.findall(r"\(0x([0-9a-fA-F]+)\)", mods)}
    changes = {}
    spare = []
    for code, values in sorted(current.items(), reverse=True):
        symbols = set(values) - {"NoSymbol"}
        cyrillic = bool(symbols) and all(re.fullmatch(r"Cyrillic_\w+|U04[0-9a-fA-F]{2}", v) for v in symbols)
        alias = aliases.get(names.get(code))
        if code in modifiers and alias and (not symbols or cyrillic or symbols == {alias}):
            # A virtual modifier with a blank first symbol can be mistaken for a
            # free slot. Keep it a modifier even when the VNC symbol cache fills.
            if not values or values[0] != alias:
                changes[code] = [alias, alias]
        elif code not in modifiers and names.get(code) not in assigned and (not symbols or cyrillic):
            spare.append(code)

    for key in ("Cyrillic_es", "Cyrillic_em"):
        if any(names.get(code) in assigned and code not in modifiers and values[:1] == [key]
               for code, values in current.items()):
            continue
        if not spare:
            raise ValueError("Нет свободных кодов клавиатуры. Выйди из XFCE, войди и повтори настройку.")
        code = spare.pop(0)
        upper = "Cyrillic_" + key.split("_")[1].upper()
        if current[code][:2] != [key, upper]:
            changes[code] = [key, upper]

    # Old viewers can leave Cyrillic keysyms behind that a new VNC process
    # cannot recycle. Return those temporary slots to XKB when the pool runs low.
    if sum(not set(current[code]) - {"NoSymbol"} for code in spare) < min(4, len(spare)):
        for code in spare:
            if set(current[code]) - {"NoSymbol"}:
                changes[code] = []
    if changes:
        args = ["xmodmap"]
        for code, values in changes.items():
            args += ["-e", f"keycode {code} = " + " ".join(values)]
        subprocess.run(args, check=True)


def released(action):
    # XFCE's passive grab consumes synthetic events until the original letter is up.
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte)]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        return False
    try:
        # Latin and Cyrillic keysyms for the same two positions on a Mac keyboard.
        symbols = (ord("c"), 0x06D3) if action == "copy" else (ord("v"), 0x06CD)
        codes = [x11.XKeysymToKeycode(display, symbol) for symbol in symbols]
        keys = (ctypes.c_ubyte * 32)()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            x11.XQueryKeymap(display, keys)
            if not any(code and keys[code // 8] & (1 << (code % 8)) for code in codes):
                return True
            time.sleep(0.012)
        return False
    finally:
        x11.XCloseDisplay(display)


def run(action):
    cmd = "/usr/bin/xdotool"
    env = os.environ.copy()
    if not Path(cmd).is_file():
        cmd = str(ROOT / "tools/xdotool")
        env["LD_LIBRARY_PATH"] = str(ROOT / "tools")

    def query(*args):
        return subprocess.check_output([cmd, *args], env=env, text=True, stderr=subprocess.DEVNULL).strip()

    window = query("getactivewindow")
    try:
        pid = query("getwindowpid", window)
        app = Path("/proc", pid, "comm").read_text().strip().lower() if pid.isdecimal() else ""
    except (OSError, subprocess.CalledProcessError):
        app = ""
    terminal = "term" in app or app in ("kgx", "konsole", "tilix", "kitty", "alacritty")
    if terminal:
        chord = "ctrl+shift+c" if action == "copy" else "ctrl+shift+v"
    else:
        chord = "ctrl+Insert" if action == "copy" else "ctrl+v"
    if released(action) and query("getactivewindow") == window:
        subprocess.run([cmd, "key", "--clearmodifiers", chord], env=env, check=True)


if __name__ == "__main__" and sys.argv[1:] == ["prepare"]:
    try:
        prepare_keymap()
    except ValueError as error:
        sys.exit(str(error))

elif __name__ == "__main__" and sys.argv[1:] in (["copy"], ["paste"]):
    action = sys.argv[1]
    with (ROOT / (action + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(0)
        run(action)
