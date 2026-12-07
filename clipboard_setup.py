"""Enable Mac clipboard shortcuts as the XFCE desktop user (received on SSH stdin)."""

import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path.home() / ".local/share/vpsdesk/clipboard"
CHANNEL = ["/usr/bin/xfconf-query", "-c", "xfce4-keyboard-shortcuts"]
KEYS = {"c": "copy", "Cyrillic_es": "copy", "v": "paste", "Cyrillic_em": "paste"}


def attach_session(display):
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.stat().st_uid != os.getuid() or comm.read_text().strip() != "xfce4-session":
                continue
            raw = (comm.parent / "environ").read_bytes()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
        if env.get(b"DISPLAY", b"").split(b".")[0] != display.encode():
            continue
        for key in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XAUTHORITY"):
            if key.encode() in env:
                os.environ[key] = os.fsdecode(env[key.encode()])
        return
    raise ValueError("Открой рабочий стол XFCE и повтори настройку сочетаний.")


def ensure_tools():
    if Path("/usr/bin/xdotool").is_file() or (BASE / "tools/xdotool").is_file():
        return
    # Older connections may only have desktop-user privileges. Apt verifies the packages
    # against the configured repositories. Keep the two needed files together per user.
    with tempfile.TemporaryDirectory(dir=BASE) as folder:
        subprocess.run(["/usr/bin/apt-get", "download", "xdotool", "libxdo3"],
                       cwd=folder, stdout=subprocess.DEVNULL, check=True, timeout=100)
        tmp = Path(folder)
        for package in tmp.glob("*.deb"):
            subprocess.run(["/usr/bin/dpkg-deb", "-x", package, tmp / "package"], check=True)
        tools = tmp / "tools"
        tools.mkdir()
        shutil.copy2(tmp / "package/usr/bin/xdotool", tools)
        lib, = (tmp / "package/usr/lib").rglob("libxdo.so.3")
        shutil.copy2(lib, tools / lib.name)
        subprocess.run([tools / "xdotool", "version"], env=dict(os.environ, LD_LIBRARY_PATH=str(tools)),
                       stdout=subprocess.DEVNULL, check=True)
        tools.rename(BASE / "tools")


def prepare_helper(helper, source):
    if not helper.is_file() or helper.read_bytes() != source:
        with tempfile.NamedTemporaryFile(mode="wb", dir=BASE, delete=False) as file:
            file.write(source)
        tmp = Path(file.name)
        try:
            tmp.chmod(0o700)
            tmp.replace(helper)
        finally:
            tmp.unlink(missing_ok=True)
    prepared = subprocess.run([helper, "prepare"], capture_output=True, text=True)
    if prepared.returncode:
        detail = prepared.stderr.strip()
        raise ValueError(detail if detail.startswith("Нет свободных") else
                         "Не удалось подготовить клавиатуру X11. Проверь xmodmap и повтори настройку.")


def configure(source):
    # Wait for xfsettingsd to initialize the custom profile on the first XFCE login.
    for _ in range(40):
        result = subprocess.run(CHANNEL + ["-l"], text=True, capture_output=True)
        listed = set(result.stdout.splitlines())
        if result.returncode == 0 and "/commands/custom/override" in listed:
            break
        time.sleep(0.25)
    else:
        raise ValueError("Служба сочетаний XFCE ещё не готова. Повтори настройку.")
    if subprocess.check_output(CHANNEL + ["-p", "/commands/custom/override"], text=True).strip() != "true":
        raise ValueError("Включи пользовательские сочетания в настройках клавиатуры XFCE и повтори настройку.")
    helper = BASE / "shortcut"
    bindings = {}
    conflicts = []
    for modifier in ("Super", "Alt"):
        for key, action in KEYS.items():
            name = f"<{modifier}>{key}"
            prop = "/commands/custom/" + name
            command = shlex.quote(str(helper)) + " " + action
            if "/xfwm4/custom/" + name in listed:
                conflicts.append(name)
            elif prop not in listed:
                bindings[prop] = command
            elif subprocess.check_output(CHANNEL + ["-p", prop], text=True).rstrip("\n") != command:
                conflicts.append(name)
    if conflicts:
        raise ValueError("В настройках клавиатуры XFCE уже заняты сочетания " + ", ".join(conflicts)
                         + ". Освободи их и нажми кнопку ещё раз.")
    ensure_tools()
    prepare_helper(helper, source)
    autostart = Path.home() / ".config/autostart/vpsdesk-clipboard.desktop"
    autostart.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Desktop Entry values and quoted Exec arguments have separate escaping rules.
    quoted = "".join("\\" + c if c in '\\"$`' else c for c in str(helper))
    executable = quoted.replace("\\", "\\\\").replace("%", "%%")
    entry = ("[Desktop Entry]\nType=Application\nName=VPS Desk clipboard keys\nOnlyShowIn=XFCE;\n"
             + f'Exec="{executable}" prepare\n')
    with tempfile.NamedTemporaryFile(mode="w", dir=autostart.parent, delete=False) as file:
        file.write(entry)
    Path(file.name).replace(autostart)
    created = []
    try:
        for prop, command in bindings.items():
            subprocess.run(CHANNEL + ["-p", prop, "-n", "-t", "string", "-s", command], check=True)
            created.append(prop)
            if subprocess.check_output(CHANNEL + ["-p", prop], text=True).rstrip("\n") != command:
                raise ValueError("XFCE не сохранил сочетание. Повтори настройку.")
    except (OSError, ValueError, subprocess.SubprocessError):
        for prop in created:
            current = subprocess.run(CHANNEL + ["-p", prop], capture_output=True, text=True)
            if current.stdout.rstrip("\n") == bindings[prop]:
                subprocess.run(CHANNEL + ["-p", prop, "-r"], check=False)
        raise
    return {"message": "Сочетания ⌘C и ⌘V включены для русской и английской раскладок."}


def main(display, source, refresh_only=False):
    os.umask(0o077)
    helper = BASE / "shortcut"
    if refresh_only and not helper.is_file():
        return {"message": "Сочетания не настроены."}
    attach_session(display)
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (BASE / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if refresh_only:
            prepare_helper(helper, source)
            return {"message": "Клавиатура готова."}
        return configure(source)


def install(source, refresh_only=False):
    try:
        print(json.dumps(main(sys.argv[1], source, refresh_only), ensure_ascii=False))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        message = str(error) if isinstance(error, ValueError) else (
            "Проверь доступ к пакетам Ubuntu и рабочему столу XFCE, затем повтори настройку.")
        print(json.dumps({"error": message}, ensure_ascii=False))
        sys.exit(1)
