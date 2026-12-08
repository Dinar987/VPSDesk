"""Root-side setup for a dedicated Ubuntu VPS. Invoked over a pinned SSH connection."""

import base64
import fcntl
import json
import os
import platform
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LANGUAGE = "ru"


# This script is transferred by itself for the initial SSH connection.
MESSAGES = {
    "Нужна Ubuntu Server 24.04 или 26.04 LTS.": (
        "Ubuntu Server 24.04 or 26.04 LTS is required.",
        "需要 Ubuntu Server 24.04 或 26.04 LTS。",
    ),
    "Нужен VPS с systemd на x86_64 или ARM64.": (
        "An x86_64 or ARM64 VPS with systemd is required.",
        "需要使用 systemd 的 x86_64 或 ARM64 VPS。",
    ),
    "Некорректный публичный ключ или порт SSH.": (
        "Invalid public key or SSH port.",
        "公钥或 SSH 端口无效。",
    ),
    "Этот VPS привязан к другому ключу или порту.": (
        "This VPS is paired with another key or port.",
        "此 VPS 已绑定其他密钥或端口。",
    ),
    "На VPS уже есть одноимённые учётные записи или настройки. Мастер рассчитан на свободный VPS.": (
        "Accounts or settings with the same names already exist. Setup requires an unused VPS.",
        "已存在同名账户或设置。此向导需要未使用的 VPS。",
    ),
    "На VPS уже работают публичные службы: {value}. Мастер предназначен для выделенного VPS.": (
        "Public services already run on the VPS: {value}. Setup requires a dedicated VPS.",
        "VPS 上已有公共服务：{value}。此向导需要专用 VPS。",
    ),
    "На VPS уже включён UFW. Мастер рассчитан на чистый сервер и сохраняет действующие правила.": (
        "UFW is already enabled. Setup requires a clean server and preserves existing rules.",
        "VPS 已启用 UFW。此向导需要干净的服务器，并会保留已有规则。",
    ),
    "Неожиданная учётная запись: {value}": (
        "Unexpected account: {value}",
        "发现意外账户：{value}",
    ),
    "Подпись репозитория Mozilla не совпала.": (
        "The Mozilla repository signature does not match.",
        "Mozilla 仓库签名不匹配。",
    ),
    "Задай отдельный пароль для «Общего экрана». TigerVNC использует первые 8 символов.": (
        "Set a separate screen-sharing password. TigerVNC uses the first 8 characters.",
        "请为屏幕共享设置独立密码。TigerVNC 仅使用前 8 个字符。",
    ),
    "Рабочий стол не запустился. Диагностика: journalctl -u vpsdesk-screen.": (
        "The desktop did not start. Check journalctl -u vpsdesk-screen.",
        "桌面未能启动。请运行 journalctl -u vpsdesk-screen 查看详情。",
    ),
    "Появилась дополнительная служба: {value}. Настройки входа сохранены.": (
        "An additional service appeared: {value}. Login settings have been preserved.",
        "发现新增服务：{value}。登录设置已保留。",
    ),
    "Обнаружены существующие правила UFW. Проверь их перед настройкой выделенного VPS.": (
        "Existing UFW rules detected. Review them before setting up the dedicated VPS.",
        "检测到现有 UFW 规则。请先审核规则，再配置专用 VPS。",
    ),
    "Существующая конфигурация SSH перекрывает настройки мастера.": (
        "The existing SSH configuration overrides the setup settings.",
        "现有 SSH 配置会覆盖向导设置。",
    ),
    "Проверка SSH, firewall или локального рабочего стола не прошла.": (
        "SSH, firewall or local desktop verification failed.",
        "SSH、防火墙或本地桌面检查失败。",
    ),
    "Требуются права администратора VPS.": (
        "Administrator privileges on the VPS are required.",
        "需要 VPS 管理员权限。",
    ),
    "Неизвестный шаг установки.": (
        "Unknown setup step.",
        "未知的安装步骤。",
    ),
}


