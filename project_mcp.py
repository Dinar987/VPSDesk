"""VPS-side stdio tools for one turn. Tool execution takes place on the Mac."""
import json
import re
import sys
import time
import uuid

from remote import db, get, jid, task

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
WAIT = 150


def fail(message):
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def validate_manifest(manifest):
    if (not isinstance(manifest, dict) or not manifest or any(
            not re.fullmatch(r"desk_[A-Za-z0-9_-]{1,45}", server) or not isinstance(tools, list)
            or any(not isinstance(t, dict) or not NAME.fullmatch(t.get("name", "")) for t in tools)
            for server, tools in manifest.items())):
        raise ValueError("Некорректный каталог MCP")


def prepare(c):
    c.execute("""CREATE TABLE IF NOT EXISTS mcp_calls
              (id TEXT PRIMARY KEY,turn TEXT,server TEXT,tool TEXT,args TEXT,expires INT,result TEXT)""")


def is_current(c, turn):
    return not get(c, "close") and (get(c, "terminalInstance") == turn or
           (get(c, "turn") == turn and get(c, "phase") == "running" and get(c, "cancel") != turn))


def available(c, turn, server):
    if not is_current(c, turn):
        return []
    return get(c, "mcp:" + turn, {}).get(server, [])


def invoke(c, turn, server, name, args):
    if not isinstance(args, dict) or name not in {t["name"] for t in available(c, turn, server)}:
        return fail("Tool is unavailable for this turn.")
    raw = json.dumps(args, ensure_ascii=False)
    if len(raw.encode()) > 32000:
        return fail("Tool arguments are too large.")
    ident = uuid.uuid4().hex
    c.execute("INSERT INTO mcp_calls VALUES(?,?,?,?,?,?,NULL)",
              (ident, turn, server, name, raw, int(time.time()) + WAIT))
    try:
        until = time.monotonic() + WAIT
        while time.monotonic() < until:
            row = c.execute("SELECT result FROM mcp_calls WHERE id=?", (ident,)).fetchone()
            if not row or not is_current(c, turn):
                return fail("The chat stopped this tool call.")
            if row[0] is not None:
                return json.loads(row[0])
            time.sleep(0.2)
        return fail("VPS Desk did not return a result in time. Check the Mac connection and chat permissions.")
    finally:
        c.execute("DELETE FROM mcp_calls WHERE id=?", (ident,))


def main():
    c = db(task(sys.argv[1]))
    turn, server = jid(sys.argv[2]), sys.argv[3]
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            if "id" not in msg:
                continue
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            method = msg.get("method")
            if method == "initialize":
                result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-03-26"),
                          "capabilities": {"tools": {}}, "serverInfo": {"name": server, "version": "1"}}
            elif method == "tools/list":
                result = {"tools": available(c, turn, server)}
            elif method == "tools/call":
                params = msg["params"]
                result = invoke(c, turn, server, params["name"], params.get("arguments", {}))
            elif method == "ping":
                result = {}
            else:
                reply["error"] = {"code": -32601, "message": "Unsupported method"}
            if "error" not in reply:
                reply["result"] = result
            print(json.dumps(reply, ensure_ascii=False), flush=True)
        except (ValueError, KeyError, TypeError):
            continue


if __name__ == "__main__":
    main()
