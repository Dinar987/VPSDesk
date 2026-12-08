"""VPS Desk remote endpoint. Transport is SSH/stdio. All task data is on tmpfs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import workspace_sync
from fileset import MAX_WIRE, git, inspect_archive, inventory, pack, read_file

HERE = Path(__file__).resolve().parent
BASE = Path("/dev/shm") / ("vps-desk-" + str(os.getuid()))
TTL = 48 * 3600
os.umask(0o077)


def jid(s):
    if not isinstance(s, str) or not re.fullmatch("[0-9a-f]{32}", s):
        raise ValueError("Неверный ID")
    return s


def task(s):
    p = BASE / jid(s)
    if p.is_symlink():
        raise ValueError("Invalid task directory")
    return p


def db(p):
    if not (p / "state.db").is_file():
        raise ValueError("Сеанс на VPS отсутствует. Возможно, VPS перезапускался.")
    c = sqlite3.connect(p / "state.db", timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def get(c, k, default=None):
    row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return json.loads(row[0]) if row else default


def put(c, k, v):
    c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, json.dumps(v, ensure_ascii=False)))


def event(c, kind, body):
    c.execute(
        "INSERT INTO events(kind,body,ts) VALUES(?,?,?)",
        (kind, json.dumps(body, ensure_ascii=False), int(time.time())),
    )


def create(p, linked=False):
    BASE.mkdir(mode=0o700, exist_ok=True)
    s = BASE.lstat()
    if BASE.is_symlink() or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise ValueError("Небезопасный временный каталог")
    if linked:
        # Keep the single MCP owner check and publication of its task directory atomic.
        with workspace_sync.directory_lock(BASE):
            return create_from_input(p, linked)
    return create_from_input(p, linked)


def create_from_input(p, linked):
    with tempfile.NamedTemporaryFile(dir=BASE) as src:
        remaining = MAX_WIRE
        while True:
            b = sys.stdin.buffer.read(131072)
            if not b:
                break
            remaining -= len(b)
            if remaining < 0:
                raise ValueError("Слишком большой проект")
            src.write(b)
        src.flush()
        import hashlib

        src.seek(0)
        digest = hashlib.file_digest(src, "sha256").hexdigest()
        if p.exists():
            c = db(p)
            if get(c, "input") != digest:
                raise ValueError("ID занят другим снимком")
            return creation_result(p, get(c, "initialConflicts", []))
        temp = Path(tempfile.mkdtemp(dir=BASE, prefix=".upload-"))
        try:
            import zipfile
            reviewed = set()
            conflicts = []
            if linked:
                with zipfile.ZipFile(src.name) as z:
                    name = z.comment.decode("utf8")
                manifest = inspect_archive(src.name, initial_reviews=reviewed)
                conflicts = workspace_sync.link_project(temp, src.name, name, manifest)
            else:
                root = temp / "project"
                root.mkdir()
                manifest = inspect_archive(src.name, root, initial_reviews=reviewed)
                git(root, "init", "-q", "--template=")
                git(root, "add", "-f", "-A", "--", ".")
                git(
                    root,
                    "-c",
                    "user.name=VPS Desk",
                    "-c",
                    "user.email=session@localhost",
                    "-c",
                    "commit.gpgSign=false",
                    "commit",
                    "-qm",
                    "Session snapshot",
                    "--allow-empty",
                )
            c = sqlite3.connect(temp / "state.db", isolation_level=None)
            c.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
            CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,body TEXT,ts INTEGER);
            CREATE TABLE turns(id TEXT PRIMARY KEY,agent TEXT,prompt TEXT,state TEXT);
            CREATE TABLE replies(id TEXT PRIMARY KEY,body TEXT);""")
            put(c, "initialConflicts", conflicts)
            put(c, "input", digest)
            put(c, "names", list(manifest))
            put(c, "reviewed", sorted(reviewed))
            put(c, "activity", time.time())
            put(c, "phase", "ready")
            c.close()
            temp.rename(p)
        finally:
            if temp.exists():
                shutil.rmtree(temp)
    try:
        spawn(p)
    except Exception:
        shutil.rmtree(p)
        raise
    return creation_result(p, conflicts)


def creation_result(p, conflicts):
    binding = p / "workspace.json"
    return {"ok": True, "conflicts": conflicts,
            "binding": json.loads(binding.read_text()) if binding.is_file() else None}


