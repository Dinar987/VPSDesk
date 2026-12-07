"""Narrow MCP adapter on the VPS. It knows neither how nor where to reach production."""

import json
import sys
import time
import uuid
from remote import db, event, get, jid, task

TOOLS = [
    {
        "name": "read_logs",
        "description": "Request logs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "maxLength": 80},
                "minutes": {"type": "integer", "minimum": 1, "maximum": 15},
                "lines": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "log_result",
        "description": "Get the result of a log request.",
        "inputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string"}},
            "required": ["request_id"],
            "additionalProperties": False,
        },
    },
]


def call(c, name, a):
    if not isinstance(a, dict):
        raise ValueError("Invalid arguments")
    if name == "read_logs":
        if set(a) - {"service", "minutes", "lines"}:
            raise ValueError("Unsupported filter")
        service = a.get("service", "")
        minutes = a.get("minutes", 10)
        lines = a.get("lines", 25)
        if (
            not isinstance(service, str)
            or len(service) > 80
            or type(minutes) != int
            or not 1 <= minutes <= 15
            or type(lines) != int
            or not 1 <= lines <= 50
        ):
            raise ValueError("Outside tool limits")
        rid = uuid.uuid4().hex
        event(
            c,
            "log_request",
            {
                "id": rid,
                "service": service,
                "minutes": minutes,
                "lines": lines,
                "at": int(time.time()),
                "turn": get(c, "turn"),
            },
        )
    elif name == "log_result":
        rid = jid(a.get("request_id"))
    else:
        raise ValueError("Unknown tool")
    deadline = time.monotonic() + (15 if name == "read_logs" else 0)
    while True:
        row = c.execute("SELECT body FROM replies WHERE id=?", (rid,)).fetchone()
        if row:
            return json.loads(row[0])
        if time.monotonic() >= deadline:
            return {"status": "pending", "request_id": rid}
        time.sleep(0.3)


def main():
    c = db(task(sys.argv[1]))
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            mid = msg.get("id")
            if mid is None:
                continue
            method = msg.get("method")
            p = msg.get("params", {})
            if method == "initialize":
                v = {
                    "protocolVersion": p.get("protocolVersion", "2025-03-26"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "VPS Desk project logs", "version": "1"},
                }
            elif method == "ping":
                v = {}
            elif method == "tools/list":
                v = {"tools": TOOLS}
            elif method == "tools/call":
                try:
                    result = call(c, p["name"], p.get("arguments", {}))
                    bad = result.get("status") == "denied"
                except Exception as e:
                    result = {"status": "denied", "reason": str(e)[:160]}
                    bad = True
                v = {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "isError": bad,
                }
            else:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": mid,
                            "error": {"code": -32601, "message": "Unsupported method"},
                        }
                    ),
                    flush=True,
                )
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": v}), flush=True)
        except (ValueError, TypeError, KeyError):
            continue


if __name__ == "__main__":
    main()
