"""The interactive agent runs in its own tmux server inside the task directory."""
import base64
import errno
import fcntl
import json
import os
import pty
import select
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import termios
import tempfile
import time
import uuid
from pathlib import Path

from providers import official, project_servers
import project_mcp
from workspace_sync import project, release_project
from remote import db, get, put, task

PRIVATE_TOOLS = Path.home() / ".local/share/vps-desk/tools"
PRIVATE_TMUX = PRIVATE_TOOLS / "tmux" / "tmux"
TMUX = "/usr/bin/tmux" if os.access("/usr/bin/tmux", os.X_OK) else str(PRIVATE_TMUX)
BUSY = "Сначала выйди из CLI в терминале этой задачи."


def ensure_tmux():
    """On a legacy VPS without sudo, unpack the signed Ubuntu packages for this user."""
    if os.access(TMUX, os.X_OK):
        return
    if TMUX != str(PRIVATE_TMUX):
        raise SystemExit(80)
    PRIVATE_TOOLS.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = dict(os.environ, LC_ALL="C")
    try:
        with (PRIVATE_TOOLS / "tmux-install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if os.access(TMUX, os.X_OK):
                return
            with tempfile.TemporaryDirectory(dir=PRIVATE_TOOLS) as name:
                temp = Path(name)
                apt = ["/usr/bin/apt-get", "-o", "APT::Get::AllowUnauthenticated=false"]
                plan = subprocess.check_output(apt + ["-s", "--no-install-recommends", "--no-upgrade",
                                               "--no-remove", "install", "tmux"], env=env, text=True, timeout=30)
                packages = {line.split()[1] for line in plan.splitlines() if line.startswith("Inst ")}
                if not all(pkg == "tmux" or re.fullmatch(r"libevent-core-[a-zA-Z0-9.+-]+", pkg)
                           for pkg in packages):
                    raise ValueError("Unsupported dependencies")
                subprocess.run(apt + ["download", *sorted(packages | {"tmux"})], cwd=temp, env=env,
                               check=True, stdout=subprocess.DEVNULL, timeout=100)
                extracted, ready = temp / "packages", temp / "ready"
                ready.mkdir(mode=0o700)
                for package in temp.glob("*.deb"):
                    subprocess.run(["/usr/bin/dpkg-deb", "-x", package, extracted], check=True, timeout=20)
                shutil.copy2(extracted / "usr/bin/tmux", ready / "tmux.bin")
                for lib in extracted.rglob("libevent_core*.so.*"):
                    if lib.is_file():
                        shutil.copy2(lib, ready / lib.name)
                # The loader applies this path only to tmux. CLI subprocesses retain their normal environment.
                loader = "/usr/bin/ld.so"
                subprocess.run([loader, "--library-path", ready, ready / "tmux.bin", "-V"],
                               check=True, stdout=subprocess.DEVNULL, timeout=5)
                cmd = shlex.join([loader, "--library-path", str(PRIVATE_TMUX.parent),
                                  str(PRIVATE_TMUX.parent / "tmux.bin")])
                wrapper = ready / "tmux"
                wrapper.write_text('#!/bin/sh\nexec ' + cmd + ' "$@"\n')
                wrapper.chmod(0o700)
                ready.rename(PRIVATE_TMUX.parent)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit(80) from None


def command(folder):
    return [TMUX, "-u", "-S", str(folder / "terminal.sock")]


def active(folder):
    if not (folder / "terminal.sock").is_socket():
        return False
    return subprocess.run(command(folder) + ["has-session"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4).returncode == 0


def stop_cli(folder):
    """Stop this chat's private tmux server while holding the session DB write lock."""
    socket = folder / "terminal.sock"
    try:
        info = socket.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("Не удалось подтвердить сокет CLI этого чата.")
    if not active(folder):
        return
    subprocess.run(command(folder) + ["kill-server"], timeout=5, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # The CLI can exit on its own between has-session and kill-server.
    until = time.monotonic() + 2
    while active(folder):
        if time.monotonic() >= until:
            raise ValueError("Не удалось закрыть CLI этого чата. Повтори попытку.")
        time.sleep(0.05)


def dimensions(cols, rows):
    if type(cols) is not int or type(rows) is not int or not (2 <= cols <= 600 and 1 <= rows <= 250):
        raise ValueError("Invalid terminal dimensions")
    return struct.pack("HHHH", rows, cols, 0, 0)


def interactive_command(folder, agent, exe, instance, manifest):
    config = folder / "terminal-mcp.json"
    if not manifest or agent != "agy":
        release_project(folder)
        config.unlink(missing_ok=True)
    if not manifest:
        return [exe]
    servers = project_servers(folder, instance, manifest)
    if agent == "claude":
        return [exe, "--mcp-config", json.dumps({"mcpServers": servers})]
    # The workspace-scoped config is a link to task metadata, outside file snapshots.
    # Never replace an existing project file or follow a project-controlled directory link.
    agents = project(folder) / ".agents"
    try:
        agents.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(agents, os.O_DIRECTORY | os.O_NOFOLLOW)
    except (FileExistsError, NotADirectoryError):
        raise SystemExit(85) from None
    try:
        try:
            os.symlink(str(config), "mcp_config.json", dir_fd=fd)
        except FileExistsError:
            try:
                owned = os.readlink("mcp_config.json", dir_fd=fd) == str(config)
            except OSError:
                owned = False
            if not owned:
                raise SystemExit(85)
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as f:
            json.dump({"mcpServers": servers}, f)
        os.replace(f.name, config)
    finally:
        os.close(fd)
    return [exe]


def prepare(folder, agent, cols, rows, *, attach_only=False, expected=None, instance=None, manifest=None):
    if agent not in ("claude", "agy"):
        raise ValueError("Unknown agent")
    dimensions(cols, rows)
    con = db(folder)
    ensure_tmux()
    try:
        # Serialize starts with structured sends, snapshots and finalization.
        con.execute("BEGIN IMMEDIATE")
        if get(con, "close") or con.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
            raise SystemExit(81)
        if active(folder):
            agent = get(con, "terminalAgent", agent)
            instance = get(con, "terminalInstance")
            if expected and instance != expected:
                raise SystemExit(81)
        else:
            if attach_only or expected:
                raise SystemExit(81)
            exe = official(agent)
            if not os.access(exe, os.X_OK):
                raise SystemExit(82)
            instance = instance or uuid.uuid4().hex
            old = get(con, "terminalInstance")
            if old and get(con, "mcp:" + old):
                con.execute("DELETE FROM mcp_calls WHERE turn=?", (old,))
                con.execute("DELETE FROM meta WHERE k=?", ("mcp:" + old,))
            if manifest:
                project_mcp.validate_manifest(manifest)
                project_mcp.prepare(con)
                put(con, "mcp:" + instance, manifest)
            argv = interactive_command(folder, agent, exe, instance, manifest)
            subprocess.run(command(folder) + [
                "-f", "/dev/null", "new-session", "-d", "-x", str(cols), "-y", str(rows),
                "-s", "cli", "-c", str(project(folder)), "/usr/bin/env",
                "TERM=tmux-256color", "COLORTERM=truecolor",
                "PATH=" + str(Path.home() / ".local/bin") + ":" + os.environ.get("PATH", "/usr/bin:/bin"), *argv,
                ";", "set-option", "-g", "status", "off",
                ";", "set-option", "-g", "prefix", "None",
                ";", "set-option", "-as", "terminal-features", ",xterm-256color:RGB",
            ], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=8)
            put(con, "terminalAgent", agent)
            put(con, "terminalInstance", instance)
        put(con, "activity", time.time())
        con.execute("COMMIT")
    finally:
        con.close()
    return agent, instance


def relay(fd):
    # SSH stdin carries bounded input/resize frames. Stdout carries untouched PTY bytes.
    pending = bytearray()
    while True:
        readable, _, _ = select.select([0, fd], [], [])
        if fd in readable:
            try:
                output = os.read(fd, 16384)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return
                raise
            if not output:
                return
            sys.stdout.buffer.write(output)
            sys.stdout.buffer.flush()
        if 0 not in readable:
            continue
        chunk = os.read(0, 8192)
        if not chunk:
            return
        pending.extend(chunk)
        while b"\n" in pending:
            line, _, rest = pending.partition(b"\n")
            pending = rest
            if len(line) > 65536:
                raise ValueError("Oversized input")
            frame = json.loads(line)
            if "size" in frame:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, dimensions(*frame["size"]))
            else:
                data = memoryview(base64.b64decode(frame["input"], validate=True))
                while data:
                    data = data[os.write(fd, data):]
        if len(pending) > 65536:
            raise ValueError("Oversized input")


def main():
    sid, agent, width, height = sys.argv[1:5]
    folder = task(sid)
    cols, rows = int(width), int(height)
    extra = sys.argv[5:]
    expected = extra[1] if len(extra) == 2 and extra[0] == "--attach-instance" else None
    agent, _ = prepare(folder, agent, cols, rows, attach_only=extra == ["--attach-only"], expected=expected)
    pid, fd = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, dimensions(cols, rows))
            env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
            os.execve(TMUX, command(folder) + ["attach-session", "-t", "cli"], env)
        finally:
            os._exit(1)
    try:
        # A fixed one-line greeting precedes the raw, possibly binary, terminal output.
        print("VPSDESK-CLI " + agent, flush=True)
        relay(fd)
    finally:
        os.close(fd)
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)


if __name__ == "__main__":
    main()
