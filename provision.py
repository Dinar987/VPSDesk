"""Mac-side SSH bootstrap and private VNC tunnel. Only public metadata goes into settings."""

import base64
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

import deploy

APP = Path(__file__).resolve().parent
ADMIN, RUN, VIEW = "vpsdesk-admin", "vpsdesk-run", "vpsdesk-view"
SSH = "/usr/bin/ssh"
STEPS = (
    "Ключ SSH на Mac",
    "Учётные записи и проверка доступа",
    "Firefox, XFCE и пакеты Ubuntu",
    "Claude Code и Antigravity",
    "Пароль и рабочий стол",
    "Служба проектов",
    "Защита SSH и firewall",
    "Проверка нового подключения",
)
CHALLENGES = {}


def save(path, obj):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        try:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def endpoint(host, port, user):
    host = host.strip().lower()
    try:
        addr = ipaddress.ip_address(host)
        if "%" in host:
            raise ValueError()
        host = str(addr)
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in host.split(".")
        ):
            raise ValueError("Укажи IP или DNS-имя сервера без протокола.")
    if (
        not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user)
        or not re.fullmatch(r"[0-9]{1,5}", str(port))
        or not 1 <= int(port) <= 65535
    ):
        raise ValueError("Проверь пользователя и порт SSH (1–65535).")
    return {"host": host, "port": int(port), "login": user}


def server_id(p):
    return hashlib.sha256((p["host"] + "\0" + str(p["port"])).encode()).hexdigest()[:20]


def directory(data, p):
    return data / "servers" / server_id(p)


def keyfile(p):
    return Path.home() / ".ssh" / ("vpsdesk-" + server_id(p))


def pinned(data, p):
    return directory(data, p) / "known_hosts"


def scan(data, host, port, login, identity=""):
    p = endpoint(host, port, login)
    if identity:
        path = Path(identity).expanduser()
        if not path.is_absolute() or not path.is_file() or "\n" in str(path):
            raise ValueError("Выбери существующий файл ключа SSH или оставь поле пустым.")
        p["identity"] = str(path)
    try:
        out = subprocess.run(
            ["/usr/bin/ssh-keyscan", "-T", "6", "-t", "ed25519", "-p", str(p["port"]), p["host"]],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        ).stdout
        keys = {
            " ".join(line.split()[1:3])
            for line in out.splitlines()
            if len(line.split()) == 3 and line.split()[1] == "ssh-ed25519"
        }
        if len(keys) != 1:
            raise ValueError()
        key = keys.pop()
        digest = hashlib.sha256(base64.b64decode(key.split()[1], validate=True)).digest()
    except (ValueError, OSError, subprocess.TimeoutExpired):
        raise ValueError(
            "Не удалось получить однозначный ключ ED25519. Проверь адрес и порт SSH."
        ) from None
    line = "vd-" + server_id(p) + " " + key + "\n"
    kh = pinned(data, p)
    if kh.exists() and kh.read_text() != line:
        raise ValueError(
            "Ключ этого VPS изменился. При переустановке сначала проверь новый ключ в консоли хостера."
        )
    token = secrets.token_hex(16)
    CHALLENGES.clear()
    CHALLENGES[token] = (time.monotonic() + 300, p, line)
    return {
        "token": token,
        "host": p["host"],
        "port": p["port"],
        "fingerprint": "SHA256:" + base64.b64encode(digest).decode().rstrip("="),
    }


def config_path_value(path):
    # ssh reparses -o values as ssh_config syntax.
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def connection(data, p, user, *, interactive=False, initial=False, forward=False, control=None):
    args = [
        SSH,
        "-F",
        "/dev/null",
        "-tt" if interactive else "-T",
        "-p",
        str(p["port"]),
        "-o",
        "LogLevel=ERROR",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "HostKeyAlgorithms=ssh-ed25519",
        "-o",
        "HostKeyAlias=vd-" + server_id(p),
        "-o",
        "UserKnownHostsFile=" + config_path_value(pinned(data, p)),
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "ConnectTimeout=9",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "UseKeychain=yes",
        "-o",
        "ClearAllForwardings=" + ("no" if forward else "yes"),
    ]
    if not initial:
        args += [
            "-i",
            str(keyfile(p)),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "PreferredAuthentications=publickey",
        ]
    elif p.get("identity"):
        args += ["-i", p["identity"], "-o", "IdentitiesOnly=yes"]
    if not interactive:
        args += ["-o", "BatchMode=yes"]
    if control:
        args += ["-o", "ControlMaster=auto", "-o", "ControlPersist=45", "-S", str(control)]
    else:
        args += ["-S", "none"]
    return args + ["-l", user, "--", p["host"]]