def text(message):
    if LANGUAGE == "ru":
        return message
    return MESSAGES[message][1 if LANGUAGE == "zh-Hans" else 0]


ADMIN = "vpsdesk-admin"
RUN = "vpsdesk-run"
VIEW = "vpsdesk-view"
USERS = (ADMIN, RUN, VIEW)
BASE = Path("/usr/local/lib/vpsdesk")
STATE = Path("/var/lib/vpsdesk")
OWNER = STATE / "owner.pub"
PORT = STATE / "ssh-port"
PENDING = STATE / "rollback.json"
SSHD = Path("/etc/ssh/sshd_config.d/00-00-vpsdesk.conf")
TIMER = "vpsdesk-ssh-rollback"
GROUPS = Path("/etc/sudoers.d/70-vpsdesk")
VNC = "vpsdesk-screen.service"
VNCFILE = "/home/vpsdesk-view/.config/tigervnc/passwd"
ENV = dict(
    os.environ,
    PATH="/usr/sbin:/usr/bin:/sbin:/bin",
    LC_ALL="C",
    DEBIAN_FRONTEND="noninteractive",
    NEEDRESTART_MODE="l",
)
HARDEN = """# Managed by VPS Desk.
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowAgentForwarding no
X11Forwarding no
GatewayPorts no
AllowTcpForwarding local
"""
SUDOERS = """vpsdesk-admin ALL=(ALL:ALL) NOPASSWD: ALL
vpsdesk-view ALL=(vpsdesk-run) NOPASSWD: /usr/local/lib/vpsdesk/login-claude "", /usr/local/lib/vpsdesk/login-agy ""
"""
SERVICE = """[Unit]
Description=VPS Desk private XFCE desktop
After=network.target
[Service]
Type=simple
User=vpsdesk-view
Group=vpsdesk-view
WorkingDirectory=/home/vpsdesk-view
RuntimeDirectory=vpsdesk-view
RuntimeDirectoryMode=0700
Environment=HOME=/home/vpsdesk-view XDG_RUNTIME_DIR=/run/vpsdesk-view LANG=C.UTF-8
ExecStart=/usr/bin/tigervncserver :19 -fg -localhost yes -rfbport 5919 -SecurityTypes VncAuth -PasswordFile /home/vpsdesk-view/.config/tigervnc/passwd -geometry 1440x900 -depth 24 -xstartup /usr/local/lib/vpsdesk/xfce
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
"""
DESKTOP = """#!/bin/sh
set -eu
export DISPLAY=:19 XAUTHORITY=/home/vpsdesk-view/.Xauthority XDG_RUNTIME_DIR=/run/vpsdesk-view
case "$1" in
  flow) exec /usr/bin/firefox 'https://labs.google/fx/en/tools/flow' ;;
  claude-login) exec /usr/bin/xfce4-terminal --disable-server --hold --title='Claude Code' -x /usr/bin/sudo -n -H -u vpsdesk-run /usr/local/lib/vpsdesk/login-claude ;;
  agy-login) exec /usr/bin/xfce4-terminal --disable-server --hold --title='Antigravity' -x /usr/bin/sudo -n -H -u vpsdesk-run /usr/local/lib/vpsdesk/login-agy ;;
  *) exit 2 ;;
esac
"""
MOZ_KEY = "35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3"


def cmd(*args, **kw):
    return subprocess.run(list(map(str, args)), env=ENV, check=True, **kw)


