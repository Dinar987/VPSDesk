"""Adapters for the users' installed Claude Code and Antigravity binaries."""

import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from workspace_sync import project
from remote import HERE, event, get, put


def visible(s, limit=12000):
    s = re.sub(
        r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[private key]",
        str(s),
    )
    s = re.sub(
        r"(?i)(bearer\s+|(?:api[_-]?key|password|access_token|authorization)\s*[:=]\s*)[^\s,;]+",
        r"\1[скрыто]",
        s,
    )
    s = re.sub(r"\b(?:sk-(?:ant-|proj-)[\w-]{25,}|gh[pousr]_[\w]{25,})", "[скрыто]", s)
    return "".join(ch for ch in s[:limit] if ch in "\n\t" or ord(ch) >= 32)


def cancelled(c, turn):
    return get(c, "cancel") == turn or get(c, "close", False)


def permit(c, row, title, details):
    rid = uuid.uuid4().hex
    b = {
        "id": rid,
        "agent": row["agent"],
        "title": visible(title, 160),
        "details": visible(details, 6000),
        "turn": row["id"],
    }
    put(c, "permission", b)
    put(c, "phase", "permission")
    event(c, "permission", b)
    try:
        until = time.monotonic() + 12 * 3600
        while time.monotonic() < until and not cancelled(c, row["id"]):
            answer = c.execute("SELECT body FROM replies WHERE id=?", (rid,)).fetchone()
            if answer:
                return json.loads(answer[0]) is True
            time.sleep(0.35)
        return False
    finally:
        put(c, "permission", None)
        put(c, "phase", "running")


