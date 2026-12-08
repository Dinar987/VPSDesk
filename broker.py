"""Mac-only MCP client. The VPS never receives the launcher or production credentials."""

import json
import os
import re
import time
import tomllib
from pathlib import Path
import mcp_client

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
    if tool is None:
        catalog = mcp_client.exchange(cfg)
        available = [k for k in ("loki_tail_logs", "tail_logs") if k in catalog]
        services = {v for k in available for v in catalog[k].get("inputSchema", {})
                    .get("properties", {}).get("service", {}).get("enum", [])
                    if isinstance(v, str) and SERVICE.fullmatch(v)}
        return {"available": available, "services": sorted(services)}
    result = mcp_client.exchange(cfg, tool, args)
    if result.get("isError"):
        raise ValueError("MCP отклонил запрос логов")
    text = "\n".join(x["text"] for x in result["content"])
    return text or json.dumps(result.get("structuredContent", {}), ensure_ascii=False)


NO_GRANT = "Разрешение отсутствует или истекло"
OTHER_SERVICE = "Другой сервис не разрешён"


def request_error(q, now):
    if not isinstance(q, dict) or set(q) - {"id", "service", "minutes", "lines", "at", "turn"}:
        return "Недопустимый запрос"
    service = q.get("service", "")
    if not isinstance(service, str) or (service and not SERVICE.fullmatch(service)):
        return "Некорректное имя сервиса"
    if type(q.get("at")) != int or not -5 <= now - q["at"] <= 120:
        return "Запрос устарел или был создан до разрешения"
    if type(q.get("minutes")) != int or not 1 <= q["minutes"] <= 15:
        return "Период вне разрешения"
    if type(q.get("lines")) != int or not 1 <= q["lines"] <= 50:
        return "Слишком много строк"
    return None


def allowed(grant, q, now):
    error = request_error(q, now)
    if error:
        return error
    if not grant or not grant.get("active") or not grant["start"] <= now < grant["end"]:
        return NO_GRANT
    if q.get("service", "") not in ("", grant["service"]):
        return OTHER_SERVICE
    if q["at"] < grant["start"] - 2 and not (grant.get("request") and grant["request"] == q.get("id")):
        return "Запрос устарел или был создан до разрешения"
    if q["minutes"] > grant["minutes"]:
        return "Период вне разрешения"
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
