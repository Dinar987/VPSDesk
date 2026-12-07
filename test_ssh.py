"""Opt-in live transport check. Creates a synthetic task only, without invoking a model or reading operational logs."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def run():
    with tempfile.TemporaryDirectory(prefix="vpsdesk-check-") as folder:
        root = Path(folder)
        os.environ["VPSDESK_DATA"] = str(root / "state")
        import desk
        import broker

        desk.master[desk.master.index("-S") + 1] = str(root / "mux")
        src = root / "Transport check"
        src.mkdir()
        (src / "sample.txt").write_text("VPS Desk synthetic input\n")
        (src / "keep-local.txt").write_text("Mac fixture\n")
        release = (desk.APP / "release").read_text().strip()
        assert desk.remote("health")["screen"]
        pv = desk.preview(src)
        created = desk.create(pv["token"], ["sample.txt"])
        if created.get("warning"):
            raise RuntimeError(created["warning"])
        sid = created["id"]
        s = desk.session(sid)
        remote_py = ".local/share/vps-desk/" + release + "/"
        fixture = r"""
from pathlib import Path
import sys
sys.path.insert(0,str(Path.home()/".local/share/vps-desk"/sys.argv[2]))
from remote import alive,task
p=task(sys.argv[1]);root=p/"project"
assert (root/"sample.txt").read_text()=="VPS Desk synthetic input\n"
assert not (root/"keep-local.txt").exists()
assert alive(p)
(root/"sample.txt").write_text("VPS Desk synthetic result\n")
(root/"new.txt").write_text("new fixture\n")
print("worker alive and selected files verified")
"""

        def ssh(args, body):
            return subprocess.run(
                desk.master + args, input=body, text=True, capture_output=True, timeout=22, check=True
            )

        try:
            # Drop this test's private SSH master, then reconnect with the same task.
            subprocess.run(
                ["/usr/bin/ssh", "-S", str(root / "mux"), "-O", "exit", "ai-vps"],
                capture_output=True,
                timeout=10,
            )
            time.sleep(0.6)
            ssh(["/usr/bin/python3", "-E", "-s", "-", sid, release], fixture)
            assert (src / "sample.txt").read_text() == "VPS Desk synthetic input\n"
            print(
                "SSH reconnected; detached worker, project selection and untouched Mac baseline verified",
                flush=True,
            )
            data = desk.snapshot(s)
            s = desk.session(sid)
            assert len(data["files"]) == 2 and desk.detail(s, "sample.txt")["hunks"]
            desk.accept(s, data["rev"], {"sample.txt": None})
            assert not (src / "new.txt").exists()
            assert (src / "sample.txt").read_text() == "VPS Desk synthetic result\n"

            def log_through_mac(expected):
                proto = [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "read_logs", "arguments": {"lines": 2, "minutes": 2}},
                    },
                ]
                p = subprocess.Popen(
                    desk.master + ["/usr/bin/python3", "-E", "-s", remote_py + "project_logs.py", sid],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                p.stdin.write("".join(json.dumps(msg) + "\n" for msg in proto))
                p.stdin.close()
                deadline = time.monotonic() + 15
                try:
                    while p.poll() is None and time.monotonic() < deadline:
                        desk.dispatch("tick", {"id": sid})
                        time.sleep(0.12)
                    assert p.poll() == 0
                    replies = [json.loads(line) for line in p.stdout]
                    assert [x["name"] for x in replies[1]["result"]["tools"]] == ["read_logs", "log_result"]
                    actual = json.loads(replies[-1]["result"]["content"][0]["text"])
                    assert actual["status"] == expected
                    if expected == "ok":
                        assert actual["text"] == "sanitised fixture\n"
                finally:
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                    p.stdout.close()

            desk.dispatch("grant", {"id": sid, "service": "vpsdesk-fixture", "tool": "loki_tail_logs"})
            with patch.object(broker, "mcp", return_value="sanitised fixture\n") as only_reader:
                log_through_mac("ok")
                desk.dispatch("revoke", {"id": sid})
                log_through_mac("denied")
                only_reader.assert_called_once_with(
                    "loki_tail_logs", {"service": "vpsdesk-fixture", "since": "2m", "lines": 2}
                )
            print(
                "Verified remote MCP request, Mac-only synthetic response, and rejection after revocation",
                flush=True,
            )
            desk.dispatch("finish", {"id": sid})
            assert desk.dispatch("changes", {"id": sid})["files"]
            try:
                desk.remote("poll", s, {})
            except ValueError as exc:
                assert str(exc).startswith("Сеанс на VPS отсутствует")
            else:
                raise AssertionError("Remote task still exists")
            print("File-level acceptance, cached review and remote cleanup passed", flush=True)
        finally:
            desk.remote("close", s)
            subprocess.run(
                ["/usr/bin/ssh", "-S", str(root / "mux"), "-O", "exit", "ai-vps"],
                capture_output=True,
                timeout=8,
            )


if __name__ == "__main__":
    run()