class Channel:
    def __init__(self, args, p, c, row):
        self.c = c
        self.row = row
        self.deadline = None
        self.q = queue.Queue(maxsize=256)
        self.errors = []
        env = dict(
            os.environ, PATH=str(Path.home() / ".local/bin") + ":/usr/local/bin:/usr/bin:/bin", NO_COLOR="1"
        )
        env.pop("PYTHONPATH", None)
        self.proc = subprocess.Popen(
            args,
            cwd=project(p),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        threading.Thread(target=self.read, daemon=True).start()

        def err():
            with self.proc.stderr as stream:
                for line in stream:
                    self.errors.append(visible(line.decode(errors="replace").strip(), 400))
                    self.errors = self.errors[-4:]

        threading.Thread(target=err, daemon=True).start()

    def read(self):
        try:
            with self.proc.stdout as stream:
                while True:
                    b = stream.readline(4 * 1024 * 1024 + 1)
                    if not b or len(b) > 4 * 1024 * 1024:
                        break
                    try:
                        self.q.put(json.loads(b))
                    except ValueError:
                        pass
        finally:
            self.q.put(None)

    def send(self, m):
        self.proc.stdin.write((json.dumps(m, ensure_ascii=False) + "\n").encode())
        self.proc.stdin.flush()

    def recv(self):
        while not cancelled(self.c, self.row["id"]):
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise TimeoutError("Агент не успел вернуть список моделей")
            try:
                m = self.q.get(timeout=0.35)
            except queue.Empty:
                continue
            if m is None:
                raise RuntimeError("CLI завершился. " + visible(" ".join(self.errors), 600))
            return m
        raise RuntimeError("Задача остановлена пользователем.")

    def close(self):
        try:
            self.proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.proc.wait()


def mcp_args(p):
    return {"command": "/usr/bin/python3", "args": ["-E", "-s", str(HERE / "project_logs.py"), p.name]}


def project_servers(p, turn, manifest):
    return {name: {"command": "/usr/bin/python3", "args": [
        "-E", "-s", str(HERE / "project_mcp.py"), p.name, turn, name]} for name in manifest}


def turn_mcp(p, c, row, catalog):
    manifest = {} if catalog else get(c, "mcp:" + row["id"], {})
    servers = project_servers(p, row["id"], manifest)
    tools = [(name, t["name"]) for name, entries in manifest.items() for t in entries]
    if not any(name.startswith("desk_serv_") for name in manifest):
        servers["vpsdesk_project_logs"] = mcp_args(p)
        tools.extend(("vpsdesk_project_logs", name) for name in ("read_logs", "log_result"))
    return servers, tools


def official(name):
    return str(Path.home() / ".local/bin" / name)


def model_choices(options, id_key, label_key):
    models = {}
    for opt in options:
        if not isinstance(opt, dict):
            continue
        value = opt.get(id_key)
        if isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable() and not value.startswith("-"):
            models[value] = visible(opt.get(label_key) or value, 160)
    return [{"id": k, "name": v} for k, v in models.items()]


def check_choice(model, choices):
    if model and not any(opt["id"] == model for opt in choices):
        raise ValueError("Эта модель больше недоступна. Обнови список моделей в чате.")


def claude(p, c, row, model="", catalog=False):
    saved = get(c, "claudeSession")
    servers, tools = turn_mcp(p, c, row, catalog)
    allowed = ["mcp__" + server + "__" + name for server, name in tools]
    hook = {"type": "command", "command": "/usr/bin/python3 " + str(HERE / "quota.py") + " " + p.name}
    config = {"statusLine": hook}
    args = [
        official("claude"),
        "-p",
        "--verbose",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--permission-prompt-tool",
        "stdio",
        "--permission-prompts",
        "host",
        "--permission-mode",
        "default",
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": servers}),
        "--allowedTools",
        ",".join(allowed),
        "--settings",
        json.dumps(config),
    ]
    if catalog:
        args += ["--no-session-persistence"]
    elif saved:
        args += ["--resume", saved]
    if model:
        args += ["--model", model]
    ch = Channel(args, p, c, row)
    if catalog:
        ch.deadline = time.monotonic() + 14
    sent = False
    wrote = False
    session = None

    def user():
        ch.send(
            {
                "type": "user",
                "message": {"role": "user", "content": row["prompt"]},
                "parent_tool_use_id": None,
                "session_id": "",
            }
        )

    try:
        init = uuid.uuid4().hex
        ch.send(
            {"type": "control_request", "request_id": init, "request": {"subtype": "initialize", "hooks": {}}}
        )
        while True:
            m = ch.recv()
            kind = m.get("type")
            if kind == "control_response" and not sent:
                response = m.get("response", {})
                if response.get("request_id") == init:
                    if response.get("subtype") == "error":
                        raise RuntimeError(visible(response.get("error", "Ошибка запуска Claude"), 500))
                    if catalog or model:
                        choices = model_choices(response.get("response", {}).get("models", []), "value", "displayName")
                        if catalog:
                            return choices
                        check_choice(model, choices)
                    user()
                    sent = True
            elif kind == "control_request":
                req = m.get("request", {})
                tool = req.get("tool_name", "")
                inp = req.get("input", {})
                if req.get("subtype") == "can_use_tool":
                    legacy = tool in ("mcp__vpsdesk_project_logs__read_logs", "mcp__vpsdesk_project_logs__log_result")
                    allow = not catalog and (legacy or permit(c, row, tool, json.dumps(inp, ensure_ascii=False)))
                    detail = (
                        {"behavior": "allow", "updatedInput": inp}
                        if allow
                        else {"behavior": "deny", "message": "Пользователь не разрешил действие"}
                    )
                    ch.send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": m["request_id"],
                                "response": detail,
                            },
                        }
                    )
                else:
                    ch.send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "error",
                                "request_id": m["request_id"],
                                "error": "Unsupported control",
                            },
                        }
                    )
            elif kind in ("system", "assistant", "result"):
                if m.get("session_id"):
                    session = m["session_id"]
                if kind == "assistant":
                    for bit in m.get("message", {}).get("content", []):
                        if bit.get("type") == "text":
                            event(
                                c,
                                "assistant",
                                {
                                    "agent": "claude",
                                    "text": visible(bit.get("text", ""), 64000),
                                    "turn": row["id"],
                                },
                            )
                            wrote = True
                        elif bit.get("type") == "tool_use":
                            event(c, "tool", {"agent": "claude", "text": visible(bit.get("name", ""), 150)})
                elif kind == "result":
                    if m.get("is_error") or m.get("subtype") not in ("success", None):
                        raise RuntimeError(
                            visible(
                                m.get("result")
                                or " ".join(m.get("errors", []))
                                or "Проверь авторизацию Claude Code на VPS",
                                900,
                            )
                        )
                    if not wrote and m.get("result"):
                        event(
                            c,
                            "assistant",
                            {"agent": "claude", "text": visible(m["result"], 64000), "turn": row["id"]},
                        )
                    if session:
                        put(c, "claudeSession", session)
                    return
            elif kind == "rate_limit_event":
                info = m.get("rate_limit_info", {})
                if isinstance(info, dict):
                    q = {
                        k: info[k]
                        for k in ("rateLimitType", "resetsAt", "utilization", "status")
                        if k in info
                    }
                    if q:
                        put(c, "claudeQuota", dict(q, observed=int(time.time())))
    finally:
        ch.close()


