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
    # When VNC allocates a keysym on its first keypress, XFCE can miss that first grab.
    lines = subprocess.check_output(["xmodmap", "-pke"], text=True).splitlines()
    current = {int(line.split()[1]): line.partition("=")[2].split() for line in lines}
    missing = [key for key in ("Cyrillic_es", "Cyrillic_em")
               if not any(values and values[0] == key for values in current.values())]
    if not missing:
        return
    mods = subprocess.check_output(["xmodmap", "-pm"], text=True)
    modifiers = {int(code, 16) for code in re.findall(r"\(0x([0-9a-fA-F]+)\)", mods)}
    slots = [code for code, values in current.items() if not set(values) - {"NoSymbol"} and code not in modifiers]
    if len(slots) < len(missing):
        # A long-lived VNC server may have filled the spare slots. Only reclaim a
        # duplicate printable symbol on a key unused in the configured XKB layout.
        rules = subprocess.check_output(["setxkbmap", "-print"])
        layout = subprocess.check_output(["xkbcomp", "-w0", "-xkb", "-", "-"], input=rules).decode()
        names = {int(code): name for name, code in re.findall(r"^\s*<([^>]+)>\s*=\s*(\d+);", layout, re.M)}
        assigned = set(re.findall(r"\bkey\s+<([^>]+)>\s*\{", layout))
        for code, values in reversed(list(current.items())):
            if code in modifiers or names.get(code) in assigned or not values:
                continue
            value = values[0]
            if (value != "NoSymbol" and set(values) <= {value, "NoSymbol"}
                    and (len(value) == 1 or re.fullmatch(r"U[0-9A-Fa-f]{4,6}", value))
                    and any(value in other for n, other in current.items() if n != code)):
                slots.append(code)
    if len(slots) < len(missing):
        raise ValueError("Нет свободных кодов клавиатуры. Выйди из XFCE, войди и повтори настройку.")
    args = ["xmodmap"]
    for key, code in zip(missing, slots):
        upper = "Cyrillic_" + key.split("_")[1].upper()
        args += ["-e", f"keycode {code} = {key} {upper}"]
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
