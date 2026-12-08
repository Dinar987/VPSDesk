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
import struct
import subprocess
import sys
import termios
import tempfile
import time
import uuid
from pathlib import Path

from providers import official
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


def dimensions(cols, rows):
    if type(cols) is not int or type(rows) is not int or not (2 <= cols <= 600 and 1 <= rows <= 250):
        raise ValueError("Invalid terminal dimensions")
    return struct.pack("HHHH", rows, cols, 0, 0)


def prepare(folder, agent, cols, rows, *, attach_only=False):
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
        else:
            if attach_only:
                raise SystemExit(81)
            exe = official(agent)
            if not os.access(exe, os.X_OK):
                raise SystemExit(82)
            subprocess.run(command(folder) + [
                "-f", "/dev/null", "new-session", "-d", "-x", str(cols), "-y", str(rows),
                "-s", "cli", "-c", str(folder / "project"), "/usr/bin/env",
                "TERM=tmux-256color", "COLORTERM=truecolor",
                "PATH=" + str(Path.home() / ".local/bin") + ":" + os.environ.get("PATH", "/usr/bin:/bin"), exe,
                ";", "set-option", "-g", "status", "off",
                ";", "set-option", "-g", "prefix", "None",
                ";", "set-option", "-as", "terminal-features", ",xterm-256color:RGB",
            ], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=8)
            put(con, "terminalAgent", agent)
            put(con, "terminalInstance", uuid.uuid4().hex)
        put(con, "activity", time.time())
        con.execute("COMMIT")
    finally:
        con.close()
    return agent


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
    agent = prepare(folder, agent, cols, rows, attach_only=sys.argv[5:] == ["--attach-only"])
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
