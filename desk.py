"""Local native-app backend. Each session has a private baseline and a verified returned snapshot."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
import broker
import chat_mcp
import mcp_client
import deploy
import downloads
import provision
import workspace_sync
from fileset import (
    FileReviewRequired,
    GEN,
    MAX_WIRE,
    anchored,
    atomic_write,
    collisions,
    content,
    diff_parts,
    hunk_text,
    inspect_archive,
    inventory,
    pack,
    partial,
    read_file,
    signature,
    valid,
)

APP = Path(__file__).resolve().parent
DATA = Path(os.environ.get("VPSDESK_DATA") or Path.home() / "Library/Application Support/VPS Desk")
if not DATA.is_absolute():
    raise ValueError("Папка состояния должна иметь абсолютный путь")
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
os.umask(0o077)
HOST = "ai-vps"
REMOTE = ".local/share/vps-desk/" + (APP / "release").read_text().strip() + "/remote.py"
# Keep the SSH multiplex socket short and private even on macOS with a long TMPDIR.
CONTROL = Path("/private/tmp") / ("vpsdesk-" + str(os.getuid()))
CONTROL.mkdir(mode=0o700, exist_ok=True)
cs = CONTROL.lstat()
if not stat.S_ISDIR(cs.st_mode) or cs.st_uid != os.getuid() or cs.st_mode & 0o077:
    raise RuntimeError("Небезопасный каталог управляющего сокета")
master = [
    "/usr/bin/ssh",
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ConnectTimeout=6",
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=2",
    "-o",
    "ControlMaster=auto",
    "-o",
    "ControlPersist=45",
    "-S",
    str(CONTROL / "mux"),
    HOST,
]
DB = sqlite3.connect(DATA / "desk.sqlite", timeout=10, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.executescript("""PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,root TEXT,identity TEXT,created INT,status TEXT,release TEXT,lastseq INT DEFAULT 0,phase TEXT DEFAULT 'ready',grant TEXT,quota TEXT,review TEXT,permission TEXT);
CREATE TABLE IF NOT EXISTS events(sid TEXT,seq INT,kind TEXT,body TEXT,ts INT,PRIMARY KEY(sid,seq));
CREATE TABLE IF NOT EXISTS log_calls(sid TEXT,id TEXT,state TEXT,ts INT,note TEXT,PRIMARY KEY(sid,id));
CREATE TABLE IF NOT EXISTS accepted(sid TEXT,path TEXT,sig TEXT,rev TEXT,parts TEXT,PRIMARY KEY(sid,path));
CREATE TABLE IF NOT EXISTS sync_base(sid TEXT,path TEXT,sig TEXT,data BLOB,ex INT,PRIMARY KEY(sid,path));
CREATE TABLE IF NOT EXISTS outbox(sid TEXT,id TEXT,payload TEXT,PRIMARY KEY(sid,id));""")
PICK = {}
FILE_REVIEWS = {}
SYNC_CACHE = {}
READY_RELEASES = set()
PENDING = {}
MCP = chat_mcp.ChatMCP(DB, DATA)
BROWSER_FILES = downloads.Downloads()


def browser_transport():
    profile = provision.profile(DATA)
    if profile:
        # Firefox and the agent have separate homes on servers configured through the wizard.
        ssh = provision.connection(DATA, profile, provision.VIEW)
    elif (Path.home() / "Desktop/Экран VPS.command").is_file():
        ssh = master
    else:
        raise ValueError("Сначала подключи VPS в настройках.")
    return ssh + [downloads.REMOTE_COMMAND]


def dump(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def decode(v, default=None):
    return json.loads(v) if v else default


def sf(s):
    return DATA / s["id"]


def session(i):
    s = DB.execute("SELECT * FROM sessions WHERE id=?", (i,)).fetchone()
    if not s:
        raise ValueError("Сеанс не найден")
    return s


def remote_target(s):
    script = s["release"] if s else REMOTE
    if not re.fullmatch(r"\.local/share/vps-desk/[a-zA-Z0-9._-]+/remote\.py", script):
        raise ValueError("Invalid release path")
    ident = s["id"] if s else ""
    if s and not re.fullmatch(r"[a-f0-9]{32}", ident):
        raise ValueError("Invalid task")
    if s is None:
        profile = provision.profile(DATA)
    else:
        # Older sessions belong to the original SSH alias.
        profile = provision.read(sf(s) / "server.json")
    ssh = master
    if profile:
        control = CONTROL / ("m-" + provision.server_id(profile))
        ssh = provision.connection(DATA, profile, provision.RUN, control=control)
    return ssh, script, ident


def remote(op, s=None, data=None, upload=None, download=None):
    if op not in {
        "create", "create-linked", "sync-files", "sync-session-files",
        "workspace-binding", "delete-linked", "delete-session",
        "export",
        "poll",
        "send",
        "send-model",
        "end-cli",
        "models",
        "mcp-upgrade", "mcp-reply", "send-mcp", "terminal-start",
        "reply",
        "close",
        "cancel",
        "health",
        "limits",
        "desktop",
    }:
        raise ValueError("Invalid operation")
    ssh, script, ident = remote_target(s)
    if op in ("mcp-upgrade", "sync-files", "sync-session-files", "workspace-binding", "delete-linked", "delete-session"):
        # A standalone sync receiver uses the existing session and SSH account.
        # Its release can be newer than the running CLI and chat worker.
        script = REMOTE
    if script == REMOTE and tuple(ssh) not in READY_RELEASES:
        # stdin carries queued requests from the Mac app. The SSH probe must never read them.
        probe = subprocess.run(ssh + ["test", "-f", script], stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        if probe.returncode == 1:
            try:
                deploy.send(ssh, update_only=True)
            except subprocess.SubprocessError:
                raise ValueError("Не удалось обновить компоненты VPS Desk на сервере. Проверь подключение и повтори попытку.") from None
        elif probe.returncode:
            raise ValueError("SSH недоступен. Проверь подключение к VPS.")
        READY_RELEASES.add(tuple(ssh))
    args = ssh + ["/usr/bin/python3", "-E", "-s", script, op] + ([ident] if ident else [])
    timeout = {"terminal-start": 150, "delete-linked": 150, "delete-session": 40}.get(op)
    if timeout is None:
        timeout = 110 if upload or download else (27 if op in ("limits", "models") else 14)
    with tempfile.TemporaryFile() as err:
        if download:
            with open(download, "wb") as target:
                p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
                timer = threading.Timer(timeout, p.kill)
                timer.start()
                try:
                    left = MAX_WIRE
                    while True:
                        chunk = p.stdout.read(131072)
                        if not chunk:
                            break
                        left -= len(chunk)
                        if left < 0:
                            raise ValueError("VPS превысил максимальный размер снимка")
                        target.write(chunk)
                    rc = p.wait()
                finally:
                    timer.cancel()
                    if p.poll() is None:
                        p.kill()
                        p.wait()
            result = b""
        else:
            with open(upload or os.devnull, "rb") as f:
                # Bound stdout even if the SSH peer returns malformed data.
                p = subprocess.Popen(
                    args, stdin=f if upload else subprocess.PIPE, stdout=subprocess.PIPE, stderr=err
                )
                timer = threading.Timer(timeout, p.kill)
                timer.start()
                try:
                    if not upload:
                        p.stdin.write((dump(data or {}) + "\n").encode())
                        p.stdin.close()
                    cap = 9 * 1024**2
                    result = p.stdout.read(cap + 1)
                    if len(result) > cap:
                        raise ValueError("Ответ VPS превышает лимит")
                    rc = p.wait()
                finally:
                    timer.cancel()
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                    p.stdout.close()
        if rc:
            if op == "terminal-start" and rc in (80, 81, 82, 85):
                raise SystemExit(rc)
            err.seek(0)
            msg = err.read(2500).decode(errors="replace").strip()
            raise ValueError(
                ("SSH недоступен. " if rc in (255, -9) else "")
                + (msg[:550] or "Сеанс не ответил. Повтори подключение.")
            )
        return {} if download else json.loads(result)


def default_agent():
    return "agy" if provision.read(DATA / "default-agent.json") == "agy" else "claude"


def chat_agent(s):
    saved = provision.read(sf(s) / "agent.json")
    if saved in ("claude", "agy"):
        return saved
    # Older chats have no saved picker. A pending turn is newer than the delivered history.
    recent = DB.execute("""
        SELECT coalesce(
            (SELECT json_extract(payload,'$.agent') FROM outbox WHERE sid=? ORDER BY rowid DESC LIMIT 1),
            (SELECT json_extract(body,'$.agent') FROM events WHERE sid=? AND kind='user' ORDER BY seq DESC LIMIT 1)
        )
    """, (s["id"], s["id"])).fetchone()[0]
    return recent if recent in ("claude", "agy") else default_agent()


def sessions():
    def title(raw):
        body = decode(raw)
        text = body.get("text") if isinstance(body, dict) else None
        return text.strip().partition("\n")[0][:120] if isinstance(text, str) else ""

    return [
        dict(
            id=r["id"],
            name=Path(r["root"]).name,
            path=r["root"],
            status=r["status"],
            phase=r["phase"],
            agent=chat_agent(r),
            created=r["created"],
            number=r["chat_number"],
            title=title(r["first_message"]),
        )
        for r in DB.execute("""
            SELECT s.*, row_number() OVER (PARTITION BY root ORDER BY created, s.rowid) AS chat_number,
                        (SELECT body FROM events WHERE sid=s.id AND kind='user'
                         ORDER BY seq LIMIT 1) AS first_message
            FROM sessions s ORDER BY created DESC, s.rowid DESC
        """)
    ]


def project_removal(s):
    rows = DB.execute("SELECT * FROM sessions WHERE root=? ORDER BY id", (s["root"],)).fetchall()
    folders = {}
    for chat in rows:
        config = provision.read(sf(chat) / "workspace.json", {})
        if config.get("folder"):
            profile = provision.read(sf(chat) / "server.json")
            host = f'{profile["host"]}:{profile["port"]}' if profile else HOST
            folders[chat["id"]] = [host, workspace_sync.relative_folder(config["folder"])]
    return {"root": s["root"], "chats": [r["id"] for r in rows], "folders": folders}


def remember_binding(chat, state):
    saved = state.get("binding")
    binding = saved or remote("workspace-binding", chat).get("binding")
    if binding:
        if not isinstance(binding, list) or len(binding) != 3 or binding[0] != state["folder"]:
            raise ValueError("Привязка постоянной папки изменилась.")
        if not saved:
            state["binding"] = binding
            provision.save(sf(chat) / "workspace.json", state)
    return binding


def discard_local_queue(sid):
    DB.execute("UPDATE log_calls SET state='declined' WHERE sid=? AND state='waiting'", (sid,))
    return DB.execute("DELETE FROM outbox WHERE sid=?", (sid,)).rowcount


def delete_project(s, request):
    plan = project_removal(s)
    if request.get("plan") != plan or type(request.get("deleteFolders")) is not bool:
        raise ValueError("Список чатов или папок изменился. Открой удаление проекта ещё раз.")
    if not all(re.fullmatch(r"[a-f0-9]{32}", i) for i in plan["chats"]):
        raise ValueError("Некорректный ID чата.")
    chats = [session(i) for i in plan["chats"]]
    linked = []
    if request["deleteFolders"]:
        for other in DB.execute("SELECT * FROM sessions WHERE root<>?", (s["root"],)):
            state = provision.read(sf(other) / "workspace.json", {})
            if state.get("folder"):
                other_folder = Path(state["folder"])
                profile = provision.read(sf(other) / "server.json")
                host = f'{profile["host"]}:{profile["port"]}' if profile else HOST
                for target, name in plan["folders"].values():
                    path = Path(name)
                    if host == target and (path == other_folder or path in other_folder.parents or other_folder in path.parents):
                        raise ValueError("Постоянная папка связана с другим проектом. Можно удалить чаты, сохранив папку.")
        for chat in chats:
            if chat["id"] in plan["folders"]:
                state = provision.read(sf(chat) / "workspace.json")
                if state.get("folderRemoved"):
                    continue
                binding = remember_binding(chat, state)
                if not binding:
                    raise ValueError("Нет подтверждённой привязки к папке VPS. Сними галочку удаления постоянной папки.")
                linked.append((chat, state, binding))
    active_chats = [chat for chat in chats if chat["status"] in ("open", "upload")]
    # Clear all local deliveries before the first SSH call, even if a peer is offline.
    with DB:
        DB.execute("BEGIN IMMEDIATE")
        for chat in active_chats:
            MCP.close(chat["id"])
            discard_local_queue(chat["id"])
            DB.execute("UPDATE sessions SET grant=NULL WHERE id=?", (chat["id"],))
    first_error = None
    for chat in active_chats:
        try:
            remote("delete-session", chat)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if first_error is None:
                first_error = exc
            continue
        DB.execute("UPDATE sessions SET status='closed',phase='ready',permission=NULL,grant=NULL WHERE id=?", (chat["id"],))
    if first_error is not None:
        raise first_error
    for chat, state, binding in linked:
        remote("delete-linked", chat, {"binding": binding})
        state["folderRemoved"] = True
        provision.save(sf(chat) / "workspace.json", state)
    # All remote work is acknowledged before removing the connection information.
    # A retry after interruption can finish the remaining local cleanup offline.
    for chat in chats:
        i = chat["id"]
        folder = sf(chat)
        if folder.is_dir():
            shutil.rmtree(folder)
        SYNC_CACHE.pop(i, None)
        for key in [key for key in PENDING if key[0] == i]:
            PENDING.pop(key)
    if provision.read(DATA / "last-chat.json") in plan["chats"]:
        (DATA / "last-chat.json").unlink(missing_ok=True)
    DB.execute("BEGIN IMMEDIATE")
    try:
        for i in plan["chats"]:
            MCP.close(i)
            for table in ("events", "log_calls", "accepted", "sync_base", "outbox"):
                DB.execute(f"DELETE FROM {table} WHERE sid=?", (i,))
            DB.execute("DELETE FROM sessions WHERE id=?", (i,))
        DB.execute("COMMIT")
    except Exception:
        DB.execute("ROLLBACK")
        raise
    return {}


def preview(path):
    root = Path(path).resolve(strict=True)
    sensitive = {
        ".ssh",
        ".aws",
        ".gnupg",
        ".codex",
        ".claude",
        ".gemini",
        ".kube",
        ".docker",
        ".config",
        "keychains",
        ".secrets",
    }
    if any(part.casefold() in sensitive for part in root.parts):
        raise ValueError("Выбери рабочий проект")
    if (
        not root.is_dir()
        or root in (Path.home(), Path("/"), Path("/Users"), Path.home() / "Library")
        or root == DATA
        or DATA in root.parents
    ):
        raise ValueError("Выбери папку конкретного проекта")
    files = inventory(root)
    token = uuid.uuid4().hex
    PICK.clear()
    PICK[token] = (root, {x["path"] for x in files})
    return {"token": token, "name": root.name, "path": str(root), "files": files}


def create(token, names, workspace="", *, progress=None):
    if workspace:
        workspace = workspace_sync.relative_folder(workspace)
    if token not in PICK:
        raise ValueError("Выбери папку ещё раз")
    root, allowed = PICK[token]
    if not names or len(set(names)) != len(names) or not set(names) <= allowed:
        raise ValueError("Некорректный выбор файлов")
    result = create_session(root, names, provision.profile(DATA), workspace=workspace, offered=allowed, progress=progress)
    if "fileReview" in result:
        FILE_REVIEWS[result["fileReview"]["token"]]["picker"] = token
    else:
        del PICK[token]
    return result


def confirm_files(token, include, *, progress=None):
    review = FILE_REVIEWS.pop(token, None)
    if not review or time.monotonic() > review["until"]:
        raise ValueError("Выбор файлов устарел. Открой проект ещё раз.")
    if include is None:
        return {}
    if not isinstance(include, list) or not all(isinstance(n, str) for n in include):
        raise ValueError("Некорректный выбор файлов")
    selected = set(include)
    flagged = review["flagged"]
    if not selected <= flagged.keys():
        raise ValueError("Некорректный выбор файлов")
    names = [n for n in review["names"] if n not in flagged or n in selected]
    if not names:
        raise ValueError("На Mac не осталось выбранных файлов.")
    st = review["root"].stat()
    if (st.st_dev, st.st_ino) != review["identity"]:
        raise ValueError("Исходную папку заменили или переместили")
    approvals = dict(review["approvals"])
    approvals.update({n: flagged[n] for n in selected})
    result = create_session(review["root"], names, review["profile"], review["agent"], approvals, review["workspace"], review["offered"], progress=progress)
    if "picker" in review:
        if "fileReview" in result:
            FILE_REVIEWS[result["fileReview"]["token"]]["picker"] = review["picker"]
        else:
            PICK.pop(review["picker"], None)
    return result


def new_chat(source, *, progress=None):
    root = own_root(source)
    selected = set(provision.read(sf(source) / "base.json"))
    selected.update(row[0] for row in DB.execute("SELECT path FROM sync_base WHERE sid=?", (source["id"],)))
    names = sorted(name for name in selected if anchored(root, name).exists())
    if not names:
        raise ValueError("На Mac не осталось выбранных файлов. Через «Новый проект» выбери файлы заново.")
    return create_session(root, names, provision.read(sf(source) / "server.json"), chat_agent(source), progress=progress)


def create_session(root, names, profile, agent=None, approvals=None, workspace="", offered=None, *, progress=None):
    ident = uuid.uuid4().hex
    folder = DATA / ident
    folder.mkdir()
    try:
        provision.save(folder / "server.json", profile)
        provision.save(folder / "agent.json", agent or default_agent())
        if progress:
            progress({"stage": "prepare", "files": len(names)})
        if offered is None:
            offered = {f["path"] for f in inventory(root)}
        provision.save(folder / "sync-excluded.json", sorted(set(offered).difference(names)))
        base = pack(root, names, folder / "base.zip", approvals=approvals)
        if workspace:
            with zipfile.ZipFile(folder / "base.zip", "a") as z:
                z.comment = workspace.encode()
            provision.save(folder / "workspace.json", {"folder": workspace, "enabled": True, "problems": {}})
        if approvals:
            provision.save(folder / "reviewed.json", [n for n in base if approvals.get(n) == base[n][0]])
        (folder / "base.json").write_text(dump(base))
        st = root.stat()
        DB.execute(
            "INSERT INTO sessions(id,root,identity,created,status,release) VALUES(?,?,?,?,?,?)",
            (ident, str(root), dump([st.st_dev, st.st_ino]), int(time.time()), "upload", REMOTE),
        )
    except FileReviewRequired as exc:
        shutil.rmtree(folder)
        token = uuid.uuid4().hex
        st = root.stat()
        FILE_REVIEWS.clear()
        FILE_REVIEWS[token] = {"root": root, "identity": (st.st_dev, st.st_ino), "names": names,
                               "profile": profile, "workspace": workspace, "agent": agent, "flagged": exc.flagged,
                               "offered": offered, "approvals": approvals or {}, "until": time.monotonic() + 1800}
        return {"fileReview": {"token": token, "paths": sorted(exc.flagged), "total": len(names),
                               "host": profile["host"] if profile else HOST}}
    except Exception:
        shutil.rmtree(folder)
        raise
    s = session(ident)
    try:
        upload_initial(s, progress=progress)
        DB.execute("UPDATE sessions SET status='open' WHERE id=?", (ident,))
    except Exception as e:
        return {"id": ident, "warning": "Снимок сохранён на Mac. Повтори отправку. " + str(e)}
    return {"id": ident}


def upload_initial(s, *, progress=None):
    folder = sf(s)
    state = provision.read(folder / "workspace.json")
    linked = state and state.get("folder")
    if progress:
        progress({"stage": "upload", "bytes": (folder / "base.zip").stat().st_size})
    result = remote("create-linked" if linked else "create", s, upload=folder / "base.zip")
    if linked:
        state["binding"] = result.get("binding")
        state["problems"] = {n: "conflict" for n in result["conflicts"]}
        provision.save(folder / "workspace.json", state)


def sync_exclusions(root, folder, selected):
    path = folder / "sync-excluded.json"
    excluded = provision.read(path)
    if excluded is None:
        # Legacy pickers saved only selected paths. Preserve existing omissions.
        excluded = sorted(f["path"] for f in inventory(root, skip=selected))
        provision.save(path, excluded)
    return excluded


def sync_workspace(s):
    folder = sf(s)
    config = folder / "workspace.json"
    state = provision.read(config)
    if not state or not state["enabled"]:
        return
    cache = SYNC_CACHE.setdefault(s["id"], {})
    before = dict(state)
    try:
        def upload(archive):
            op = "sync-files" if state["folder"] else "sync-session-files"
            reply = remote(op, s, upload=archive)
            state["lastCheck"] = int(time.time())
            return reply

        root = own_root(s)
        initial = provision.read(folder / "base.json")
        excluded = sync_exclusions(root, folder, initial)
        problems = workspace_sync.send_changes(
            DB, s["id"], root, folder, initial, state, cache, upload, exclude=excluded)
        state.update(problems=problems, error="")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        cache.clear()
        state["error"] = str(exc)[:360]
    if state != before:
        provision.save(config, state)


def own_root(s):
    root = Path(s["root"])
    st = root.stat()
    if root.is_symlink() or [st.st_dev, st.st_ino] != decode(s["identity"]):
        raise ValueError("Исходную папку заменили или переместили")
    return root


def current(root, n):
    v = read_file(root, n)
    return signature(*v) if v is not None else None


def review_base(s, rev, ext):
    folder = sf(s)
    state = provision.read(folder / "workspace.json")
    # Snapshots taken before the first opt-in used the original project baseline.
    name = rev + "-base" if state and rev != state.get("originalReview") else "base"
    return folder / (name + ext)


def review_data(s):
    rev = s["review"]
    if not rev:
        raise ValueError("Сначала получи изменения")
    d = sf(s)
    return rev, decode(review_base(s, rev, ".json").read_text()), decode((d / (rev + ".json")).read_text())


def snapshot(s, report=True):
    d = sf(s)
    with tempfile.NamedTemporaryFile(dir=d, delete=False) as t:
        tmp = Path(t.name)
    base_tmp = tmp.with_suffix(".base")
    try:
        remote("export", s, download=tmp)
        manifest = inspect_archive(tmp, returning=set(provision.read(d / "reviewed.json", [])))
        linked = (d / "workspace.json").is_file()
        if linked:
            base = workspace_sync.baseline(DB, s["id"], d / "base.zip", base_tmp)
        else:
            base = decode((d / "base.json").read_text())
        collisions(set(base) | set(manifest))
        fingerprint = [sorted(base.items()), sorted(manifest.items())] if linked else sorted(manifest.items())
        rev = hashlib.sha256(dump(fingerprint).encode()).hexdigest()[:24]
        if linked:
            os.replace(base_tmp, review_base(s, rev, ".zip"))
            provision.save(review_base(s, rev, ".json"), base)
        os.replace(tmp, d / (rev + ".zip"))
        (d / (rev + ".json")).write_text(dump(manifest))
        DB.execute("UPDATE sessions SET review=? WHERE id=?", (rev, s["id"]))
        old = s["review"]
        if old and old != rev and re.fullmatch(r"[a-f0-9]{24}", old):
            for ext in (".zip", ".json", "-base.zip", "-base.json"):
                (d / (old + ext)).unlink(missing_ok=True)
        return changes(session(s["id"])) if report else rev
    finally:
        tmp.unlink(missing_ok=True)
        base_tmp.unlink(missing_ok=True)


def applied(s, n):
    r = DB.execute("SELECT * FROM accepted WHERE sid=? AND path=?", (s["id"], n)).fetchone()
    return dict(r) if r else None


def changes(s):
    rev, base, end = review_data(s)
    try:
        root = own_root(s)
    except (OSError, ValueError):
        root = None
    out = []
    for n in sorted(set(base) | set(end)):
        a, b = base.get(n), end.get(n)
        if a == b:
            continue
        prev = applied(s, n)
        expected = decode(prev["sig"]) if prev else a
        try:
            if root is None:
                raise ValueError("Исходная папка недоступна")
            act = current(root, n)
            status = "done" if act == b else ("conflict" if act != expected else "available")
        except (OSError, ValueError):
            status = "conflict"
        out.append(
            {
                "path": n,
                "kind": "add" if a is None else "delete" if b is None else "edit",
                "status": status,
                "group": "Сгенерированные"
                if Path(n).name.lower() in GEN or ".min." in n
                else "Тесты"
                if re.search(r"(^|/)(__tests__|tests?|spec)(/|_)|[._](test|spec)[.]", n, re.I)
                else "Код",
                "before": a,
                "after": b,
            }
        )
    return {"rev": rev, "files": out, "rootAvailable": root is not None}


def detail(s, n):
    rev, base, end = review_data(s)
    if n not in base and n not in end:
        raise ValueError("Неизвестный файл")
    with zipfile.ZipFile(review_base(s, rev, ".zip")) as a, zipfile.ZipFile(sf(s) / (rev + ".zip")) as b:
        x, y = content(a, n), content(b, n)
        parts = diff_parts(x, y)
    if parts is None:
        return {"binary": True, "hunks": [], "before": base.get(n), "after": end.get(n)}
    old, new, g = parts
    return {
        "hunks": [hunk_text(old, new, h) for h in g],
        "partial": x is not None and y is not None and x[1] == y[1],
        "modeChanged": x is not None and y is not None and x[1] != y[1],
        "before": base.get(n),
        "after": end.get(n),
    }


def accept(s, rev, choices):
    actual, base, end = review_data(s)
    root = own_root(s)
    if rev != actual or not choices or not isinstance(choices, dict):
        raise ValueError("Список изменений устарел")
    plan = []
    done = []
    folder = sf(s)
    synced_paths = set()
    if (folder / "workspace.json").is_file():
        synced_paths.update(provision.read(folder / "base.json"))
        synced_paths.update(row[0] for row in DB.execute("SELECT path FROM sync_base WHERE sid=?", (s["id"],)))
    with zipfile.ZipFile(review_base(s, rev, ".zip")) as bz, zipfile.ZipFile(sf(s) / (rev + ".zip")) as rz:
        for n, indices in choices.items():
            if not valid(n) or base.get(n) == end.get(n):
                raise ValueError("Неверный выбор файла")
            old = read_file(root, n)
            old_sig = signature(*old) if old is not None else None
            before, after = content(bz, n), content(rz, n)
            prev = applied(s, n)
            expected = decode(prev["sig"]) if prev else base.get(n)
            if old_sig == end.get(n):
                continue
            if old_sig != expected:
                raise ValueError("Конфликт на Mac: " + n)
            if indices is not None and prev:
                if prev["rev"] != rev:
                    raise ValueError("Для новой версии ранее принятого файла выбери файл целиком")
                previous = decode(prev["parts"])
                if previous is not None:
                    indices = sorted(set(previous) | set(indices))
            desired = partial(before, after, indices)
            plan.append((n, old, desired, indices))
        DB.execute("BEGIN IMMEDIATE")
        try:
            for n, old, desired, indices in plan:
                if read_file(root, n) != old:
                    raise ValueError("Файл изменился после просмотра: " + n)
                atomic_write(root, n, desired, expected=old)
                done.append((n, old, desired))
                sig = signature(*desired) if desired is not None else None
                if indices is None and n in synced_paths:
                    workspace_sync.record_base(DB, s["id"], n, desired)
                DB.execute(
                    "INSERT OR REPLACE INTO accepted VALUES(?,?,?,?,?)",
                    (s["id"], n, dump(sig), rev, dump(indices)),
                )
            DB.execute("COMMIT")
        except Exception:
            DB.execute("ROLLBACK")
            for n, old, desired in reversed(done):
                if read_file(root, n) == desired:
                    atomic_write(root, n, old, expected=desired)
            raise
    return changes(s)


def process_logs(s, q):
    if not isinstance(q, dict):
        return
    rid = q.get("id", "")
    if not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{32}", rid):
        return
    ident = s["id"]
    key_ = (ident, rid)
    row = DB.execute("SELECT state,note FROM log_calls WHERE sid=? AND id=?", key_).fetchone()
    state = row[0] if row else None
    if state == "sent":
        return
    if state in ("waiting", "declined"):
        q = decode(row["note"])
    if key_ not in PENDING:
        g = decode(session(ident)["grant"])
        now = int(time.time())
        reason = broker.allowed(g, q, now)
        if state is None and q.get("service") and reason in (broker.NO_GRANT, broker.OTHER_SERVICE):
            request = {k: q[k] for k in ("id", "service", "minutes", "lines", "at")}
            DB.execute("INSERT INTO log_calls VALUES(?,?,'waiting',?,?)", (*key_, now, dump(request)))
            return
        if state == "waiting" and (g or {}).get("request") != rid:
            reason = broker.request_error(q, now)
            if not reason:
                return
        elif state == "declined":
            reason = "Чтение логов отклонено"
        elif state == "reserved":
            reason = "Прерванный запрос. Создай новый запрос."
        elif reason == broker.NO_GRANT and not q.get("service"):
            reason += ". Укажи имя нужного сервиса в read_logs, чтобы запросить доступ в чате."
        result = {"status": "denied", "reason": reason} if reason else None
        DB.execute("BEGIN IMMEDIATE")
        try:
            DB.execute(
                "INSERT OR REPLACE INTO log_calls VALUES(?,?,?,?,?)",
                (ident, rid, "reserved", now, reason or "Запрошено"),
            )
            if not reason:
                g["calls"] += 1
                g["lines"] += q["lines"]
                DB.execute("UPDATE sessions SET grant=? WHERE id=?", (dump(g), ident))
            DB.execute("COMMIT")
        except Exception:
            DB.execute("ROLLBACK")
            raise
        if result is None:
            try:
                result = broker.result_for(g, q)
                g["bytes"] += len(result["text"].encode())
            except Exception as e:
                result = {"status": "denied", "reason": str(e)[:160]}
            DB.execute("UPDATE sessions SET grant=? WHERE id=?", (dump(g), ident))
        PENDING[key_] = (g.get("id") if g else None, result)
    grant_id, result = PENDING[key_]
    g = decode(session(ident)["grant"])
    if result["status"] == "ok" and (
        not g or not g["active"] or g.get("id") != grant_id or time.time() >= g["end"]
    ):
        result = {"status": "denied", "reason": "Разрешение истекло или отозвано"}
    remote("reply", s, {"id": rid, "value": result})
    note = (
        (result.get("service", "") + " · " + str(len(result.get("text", "").encode())) + " Б")
        if result["status"] == "ok"
        else result["reason"]
    )
    DB.execute("UPDATE log_calls SET state='sent',note=? WHERE sid=? AND id=?", (note, ident, rid))
    PENDING.pop(key_, None)


def upgrade_mcp_session(s):
    if s["release"] != REMOTE:
        remote("mcp-upgrade", s)
        DB.execute("UPDATE sessions SET release=? WHERE id=?", (REMOTE, s["id"]))
        return session(s["id"])
    return s


def pump(s):
    if s["status"] != "open":
        return
    sync_workspace(s)
    # A decision and delivery may span several polls, a lost SSH reply, or a Mac restart.
    for row in DB.execute("SELECT id FROM log_calls WHERE sid=? AND state!='sent' ORDER BY ts,rowid",
                          (s["id"],)).fetchall():
        process_logs(s, {"id": row["id"]})
    for cmd in DB.execute("SELECT * FROM outbox WHERE sid=?", (s["id"],)).fetchall():
        payload = decode(cmd["payload"])
        try:
            manifest = MCP.bind(s["id"], payload["id"])
            if manifest:
                if s["release"] != REMOTE and s["phase"] == "terminal":
                    # Let the regular poll below notice that the old CLI has exited.
                    break
                s = upgrade_mcp_session(s)
                remote("send-mcp", s, dict(payload, mcp=manifest))
            else:
                remote("send-model" if payload.get("model") else "send", s, payload)
        except ValueError as exc:
            if "Сначала выйди из CLI" not in str(exc):
                raise
            # Keep the queued message, and still poll so the user can reattach and exit.
            break
        DB.execute("DELETE FROM outbox WHERE sid=? AND id=?", (s["id"], cmd["id"]))
    r = remote("poll", s, {"after": s["lastseq"]})
    if r.get("phase") == "terminal" and r.get("terminalInstance"):
        MCP.terminal_instances[s["id"]] = r["terminalInstance"]
    else:
        MCP.terminal_instances.pop(s["id"], None)
    MCP.handle(s["id"], r.get("mcpCall") if r.get("phase") in ("running", "terminal") else None,
               lambda result: remote("mcp-reply", s, result))
    for e in r.get("events", []):
        if not isinstance(e.get("seq"), int) or e["seq"] <= s["lastseq"]:
            continue
        if e["kind"] == "log_request":
            process_logs(s, e["body"])
        elif e["kind"] == "end":
            finished = DB.execute("DELETE FROM mcp_turns WHERE sid=? AND turn=?", (s["id"], e["body"].get("turn")))
            if finished.rowcount:
                MCP.abort(s["id"])
                DB.execute("DELETE FROM mcp_receipts WHERE sid=?", (s["id"],))
        DB.execute(
            "INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)",
            (s["id"], e["seq"], e["kind"], dump(e["body"]), e["ts"]),
        )
        DB.execute("UPDATE sessions SET lastseq=? WHERE id=?", (e["seq"], s["id"]))
    DB.execute(
        "UPDATE sessions SET phase=?,permission=?,quota=? WHERE id=?",
        (r.get("phase", "ready"), dump(r.get("permission")), dump(r.get("quota")), s["id"]),
    )


def view(s, after=0):
    waiting = DB.execute("SELECT note FROM log_calls WHERE sid=? AND state='waiting' ORDER BY ts,rowid LIMIT 1",
                         (s["id"],)).fetchone()
    return {
        "id": s["id"],
        "name": Path(s["root"]).name,
        "path": s["root"],
        "status": s["status"],
        "workspace": provision.read(sf(s) / "workspace.json"),
        "phase": s["phase"],
        "terminalInstance": MCP.terminal_instances.get(s["id"]),
        "grant": decode(s["grant"]),
        "mcp": MCP.view(s["id"]),
        "outbox": DB.execute("SELECT count(*) FROM outbox WHERE sid=?", (s["id"],)).fetchone()[0],
        "quota": decode(s["quota"]),
        "review": s["review"],
        "permission": decode(s["permission"]),
        "logRequest": decode(waiting[0]) if waiting and s["status"] == "open" else None,
        "events": [
            {"seq": e["seq"], "kind": e["kind"], "ts": e["ts"], "body": decode(e["body"])}
            for e in DB.execute(
                "SELECT * FROM events WHERE sid=? AND seq>? ORDER BY seq LIMIT 250", (s["id"], int(after))
            )
        ],
        "audit": [
            dict(e)
            for e in DB.execute(
                """SELECT id,ts,CASE state WHEN 'waiting' THEN 'Ждёт разрешения'
                       WHEN 'declined' THEN 'Чтение логов отклонено' ELSE note END AS note,state
                   FROM log_calls WHERE sid=? ORDER BY ts DESC,rowid DESC LIMIT 20""", (s["id"],)
            )
        ],
    }


def dispatch(op, p, *, progress=None):
    if op == "home":
        configured = provision.profile(DATA)
        legacy = (Path.home() / "Desktop/Экран VPS.command").is_file()
        return {"sessions": sessions(), "lastChat": provision.read(DATA / "last-chat.json"),
                "launcher": bool(configured or legacy),
                "server": configured["host"] if configured else ("ai-vps" if legacy else ""),
                "managed": bool(configured)}
    if op == "setup-scan":
        return provision.scan(DATA, p["host"], p["port"], p["login"], p.get("identity", ""))
    if op == "setup-begin":
        if DB.execute("SELECT 1 FROM sessions WHERE status IN ('upload','open') LIMIT 1").fetchone():
            raise ValueError("Сначала заверши активный проект.")
        return provision.begin(DATA, p["token"], p.get("language", "ru"))
    if op == "setup-status":
        return provision.status(DATA)
    if op == "clipboard-shortcuts":
        configured = provision.profile(DATA)
        if p.get("server") != (configured["host"] if configured else "ai-vps"):
            raise ValueError("Подключённый сервер изменился. Открой настройки ещё раз.")
        if provision.status(DATA)["state"] in ("running", "queued"):
            raise ValueError("Дождись завершения мастера настройки.")
        return provision.enable_shortcuts(DATA, configured)
    if op == "vnc":
        return provision.screen(DATA, provision.profile(DATA), CONTROL)
    if op == "downloads-list":
        return BROWSER_FILES.refresh(browser_transport())
    if op == "downloads-save":
        return BROWSER_FILES.start(browser_transport(), p.get("catalog"), p.get("indexes"))
    if op == "downloads-status":
        return BROWSER_FILES.status(p.get("known", ""))
    if op == "preview":
        if progress:
            progress({"stage": "scan"})
        return preview(p["path"])
    if op == "create":
        return create(p["token"], p["files"], p.get("workspace", ""), progress=progress)
    if op == "confirm-files":
        return confirm_files(p["token"], p["include"], progress=progress)
    if op == "limits":
        live = remote("limits")
        if "claudeQuota" not in live and live.get("claudeLogin") is not False and not live.get("claudePlanUnavailable"):
            profile = provision.profile(DATA)
            recent = DB.execute("SELECT id,quota FROM sessions WHERE quota IS NOT NULL AND quota!='null' ORDER BY created DESC")
            cached = (decode(r["quota"]) for r in recent if provision.read(sf(r) / "server.json") == profile)
            live["claudeQuota"] = max(cached, key=lambda q: q.get("observed", 0), default=None)
            live["claudeCached"] = bool(live["claudeQuota"])
        return live
    if op == "desktop":
        target = p["target"]
        if target not in ("flow", "claude-login", "agy-login"):
            raise ValueError("Некорректное действие")
        managed = provision.profile(DATA)
        if managed:
            return provision.desktop(DATA, managed, target)
        return remote("desktop", data={"target": target})
    if op == "mcp":
        return broker.mcp()
    if op == "mcp-sources":
        return MCP.options()
    if op == "mcp-import-file":
        mcp_client.import_source(DATA, p["path"])
        return MCP.options()
    s = session(p["id"])
    i = s["id"]
    if op == "project-removal":
        return project_removal(s)
    if op == "delete-project":
        return delete_project(s, p)
    if op == "end-cli":
        if s["status"] != "open" or not re.fullmatch(r"[a-f0-9]{32}", p.get("instance", "")):
            raise ValueError("Сеанс закрыт")
        return remote("end-cli", s, {"instance": p["instance"]})
    if op in ("mcp-tools", "mcp-save", "mcp-remove", "mcp-allow", "mcp-deny"):
        if s["status"] != "open":
            raise ValueError("Открой активный сеанс")
        if op == "mcp-tools":
            return MCP.discover(i, p["server"])
        if op == "mcp-save":
            conn = mcp_client.connections(DATA).get(p["server"])
            if not conn or conn[0] != p.get("label"):
                raise ValueError("Список MCP изменился. Открой его заново.")
            def upgrade():
                if DB.execute("SELECT 1 FROM outbox WHERE sid=?", (i,)).fetchone():
                    raise ValueError("Дождись завершения текущего ответа")
                if s["phase"] != "terminal":
                    upgrade_mcp_session(s)
            MCP.save(i, p["server"], p["token"], p["modes"], upgrade if s["release"] != REMOTE else None)
        elif op == "mcp-remove":
            MCP.remove(i, p["server"])
        else:
            q = MCP.waiting.get(i)
            if (not q or q["id"] != p["request"] or any(q[k] != p.get(k) for k in ("server", "tool", "args"))):
                raise ValueError("Запрос больше не активен")
            MCP.handle(i, q, lambda result: remote("mcp-reply", s, result), decision=(op == "mcp-allow"))
        return MCP.view(i)
    if op == "new-chat":
        return new_chat(s, progress=progress)
    if op == "select-agent":
        agent = p.get("agent")
        if agent not in ("claude", "agy"):
            raise ValueError("Неизвестный агент")
        provision.save(sf(s) / "agent.json", agent)
        provision.save(DATA / "default-agent.json", agent)
        return {}
    if op == "view":
        if p.get("opened") is True:
            provision.save(DATA / "last-chat.json", i)
        return view(s, p.get("after", 0))
    if op == "models":
        if s["status"] != "open" or p.get("agent") not in ("claude", "agy"):
            raise ValueError("Выбор модели доступен в открытом чате")
        try:
            return remote("models", s, {"agent": p["agent"]})
        except ValueError as exc:
            if "Неизвестная команда" in str(exc):
                return {"models": [], "legacy": True}
            raise
    if op == "sync-toggle":
        config = sf(s) / "workspace.json"
        if type(p.get("enabled")) is not bool or s["status"] != "open":
            raise ValueError("Автоотправка доступна в открытом чате")
        state = provision.read(config)
        if state is None:
            if not p["enabled"]:
                return view(s, s["lastseq"])
            own_root(s)
            state = {"folder": None, "originalReview": s["review"], "problems": {}}
        state["enabled"] = p["enabled"]
        provision.save(config, state)
        SYNC_CACHE.pop(i, None)
        return view(s, s["lastseq"])
    if op == "tick":
        if s["status"] == "open":
            try:
                pump(s)
            except ValueError as exc:
                if not str(exc).startswith("Сеанс на VPS отсутствует."):
                    raise
                DB.execute(
                    "UPDATE sessions SET status='missing',phase='ready',permission=NULL,grant=NULL WHERE id=?",
                    (i,),
                )
                MCP.close(i)
        return view(session(i), p.get("after", 0))
    if op == "retry":
        if s["status"] != "upload":
            raise ValueError("Повторная отправка недоступна")
        upload_initial(s, progress=progress)
        DB.execute("UPDATE sessions SET status='open' WHERE id=?", (i,))
        return {}
    if op == "send":
        if s["status"] != "open":
            raise ValueError("Сеанс закрыт")
        cid = p["messageId"]
        model = p.get("model", "")
        if not isinstance(model, str) or len(model) > 200 or (model and (not model.isprintable() or model.startswith("-"))):
            raise ValueError("Некорректная модель")
        if (
            not re.fullmatch("[a-f0-9]{32}", cid)
            or p["agent"] not in ("claude", "agy")
            or not 1 <= len(p["text"].strip()) <= 32000
        ):
            raise ValueError("Неверное сообщение")
        queued = DB.execute("SELECT id FROM outbox WHERE sid=?", (i,)).fetchone()
        if queued and queued["id"] != cid:
            raise ValueError("Уже есть сообщение, ожидающее отправки")
        DB.execute(
            "INSERT OR IGNORE INTO outbox VALUES(?,?,?)",
            (i, cid, dump({"id": cid, "agent": p["agent"], "text": p["text"], "model": model})),
        )
        try:
            pump(s)
        except Exception as e:
            if "Дождись завершения" in str(e) or "Неизвестная команда" in str(e):
                DB.execute("DELETE FROM outbox WHERE sid=? AND id=?", (i, cid))
                raise
            return {"queued": True}
        return {}
    if op == "permit":
        perm = decode(s["permission"])
        if not perm or perm["id"] != p["request"] or type(p["allow"]) != bool:
            raise ValueError("Запрос больше не активен")
        return remote("reply", s, {"id": p["request"], "value": p["allow"]})
    if op == "cancel":
        MCP.abort(i)
        DB.execute("DELETE FROM mcp_turns WHERE sid=?", (i,))
        dropped = discard_local_queue(i)
        try:
            return remote("cancel", s)
        except ValueError:
            if not dropped:
                raise
            return {"localOnly": True}
    if op == "snapshot":
        return snapshot(s)
    if op == "changes":
        return changes(s)
    if op == "detail":
        return detail(s, p["path"])
    if op == "apply":
        return accept(s, p["rev"], p["files"])
    if op == "grant":
        if s["status"] != "open":
            raise ValueError("Открой активный сеанс")
        name = p["service"].strip()
        if not broker.SERVICE.fullmatch(name) or p["tool"] not in ("tail_logs", "loki_tail_logs"):
            raise ValueError("Некорректный сервис или инструмент")
        # Each explicit grant starts a new, visible budget; no remote operation can renew one.
        now = int(time.time())
        request = None
        if "request" in p:
            row = DB.execute("SELECT note FROM log_calls WHERE sid=? AND id=? AND state='waiting'",
                             (i, p["request"])).fetchone()
            request = decode(row[0]) if row else None
            if not request or request["service"] != name or broker.request_error(request, now):
                raise ValueError("Запрос больше не активен")
        g = dict(
            id=uuid.uuid4().hex,
            active=True,
            service=name,
            tool=p["tool"],
            start=now,
            end=now + 3600,
            minutes=15,
            calls=0,
            lines=0,
            bytes=0,
        )
        if request:
            g["request"] = request["id"]
        DB.execute("UPDATE sessions SET grant=? WHERE id=?", (dump(g), i))
        if request:
            process_logs(s, request)
        return g
    if op == "decline-log":
        DB.execute("UPDATE log_calls SET state='declined' WHERE sid=? AND id=? AND state='waiting'", (i, p["request"]))
        return {}
    if op == "revoke":
        DB.execute("UPDATE log_calls SET state='declined' WHERE sid=? AND state='waiting'", (i,))
        DB.execute("UPDATE sessions SET grant=NULL WHERE id=?", (i,))
        return {}
    if op in ("finish", "discard"):
        if op == "finish" and DB.execute("SELECT 1 FROM outbox WHERE sid=?", (i,)).fetchone():
            raise ValueError("Сообщение ожидает отправки. Дождись доставки или нажми «Остановить».")
        if s["status"] in ("open", "upload"):
            try:
                if s["status"] == "open" and op == "finish":
                    snapshot(s, report=False)
                state = provision.read(sf(s) / "workspace.json", {})
                if state.get("folder") and not state.get("binding"):
                    remember_binding(s, state)
                remote("close", s)
            except ValueError as exc:
                if not str(exc).startswith("Сеанс на VPS отсутствует."):
                    raise
        DB.execute("DELETE FROM outbox WHERE sid=?", (i,))
        MCP.close(i)
        DB.execute("UPDATE log_calls SET state='sent', note='Сеанс завершён' WHERE sid=? AND state IN ('waiting','declined')", (i,))
        DB.execute(
            "UPDATE sessions SET status='closed',phase='ready',permission=NULL,grant=NULL WHERE id=?", (i,)
        )
        return {}
    raise ValueError("Неизвестное действие")


def main():
    lock = open(DATA / "app.lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("VPS Desk уже запущен")
    for line in sys.stdin:
        ident = None
        try:
            q = json.loads(line)
            ident = q["req"]
            def progress(event):
                print(dump({"req": ident, "progress": event}), flush=True)

            result = dispatch(q["op"], q.get("params", {}), progress=progress)
            reply = {"req": ident, "ok": True, "value": result}
        except Exception as e:
            reply = {"req": ident, "ok": False, "error": str(e)[:840]}
        print(dump(reply), flush=True)


def terminal_client(ident, agent, width, height):
    from terminal_session import dimensions
    import shlex

    cols, rows = int(width), int(height)
    dimensions(cols, rows)
    s = session(ident)
    if s["status"] != "open" or agent not in ("claude", "agy"):
        raise SystemExit(84)
    queued = DB.execute("SELECT 1 FROM outbox WHERE sid=?", (ident,)).fetchone()
    instance = None
    if DB.execute("SELECT 1 FROM mcp_grants WHERE sid=?", (ident,)).fetchone():
        if s["release"] != REMOTE:
            phase = remote("poll", s, {"after": s["lastseq"]})["phase"]
            if phase == "terminal":
                queued = True  # Reattach to the existing CLI without replacing it.
            elif phase != "ready" or queued:
                raise SystemExit(81)
            else:
                s = upgrade_mcp_session(s)
        if s["release"] == REMOTE:
            candidate = uuid.uuid4().hex
            manifest = MCP.bind(ident, candidate, terminal=True)
            result = remote("terminal-start", s, {"agent": agent, "instance": candidate, "mcp": manifest,
                            "cols": cols, "rows": rows, "attachOnly": bool(queued)})
            instance = result["instance"]
            if instance != candidate:
                DB.execute("DELETE FROM mcp_terminal_turns WHERE sid=? AND turn=?", (ident, candidate))
    ssh, script, sid = remote_target(s)
    # Closing a terminal must never terminate a control master owned by this connection.
    ssh = ["ControlMaster=no" if arg == "ControlMaster=auto" else arg for arg in ssh]
    runner = str(Path(script).with_name("terminal_session.py"))
    argv = ["/usr/bin/python3", "-E", "-s", runner, sid, agent, str(cols), str(rows)]
    if instance:
        argv.extend(["--attach-instance", instance])
    elif queued:
        argv.append("--attach-only")
    # The task stays pinned to its original account, host key and worker release.
    os.execv(ssh[0], ssh + ["test -f " + shlex.quote(runner) + " || exit 83; exec " + shlex.join(argv)])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--terminal"]:
        terminal_client(*sys.argv[2:])
        raise SystemExit(1)
    try:
        main()
    finally:
        BROWSER_FILES.close()