def acp_models(state):
    for opt in state.get("configOptions", []):
        if opt.get("type") == "select" and (opt.get("category") == "model" or opt.get("id") == "model"):
            options = []
            for entry in opt.get("options", []):
                options.extend(entry.get("options", [entry]))
            return opt["id"], model_choices(options, "value", "name")
    legacy = state.get("models") or {}
    return None, model_choices(legacy.get("availableModels", []), "modelId", "name")


def antigravity(p, c, row, model="", catalog=False):
    configured, _ = turn_mcp(p, c, row, catalog)
    ch = Channel([official("agy"), "acp", "--stdio"], p, c, row)
    if catalog:
        ch.deadline = time.monotonic() + 14
    n = 0
    config_state = {}
    chunks = []
    size = 0
    last = 0.0

    def flush():
        nonlocal size, last
        if chunks:
            event(c, "delta", {"agent": "agy", "text": visible("".join(chunks), 64000), "turn": row["id"]})
            chunks.clear()
            size = 0
            last = time.monotonic()

    def request(method, params):
        nonlocal n, size
        n += 1
        own = n
        ch.send({"jsonrpc": "2.0", "id": own, "method": method, "params": params})
        while True:
            m = ch.recv()
            if m.get("id") == own and "method" not in m:
                if "error" in m:
                    raise RuntimeError(visible(m["error"].get("message", "Ошибка Antigravity"), 800))
                return m.get("result", {})
            method2 = m.get("method")
            params2 = m.get("params", {})
            if method2 == "session/update":
                u = params2.get("update", {})
                kind = u.get("sessionUpdate")
                if kind == "config_option_update":
                    config_state["configOptions"] = u.get("configOptions", [])
                if method != "session/prompt":
                    continue  # Loading a session can replay the previous conversation.
                if kind == "agent_message_chunk" and u.get("content", {}).get("type") == "text":
                    t = u["content"].get("text", "")
                    chunks.append(t)
                    size += len(t)
                    if size > 2000 or time.monotonic() - last > 0.6:
                        flush()
                if kind == "tool_call":
                    event(c, "tool", {"agent": "agy", "text": visible(u.get("title", "Инструмент"), 160)})
            elif method2 == "session/request_permission":
                if catalog:
                    ch.send({"jsonrpc": "2.0", "id": m["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                    continue
                flush()
                tc = params2.get("toolCall", {})
                options = params2.get("options", [])
                allow = permit(
                    c,
                    row,
                    tc.get("title", "Действие Antigravity"),
                    json.dumps(tc.get("rawInput", tc.get("locations", [])), ensure_ascii=False),
                )
                choice = next(
                    (
                        x.get("optionId")
                        for x in options
                        if x.get("kind") == ("allow_once" if allow else "reject_once")
                    ),
                    None,
                )
                outcome = {"outcome": "selected", "optionId": choice} if choice else {"outcome": "cancelled"}
                ch.send({"jsonrpc": "2.0", "id": m["id"], "result": {"outcome": outcome}})
            elif method2 and "id" in m:
                ch.send(
                    {
                        "jsonrpc": "2.0",
                        "id": m["id"],
                        "error": {"code": -32601, "message": "Unsupported client capability"},
                    }
                )

    try:
        caps = request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "VPS Desk", "version": "1.0"},
            },
        )
        servers = [dict(args, name=name, env=[]) for name, args in configured.items()]
        sid = get(c, "agySession")
        args = {"cwd": str(project(p)), "mcpServers": servers}
        if sid and caps.get("agentCapabilities", {}).get("loadSession"):
            state = request("session/load", dict(args, sessionId=sid))
        else:
            state = request("session/new", args)
            sid = state["sessionId"]
            if not catalog or (not get(c, "agySession") and caps.get("agentCapabilities", {}).get("loadSession")):
                put(c, "agySession", sid)
        if catalog or model:
            config_id, choices = acp_models({**config_state, **state})
            if catalog:
                return choices
            check_choice(model, choices)
            if config_id:
                result = request("session/set_config_option", {"sessionId": sid, "configId": config_id, "value": model})
                current = next((o.get("currentValue") for o in result.get("configOptions", []) if o.get("id") == config_id), None)
                if current is not None and current != model:
                    raise ValueError("Antigravity не подтвердил выбранную модель. Обнови список моделей.")
            else:
                request("session/set_model", {"sessionId": sid, "modelId": model})
        request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": row["prompt"]}]})
    finally:
        flush()
        ch.close()


def run_turn(p, c, row):
    model = get(c, "model:" + row["id"], "")
    (claude if row["agent"] == "claude" else antigravity)(p, c, row, model)