def spawn(p):
    subprocess.run(
        [
            "/usr/bin/screen",
            "-dmS",
            "vpsdesk-" + p.name,
            "/usr/bin/python3",
            "-E",
            "-s",
            str(HERE / "remote.py"),
            "serve",
            p.name,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=8,
    )


def alive(p):
    with open(p / "worker.lock", "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True


def bounded_json():
    b = sys.stdin.buffer.read(550001)
    if len(b) > 550000:
        raise ValueError("Слишком большой запрос")
    return json.loads(b or b"{}")


def desktop_action(target, launch=True):
    actions = {
        "flow": ["/usr/bin/xdg-open", "https://labs.google/fx/en/tools/flow"],
        "claude-login": [
            "/usr/bin/xfce4-terminal",
            "--hold",
            "--title=Claude Code",
            "-x",
            str(Path.home() / ".local/bin/claude"),
            "auth",
            "login",
        ],
        "agy-login": [
            "/usr/bin/xfce4-terminal",
            "--hold",
            "--title=Antigravity",
            "-x",
            str(Path.home() / ".local/bin/agy"),
            "acp",
            "--login",
        ],
    }
    if target not in actions:
        raise ValueError("Неизвестное действие рабочего стола")
    pids = subprocess.run(
        ["/usr/bin/pgrep", "-u", str(os.getuid()), "-x", "xfce4-session"], capture_output=True, text=True
    ).stdout.split()
    env = dict(os.environ)
    for pid in pids:
        try:
            items = (Path("/proc") / pid / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        fields = {
            os.fsdecode(k): os.fsdecode(v)
            for item in items
            for k, sep, v in [item.partition(b"=")]
            if sep
            and k
            in {
                b"DISPLAY",
                b"XAUTHORITY",
                b"DBUS_SESSION_BUS_ADDRESS",
                b"XDG_RUNTIME_DIR",
                b"XDG_CURRENT_DESKTOP",
                b"DESKTOP_SESSION",
            }
        }
        if re.fullmatch(r":[0-9]+(?:\.[0-9]+)?", fields.get("DISPLAY", "")):
            env.update(fields)
            break
    else:
        raise ValueError("Рабочий стол Ubuntu не запущен. Открой «Экран VPS» и войди в сеанс.")
    if not os.access(actions[target][0], os.X_OK):
        raise ValueError("Приложение Ubuntu не найдено")
    if launch:
        process = subprocess.Popen(
            actions[target],
            cwd=Path.home(),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            if process.wait(timeout=0.25):
                raise ValueError("Ubuntu не смогла открыть окно. Проверь «Экран VPS».")
        except subprocess.TimeoutExpired:
            pass
    return {"ok": True}


def inspect_agy_limits():
    out = {}
    exe = Path.home() / ".local/bin/agy"
    try:
        r = subprocess.run(
            [exe, "usage", "--json"], stdin=subprocess.DEVNULL, capture_output=True, timeout=12
        )
        if r.returncode == 0:
            val = json.loads(r.stdout)

            def clean(x, depth=0):
                if depth > 8:
                    return None
                if isinstance(x, list):
                    return [clean(a, depth + 1) for a in x[:40]]
                if isinstance(x, dict):
                    return {
                        str(k)[:80]: clean(v, depth + 1)
                        for k, v in list(x.items())[:80]
                        if not re.search("token|email|account|credential|secret|billing.id|url", str(k), re.I)
                    }
                if isinstance(x, str):
                    return x[:140] if not re.search(r"@|://|[\w-]{65}", x) else None
                return x if isinstance(x, (int, float, bool)) else None

            out["agy"] = clean(val)
        else:
            out["agyError"] = "Antigravity · квота недоступна. Проверь вход на VPS."
    except Exception:
        out["agyError"] = "Не удалось прочитать квоту."
    return out


def inspect_claude_limits():
    exe = Path.home() / ".local/bin/claude"
    out = {"claudeLogin": None}
    try:
        auth = subprocess.run([exe, "auth", "status"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=7)
        out["claudeLogin"] = json.loads(auth.stdout).get("loggedIn")
        if out["claudeLogin"] is False:
            return out
        # Structured /usage. No user message, model call, or transcript scan.
        request = {"type": "control_request", "request_id": "quota",
                   "request": {"subtype": "get_usage", "skip_behaviors": True}}
        result = subprocess.run(
            [exe, "-p", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json",
             "--no-session-persistence", "--tools", "", "--strict-mcp-config", "--mcp-config",
             '{"mcpServers":{}}', "--setting-sources", "user", "--settings", '{"disableAllHooks":true}'],
            input=json.dumps(request) + "\n", text=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=12, cwd="/",
        )
        for line in result.stdout.splitlines():
            msg = json.loads(line)
            reply = msg.get("response") or {}
            if (msg.get("type") != "control_response" or reply.get("request_id") != "quota"
                    or reply.get("subtype") != "success"):
                continue
            data = reply.get("response") or {}
            limits = data.get("rate_limits") or {}
            windows = {}
            for name in ("five_hour", "seven_day"):
                window = limits.get(name)
                if not isinstance(window, dict):
                    continue
                used = window.get("utilization")  # /usage reports 0–100; stream events use 0–1.
                if type(used) not in (int, float) or not 0 <= used <= 100:
                    continue
                windows[name] = {"used_percentage": used}
                reset = window.get("resets_at")
                if isinstance(reset, str):
                    try:
                        reset = datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp()
                    except (ValueError, OverflowError, OSError):
                        reset = None
                if type(reset) in (float, int) and 0 < reset < 1e11:
                    windows[name]["resets_at"] = int(reset)
            if windows:
                out["claudeQuota"] = dict(windows, observed=int(time.time()))
            elif data.get("rate_limits_available") is False:
                out["claudePlanUnavailable"] = True
            break
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass  # Older CLI versions may only report quota alongside a session event.
    return out


def inspect_limits():
    with ThreadPoolExecutor(max_workers=1) as pool:
        agy = pool.submit(inspect_agy_limits)
        return {**inspect_claude_limits(), **agy.result()}


def cancel_turns(c):
    # Caller holds the same DB write lock used to claim or enqueue a turn.
    put(c, "cancel", get(c, "turn", ""))
    c.execute("UPDATE turns SET state='cancelled' WHERE state='queued'")
    if get(c, "phase") == "queued":
        put(c, "phase", "ready")


def rpc(op, p, data):
    from terminal_session import BUSY, active

    c = db(p)
    if op == "terminal-start":
        from terminal_session import prepare
        c.close()
        _, instance = prepare(p, data["agent"], data["cols"], data["rows"], attach_only=data["attachOnly"],
                              instance=jid(data["instance"]), manifest=data["mcp"])
        return {"instance": instance}
    if op == "end-cli":
        from terminal_session import stop_cli

        c.execute("BEGIN IMMEDIATE")
        try:
            if jid(data["instance"]) != get(c, "terminalInstance"):
                raise ValueError("Сеанс CLI изменился. Открой терминал ещё раз.")
            stop_cli(p)
            c.execute("COMMIT")
        finally:
            c.close()
        return {"ok": True}
    if op == "mcp-upgrade":
        # Older screens keep their imported adapter in memory. Handoff only an idle
        # worker, under the same DB lock used to claim new turns. Keep its tmpfs data.
        c.execute("BEGIN IMMEDIATE")
        try:
            if active(p):
                raise ValueError(BUSY)
            if get(c, "close") or get(c, "phase") != "ready" or c.execute(
                    "SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
                raise ValueError("Дождись завершения текущего ответа")
            if alive(p) and get(c, "workerRelease") != HERE.name:
                subprocess.run(["/usr/bin/screen", "-S", "vpsdesk-" + p.name, "-X", "quit"],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
                until = time.monotonic() + 3
                while alive(p) and time.monotonic() < until:
                    time.sleep(.05)
                if alive(p):
                    raise ValueError("Не удалось обновить обработчик чата")
        finally:
            c.execute("ROLLBACK")
        if not alive(p):
            spawn(p)
        until = time.monotonic() + 3
        while time.monotonic() < until:
            if alive(p) and get(c, "workerRelease") == HERE.name:
                return {"ok": True}
            time.sleep(.05)
        raise ValueError("Не удалось обновить обработчик чата")
    if op == "mcp-reply":
        c.execute("""UPDATE mcp_calls SET result=? WHERE id=? AND turn=? AND result IS NULL AND expires>=?""",
                  (json.dumps(data["value"], ensure_ascii=False), jid(data["id"]), jid(data["turn"]), int(time.time())))
        return {"ok": True}
    if op == "models":
        from providers import antigravity, claude
        import uuid

        agent = data.get("agent")
        if agent not in ("claude", "agy"):
            raise ValueError("Неизвестный агент")
        if get(c, "phase") != "ready":
            raise ValueError("Дождись завершения текущего ответа")
        probe = {"id": uuid.uuid4().hex, "agent": agent}
        adapter = claude if agent == "claude" else antigravity
        return {"models": adapter(p, c, probe, catalog=True)}
    if op == "poll":
        put(c, "activity", time.time())
        if not alive(p):
            spawn(p)
        seq = max(0, int(data.get("after", 0)))
        events = [
            {"seq": a["seq"], "kind": a["kind"], "ts": a["ts"], "body": json.loads(a["body"])}
            for a in c.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 90", (seq,))
        ]
        request = None
        in_terminal = active(p)
        turn = get(c, "terminalInstance") if in_terminal else get(c, "turn")
        if turn and (in_terminal or get(c, "phase") == "running") and get(c, "mcp:" + turn):
            row = c.execute("""SELECT id,turn,server,tool,args,expires FROM mcp_calls
                WHERE turn=? AND result IS NULL AND expires>=? ORDER BY rowid LIMIT 1""", (turn, int(time.time()))).fetchone()
            if row:
                request = {**dict(row), "args": json.loads(row["args"])}
        return {
            "events": events,
            "phase": "terminal" if in_terminal else get(c, "phase"),
            "terminalInstance": get(c, "terminalInstance"),
            "mcpCall": request,
            "quota": get(c, "claudeQuota"),
            "permission": get(c, "permission"),
        }
    if op in ("send", "send-model", "send-mcp"):
        ident = jid(data["id"])
        agent = data["agent"]
        model = data.get("model", "")
        if not isinstance(model, str) or len(model) > 200 or (model and (not model.isprintable() or model.startswith("-"))):
            raise ValueError("Некорректная модель")
        prompt = data["text"]
        if (
            agent not in ("claude", "agy")
            or not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt) > 32000
        ):
            raise ValueError("Некорректное сообщение")
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM turns WHERE id=?", (ident,)).fetchone():
            if active(p):
                c.execute("ROLLBACK")
                raise ValueError(BUSY)
            if get(c, "close"):
                c.execute("ROLLBACK")
                raise ValueError("Сеанс закрыт")
            if c.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
                c.execute("ROLLBACK")
                raise ValueError("Дождись завершения текущего ответа")
            c.execute("INSERT INTO turns VALUES(?,?,?,'queued')", (ident, agent, prompt))
            if op == "send-mcp":
                from project_mcp import prepare, validate_manifest
                manifest = data["mcp"]
                validate_manifest(manifest)
                prepare(c)
                put(c, "mcp:" + ident, manifest)
            if model:
                put(c, "model:" + ident, model)
            event(c, "user", {"text": prompt, "agent": agent, "turn": ident, "model": model})
            put(c, "phase", "queued")
        put(c, "activity", time.time())
        c.execute("COMMIT")
        if not alive(p):
            spawn(p)
        return {"ok": True}
    if op == "reply":
        rid = jid(data["id"])
        result = data["value"]
        c.execute("INSERT OR IGNORE INTO replies VALUES(?,?)", (rid, json.dumps(result, ensure_ascii=False)))
        return {"ok": True}
    if op == "cancel":
        with c:
            c.execute("BEGIN IMMEDIATE")
            cancel_turns(c)
        return {"ok": True}
    raise ValueError("Неизвестная команда")


def export(p):
    c = db(p)
    c.execute("BEGIN IMMEDIATE")
    if c.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
        raise ValueError("Агент ещё работает")
    with tempfile.NamedTemporaryFile(dir=BASE) as f:
        root = workspace_sync.project(p)
        if (p / "workspace.json").exists():
            names = [name for name in get(c, "names", []) if read_file(root, name) is not None]
        else:
            files = inventory(root, get(c, "names", []),
                              managed_links={".agents/mcp_config.json": p / "terminal-mcp.json"})
            names = [x["path"] for x in files]
        pack(root, names, f.name, returning=set(get(c, "reviewed", [])))
        put(c, "activity", time.time())
        c.execute("COMMIT")
        f.seek(0)
        shutil.copyfileobj(f, sys.stdout.buffer)


def serve(p):
    from providers import run_turn
    from terminal_session import active

    with open(p / "worker.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        c = db(p)
        if c.execute("UPDATE turns SET state='interrupted' WHERE state='running'").rowcount:
            event(
                c,
                "notice",
                {"text": "Процесс агента остановился. Сохранившиеся файлы доступны для проверки."},
            )
        put(c, "phase", "ready")
        put(c, "permission", None)
        put(c, "workerRelease", HERE.name)
        while p.is_dir():
            if time.time() - get(c, "activity", time.time()) > TTL:
                c.execute("BEGIN IMMEDIATE")
                if time.time() - get(c, "activity", time.time()) > TTL:
                    if active(p):
                        put(c, "activity", time.time())
                    else:
                        put(c, "close", True)
                c.execute("COMMIT")
            if get(c, "close"):
                c.close()
                workspace_sync.release_project(p)
                shutil.rmtree(p)
                return
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM turns WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                c.execute("UPDATE turns SET state='running' WHERE id=?", (row["id"],))
                put(c, "turn", row["id"])
                put(c, "phase", "running")
                put(c, "cancel", None)
            c.execute("COMMIT")
            if not row:
                time.sleep(0.35)
                continue
            try:
                run_turn(p, c, row)
            except Exception as e:
                event(c, "error", {"text": str(e)[:1600], "agent": row["agent"]})
            finally:
                if get(c, "mcp:" + row["id"]):
                    c.execute("DELETE FROM mcp_calls WHERE turn=?", (row["id"],))
                    c.execute("DELETE FROM meta WHERE k=?", ("mcp:" + row["id"],))
                c.execute("UPDATE turns SET state='finished' WHERE id=?", (row["id"],))
                put(c, "phase", "ready")
                put(c, "permission", None)
                put(c, "activity", time.time())
                event(c, "end", {"turn": row["id"], "agent": row["agent"]})


def main():
    op = sys.argv[1]
    if op == "health":
        print(json.dumps({"ok": True, "version": 1, "screen": bool(shutil.which("screen"))}))
        return
    if op == "limits":
        print(json.dumps(inspect_limits()))
        return
    if op == "desktop":
        print(json.dumps(desktop_action(bounded_json().get("target"))))
        return
    p = task(sys.argv[2])
    if op in ("create", "create-linked"):
        result = create(p, linked=op == "create-linked")
    elif op in ("sync-files", "sync-session-files"):
        with tempfile.NamedTemporaryFile(dir=p) as archive, db(p) as c:
            remaining = MAX_WIRE
            while chunk := sys.stdin.buffer.read(131072):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("Слишком большой архив")
                archive.write(chunk)
            archive.flush()
            c.execute("BEGIN IMMEDIATE")
            if get(c, "close"):
                raise ValueError("Сеанс закрыт")
            names = get(c, "names", [])
            original_count = len(names)
            conflicts = workspace_sync.receive(p, archive.name, names,
                                               session_copy=op == "sync-session-files")
            if len(names) != original_count:
                put(c, "names", names)
            result = {"conflicts": conflicts}
    elif op == "serve":
        serve(p)
        return
    elif op == "export":
        export(p)
        return
    elif op == "workspace-binding":
        binding = p / "workspace.json"
        result = {"binding": json.loads(binding.read_text()) if binding.is_file() else None}
    elif op == "delete-linked":
        data = bounded_json()
        workspace_sync.remove_linked(BASE, p.name, data["binding"])
        result = {"ok": True}
    elif op in ("close", "delete-session"):
        if p.exists():
            from terminal_session import BUSY, active, stop_cli

            c = db(p)
            try:
                c.execute("BEGIN IMMEDIATE")
                if op == "delete-session":
                    stop_cli(p)
                    cancel_turns(c)
                elif c.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
                    raise ValueError("Сначала останови агента")
                elif active(p):
                    raise ValueError(BUSY)
                put(c, "close", True)
                c.execute("COMMIT")
            finally:
                c.close()
            try:
                if p.exists() and not alive(p):
                    workspace_sync.release_project(p)
                    shutil.rmtree(p)
            except FileNotFoundError:
                if p.exists():
                    raise
            until = time.monotonic() + (15 if op == "delete-session" else 5)
            while p.exists() and time.monotonic() < until:
                time.sleep(0.12)
            if p.exists():
                raise ValueError("Удаление рабочей копии ещё выполняется. Повтори завершение.")
        result = {"ok": True}
    else:
        result = rpc(op, p, bounded_json())
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(str(e)[:1400], file=sys.stderr)
        sys.exit(1)