def output(*args):
    return cmd(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def write(path, data, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def as_user(user, *args, **kw):
    return cmd(
        "runuser",
        "-u",
        user,
        "--",
        "/usr/bin/env",
        "-i",
        "HOME=/home/" + user,
        "USER=" + user,
        "LOGNAME=" + user,
        "LANG=C.UTF-8",
        "PATH=/home/" + user + "/.local/bin:/usr/local/bin:/usr/bin:/bin",
        *args,
        cwd="/",
        **kw,
    )


def validate_os():
    release = dict(
        line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line
    )
    if release.get("ID", "").strip('"') != "ubuntu" or release.get("VERSION_ID", "").strip('"') not in {
        "24.04",
        "26.04",
    }:
        raise ValueError(text("Нужна Ubuntu Server 24.04 или 26.04 LTS."))
    if platform.machine() not in ("aarch64", "x86_64") or not Path("/run/systemd/system").is_dir():
        raise ValueError(text("Нужен VPS с systemd на x86_64 или ARM64."))


def public_listeners(port, *, tcp_only=False):
    for line in output("ss", "-H", "-lnut").splitlines():
        proto, _, _, _, local, *_ = line.split()
        if tcp_only and proto != "tcp":
            continue
        host, _, number = local.rpartition(":")
        if host.startswith(("127.", "[::1]", "[fe80:")) or (proto == "udp" and number in ("68", "546")):
            continue
        if proto == "tcp" and number == str(port):
            continue
        yield proto + "/" + number


def bootstrap(pub, port):
    validate_os()
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{40,120}={0,2}", pub) or not 1 <= port <= 65535:
        raise ValueError(text("Некорректный публичный ключ или порт SSH."))
    if OWNER.exists():
        if OWNER.read_text().strip() != pub or PORT.read_text().strip() != str(port):
            raise ValueError(text("Этот VPS привязан к другому ключу или порту."))
    else:
        taken = {u.pw_name for u in pwd.getpwall()} & set(USERS)
        reserved = [
            GROUPS,
            SSHD,
            BASE,
            Path("/etc/systemd/system") / VNC,
            *(Path("/home") / u for u in USERS),
        ]
        conflicts = [str(p) for p in reserved if p.exists() or p.is_symlink()]
        if taken or conflicts:
            raise ValueError(
                text("На VPS уже есть одноимённые учётные записи или настройки. Мастер рассчитан на свободный VPS.")
            )
        listeners = sorted(set(public_listeners(port)))
        if listeners:
            raise ValueError(
                text("На VPS уже работают публичные службы: {value}. Мастер предназначен для выделенного VPS.").format(value=", ".join(listeners))
            )
        if shutil.which("ufw") and "Status: active" in output("ufw", "status"):
            raise ValueError(
                text("На VPS уже включён UFW. Мастер рассчитан на чистый сервер и сохраняет действующие правила.")
            )
        STATE.mkdir(mode=0o700, exist_ok=True)
        write(PORT, str(port), 0o600)
        write(OWNER, pub + "\n", 0o600)
    BASE.mkdir(mode=0o755, exist_ok=True)
    for user in USERS:
        try:
            account = pwd.getpwnam(user)
        except KeyError:
            cmd("useradd", "--create-home", "--user-group", "--shell", "/bin/bash", user)
            account = pwd.getpwnam(user)
        if account.pw_dir != "/home/" + user or account.pw_uid == 0:
            raise ValueError(text("Неожиданная учётная запись: {value}").format(value=user))
        # Work under the target UID when touching user-controlled paths.
        as_user(user, "/bin/chmod", "700", account.pw_dir)
        options = {
            "vpsdesk-run": "restrict",
            "vpsdesk-view": 'restrict,port-forwarding,permitopen="127.0.0.1:5919"',
            "vpsdesk-admin": "no-agent-forwarding,no-X11-forwarding",
        }[user]
        as_user(
            user,
            "/bin/sh",
            "-eu",
            "-c",
            'umask 077; cd "$HOME"; mkdir -p .ssh; chmod 700 .ssh; printf "%s\n" "$1" > .ssh/authorized_keys; chmod 600 .ssh/authorized_keys',
            "set-key",
            options + " " + pub,
        )
    write(GROUPS, SUDOERS, 0o440)
    cmd("visudo", "-cf", GROUPS)


def packages():
    apt = ["apt-get", "-o", "DPkg::Lock::Timeout=180", "-o", "Acquire::Retries=3"]
    cmd(*apt, "update", "-qq")
    cmd(
        *apt,
        "install",
        "-y",
        "--no-install-recommends",
        "ca-certificates",
        "curl",
        "gnupg",
        "sudo",
        "ufw",
        "unattended-upgrades",
        "screen",
        "tmux",
        "git",
        "rsync",
        "dbus-x11",
        "xauth",
        "x11-utils",
        "xfce4",
        "xfce4-terminal",
        "xdotool",
        "tigervnc-standalone-server",
        "tigervnc-tools",
        "fonts-dejavu",
        "xdg-utils",
    )
    with tempfile.TemporaryDirectory() as d:
        key = Path(d) / "mozilla.asc"
        cmd(
            "curl",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "-fsSL",
            "--retry",
            "3",
            "-o",
            key,
            "https://packages.mozilla.org/apt/repo-signing-key.gpg",
        )
        lines = output("gpg", "--batch", "--homedir", d, "--with-colons", "--show-keys", key).splitlines()
        fingerprints = [
            lines[i + 1].split(":")[9] for i, line in enumerate(lines) if line.startswith("pub:")
        ]
        if fingerprints != [MOZ_KEY]:
            raise ValueError(text("Подпись репозитория Mozilla не совпала."))
        write("/etc/apt/keyrings/vpsdesk-mozilla.asc", key.read_bytes())
    write(
        "/etc/apt/sources.list.d/vpsdesk-mozilla.sources",
        "Types: deb\nURIs: https://packages.mozilla.org/apt\nSuites: mozilla\nComponents: main\nSigned-By: /etc/apt/keyrings/vpsdesk-mozilla.asc\n",
    )
    write(
        "/etc/apt/preferences.d/vpsdesk-mozilla",
        "Package: firefox firefox-*\nPin: origin packages.mozilla.org\nPin-Priority: 1001\n",
    )
    cmd(*apt, "update", "-qq")
    cmd(*apt, "install", "-y", "--no-install-recommends", "firefox")
    write(
        "/etc/apt/apt.conf.d/52vpsdesk-upgrades",
        'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n',
    )
    policy = Path("/etc/firefox/policies/policies.json")
    current = json.loads(policy.read_text()) if policy.exists() else {}
    p = current.setdefault("policies", {})
    p.setdefault("RequestedLocales", ["en-US"])
    p.setdefault(
        "SearchEngines",
        {
            "Add": [
                {
                    "Name": "Google (English)",
                    "URLTemplate": "https://www.google.com/search?hl=en&q={searchTerms}",
                }
            ],
            "Default": "Google (English)",
        },
    )
    write(policy, json.dumps(current, indent=2) + "\n")
    # Keep the original SSH session open while sshd reloads any updated libraries.
    cmd("sshd", "-t")
    cmd("systemctl", "reload", "ssh")


def agents():
    for name, url in (
        ("claude", "https://claude.ai/install.sh"),
        ("agy", "https://antigravity.google/cli/install.sh"),
    ):
        dest = "/home/" + RUN + "/.local/bin/" + name
        probe = ["runuser", "-u", RUN, "--", "env", "HOME=/home/" + RUN, dest, "--version"]
        if subprocess.run(probe, env=ENV, cwd="/", capture_output=True, check=False).returncode:
            # Fetch and execute as the unprivileged agent, including all installer-created files.
            as_user(
                RUN,
                "/bin/bash",
                "-eu",
                "-c",
                'cd "$HOME"; umask 077; f=$(mktemp); trap \'rm -f -- "$f"\' EXIT; curl --proto =https --proto-redir =https -fsSL --retry 3 "$1" -o "$f"; /bin/bash "$f"',
                "install-cli",
                url,
            )
        as_user(RUN, dest, "--version", timeout=60)


def desktop():
    for name, argv in (("claude", "claude auth login"), ("agy", "agy acp --login")):
        write(
            BASE / ("login-" + name),
            "#!/bin/sh\ncd /home/vpsdesk-run || exit 1\nexec /usr/bin/env -i HOME=/home/vpsdesk-run USER=vpsdesk-run TERM=xterm-256color LANG=C.UTF-8 PATH=/home/vpsdesk-run/.local/bin:/usr/bin:/bin /home/vpsdesk-run/.local/bin/"
            + argv
            + "\n",
            0o755,
        )
    write(
        BASE / "xfce",
        "#!/bin/sh\nunset SESSION_MANAGER DBUS_SESSION_BUS_ADDRESS\nexec /usr/bin/dbus-run-session -- /usr/bin/xfce4-session\n",
        0o755,
    )
    write(BASE / "open", DESKTOP, 0o755)
    as_user(VIEW, "mkdir", "-p", str(Path(VNCFILE).parent))
    if subprocess.run(["runuser", "-u", VIEW, "--", "test", "-s", VNCFILE], check=False).returncode:
        print(
            text("Задай отдельный пароль для «Общего экрана». TigerVNC использует первые 8 символов."), flush=True
        )
        as_user(VIEW, "tigervncpasswd", VNCFILE)
    write(Path("/etc/systemd/system") / VNC, SERVICE)
    cmd("systemctl", "daemon-reload")
    cmd("systemctl", "enable", "--now", VNC)
    for _ in range(35):
        if screen_ok():
            return
        time.sleep(1)
    raise ValueError(text("Рабочий стол не запустился. Диагностика: journalctl -u vpsdesk-screen."))


def screen_ok():
    lines = output("ss", "-H", "-lnt", "sport = :5919").splitlines()
    return (
        bool(lines)
        and all(line.split()[3] in ("127.0.0.1:5919", "[::1]:5919") for line in lines)
        and subprocess.run(
            ["pgrep", "-u", VIEW, "-x", "xfce4-session"], stdout=subprocess.DEVNULL, check=False
        ).returncode
        == 0
    )


def effective():
    settings = dict(
        x.split(" ", 1)
        for x in output("sshd", "-T", "-C", "user=" + ADMIN + ",host=localhost,addr=127.0.0.1").splitlines()
        if " " in x
    )
    return all(
        settings.get(k) == v
        for k, v in (
            ("pubkeyauthentication", "yes"),
            ("passwordauthentication", "no"),
            ("kbdinteractiveauthentication", "no"),
            ("permitrootlogin", "no"),
        )
    )


def disarm(attempt):
    PENDING.unlink(missing_ok=True)
    if attempt:
        subprocess.run(
            ["systemctl", "--no-block", "stop", TIMER + "-" + attempt + ".timer"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    cmd("systemctl", "disable", "vpsdesk-boot-rollback.service")


def rollback(expected=None):
    if not PENDING.exists():
        return
    old = json.loads(PENDING.read_text())
    if expected is not None and old.get("attempt") != expected:
        return
    if not old["ufw"]:
        cmd("ufw", "--force", "disable")
    for path, data in old["firewall_files"].items():
        write(path, base64.b64decode(data["content"]), data["mode"])
    if old["ufw"]:
        cmd("ufw", "reload")
    if old["sshd"] is None:
        SSHD.unlink(missing_ok=True)
    else:
        write(SSHD, old["sshd"])
    cmd("sshd", "-t")
    cmd("systemctl", "reload", "ssh")
    disarm(old.get("attempt"))


def firewall_rules():
    return {line for line in output("ufw", "show", "added").splitlines() if line.startswith("ufw ")}


def harden():
    port = int(PORT.read_text())
    active = "Status: active" in output("ufw", "status")
    if effective() and active and SSHD.exists() and SSHD.read_text() == HARDEN:
        # A reconnected Mac can verify and commit the same protected attempt.
        return
    if PENDING.exists():
        rollback()
        active = "Status: active" in output("ufw", "status")
    listeners = sorted(set(public_listeners(port, tcp_only=True)))
    if listeners:
        raise ValueError(
            text("Появилась дополнительная служба: {value}. Настройки входа сохранены.").format(value=", ".join(listeners))
        )
    if firewall_rules() - {"ufw allow " + str(port) + "/tcp"}:
        raise ValueError(
            text("Обнаружены существующие правила UFW. Проверь их перед настройкой выделенного VPS.")
        )
    # An uncommitted attempt is rolled back independently of this SSH connection.
    paths = map(
        Path, ("/etc/default/ufw", "/etc/ufw/ufw.conf", "/etc/ufw/user.rules", "/etc/ufw/user6.rules")
    )
    backups = {
        str(p): {"content": base64.b64encode(p.read_bytes()).decode(), "mode": p.stat().st_mode & 0o777}
        for p in paths
        if p.exists()
    }
    attempt = secrets.token_hex(8)
    write(
        PENDING,
        json.dumps(
            {
                "attempt": attempt,
                "ufw": active,
                "firewall_files": backups,
                "sshd": SSHD.read_text() if SSHD.exists() else None,
            }
        ),
        0o600,
    )
    try:
        # The boot unit also handles power loss in the middle of this transaction.
        cmd("systemctl", "enable", "vpsdesk-boot-rollback.service")
        cmd(
            "systemd-run",
            "--unit=" + TIMER + "-" + attempt,
            "--on-active=4min",
            "--collect",
            "/usr/bin/python3",
            "-I",
            BASE / "setup.py",
            "rollback",
            attempt,
        )
        cmd("ufw", "allow", str(port) + "/tcp")
        cmd("ufw", "default", "deny", "incoming")
        write(SSHD, HARDEN)
        cmd("sshd", "-t")
        if not effective():
            raise ValueError(text("Существующая конфигурация SSH перекрывает настройки мастера."))
        cmd("systemctl", "reload", "ssh")
        cmd("ufw", "--force", "enable")
    except BaseException:
        rollback()
        raise


def verify():
    port = int(PORT.read_text())
    firewall = output("ufw", "status", "verbose")
    if (
        not effective()
        or not screen_ok()
        or "Status: active" not in firewall
        or "Default: deny (incoming)" not in firewall
        or firewall_rules() != {"ufw allow " + str(port) + "/tcp"}
    ):
        raise ValueError(text("Проверка SSH, firewall или локального рабочего стола не прошла."))
    as_user(RUN, "/home/" + RUN + "/.local/bin/claude", "--version", timeout=60)
    as_user(RUN, "/home/" + RUN + "/.local/bin/agy", "--version", timeout=60)
    cmd("firefox", "--version", capture_output=True, timeout=20)


def commit():
    verify()
    if PENDING.exists():
        disarm(json.loads(PENDING.read_text()).get("attempt"))


def main(argv):
    if os.geteuid() != 0:
        raise ValueError(text("Требуются права администратора VPS."))
    # Serializes attempts and also synchronizes the delayed rollback with commit.
    with open("/run/lock/vpsdesk-setup.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        op = argv[0]
        if op == "bootstrap":
            bootstrap(argv[1], int(argv[2]))
            write(BASE / "setup.py", base64.b64decode(argv[3]), 0o755)
            write(
                "/etc/systemd/system/vpsdesk-boot-rollback.service",
                "[Unit]\nDescription=Restore interrupted VPS Desk SSH setup\nConditionPathExists=/var/lib/vpsdesk/rollback.json\nAfter=ssh.service ufw.service\n[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -I /usr/local/lib/vpsdesk/setup.py rollback\n[Install]\nWantedBy=multi-user.target\n",
            )
            return
        if (
            op not in ("packages", "agents", "desktop", "harden", "commit", "rollback", "verify")
            or not OWNER.exists()
        ):
            raise ValueError(text("Неизвестный шаг установки."))
        if op == "rollback":
            rollback(*argv[1:])
        else:
            globals()[op]()


if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        if len(args) >= 3 and args[0] == "--language" and args[1] in ("ru", "en", "zh-Hans"):
            LANGUAGE = args[1]
            args = args[2:]
        main(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error)[:450], file=sys.stderr)
        sys.exit(1)
