"""Mac-controlled permissions and request delivery for the current chat turn."""
import hashlib
import json
import re
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import mcp_client
from project_mcp import fail


class ChatMCP:
    def __init__(self, db, data):
        self.db = db
        self.data = data
        db.executescript("""
            CREATE TABLE IF NOT EXISTS mcp_grants(sid TEXT,server TEXT,revision TEXT,config TEXT,
                label TEXT,tools TEXT,modes TEXT,PRIMARY KEY(sid,server));
            CREATE TABLE IF NOT EXISTS mcp_turns(sid TEXT PRIMARY KEY,turn TEXT,bindings TEXT);
            CREATE TABLE IF NOT EXISTS mcp_terminal_turns(sid TEXT,turn TEXT,bindings TEXT,PRIMARY KEY(sid,turn));
            CREATE TABLE IF NOT EXISTS mcp_receipts(sid TEXT,id TEXT,PRIMARY KEY(sid,id));
        """)
        self.terminal_instances = {}
        self.waiting = {}
        self.results = {}
        self.catalogs = {}
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-mcp")

    def options(self):
        return [{"id": k, "name": v[0], "source": v[3]} for k, v in mcp_client.connections(self.data).items()]

    def grant(self, sid, server):
        return self.db.execute("SELECT * FROM mcp_grants WHERE sid=? AND server=?", (sid, server)).fetchone()

    def discover(self, sid, server):
        conn = mcp_client.connections(self.data).get(server)
        if not conn:
            raise ValueError("Подключение MCP недоступно")
        catalog = mcp_client.exchange(conn[1])
        token = uuid.uuid4().hex
        self.catalogs[sid] = (token, server, conn[2], catalog)
        g = self.grant(sid, server)
        modes = json.loads(g["modes"]) if g and g["config"] == conn[2] else {}
        return {"token": token, "tools": [{"name": t, "description": v.get("description", ""),
                 "auto": mcp_client.automatic(conn, t, v), "mode": modes.get(t, "off")} for t, v in catalog.items()]}

    def save(self, sid, server, token, modes, prepare=None):
        entry = self.catalogs.get(sid)
        conn = mcp_client.connections(self.data).get(server)
        if (not conn or not entry or entry[:3] != (token, server, conn[2]) or not isinstance(modes, dict)
                or any(t not in entry[3] or mode not in ("ask", "auto") or
                       (mode == "auto" and not mcp_client.automatic(conn, t, entry[3][t])) for t, mode in modes.items())):
            raise ValueError("Список MCP изменился. Открой его заново.")
        if not modes:
            self.remove(sid, server)
            return
        schemas = [entry[3][t] for t in modes]
        if len(json.dumps(schemas, ensure_ascii=False).encode()) > 360_000:
            raise ValueError("Слишком большой каталог MCP. Выбери меньше инструментов.")
        if prepare:
            prepare()
        self.abort(sid, server)
        self.db.execute("INSERT OR REPLACE INTO mcp_grants VALUES(?,?,?,?,?,?,?)",
                        (sid, server, uuid.uuid4().hex, conn[2], conn[0], json.dumps(schemas), json.dumps(modes)))
        self.catalogs.pop(sid, None)

    def remove(self, sid, server):
        self.abort(sid, server)
        self.db.execute("DELETE FROM mcp_grants WHERE sid=? AND server=?", (sid, server))
        self.catalogs.pop(sid, None)

    def abort(self, sid, server=None):
        job = self.results.get(sid)
        if job and (server is None or server == job[2]):
            job[3].set()
            job[1].cancel()
            self.results.pop(sid, None)

    def close(self, sid):
        self.terminal_instances.pop(sid, None)
        for table in ("mcp_grants", "mcp_turns", "mcp_terminal_turns", "mcp_receipts"):
            self.db.execute("DELETE FROM " + table + " WHERE sid=?", (sid,))
        self.waiting.pop(sid, None)
        self.abort(sid)
        self.catalogs.pop(sid, None)

    def view(self, sid):
        q = self.waiting.get(sid)
        prompt = None
        if q and q["expires"] > time.time() and self.authority(sid, q):
            prompt = {k: q[k] for k in ("id", "tool", "args", "server", "expires")}
        terminal = self.terminal_instances.get(sid)
        row = self.db.execute("SELECT bindings FROM mcp_terminal_turns WHERE sid=? AND turn=?", (sid, terminal)).fetchone()
        loaded = dict(json.loads(row[0]).values()) if row else {}
        pending = bool(terminal) and any(loaded.get(g["server"]) != g["revision"] for g in
                  self.db.execute("SELECT server,revision FROM mcp_grants WHERE sid=?", (sid,)))
        return {"terminalRestart": pending, "grants": [{"id": r["server"], "name": r["label"], "count": len(json.loads(r["modes"]))}
                for r in self.db.execute("SELECT * FROM mcp_grants WHERE sid=? ORDER BY label", (sid,))],
                "request": prompt}

    def bind(self, sid, turn, *, terminal=False):
        table = "mcp_terminal_turns" if terminal else "mcp_turns"
        row = self.db.execute("SELECT turn,bindings FROM " + table + " WHERE sid=? AND turn=?", (sid, turn)).fetchone()
        old = json.loads(row["bindings"]) if row and row["turn"] == turn else None
        grants = self.db.execute("SELECT * FROM mcp_grants WHERE sid=?", (sid,)).fetchall()
        configured = mcp_client.connections(self.data) if grants else {}
        bindings, manifest = {}, {}
        for g in grants:
            key = g["server"]
            suffix = hashlib.sha256((sid + "/" + key).encode()).hexdigest()[:12]
            alias = "desk_" + g["label"][:24] + "_" + suffix
            binding = [key, g["revision"]]
            if old is not None and old.get(alias) != binding:
                continue
            conn = configured.get(key)
            if conn and g["config"] == conn[2]:
                bindings[alias] = binding
                manifest[alias] = json.loads(g["tools"])
        if len(json.dumps(manifest, ensure_ascii=False).encode()) > 360_000:
            raise ValueError("Слишком большой каталог MCP. Выбери меньше инструментов.")
        if old is None:
            self.db.execute("INSERT OR REPLACE INTO " + table + " VALUES(?,?,?)", (sid, turn, json.dumps(bindings)))
        return manifest

    def authority(self, sid, q):
        instance = self.terminal_instances.get(sid)
        if instance and q["turn"] != instance:
            return None
        table = "mcp_terminal_turns" if instance else "mcp_turns"
        bound = self.db.execute("SELECT bindings FROM " + table + " WHERE sid=? AND turn=?", (sid, q["turn"])).fetchone()
        binding = json.loads(bound[0]).get(q["server"]) if bound else None
        if not binding:
            return None
        g = self.grant(sid, binding[0])
        if not g or g["revision"] != binding[1]:
            return None
        conn = mcp_client.connections(self.data).get(binding[0])
        mode = json.loads(g["modes"]).get(q["tool"])
        schema = next((t for t in json.loads(g["tools"]) if t["name"] == q["tool"]), None)
        if (not conn or conn[2] != g["config"] or not mode or not mcp_client.enabled(conn[1], q["tool"])
                or not schema or (mode == "auto" and not mcp_client.automatic(conn, q["tool"], schema))):
            return None
        return conn, mode, schema, binding[0]

    def handle(self, sid, q, reply, decision=None):
        if not q:
            self.waiting.pop(sid, None)
            self.abort(sid)
            return
        if (not isinstance(q, dict) or not all(isinstance(q.get(k), str) for k in ("id","turn","server","tool"))
                or not re.fullmatch("[0-9a-f]{32}", q["id"]) or not re.fullmatch("[0-9a-f]{32}", q["turn"])
                or not isinstance(q.get("args"), dict) or type(q.get("expires")) is not int):
            return
        rid = q["id"]
        fingerprint = hashlib.sha256(json.dumps(q, sort_keys=True).encode()).hexdigest()
        allowed = self.authority(sid, q) if 0 < q["expires"] - time.time() <= 155 else None
        pending = self.waiting.get(sid)
        cached = self.results.get(sid)
        if not allowed or (pending and pending["id"] == rid and pending != q):
            result = fail("Permission expired or was revoked on the Mac.")
        elif cached and cached[0] == fingerprint:
            if not cached[1].done():
                return
            try:
                result = cached[1].result()
            except Exception:
                result = fail("MCP on the Mac could not complete the call. Check its configuration and tool limits.")
        elif decision is False:
            result = fail("The user declined this MCP call.")
            self.db.execute("INSERT OR IGNORE INTO mcp_receipts VALUES(?,?)", (sid, rid))
        elif self.db.execute("SELECT 1 FROM mcp_receipts WHERE sid=? AND id=?", (sid,rid)).fetchone():
            result = fail("Previous call was interrupted; its outcome is unknown.")
        elif allowed[1] == "ask" and decision is not True:
            self.waiting[sid] = q
            return
        else:
            self.db.execute("INSERT INTO mcp_receipts VALUES(?,?)", (sid, rid))
            stop = threading.Event()
            def execute():
                if stop.is_set() or time.time() >= q["expires"]:
                    return fail("MCP request expired.")
                return mcp_client.exchange(allowed[0][1], q["tool"], q["args"], expected=allowed[2])
            self.results[sid] = (fingerprint, self.pool.submit(execute), allowed[3], stop)
            self.waiting.pop(sid, None)
            return
        self.waiting.pop(sid, None)
        reply({"id": rid, "turn": q["turn"], "value": result})
        self.results.pop(sid, None)
