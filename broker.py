"""Mac-only MCP client. The VPS never receives the launcher or production credentials."""

import json
import os
import re
import selectors
import signal
import subprocess
import time
import tomllib
from pathlib import Path

SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")


def config():
    with (Path.home() / ".codex/config.toml").open("rb") as f:
        section = tomllib.load(f)["mcp_servers"]["serv"]
    cmd = section.get("command")
    if (
        section.get("enabled", True) is False
        or not isinstance(cmd, str)
        or not os.path.isabs(cmd)
        or not os.access(cmd, os.X_OK)
    ):
        raise ValueError("Локальный stdio MCP serv недоступен. Проверь его конфигурацию на Mac.")
    return section


def mcp(tool=None, args=None):
    cfg = config()
    if tool is not None and tool not in ("loki_tail_logs", "tail_logs"):
        raise ValueError("Инструмент не разрешён")
    per_tool = cfg.get("tools", {}).get(tool, {}) if tool else {}
    if per_tool.get("enabled") is False or per_tool.get("approval_mode") in ("deny", "disabled"):
        raise ValueError("Инструмент отключён в конфигурации MCP")
    if tool and (
        tool in cfg.get("disabled_tools", []) or ("enabled_tools" in cfg and tool not in cfg["enabled_tools"])
    ):
        raise ValueError("Инструмент отключён в конфигурации MCP")
    env = dict(os.environ)
    env.update(cfg.get("env", {}))
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "/usr/bin:/bin")
    proc = subprocess.Popen(
        [cfg["command"], *cfg.get("args", [])],
        cwd=cfg.get("cwd") or Path.home(),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    buf = bytearray()
    deadline = time.monotonic() + 30

    def send(x):
        proc.stdin.write((json.dumps(x) + "\n").encode())
        proc.stdin.flush()

    def response(mid):
        while time.monotonic() < deadline:
            k = buf.find(b"\n")
            if k >= 0:
                line = bytes(buf[:k])
                del buf[: k + 1]
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("id") != mid:
                    continue
                if "error" in m:
                    raise ValueError("MCP отклонил запрос. Проверь имя сервиса и доступ на Mac.")
                return m.get("result", {})
            if not sel.select(max(0.02, deadline - time.monotonic())):
                break
            block = os.read(proc.stdout.fileno(), 65536)
            if not block:
                raise ValueError("Соединение с локальным MCP завершилось")
            buf.extend(block)
            if len(buf) > 4 * 1024**2:
                raise ValueError("Ответ MCP слишком велик")
        raise ValueError("Истекло время ожидания локального MCP")

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "VPS Desk", "version": "1"},
                },
            }
        )
        response(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        desc = {x.get("name"): x for x in response(2).get("tools", [])}
        if tool is None:
            available = [k for k in ("loki_tail_logs", "tail_logs") if k in desc]
            return {
                "available": available,
                "services": sorted(
                    {
                        v
                        for k in available
                        for v in desc[k]
                        .get("inputSchema", {})
                        .get("properties", {})
                        .get("service", {})
                        .get("enum", [])
                        if isinstance(v, str) and SERVICE.fullmatch(v)
                    }
                ),
            }
        if tool not in desc:
            raise ValueError("Инструмент чтения логов недоступен")
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        result = response(3)
        if result.get("isError"):
            raise ValueError("MCP отклонил запрос логов")
        text = "\n".join(x.get("text", "") for x in result.get("content", []) if x.get("type") == "text")
        if not text and result.get("structuredContent"):
            text = json.dumps(result["structuredContent"], ensure_ascii=False)
        return text
    finally:
        sel.close()
        proc.stdin.close()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


def allowed(grant, q, now):
    if not grant or not grant.get("active") or not grant["start"] <= now < grant["end"]:
        return "Разрешение отсутствует или истекло"
    if not isinstance(q, dict) or set(q) - {"id", "service", "minutes", "lines", "at", "turn"}:
        return "Недопустимый запрос"
    if q.get("service", "") not in ("", grant["service"]):
        return "Другой сервис не разрешён"
    if type(q.get("at")) != int or q["at"] < grant["start"] - 2 or not -5 <= now - q["at"] <= 120:
        return "Запрос устарел или был создан до разрешения"
    if type(q.get("minutes")) != int or not 1 <= q["minutes"] <= grant["minutes"]:
        return "Период вне разрешения"
    if type(q.get("lines")) != int or not 1 <= q["lines"] <= 50:
        return "Слишком много строк"
    if grant["calls"] >= 10 or grant["lines"] + q["lines"] > 300 or grant["bytes"] >= 96000:
        return "Лимит задачи исчерпан"
    return None


def result_for(grant, q, reader=None):
    reader = reader or mcp
    text = reader(
        grant["tool"], {"service": grant["service"], "since": str(q["minutes"]) + "m", "lines": q["lines"]}
    )
    # The existing MCP performs content sanitisation. Enforce the transport budget separately.
    limit = min(12000, 96000 - grant["bytes"])
    clipped = text.encode("utf8")[:limit].decode("utf8", "ignore")
    return {
        "status": "ok",
        "service": grant["service"],
        "text": clipped,
        "truncated": len(clipped) < len(text),
        "at": int(time.time()),
    }