def status(data):
    s = read(data / "setup-state.json", {"state": "idle"})
    if s["state"] in ("running", "queued"):
        with (data / "setup.lock").open("a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return dict(s, steps=STEPS)
        if s["state"] == "running" or time.time() - s.get("time", 0) > 90:
            s = dict(
                s,
                state="error",
                message="Окно настройки было закрыто. Запусти мастер ещё раз, чтобы продолжить.",
            )
    return dict(s, steps=STEPS)


def begin(data, token, language="ru"):
    language = language if language in ("en", "ru", "zh-Hans") else "en"
    challenge = CHALLENGES.pop(token, None)
    if not challenge or challenge[0] < time.monotonic():
        raise ValueError("Проверка адреса устарела. Нажми «Проверить SSH» ещё раз.")
    _, p, line = challenge
    if status(data)["state"] in ("running", "queued"):
        raise ValueError("Настройка уже запущена.")
    folder = directory(data, p)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    kh = pinned(data, p)
    if not kh.exists():
        with kh.open("x") as f:
            f.write(line)
    if kh.read_text() != line:
        raise ValueError("Отпечаток SSH изменился.")
    token = secrets.token_hex(16)
    save(data / "setup-request.json", {"nonce": token, "profile": p, "language": language})
    save(data / "setup-state.json", {"state": "queued", "step": 0, "host": p["host"], "time": time.time()})
    launcher = data / {"ru": "Настроить VPS.command", "en": "Set up VPS.command", "zh-Hans": "设置 VPS.command"}[language]
    argv = [sys.executable, "-E", "-s", "-B", str(APP / "provision.py"), str(data), token]
    launcher.write_text("#!/bin/sh\nexec " + shlex.join(argv) + "\n")
    launcher.chmod(0o700)
    try:
        subprocess.run(["/usr/bin/open", "-a", "Terminal", str(launcher)], check=True)
    except (OSError, subprocess.SubprocessError):
        save(data / "setup-state.json", {"state": "error", "message": "macOS не открыла Terminal."})
        raise
    return status(data)


def profile(data):
    return read(data / "connection.json")


def terminal_text(message, language, value=None):
    if language != "ru":
        catalog = read(APP / "system-messages.json", {})
        labels = catalog.get(message)
        if labels:
            message = labels[1 if language == "zh-Hans" else 0]
    return message if value is None else message.replace("{value}", value)


def run_setup(data, nonce):
    req = read(data / "setup-request.json", {})
    language = req.get("language", "ru")
    if language not in ("ru", "en", "zh-Hans"):
        language = "en"
    def tr(message, value=None):
        return terminal_text(message, language, value)

    if not nonce or not secrets.compare_digest(req.get("nonce", ""), nonce):
        raise ValueError(tr("Эта попытка устарела. Открой мастер заново."))
    p = req["profile"]
    step = 0

    def report(state, msg=""):
        save(
            data / "setup-state.json",
            {"state": state, "host": p["host"], "step": step, "message": msg, "time": time.time()},
        )

    def progress(n):
        nonlocal step
        step = n
        report("running")
        print("\n• " + tr(STEPS[n]), flush=True)

    def ssh(user, command, *, interactive=False, initial=False, check=False, timeout=None, **kw):
        return subprocess.run(
            connection(data, p, user, interactive=interactive, initial=initial) + [command],
            check=check,
            timeout=timeout or (1800 if interactive else 60),
            **kw,
        )

    def admin(op, interactive=False):
        ssh(
            ADMIN,
            "sudo -n /usr/bin/python3 -I /usr/local/lib/vpsdesk/setup.py " + shlex.join(["--language", language, op]),
            interactive=interactive,
            check=True,
            timeout=3600 if op in ("packages", "agents") else (1800 if interactive else 150),
        )

    try:
        progress(0)
        path = keyfile(p)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if not path.exists():
            print(
                tr("Введи парольную фразу для нового ключа. macOS может сохранить её в Связке ключей."),
                flush=True,
            )
            subprocess.run(
                [
                    "/usr/bin/ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-a",
                    "64",
                    "-C",
                    "VPS Desk",
                    "-f",
                    str(path),
                ],
                check=True,
            )
        if not Path(str(path) + ".pub").is_file():
            raise ValueError("Нет открытой части ключа: " + str(path) + ".pub")
        subprocess.run(["/usr/bin/ssh-add", "--apple-use-keychain", str(path)], check=True)
        pub = " ".join(Path(str(path) + ".pub").read_text().split()[:2])
        if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{40,120}={0,2}", pub):
            raise ValueError("Неверный формат открытого ключа Mac.")
        progress(1)
        managed = ssh(ADMIN, "sudo -n true", capture_output=True).returncode == 0
        src = (APP / "provision_guest.py").read_bytes()
        encoded = base64.b64encode(zlib.compress(src, 9)).decode()
        runner = (
            "import base64,zlib,sys;src=zlib.decompress(base64.b64decode(sys.argv[1]));"
            "sys.argv=['setup.py','--language',sys.argv[3],'bootstrap',sys.argv[2],sys.argv[4],base64.b64encode(src).decode()];"
            "exec(compile(src,'setup.py','exec'))"
        )
        command = (
            "set -- $SSH_CONNECTION; exec "
            + shlex.join(["sudo", "/usr/bin/python3", "-I", "-c", runner, encoded, pub, language])
            + ' "$4"'
        )
        ssh(ADMIN if managed else p["login"], command, interactive=True, initial=not managed, check=True)
        ssh(ADMIN, "sudo -n true", check=True)
        ssh(RUN, "true", check=True)
        ssh(VIEW, "true", check=True)
        for n, op in ((2, "packages"), (3, "agents"), (4, "desktop")):
            progress(n)
            admin(op, interactive=(op == "desktop"))
        enable_shortcuts(data, p)
        progress(5)
        deploy.send(connection(data, p, RUN))
        release = (APP / "release").read_text().strip()
        health = "/usr/bin/python3 -E -s .local/share/vps-desk/" + release + "/remote.py health"
        if not json.loads(ssh(RUN, health, check=True, capture_output=True).stdout).get("screen"):
            raise ValueError("Не удалось запустить службу проектов.")
        progress(6)
        admin("harden")
        progress(7)
        # Each probe opens a fresh TCP connection, never the existing SSH master.
        ssh(RUN, health, check=True, capture_output=True)
        probe_screen(data, p)
        admin("commit")
        clean = {k: p[k] for k in ("host", "port", "login")}
        save(directory(data, p) / "profile.json", clean)
        save(data / "connection.json", clean)
        report(
            "done",
            "VPS готов. Для администрирования используй vpsdesk-admin с ключом "
            + str(path)
            + ". Вход в аккаунты доступен в блоке «Лимиты агентов».",
        )
        print("\n" + tr("Готово. Вернись в VPS Desk."), flush=True)
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as e:
        msg = (
            str(e)
            if isinstance(e, ValueError)
            else "Подробности выше в Terminal. После устранения причины повтори мастер."
        )
        report("error", msg)
        detail = tr(msg)
        if msg.startswith("Нет открытой части ключа: "):
            detail = tr("Нет открытой части ключа: {value}", msg.removeprefix("Нет открытой части ключа: "))
        print("\n" + tr("Настройка прервана на шаге «{value}».", tr(STEPS[step])) + " " + detail, file=sys.stderr)
        return 1
    return 0


def probe_screen(data, p):
    # Test SSH direct-tcpip under the same restricted identity used by the viewer.
    args = connection(data, p, VIEW, forward=True)
    i = args.index("-l")
    args[i:i] = ["-W", "127.0.0.1:5919"]
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        import select

        prefix = bytearray()
        deadline = time.monotonic() + 12
        while (
            len(prefix) < 4 and select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]
        ):
            chunk = os.read(proc.stdout.fileno(), 4 - len(prefix))
            if not chunk:
                break
            prefix.extend(chunk)
        if prefix != b"RFB ":
            raise ValueError("TigerVNC не отвечает через SSH.")
    finally:
        proc.kill()
        proc.communicate()


