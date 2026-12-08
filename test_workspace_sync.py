"""Linked-project lifecycle, bridging and interrupted transfers with isolated local peers."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

private = tempfile.TemporaryDirectory()
os.environ["VPSDESK_DATA"] = str(Path(private.name) / "state")
import desk
import fileset
import remote
import terminal_session
import workspace_sync


class LinkedProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / "guest"
        self.root = base / "mac"
        self.home.mkdir()
        self.root.mkdir()
        self.repo = self.home / "projects/WB"
        self.sessions = base / "tmpfs"
        self.name = "src/demo.py"
        self.local = self.root / self.name
        self.local.parent.mkdir()
        self.local.write_text("original\n")
        self.target = self.repo / self.name
        self.lose_reply = False
        for mock in (patch.object(Path, "home", return_value=self.home), patch.object(remote, "BASE", self.sessions),
                     patch.object(remote, "spawn"), patch.object(desk, "remote", side_effect=self.transport)):
            mock.start()
            self.addCleanup(mock.stop)

    def transport(self, op, s=None, data=None, upload=None, download=None):
        task = remote.task(s["id"])
        if upload:
            with patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(Path(upload).read_bytes()))):
                if op in ("create-linked", "create"):
                    return remote.create(task, linked=op == "create-linked")
                if op in ("sync-files", "sync-session-files"):
                    out = io.StringIO()
                    with patch.object(sys, "stdout", out), patch.object(sys, "argv", ["remote.py", op, s["id"]]):
                        remote.main()
                    if self.lose_reply:
                        self.lose_reply = False
                        raise ValueError("fixture lost reply")
                    return json.loads(out.getvalue())
        if op in ("workspace-binding", "delete-linked", "delete-session", "close"):
            out = io.StringIO()
            stream = SimpleNamespace(buffer=io.BytesIO(json.dumps(data or {}).encode()))
            with patch.object(sys, "stdin", stream), patch.object(sys, "stdout", out), \
                    patch.object(sys, "argv", ["remote.py", op, s["id"]]):
                remote.main()
            return json.loads(out.getvalue())
        if op == "export":
            with open(download, "wb") as target, patch.object(sys, "stdout", SimpleNamespace(buffer=target)):
                remote.export(task)
            return {}
        if op == "poll":
            return {"phase": "terminal", "events": []}
        raise AssertionError(op)

    def connect(self):
        pick = desk.preview(self.root)
        result = desk.dispatch("create", {"token": pick["token"], "files": [self.name], "workspace": "projects/WB"})
        self.assertNotIn("warning", result)
        self.sid = result["id"]
        return remote.task(self.sid)

    def tick(self):
        return desk.dispatch("tick", {"id": self.sid})["workspace"]

    def remove(self, folders):
        plan = desk.dispatch("project-removal", {"id": self.sid})
        return desk.dispatch("delete-project", {"id": self.sid, "plan": plan, "deleteFolders": folders})

    def test_delete_project_removes_all_chats_and_preserves_mac_and_other_project(self):
        first = self.connect()
        second = desk.new_chat(desk.session(self.sid))["id"]
        other = self.home / "other-mac-project"
        other.mkdir()
        (other / "index.py").write_text("keep")
        keep = desk.create(desk.preview(other)["token"], ["index.py"])["id"]
        desk.provision.save(desk.DATA / "last-chat.json", second)
        self.remove(True)
        self.assertFalse(self.repo.exists())
        for sid in (first.name, second):
            self.assertFalse((desk.DATA / sid).exists())
            self.assertFalse(remote.task(sid).exists())
            self.assertFalse(desk.DB.execute("SELECT id FROM sessions WHERE id=?", (sid,)).fetchone())
        self.assertTrue(remote.task(keep).exists())
        self.assertTrue((desk.DATA / keep).exists())
        self.assertTrue(self.local.is_file())
        self.assertIsNone(desk.provision.read(desk.DATA / "last-chat.json"))

    def test_delete_project_declined_folder_and_retry_after_failed_close(self):
        task = self.connect()
        stale = desk.project_removal(desk.session(self.sid))
        desk.new_chat(desk.session(self.sid))
        with self.assertRaisesRegex(ValueError, "изменился"):
            desk.dispatch("delete-project", {"id": self.sid, "plan": stale, "deleteFolders": True})
        with patch.object(terminal_session, "stop_cli", side_effect=ValueError("CLI занят")):
            with self.assertRaisesRegex(ValueError, "CLI"):
                self.remove(False)
        self.assertTrue(task.exists())
        self.assertTrue(desk.session(self.sid))
        self.remove(False)
        self.assertFalse(task.exists())
        self.assertTrue(self.target.exists())

    @unittest.skipUnless(shutil.which("tmux"), "requires a local tmux executable")
    def test_delete_closes_only_project_terminals(self):
        import subprocess
        import time
        tmux = shutil.which("tmux")
        # AF_UNIX sockets need a short path on macOS.
        with tempfile.TemporaryDirectory(dir="/tmp") as tasks, \
                patch.object(remote, "BASE", Path(tasks)), patch.object(terminal_session, "TMUX", tmux):
            self.sid = desk.create(desk.preview(self.root)["token"], [self.name])["id"]
            first = remote.task(self.sid)
            second = remote.task(desk.new_chat(desk.session(self.sid))["id"])
            other = self.home / "other-project"
            other.mkdir()
            (other / "index.py").write_text("keep")
            keep = remote.task(desk.create(desk.preview(other)["token"], ["index.py"])["id"])
            sockets = [terminal_session.command(p) for p in (first, second, keep)]
            try:
                for command in sockets:
                    subprocess.run(command + ["-f", "/dev/null", "new-session", "-d", "-s", "cli", "sleep 120"], check=True)
                self.assertTrue(all(terminal_session.active(p) for p in (first, second, keep)))
                pids = [int(subprocess.check_output(cmd + ["display-message", "-p", "#{pid}"])) for cmd in sockets]
                with self.assertRaisesRegex(ValueError, "CLI"):
                    desk.dispatch("discard", {"id": self.sid})
                self.remove(False)
                self.assertFalse(first.exists())
                self.assertFalse(second.exists())
                self.assertTrue(terminal_session.active(keep))
                for pid in pids[:2]:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(.05)
                    else:
                        self.fail("Deleted project still has a live tmux process")
            finally:
                for command in sockets:
                    subprocess.run(command + ["kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_project_deletion_stops_running_and_waiting_agents(self):
        import providers
        import threading
        import time

        self.sid = desk.create(desk.preview(self.root)["token"], [self.name])["id"]
        waiting = remote.task(self.sid)
        working = remote.task(desk.new_chat(desk.session(self.sid))["id"])
        queued = remote.task(desk.new_chat(desk.session(self.sid))["id"])
        other = self.home / "other-project"
        other.mkdir()
        (other / "index.py").write_text("keep")
        keep = remote.task(desk.create(desk.preview(other)["token"], ["index.py"])["id"])

        # Use the real workers and provider protocols with local stdin/stdout fixtures.
        cli = self.home / "fixture-cli"
        cli.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
first = json.loads(sys.stdin.readline())
Path("fixture.pid").write_text(str(os.getpid()))
if first.get("type") == "control_request":
    print(json.dumps({"type":"control_request", "request_id":"fixture", "request":{
        "subtype":"can_use_tool", "tool_name":"fixture", "input":{}}}), flush=True)
for line in sys.stdin:
    pass
""")
        cli.chmod(0o700)
        workers = []
        pids = []
        with patch.object(providers, "official", return_value=str(cli)):
            try:
                for folder, agent in ((waiting, "claude"), (working, "agy"), (keep, "agy"), (queued, "claude")):
                    remote.rpc("send", folder, {"id": "1"*32, "agent": agent, "text": "fixture"})
                    if folder != queued:
                        thread = threading.Thread(target=remote.serve, args=(folder,), daemon=True)
                        thread.start()
                        workers.append((folder, thread))
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    with remote.db(waiting) as c:
                        permitted = remote.get(c, "phase") == "permission"
                    if permitted and all((p / "project/fixture.pid").is_file() for p, _ in workers):
                        break
                    time.sleep(.05)
                self.assertTrue(permitted)
                pids = [int((p / "project/fixture.pid").read_text()) for p, _ in workers]
                with self.assertRaisesRegex(ValueError, "останови агента"):
                    desk.dispatch("discard", {"id": self.sid})
                self.remove(False)
                for folder in (waiting, working, queued):
                    self.assertFalse(folder.exists())
                for pid in pids[:2]:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                os.kill(pids[2], 0)
                with remote.db(keep) as c:
                    self.assertEqual(remote.get(c, "phase"), "running")
            finally:
                for folder, thread in workers:
                    if folder.exists():
                        with remote.db(folder) as c:
                            remote.put(c, "close", True)
                    thread.join(6)
                    self.assertFalse(thread.is_alive())

    def test_delete_tries_other_chats_and_drops_local_queue_when_ssh_fails(self):
        self.sid = desk.create(desk.preview(self.root)["token"], [self.name])["id"]
        second = desk.new_chat(desk.session(self.sid))["id"]
        first, reachable = sorted((self.sid, second))
        for sid in (first, reachable):
            desk.DB.execute("INSERT INTO outbox VALUES(?,?,?)", (sid, "fixture", "{}"))
        def unavailable(op, chat, *args, **kwargs):
            if op == "delete-session" and chat["id"] == first:
                raise ValueError("fixture offline")
            return self.transport(op, chat, *args, **kwargs)
        with patch.object(desk, "remote", side_effect=unavailable):
            with self.assertRaisesRegex(ValueError, "fixture offline"):
                self.remove(False)
        self.assertTrue(remote.task(first).exists())
        self.assertFalse(remote.task(reachable).exists())
        self.assertFalse(desk.DB.execute("SELECT 1 FROM outbox WHERE sid IN (?,?)", (first, reachable)).fetchone())
        self.remove(False)
        self.assertFalse(remote.task(first).exists())

    def test_delete_closed_legacy_folder_checks_identity_and_other_bindings(self):
        task = self.connect()
        statefile = desk.DATA / self.sid / "workspace.json"
        state = desk.provision.read(statefile)
        state.pop("binding")
        desk.provision.save(statefile, state)
        desk.dispatch("discard", {"id": self.sid})
        self.assertFalse(task.exists())
        self.assertTrue(desk.provision.read(statefile)["binding"])
        self.repo.rename(self.repo.with_name("old-WB"))
        self.repo.mkdir()
        sentinel = self.repo / "keep"
        sentinel.write_text("replacement checkout")
        with self.assertRaisesRegex(ValueError, "заменили"):
            self.remove(True)
        self.assertTrue(sentinel.exists())
        self.remove(False)
        self.assertTrue(sentinel.exists())

    def test_delete_linked_folder_blocks_shared_ancestor_and_retries_staged_removal(self):
        task = self.connect()
        inner = self.repo / "child"
        inner.mkdir()
        other = self.sessions / ("a" * 32)
        other.mkdir()
        desk.provision.save(other / "workspace.json", ["projects/WB/child", inner.stat().st_dev, inner.stat().st_ino])
        with self.assertRaisesRegex(ValueError, "другим сеансом"):
            self.remove(True)
        self.assertTrue(self.repo.exists())
        (other / "workspace.json").unlink()
        staging = self.repo.with_name(".vpsdesk-remove-" + task.name)
        self.repo.rename(staging)  # Simulate an interrupted deletion.
        self.remove(True)
        self.assertFalse(staging.exists())

    def test_enable_in_existing_chat_with_older_cli_and_saved_review(self):
        picked = desk.preview(self.root)
        self.sid = desk.create(picked["token"], [self.name])["id"]
        task = remote.task(self.sid)
        project = task / "project"
        target = project / self.name
        # The old agent created a new file, and the user already has a cached comparison.
        added = "agent.txt"
        (project / added).write_text("agent only")
        old_review = desk.snapshot(desk.session(self.sid))
        release = ".local/share/vps-desk/1.0-fixture/remote.py"
        desk.DB.execute("UPDATE sessions SET release=?,phase='terminal' WHERE id=?", (release, self.sid))
        with remote.db(task) as c:
            remote.put(c, "terminalInstance", "3" * 32)
        self.local.write_text("first local edit\n")
        self.assertIsNone(self.tick())
        self.assertEqual(target.read_text(), "original\n")
        desk.remote.reset_mock()
        result = desk.dispatch("sync-toggle", {"id": self.sid, "enabled": True})
        self.assertTrue(result["workspace"]["enabled"])
        self.assertEqual(desk.changes(desk.session(self.sid)), old_review)
        desk.accept(desk.session(self.sid), old_review["rev"], {added: None})
        (self.root / added).write_text("private local edit")
        self.assertFalse(self.tick().get("error"))
        self.assertEqual(target.read_text(), "first local edit\n")
        self.assertEqual((project / added).read_text(), "agent only")
        self.assertEqual([call.args[0] for call in desk.remote.call_args_list], ["sync-session-files", "poll"])
        self.assertEqual(desk.session(self.sid)["release"], release)
        self.assertFalse((task / "workspace.json").exists())
        with remote.db(task) as c:
            self.assertEqual(remote.get(c, "terminalInstance"), "3" * 32)
        self.local.write_text("another local edit")
        target.write_text("concurrent agent edit")
        self.assertEqual(self.tick()["problems"][self.name], "conflict")
        self.assertEqual(target.read_text(), "concurrent agent edit")
        self.assertEqual(self.local.read_text(), "another local edit")
        review = desk.snapshot(desk.session(self.sid))
        self.assertEqual(next(f for f in review["files"] if f["path"] == self.name)["status"], "conflict")
        self.assertIn("-first local edit", desk.detail(desk.session(self.sid), self.name)["hunks"][0]["lines"])

    def test_edit_snapshot_accept_pause_and_resume(self):
        task = self.connect()
        self.assertEqual(workspace_sync.project(task), self.repo)
        self.assertTrue((self.repo / ".git").is_dir())
        self.local.write_text("edited on Mac\n")
        self.assertFalse(self.tick().get("error"))
        self.assertEqual(self.target.read_text(), self.local.read_text())
        self.assertEqual(desk.snapshot(desk.session(self.sid))["files"], [])
        (self.repo / "private-to-vps.txt").write_text("outside selection")
        self.target.write_text("edited by agent\n")
        review = desk.snapshot(desk.session(self.sid))
        self.assertEqual([(f["path"], f["status"]) for f in review["files"]], [(self.name, "available")])
        detail = desk.detail(desk.session(self.sid), self.name)
        self.assertIn("-edited on Mac", detail["hunks"][0]["lines"])
        desk.accept(desk.session(self.sid), review["rev"], {self.name: None})
        self.assertEqual(self.local.read_text(), "edited by agent\n")
        desk.dispatch("sync-toggle", {"id": self.sid, "enabled": False})
        self.local.write_text("saved while paused\n")
        self.tick()
        self.assertEqual(self.target.read_text(), "edited by agent\n")
        desk.dispatch("sync-toggle", {"id": self.sid, "enabled": True})
        self.tick()
        self.assertEqual(self.target.read_text(), self.local.read_text())
        self.local.unlink()
        self.assertEqual(self.tick()["problems"][self.name], "missing")
        self.assertTrue(self.target.exists())

    def test_new_source_is_registered_across_retry_and_visible_in_reviews(self):
        omitted = self.root / "private.py"
        omitted.write_text("deliberately unchecked")
        self.connect()
        fileset.git(self.root, "init", "-q")
        (self.root / ".gitignore").write_text("ignore.py\n")
        for name in ("ignore.py", ".private.py", "export.csv"):
            (self.root / name).write_text("skip")
        new = self.root / "src/new.js"
        new.write_text("first save")
        self.lose_reply = True
        self.assertIn("lost reply", self.tick()["error"])
        new.write_text("second save")
        desk.SYNC_CACHE.clear()
        self.tick()
        self.assertFalse(self.tick()["problems"])
        self.assertEqual((self.repo / "src/new.js").read_text(), "second save")
        for name in ("private.py", "ignore.py", ".private.py", "export.csv"):
            self.assertFalse((self.repo / name).exists())
        self.assertFalse(desk.snapshot(desk.session(self.sid))["files"])
        (self.repo / "src/new.js").write_text("agent save")
        review = desk.snapshot(desk.session(self.sid))
        desk.accept(desk.session(self.sid), review["rev"], {"src/new.js": None})
        self.assertEqual(new.read_text(), "agent save")
        new.write_text("after acceptance")
        self.assertFalse(self.tick()["problems"])
        self.assertEqual((self.repo / "src/new.js").read_text(), "after acceptance")

    def test_legacy_scope_protects_existing_files_and_agent_edits(self):
        task = self.connect()
        (desk.sf(desk.session(self.sid)) / "sync-excluded.json").unlink()
        (self.root / "old.py").write_text("previously unchecked")
        self.tick()
        (self.root / "fresh.py").write_text("Mac")
        (self.repo / "fresh.py").write_text("VPS")
        (self.root / "sensitive.py").write_text("-----BEGIN " + "PRIVATE KEY-----")
        problems = self.tick()["problems"]
        self.assertEqual(problems, {"fresh.py": "conflict", "sensitive.py": "sensitive"})
        self.assertEqual((self.repo / "fresh.py").read_text(), "VPS")
        self.assertFalse((self.repo / "old.py").exists())
        with remote.db(task) as c:
            self.assertEqual(remote.get(c, "names"), [self.name])

    def test_existing_checkout_conflict_lost_ack_and_secret(self):
        self.target.parent.mkdir(parents=True)
        fileset.git(self.repo, "init", "-q", "--template=")
        self.target.write_text("remote version")
        self.connect()
        self.assertEqual(self.tick()["problems"][self.name], "conflict")
        self.assertEqual(self.target.read_text(), "remote version")
        self.local.write_text("remote version")
        self.assertFalse(self.tick()["problems"])
        self.local.write_text("first save")
        self.lose_reply = True
        self.assertIn("lost reply", self.tick()["error"])
        self.local.write_text("second save")
        self.tick()
        self.tick()
        self.assertEqual(self.target.read_text(), "second save")
        self.target.write_text("late remote edit")
        self.local.write_text("late local edit")
        self.assertEqual(self.tick()["problems"][self.name], "conflict")
        self.assertEqual(self.target.read_text(), "late remote edit")
        self.local.write_text("-----BEGIN " + "PRIVATE KEY-----\nfixture only")
        self.assertEqual(self.tick()["problems"][self.name], "sensitive")
        self.assertEqual(self.target.read_text(), "late remote edit")

    def test_editor_save_during_upload_is_preserved(self):
        self.connect()
        self.local.write_text("Mac save")
        exchange = workspace_sync.exchange
        def race(staged, target):
            if target == self.target and self.target.read_text() == "original\n":
                self.target.write_text("simultaneous agent save")
            return exchange(staged, target)
        with patch.object(workspace_sync, "exchange", side_effect=race):
            self.assertEqual(self.tick()["problems"][self.name], "conflict")
        self.assertEqual(self.target.read_text(), "simultaneous agent save")
        self.assertEqual(self.local.read_text(), "Mac save")

    def test_terminal_binding_survives_cleanup_and_refuses_substitution(self):
        task = self.connect()
        with patch.object(terminal_session, "project_servers", return_value={"sample": {}}):
            argv = terminal_session.interactive_command(task, "agy", "fixture", "1"*32, {"sample": ["read"]})
        self.assertEqual(argv, ["fixture"])
        bridge = self.repo / ".agents/mcp_config.json"
        self.assertTrue(bridge.is_symlink())
        second = desk.create(desk.preview(self.root)["token"], [self.name], "projects/WB")
        self.assertIn("уже подключена", second["warning"])
        workspace_sync.release_project(task)
        self.assertFalse(bridge.is_symlink())
        # This is the unlink performed when a session expires, not a deletion of the checkout.
        shutil.rmtree(task)
        self.assertTrue(self.target.is_file())
        desk.dispatch("retry", {"id": second["id"]})
        self.assertEqual(workspace_sync.project(remote.task(second["id"])), self.repo)
        self.repo.rename(self.repo.with_name("old-WB"))
        self.repo.symlink_to(self.repo.with_name("old-WB"), target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            workspace_sync.project(remote.task(second["id"]))

class LegacySyncTransportTests(unittest.TestCase):
    def test_only_the_sync_receiver_uses_a_new_release(self):
        legacy = ".local/share/vps-desk/older/remote.py"
        sid = "1" * 32
        # Stand-in for SSH returns its argv; no network or remote commands are executed.
        transport = [sys.executable, "-c", "import json,sys; print(json.dumps(sys.argv[1:]))"]
        with patch.object(desk, "remote_target", return_value=(transport, legacy, sid)), \
                patch.object(desk, "READY_RELEASES", {tuple(transport)}):
            self.assertEqual(desk.remote("sync-session-files")[-3:], [desk.REMOTE, "sync-session-files", sid])
            self.assertEqual(desk.remote("poll")[-3:], [legacy, "poll", sid])
