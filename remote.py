"""VPS Desk remote endpoint. Transport is SSH/stdio. All task data is on tmpfs."""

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
from fileset import MAX_WIRE, git, inspect_archive, inventory, pack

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


def create(p):
    BASE.mkdir(mode=0o700, exist_ok=True)
    s = BASE.lstat()
    if BASE.is_symlink() or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise ValueError("Небезопасный временный каталог")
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
            return {"ok": True}
        temp = Path(tempfile.mkdtemp(dir=BASE, prefix=".upload-"))
        try:
            root = temp / "project"
            root.mkdir()
            reviewed = set()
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
    return {"ok": True}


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


def inspect_limits():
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
    try:
        r = subprocess.run(
            [Path.home() / ".local/bin/claude", "auth", "status"], capture_output=True, timeout=7
        )
        out["claudeLogin"] = json.loads(r.stdout).get("loggedIn") is True
    except Exception:
        out["claudeLogin"] = None
    return out


def rpc(op, p, data):
    from terminal_session import BUSY, active

    c = db(p)
    if op == "end-cli":
        from terminal_session import command

        c.execute("BEGIN IMMEDIATE")
        try:
            if jid(data["instance"]) != get(c, "terminalInstance"):
                raise ValueError("Сеанс CLI изменился. Открой терминал ещё раз.")
            if active(p):
                subprocess.run(command(p) + ["kill-server"], check=True, timeout=5,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            c.execute("COMMIT")
        finally:
            c.close()
        return {"ok": True}
    if op == "mcp-upgrade":
        # Older screens keep their imported adapter in memory. Handoff only an idle
        # worker, under the same DB lock used to claim new turns. Keep its tmpfs data.
        c.execute("BEGIN IMMEDIATE")
        try:
            if active(p) or get(c, "close") or get(c, "phase") != "ready" or c.execute(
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
        turn = get(c, "turn")
        if turn and get(c, "mcp:" + turn) and get(c, "phase") == "running":
            row = c.execute("""SELECT id,turn,server,tool,args,expires FROM mcp_calls
                WHERE turn=? AND result IS NULL AND expires>=? ORDER BY rowid LIMIT 1""", (turn, int(time.time()))).fetchone()
            if row:
                request = {**dict(row), "args": json.loads(row["args"])}
        return {
            "events": events,
            "phase": "terminal" if active(p) else get(c, "phase"),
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
                from project_mcp import NAME, prepare
                manifest = data["mcp"]
                if (not isinstance(manifest, dict) or not manifest or any(
                        not re.fullmatch(r"desk_[A-Za-z0-9_-]{1,45}", server) or not isinstance(tools, list)
                        or any(not isinstance(t, dict) or not NAME.fullmatch(t.get("name", "")) for t in tools)
                        for server, tools in manifest.items())):
                    raise ValueError("Некорректный каталог MCP")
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
        put(c, "cancel", get(c, "turn", ""))
        c.execute("UPDATE turns SET state='cancelled' WHERE state='queued'")
        if get(c, "phase") == "queued":
            put(c, "phase", "ready")
        return {"ok": True}
    raise ValueError("Неизвестная команда")


def export(p):
    c = db(p)
    c.execute("BEGIN IMMEDIATE")
    if c.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
        raise ValueError("Агент ещё работает")
    with tempfile.NamedTemporaryFile(dir=BASE) as f:
        names = inventory(p / "project", get(c, "names", []))
        pack(p / "project", [x["path"] for x in names], f.name, returning=set(get(c, "reviewed", [])))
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
    if op == "create":
        result = create(p)
    elif op == "serve":
        serve(p)
        return
    elif op == "export":
        export(p)
        return
    elif op == "close":
        if p.exists():
            from terminal_session import BUSY, active

            c = db(p)
            c.execute("BEGIN IMMEDIATE")
            if active(p):
                c.close()
                raise ValueError(BUSY)
            if c.execute("SELECT 1 FROM turns WHERE state IN ('queued','running')").fetchone():
                raise ValueError("Сначала останови агента")
            put(c, "close", True)
            c.execute("COMMIT")
            c.close()
            if p.exists() and not alive(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                until = time.monotonic() + 5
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