def enable_shortcuts(data, p, *, refresh_only=False):
    if p:
        args = connection(data, p, VIEW)
        display = ":19"
    elif (Path.home() / "Desktop/Экран VPS.command").is_file():
        args = [SSH, "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10", "--", "ai-vps"]
        display = ":0"
    else:
        raise ValueError("Сначала подключи VPS в мастере.")
    installer = (APP / "clipboard_setup.py").read_bytes()
    helper = (APP / "clipboard_key.py").read_bytes()
    script = installer + b"\ninstall(" + repr(helper).encode("ascii") + (b", True)\n" if refresh_only else b")\n")
    result = subprocess.run(args + ["/usr/bin/python3 -I - " + display], input=script,
                            capture_output=True, timeout=15 if refresh_only else 150)
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        raise ValueError("Не удалось настроить сочетания через SSH. Проверь подключение к VPS.") from None
    if result.returncode or not answer.get("message"):
        raise ValueError(answer.get("error") or "XFCE не подтвердил настройку сочетаний.")
    return answer


def open_viewer(port, data, p):
    warning = ""
    try:
        enable_shortcuts(data, p, refresh_only=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        warning = "Экран открыт. Не удалось подготовить клавиатуру. Открой настройки VPS Desk и нажми «Включить ⌘C и ⌘V»."

    result = subprocess.run(
        ["/usr/bin/open", "-n", "-b", "com.tigervnc.tigervnc", "--args",
         "-Shared", "-SendClipboard=1", "-AcceptClipboard=1", f"127.0.0.1::{port}"],
        capture_output=True, check=False,
    )
    if result.returncode:
        raise ValueError("Не удалось открыть TigerVNC Viewer. Установи его на Mac: brew install --cask tigervnc.")
    return {"warning": warning} if warning else {}


def screen(data, p, control_dir):
    if p:
        args = connection(data, p, VIEW, forward=True)
        control = control_dir / ("v-" + server_id(p))
        args[args.index("-S") + 1] = str(control)
        marker = directory(data, p) / "screen-port.json"
        destination = "127.0.0.1:5919"
    else:
        path = Path.home() / "Desktop/Экран VPS.command"
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("Сначала подключи VPS в мастере.")
        args = [SSH, "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
                "-S", str(control_dir / "v-ai-vps"), "--", "ai-vps"]
        marker = data / "legacy-screen-port.json"
        destination = "/run/ai-vps-screen.sock"
    previous = read(marker)
    i = args.index("--")
    if isinstance(previous, int) and 1024 <= previous <= 65535:
        check = subprocess.run(
            args[:i] + ["-O", "check"] + args[i:], capture_output=True, timeout=6, check=False
        )
        if check.returncode == 0:
            return open_viewer(previous, data, p)
    for _ in range(3):
        with socket.socket() as sock:
            try:
                sock.bind(
                    (
                        "127.0.0.1",
                        previous if isinstance(previous, int) and 1024 <= previous <= 65535 else 0,
                    )
                )
            except OSError:
                sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        opts = [
            "-M",
            "-N",
            "-f",
            "-o",
            "ControlPersist=120",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{port}:{destination}",
        ]
        tunnel = subprocess.run(
            args[:i] + opts + args[i:],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        if tunnel.returncode == 0:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=7) as sock:
                    sock.settimeout(7)
                    with sock.makefile("rb") as stream:
                        if stream.read(4) != b"RFB ":
                            raise ValueError("Рабочий стол ещё не готов.")
                save(marker, port)
                return open_viewer(port, data, p)
            except OSError:
                raise ValueError("Не удалось подключиться к рабочему столу через SSH.") from None
    raise ValueError("Не удалось открыть SSH-туннель для TigerVNC Viewer.")


def desktop(data, p, target):
    if target not in ("flow", "claude-login", "agy-login"):
        raise ValueError("Неизвестное действие рабочего стола.")
    command = "/usr/bin/nohup /usr/local/lib/vpsdesk/open " + target + " </dev/null >/dev/null 2>&1 &"
    subprocess.run(connection(data, p, VIEW) + [command], check=True, timeout=15)
    return {"ok": True}


if __name__ == "__main__":
    os.umask(0o077)
    data = Path(sys.argv[1])
    with (data / "setup.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            language = read(data / "setup-request.json", {}).get("language", "ru")
            raise SystemExit(terminal_text("Мастер уже работает.", language))
        sys.exit(run_setup(data, sys.argv[2]))
