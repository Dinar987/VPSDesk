"""Deterministic tests. Data, agents, MCP replies and transport are isolated fixtures."""

import os
import sqlite3
import tempfile
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

private = tempfile.TemporaryDirectory()
os.environ["VPSDESK_DATA"] = str(Path(private.name) / "state")
import broker
import desk
import fileset
import providers
import remote


def lines(a=2, b=24):
    return "".join((f"row {i}\n" if i not in (2, 24) else f"row {a if i == 2 else b}\n") for i in range(32))


def memory_db():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("CREATE TABLE meta(k TEXT PRIMARY KEY,v TEXT)")
    c.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,body TEXT,ts INT)")
    c.execute("CREATE TABLE replies(id TEXT PRIMARY KEY,body TEXT)")
    return c


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for t in ("sessions", "events", "outbox", "log_calls", "accepted"):
            desk.DB.execute("DELETE FROM " + t)
        self.root = Path(self.temp.name) / "demo"
        self.root.mkdir()
        self.peer = Path(self.temp.name) / "peer"
        self.peer.mkdir()
        self.peers = {}
        (self.root / "main.py").write_text(lines())
        (self.root / "own.txt").write_text("only on this Mac")
        (self.root / ".env").write_text("test-only placeholder")
        self.sent = []

        def transport(op, s=None, data=None, upload=None, download=None):
            if op == "create":
                remote_root = self.peer if not self.peers else Path(self.temp.name) / s["id"]
                remote_root.mkdir(exist_ok=True)
                self.peers[s["id"]] = remote_root
                fileset.inspect_archive(upload, remote_root)
            if op == "export":
                remote_root = self.peers[s["id"]]
                fileset.pack(remote_root, [x["path"] for x in fileset.inventory(remote_root)], download)
            if op == "reply":
                self.sent.append(data)
            if op == "poll":
                return {"events": [], "phase": "ready"}
            return {}

        mock = patch.object(desk, "remote", side_effect=transport)
        mock.start()
        self.addCleanup(mock.stop)
        self.preview = desk.preview(self.root)
        self.sid = desk.create(self.preview["token"], ["main.py"])["id"]

    def test_two_projects_can_stay_open_with_independent_files(self):
        self.assertNotIn(".env", [v["path"] for v in self.preview["files"]])
        self.assertEqual(os.listdir(self.peer), ["main.py"])
        desk.DB.execute("UPDATE sessions SET phase='running' WHERE id=?", (self.sid,))
        other = Path(self.temp.name) / "other" / self.root.name
        other.mkdir(parents=True)
        (other / "main.py").write_text("second project")
        pick = desk.dispatch("preview", {"path": str(other)})
        sid = desk.dispatch("create", {"token": pick["token"], "files": ["main.py"]})["id"]
        rows = desk.sessions()
        self.assertEqual({(r["path"], r["number"], r["status"]) for r in rows}, {
            (str(self.root.resolve()), 1, "open"), (str(other.resolve()), 1, "open"),
        })
        for chat, root in [(sid, other), (self.sid, self.root)]:
            view = desk.dispatch("view", {"id": chat, "opened": True})
            self.assertEqual(view["path"], str(root.resolve()))

        (self.peers[sid] / "main.py").write_text("second project edited")
        desk.dispatch("snapshot", {"id": sid})
        desk.dispatch("apply", {"id": sid, "rev": desk.session(sid)["review"], "files": {"main.py": None}})
        desk.dispatch("finish", {"id": sid})
        self.assertEqual((other / "main.py").read_text(), "second project edited")
        self.assertEqual((self.root / "main.py").read_text(), lines())
        self.assertEqual(desk.session(sid)["status"], "closed")
        first = desk.session(self.sid)
        self.assertEqual((first["status"], first["phase"]), ("open", "running"))

    def test_new_chat_while_first_is_running(self):
        source = desk.session(self.sid)
        desk.DB.execute("UPDATE sessions SET phase='running',release='legacy' WHERE id=?", (self.sid,))
        desk.DB.execute("INSERT INTO events VALUES(?,1,'user',?,1)", (self.sid, desk.dump({"text": "Первая задача"})))
        (self.peer / "main.py").write_text("first chat only")
        (self.root / "main.py").write_text("latest Mac version")
        with patch.object(desk.provision, "profile", side_effect=AssertionError("use the source server")):
            sid = desk.dispatch("new-chat", {"id": self.sid})["id"]
        second = desk.session(sid)
        self.assertNotEqual(sid, self.sid)
        self.assertEqual((second["root"], second["release"]), (source["root"], desk.REMOTE))
        self.assertEqual((desk.session(self.sid)["phase"], second["phase"]), ("running", "ready"))
        self.assertEqual(desk.dispatch("view", {"id": sid})["events"], [])
        self.assertEqual([(s["number"], s["title"]) for s in desk.sessions()], [(2, ""), (1, "Первая задача")])
        self.assertEqual(os.listdir(self.peers[sid]), ["main.py"])
        self.assertEqual((self.peers[sid] / "main.py").read_text(), "latest Mac version")
        self.assertEqual((self.peer / "main.py").read_text(), "first chat only")
        desk.dispatch("finish", {"id": sid})
        self.assertEqual(desk.session(self.sid)["status"], "open")

    def test_agent_choice_survives_without_sending_and_is_inherited(self):
        self.addCleanup((desk.DATA / "default-agent.json").unlink, missing_ok=True)
        desk.dispatch("select-agent", {"id": self.sid, "agent": "agy"})
        child = desk.dispatch("new-chat", {"id": self.sid})["id"]
        desk.dispatch("select-agent", {"id": child, "agent": "claude"})
        sibling = desk.dispatch("new-chat", {"id": self.sid})["id"]
        agents = {s["id"]: s["agent"] for s in desk.sessions()}
        self.assertEqual(agents, {self.sid: "agy", child: "claude", sibling: "agy"})
        self.assertEqual(desk.dispatch("view", {"id": self.sid})["events"], [])
        self.assertEqual(desk.default_agent(), "claude")
        with self.assertRaisesRegex(ValueError, "Неизвестный агент"):
            desk.dispatch("select-agent", {"id": child, "agent": "unknown"})

    def test_old_chat_recovers_last_agent_or_offline_choice(self):
        (desk.sf(desk.session(self.sid)) / "agent.json").unlink()
        for seq, agent in [(1, "claude"), (2, "agy")]:
            desk.DB.execute("INSERT INTO events VALUES(?,?,'user',?,1)",
                            (self.sid, seq, desk.dump({"text": "test", "agent": agent})))
        self.assertEqual(desk.sessions()[0]["agent"], "agy")
        with patch.object(desk, "remote", side_effect=ValueError("offline")):
            desk.dispatch("send", {"id": self.sid, "messageId": uuid.uuid4().hex, "agent": "claude", "text": "test"})
        self.assertEqual(desk.sessions()[0]["agent"], "claude")

    def test_chat_upload_retry_and_conflicting_edits(self):
        with patch.object(desk, "remote", side_effect=ValueError("SSH недоступен")):
            created = desk.dispatch("new-chat", {"id": self.sid})
        sid = created["id"]
        self.assertIn("warning", created)
        self.assertEqual(desk.session(sid)["status"], "upload")
        desk.dispatch("retry", {"id": sid})
        for chat, text in [(self.sid, "first edit"), (sid, "second edit")]:
            (self.peers[chat] / "main.py").write_text(text)
            desk.dispatch("snapshot", {"id": chat})
        def accept_file(chat):
            desk.dispatch("apply", {"id": chat, "rev": desk.session(chat)["review"], "files": {"main.py": None}})
        accept_file(self.sid)
        with self.assertRaisesRegex(ValueError, "Конфликт"):
            accept_file(sid)
        self.assertEqual((self.root / "main.py").read_text(), "first edit")

    def test_browser_downloads_use_desktop_owner_and_existing_ssh(self):
        profile = desk.provision.endpoint("desktop.example", 2222, "ubuntu")
        with patch.object(desk.provision, "profile", return_value=profile):
            command = desk.browser_transport()
        self.assertEqual(command[-5:-1], ["-l", desk.provision.VIEW, "--", "desktop.example"])
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("ClearAllForwardings=yes", command)
        with patch.object(desk.provision, "profile", return_value=None), patch.object(Path, "is_file", return_value=True):
            self.assertEqual(desk.browser_transport()[:-1], desk.master)

    def test_sidebar_title_from_first_user_message(self):
        self.assertEqual(desk.sessions()[0]["title"], "")
        for seq, (kind, text) in enumerate((
            ("notice", "Сеанс открыт"),
            ("user", "  Поиск заметок\nПодробности задачи"),
            ("user", "Следующая задача"),
        ), 1):
            desk.DB.execute("INSERT INTO events VALUES(?,?,?,?,?)",
                            (self.sid, seq, kind, desk.dump({"text": text}), seq))
        summary = desk.sessions()[0]
        self.assertEqual(summary["name"], self.root.name)
        self.assertEqual(summary["title"], "Поиск заметок")

    def test_review_hunks_and_conflict(self):
        (self.peer / "main.py").write_text(lines(800, 900))
        (self.peer / "new.txt").write_text("new\n")
        (self.peer / "own.txt").write_text("changed on VPS")
        s = desk.session(self.sid)
        v = desk.snapshot(s)
        s = desk.session(self.sid)
        self.assertEqual((self.root / "main.py").read_text(), lines())
        self.assertEqual({f["path"]: f["status"] for f in v["files"]}["own.txt"], "conflict")
        self.assertEqual(len(desk.detail(s, "main.py")["hunks"]), 2)
        with self.assertRaisesRegex(ValueError, "Конфликт"):
            desk.accept(s, v["rev"], {"new.txt": None, "own.txt": None})
        self.assertFalse((self.root / "new.txt").exists())
        desk.accept(s, v["rev"], {"main.py": [0]})
        self.assertEqual((self.root / "main.py").read_text(), lines(800, 24))
        desk.accept(s, v["rev"], {"main.py": [1], "new.txt": None})
        self.assertEqual((self.root / "main.py").read_text(), lines(800, 900))
        self.assertEqual((self.root / "own.txt").read_text(), "only on this Mac")
        (self.root / "new.txt").write_text("local edit")
        self.assertEqual(
            next(f for f in desk.changes(s)["files"] if f["path"] == "new.txt")["status"], "conflict"
        )

    def test_review_with_disconnected_disk_and_explicit_discard(self):
        (self.peer / "main.py").write_text(lines(20, 30))
        desk.snapshot(desk.session(self.sid))
        self.root.rename(self.root.with_name("relocated"))
        s = desk.session(self.sid)
        v = desk.changes(s)
        self.assertFalse(v["rootAvailable"])
        self.assertEqual(v["files"][0]["status"], "conflict")
        self.assertEqual(len(desk.detail(s, "main.py")["hunks"]), 2)
        with patch.object(desk, "snapshot", side_effect=AssertionError):
            desk.dispatch("discard", {"id": self.sid})
        self.assertEqual(desk.session(self.sid)["status"], "closed")

    def test_offline_outbox_and_missing_remote(self):
        mid = uuid.uuid4().hex
        payload = {"id": self.sid, "agent": "agy", "text": "fixture", "messageId": mid}
        with patch.object(desk, "remote", side_effect=ValueError("SSH недоступен")):
            self.assertTrue(desk.dispatch("send", payload)["queued"])
            self.assertTrue(desk.dispatch("send", payload)["queued"])
        self.assertEqual(desk.DB.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        desk.dispatch("tick", {"id": self.sid})
        self.assertEqual(desk.DB.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        desk.snapshot(desk.session(self.sid))
        with patch.object(
            desk, "remote", side_effect=ValueError("Сеанс на VPS отсутствует. Возможно, VPS перезапускался.")
        ):
            self.assertEqual(desk.dispatch("tick", {"id": self.sid})["status"], "missing")
            self.assertEqual(desk.dispatch("changes", {"id": self.sid})["files"], [])
            desk.dispatch("finish", {"id": self.sid})
        self.assertEqual(desk.session(self.sid)["status"], "closed")

    def test_mac_log_grant_and_revoke(self):
        p = {"id": self.sid, "service": "test-fixture", "tool": "loki_tail_logs"}
        desk.dispatch("grant", p)
        s = desk.session(self.sid)
        q = {"id": uuid.uuid4().hex, "at": int(time.time()), "service": "", "minutes": 2, "lines": 1}
        with patch.object(broker, "mcp", return_value="cleaned fixture") as read:
            desk.process_logs(s, q)
            desk.process_logs(s, q)
            read.assert_called_once_with(
                "loki_tail_logs", {"service": "test-fixture", "since": "2m", "lines": 1}
            )
            self.assertEqual(self.sent[-1]["value"]["text"], "cleaned fixture")
            desk.dispatch("revoke", p)
            desk.process_logs(s, dict(q, id=uuid.uuid4().hex))
            self.assertEqual(self.sent[-1]["value"]["status"], "denied")
            self.assertEqual(read.call_count, 1)
        self.assertNotIn("cleaned fixture", str(desk.view(desk.session(self.sid))["audit"]))

    def test_stale_log_response_not_forwarded_after_regrant(self):
        p = {"id": self.sid, "service": "test-fixture", "tool": "tail_logs"}
        desk.dispatch("grant", p)
        s = desk.session(self.sid)
        q = {"id": uuid.uuid4().hex, "at": int(time.time()), "service": "", "minutes": 2, "lines": 1}
        with (
            patch.object(desk, "remote", side_effect=ValueError("offline")),
            patch.object(broker, "mcp", return_value="fixture"),
        ):
            with self.assertRaises(ValueError):
                desk.process_logs(s, q)
        desk.dispatch("revoke", p)
        desk.dispatch("grant", dict(p, service="other"))
        desk.process_logs(s, q)
        self.assertEqual(self.sent[-1]["value"]["status"], "denied")

    def test_selected_model_survives_offline_retry(self):
        mid = uuid.uuid4().hex
        message = {"id": self.sid, "messageId": mid, "text": "fixture", "agent": "agy", "model": "model-a"}
        with patch.object(desk, "remote", side_effect=ValueError("SSH недоступен")):
            self.assertTrue(desk.dispatch("send", message)["queued"])
            desk.dispatch("send", dict(message, model="model-b"))
        with patch.object(desk, "remote", return_value={}) as transport:
            desk.dispatch("tick", {"id": self.sid})
        op, _, data = transport.call_args_list[0].args
        self.assertEqual((op, data["id"], data["model"]), ("send-model", mid, "model-a"))


class BoundaryTests(unittest.TestCase):
    def test_remote_queue_binds_model_to_turn(self):
        c = memory_db()
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE turns(id TEXT PRIMARY KEY,agent TEXT,prompt TEXT,state TEXT)")
        data = {"id": uuid.uuid4().hex, "agent": "claude", "text": "test", "model": "model-a"}
        with patch.object(remote, "db", return_value=c), patch.object(remote, "alive", return_value=True):
            remote.rpc("send-model", Path("."), data)
            remote.rpc("send-model", Path("."), dict(data, model="model-b"))
        row = c.execute("SELECT * FROM turns").fetchone()
        with patch.object(providers, "claude") as adapter:
            providers.run_turn(Path("."), c, row)
        self.assertEqual(adapter.call_args.args[-1], "model-a")

    def test_claude_catalog_and_resumed_model(self):
        c = memory_db()
        remote.put(c, "claudeSession", "previous")
        row = {"id": "turn", "prompt": "test"}
        channel = Mock()
        def replies():
            return iter([
                {"type": "control_response", "response": {"subtype": "success", "request_id": "request",
                 "response": {"models": [{"value": "opus", "displayName": "Opus"}]}}},
                {"type": "result", "subtype": "success", "result": "ok", "session_id": "previous"},
            ])
        with patch.object(providers, "Channel", return_value=channel) as start, patch.object(providers.uuid, "uuid4", return_value=Mock(hex="request")):
            channel.recv.side_effect = replies()
            self.assertEqual(providers.claude(Path("."), c, row, catalog=True), [{"id": "opus", "name": "Opus"}])
            self.assertEqual(channel.send.call_count, 1)
            channel.recv.side_effect = replies()
            providers.claude(Path("."), c, row, model="opus")
            args = start.call_args.args[0]
            self.assertEqual(args[args.index("--model") + 1], "opus")
            self.assertEqual(args[args.index("--resume") + 1], "previous")
            channel.reset_mock()
            channel.recv.side_effect = replies()
            with self.assertRaisesRegex(ValueError, "недоступна"):
                providers.claude(Path("."), c, row, model="removed")
            self.assertEqual(channel.send.call_count, 1)

    def test_acp_catalog_and_resumed_model(self):
        c = memory_db()
        row = {"id": "turn", "prompt": "test"}
        channel = Mock()
        caps = {"id": 1, "result": {"agentCapabilities": {"loadSession": True}}}
        config = {"id": "picker", "type": "select", "category": "model", "currentValue": "one",
                  "options": [{"group": "g", "options": [{"value": "two", "name": "Second"}]}]}
        state = {"sessionId": "previous", "configOptions": [config]}
        with patch.object(providers, "Channel", return_value=channel):
            channel.recv.side_effect = [caps, {"id": 2, "result": state}]
            self.assertEqual(providers.antigravity(Path("."), c, row, catalog=True), [{"id": "two", "name": "Second"}])
            self.assertEqual([x.args[0]["method"] for x in channel.send.call_args_list], ["initialize", "session/new"])
            channel.reset_mock()
            channel.recv.side_effect = [caps, {"id": 2, "result": state},
                {"id": 3, "result": {"configOptions": [dict(config, currentValue="two")]}}, {"id": 4, "result": {}}]
            providers.antigravity(Path("."), c, row, model="two")
            sent = [x.args[0] for x in channel.send.call_args_list]
            self.assertEqual([x["method"] for x in sent], ["initialize", "session/load", "session/set_config_option", "session/prompt"])
            self.assertEqual(sent[2]["params"], {"sessionId": "previous", "configId": "picker", "value": "two"})
            channel.reset_mock()
            channel.recv.side_effect = [caps, {"id": 2, "result": state}]
            with self.assertRaisesRegex(ValueError, "недоступна"):
                providers.antigravity(Path("."), c, row, model="removed")
            self.assertEqual(channel.send.call_count, 2)

    def test_paths_links_credentials_and_executable(self):
        for name in (
            "/absolute",
            "a/../outside",
            ".git/config",
            "x/.env.dev",
            "a/.ssh/config",
            "x/\n",
            "a\\b",
            "x/..",
            "id_ed25519",
            "x/private.pem",
        ):
            self.assertFalse(fileset.valid(name), name)
        with self.assertRaises(ValueError):
            fileset.collisions(["A/b", "a/b"])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "p"
            root.mkdir()
            (root / "ok").write_text("safe")
            (root / "ok").chmod(0o700)
            (root / "link").symlink_to(root / "ok")
            self.assertNotIn("link", [a["path"] for a in fileset.inventory(root)])
            with self.assertRaises(ValueError):
                fileset.read_file(root, "link")
            z = Path(d) / "fixture.zip"
            fileset.pack(root, ["ok"], z)
            self.assertTrue(fileset.inspect_archive(z)["ok"][1])
            (root / "fixture.txt").write_text("-----BEGIN " + "PRIVATE KEY-----\nplaceholder only")
            with self.assertRaises(ValueError):
                fileset.pack(root, ["fixture.txt"], z)
            with zipfile.ZipFile(z, "w") as a:
                a.writestr("../outside", "fixture")
            with self.assertRaises(ValueError):
                fileset.inspect_archive(z, root)

    def test_git_includes_only_eligible_new_files(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            fileset.git(p, "init", "-q", "--template=")
            for name in ("tracked", "fresh", "ignored"):
                (p / name).write_text("fixture")
            (p / ".gitignore").write_text("ignored\n")
            fileset.git(p, "add", "tracked")
            found = {x["path"]: x["selected"] for x in fileset.inventory(p)}
            self.assertTrue(found["tracked"])
            self.assertFalse(found["fresh"])
            self.assertNotIn("ignored", found)

    def test_log_budget_and_payload_shape(self):
        now = 100
        g = dict(
            active=True,
            start=95,
            end=200,
            service="demo",
            minutes=15,
            calls=0,
            lines=0,
            bytes=0,
            tool="tail_logs",
        )
        q = dict(id="id", service="", minutes=1, lines=10, at=now)
        self.assertIsNone(broker.allowed(g, q, now))
        for bad in [
            dict(q, service="other"),
            dict(q, cmd="arbitrary"),
            dict(q, minutes=16),
            dict(q, at=80),
            dict(q, lines=True),
            dict(q, lines=51),
        ]:
            self.assertIsNotNone(broker.allowed(g, bad, now))
        for change in (dict(end=now), dict(calls=10), dict(bytes=96000), dict(lines=291)):
            self.assertIsNotNone(broker.allowed(dict(g, **change), q, now))
        result = broker.result_for(g, q, lambda tool, args: "ё" * 8000)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["text"].encode()), 12000)

    def test_permission_and_stream_protocols(self):
        row = {"id": uuid.uuid4().hex, "agent": "claude", "prompt": "synthetic"}
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            c = memory_db()
            calls = []

            class FakeClaude:
                def __init__(self, *args):
                    pass

                def send(self, m):
                    calls.append(m)

                def recv(self):
                    if len(calls) == 1:
                        return {
                            "type": "control_response",
                            "response": {"subtype": "success", "request_id": calls[0]["request_id"]},
                        }
                    if len(calls) == 2:
                        return {
                            "type": "control_request",
                            "request_id": "r",
                            "request": {
                                "subtype": "can_use_tool",
                                "tool_name": "mcp__vpsdesk_project_logs__read_logs",
                                "input": {},
                            },
                        }
                    return {
                        "type": "result",
                        "subtype": "success",
                        "result": "mock Claude response",
                        "session_id": "fixture-session",
                    }

                def close(self):
                    pass

            with (
                patch.object(providers, "Channel", FakeClaude),
                patch.object(providers, "permit", side_effect=AssertionError),
            ):
                providers.claude(path, c, row)
            self.assertEqual(calls[-1]["response"]["response"]["behavior"], "allow")
            self.assertEqual(remote.get(c, "claudeSession"), "fixture-session")
            rsp = []
            stream = [
                {"id": 1, "result": {"agentCapabilities": {"loadSession": True}}},
                {"id": 2, "result": {"sessionId": "fixture-agy"}},
                {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "mock agy"},
                        }
                    },
                },
                {
                    "id": 98,
                    "method": "session/request_permission",
                    "params": {
                        "toolCall": {"title": "fixture command"},
                        "options": [{"optionId": "deny_once", "kind": "reject_once"}],
                    },
                },
                {"id": 3, "result": {"stopReason": "end_turn"}},
            ]

            class FakeAgy:
                def __init__(self, *args):
                    pass

                def send(self, m):
                    rsp.append(m)

                def recv(self):
                    return stream.pop(0)

                def close(self):
                    pass

            with (
                patch.object(providers, "Channel", FakeAgy),
                patch.object(providers, "permit", return_value=False),
            ):
                providers.antigravity(path, c, dict(row, agent="agy"))
            self.assertEqual(rsp[-1]["result"]["outcome"]["optionId"], "deny_once")
            self.assertEqual(remote.get(c, "agySession"), "fixture-agy")
            self.assertEqual(c.execute("SELECT count(*) FROM events WHERE kind='delta'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
