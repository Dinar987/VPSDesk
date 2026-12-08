"""Connections owned by this Mac. Only tool schemas and selected tool results leave it."""
import hashlib
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import time
import tomllib
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
CODEX = Path.home() / ".codex/config.toml"
OPS_READERS = frozenset("""service_status tail_logs search_logs loki_tail_logs loki_search_logs
    migration_status host_metrics container_stats disk_usage path_usage printer_status deploy_info
    db_find_order db_find_product db_find_stock db_list_tables db_schema db_list_datasets db_counts
    db_sample_rows db_select_rows db_search_rows db_run_saved_query""".split())


def sources(data):
    p = data / "mcp-sources.json"
    return json.loads(p.read_bytes()) if p.is_file() else {}


def entries(path):
    raw = path.read_bytes()
    if len(raw) > 4_000_000:
        raise ValueError("Слишком большой файл конфигурации MCP")
    obj = tomllib.loads(raw.decode()) if path.suffix.lower() == ".toml" else json.loads(raw)
    entries = obj.get("mcp_servers", obj.get("mcpServers", {}))
    if not isinstance(entries, dict):
        raise ValueError("Некорректный файл конфигурации MCP")
    return entries, hashlib.sha256(raw).hexdigest()


def import_source(data, path):
    from provision import save
    path = Path(path).resolve(strict=True)
    servers, signature = entries(path)
    if not any(isinstance(v, dict) and v.get("command") for v in servers.values()):
        raise ValueError("В файле нет MCP-серверов stdio")
    saved = sources(data)
    saved[str(path)] = signature
    save(data / "mcp-sources.json", saved)


def connections(data):
    found = {}
    for path, signature in {**sources(data), str(CODEX): None}.items():
        try:
            servers, current = entries(Path(path))
        except (OSError, ValueError, UnicodeError):
            continue
        if signature and not secrets.compare_digest(current, signature):
            continue  # An edited imported launcher must be selected again on this Mac.
        for name, cfg in servers.items():
            if not isinstance(cfg, dict) or not NAME.fullmatch(name) or not cfg.get("command") or cfg.get("enabled") is False:
                continue
            key = hashlib.sha256((path + "\0" + name).encode()).hexdigest()[:20]
            fingerprint = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
            found[key] = (name, cfg, fingerprint, path)
    return found


def enabled(cfg, name):
    opts = cfg.get("tools", {}).get(name, {})
    return (opts.get("enabled", True) and opts.get("approval_mode") not in ("deny", "disabled", "never")
            and name not in cfg.get("disabled_tools", [])
            and ("enabled_tools" not in cfg or name in cfg["enabled_tools"]))


def automatic(conn, name, descriptor):
    server, cfg, _, source = conn
    policy = cfg.get("tools", {}).get(name, {}).get("approval_mode", cfg.get("default_tools_approval_mode"))
    # Unclassified custom tools can perform writes or access private local files.
    # A server-provided readOnlyHint alone cannot authorize unattended access.
    if not enabled(cfg, name) or policy not in (None, "approve", "auto"):
        return False
    if source == str(CODEX) and server == "serv" and name in OPS_READERS:
        return True
    hints = descriptor.get("annotations", {})
    return (cfg.get("tools", {}).get(name, {}).get("approval_mode") == "approve"
            and hints.get("readOnlyHint") is True and hints.get("openWorldHint") is False
            and hints.get("destructiveHint") is not True)


def exchange(cfg, tool=None, args=None, *, expected=None):
    variables = {"HOME","USER","LOGNAME","LANG","LC_ALL","TMPDIR","PATH","SHELL"}
    variables.update(cfg.get("env_vars", []))
    env = {k: os.environ[k] for k in variables if k in os.environ}
    env.update(cfg.get("env", {}))
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "/usr/bin:/bin")
    cmd = shutil.which(os.path.expanduser(cfg["command"]), path=env["PATH"])
    argv = cfg.get("args", [])
    if not cmd or not isinstance(argv, list) or not all(isinstance(v, str) for v in argv):
        raise ValueError("Проверь команду запуска MCP на Mac")
    proc = subprocess.Popen([cmd, *argv], cwd=cfg.get("cwd") or Path.home(), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    buf = bytearray()
    deadline = time.monotonic() + min(120, max(5, float(cfg.get("tool_timeout_sec", 45))))
    seq = 0

    def rpc(method, params=None, notify=False):
        nonlocal seq
        seq += 1
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            msg["id"] = seq
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
        while not notify:
            cut = buf.find(b"\n")
            if cut < 0:
                left = deadline - time.monotonic()
                if left <= 0 or not sel.select(left):
                    raise ValueError("Истекло время ожидания локального MCP")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk or len(buf) + len(chunk) > 4 * 1024**2:
                    raise ValueError("Некорректный ответ MCP")
                buf.extend(chunk)
                continue
            line = bytes(buf[:cut])
            del buf[:cut + 1]
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get("id") != seq or "method" in reply:
                continue
            if "error" in reply or not isinstance(reply.get("result"), dict):
                raise ValueError("MCP отклонил запрос")
            return reply["result"]

    try:
        rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "VPS Desk", "version": "1"}})
        rpc("notifications/initialized", {}, notify=True)
        catalog = {}
        cursor = None
        for _ in range(32):
            page = rpc("tools/list", {"cursor": cursor} if cursor else {})
            for entry in page.get("tools", []):
                name = entry.get("name") if isinstance(entry, dict) else None
                if isinstance(name, str) and NAME.fullmatch(name) and enabled(cfg, name):
                    catalog[name] = {k: entry[k] for k in ("name", "description", "inputSchema", "annotations") if k in entry}
            cursor = page.get("nextCursor")
            if not cursor:
                break
        else:
            raise ValueError("Некорректный каталог MCP")
        if tool is None:
            return catalog
        if tool not in catalog:
            raise ValueError("Инструмент отключён в конфигурации MCP")
        if expected is not None and catalog[tool] != expected:
            raise ValueError("Список MCP изменился. Открой его заново.")
        reply = rpc("tools/call", {"name": tool, "arguments": args})
        # Forward MCP text/structured results; embedded resources can contain local paths or blobs.
        parts = [v for v in reply.get("content", []) if isinstance(v, dict) and v.get("type") == "text"]
        result = {"content": [{"type": "text", "text": v["text"]} for v in parts], "isError": bool(reply.get("isError"))}
        if "structuredContent" in reply:
            result["structuredContent"] = reply["structuredContent"]
        if not parts and "structuredContent" not in reply:
            raise ValueError("Инструмент не вернул текст или структурированные данные")
        if len(json.dumps(result, ensure_ascii=False).encode()) > 350_000:
            raise ValueError("Ответ слишком большой. Сузь запрос MCP.")
        return result
    finally:
        sel.close()
        proc.stdin.close()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            except ProcessLookupError:
                proc.wait()
        proc.stdout.close()
