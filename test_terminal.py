"""Isolated terminal tests. A fixture CLI replaces both real provider accounts."""
import base64
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import remote
import terminal_session as terminal


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        (self.folder / "project").mkdir()
        c = sqlite3.connect(self.folder / "state.db")
        c.executescript("CREATE TABLE meta(k TEXT PRIMARY KEY,v TEXT);"
                        "CREATE TABLE turns(id TEXT PRIMARY KEY,agent TEXT,prompt TEXT,state TEXT);")
        c.close()

    def test_private_install_rejects_unexpected_packages_without_publishing(self):
        target = self.folder / "tools/tmux/tmux"
        plan = "Inst tmux (3.4)\nInst unrelated (1.0)\n"
        with patch.object(terminal, "TMUX", str(target)), patch.object(terminal, "PRIVATE_TMUX", target), \
                patch.object(terminal, "PRIVATE_TOOLS", target.parent.parent), \
                patch.object(subprocess, "check_output", return_value=plan), patch.object(subprocess, "run") as run:
            with self.assertRaises(SystemExit) as failure:
                terminal.ensure_tmux()
            self.assertEqual(failure.exception.code, 80)
            run.assert_not_called()
        self.assertFalse(target.exists())

    def test_sizes_and_agent_are_validated_before_start(self):
        for size in [(0, 40), (80, 999), (True, 20)]:
            with self.assertRaises(ValueError):
                terminal.dimensions(*size)
        with self.assertRaises(ValueError):
            terminal.prepare(self.folder, "sh", 80, 24)

    def test_busy_or_closing_project_cannot_launch(self):
        c = remote.db(self.folder)
        with patch.object(terminal, "TMUX", sys.executable):
            for state in ("queued", "running"):
                c.execute("INSERT OR REPLACE INTO turns VALUES('id','claude','test',?)", (state,))
                with self.assertRaises(SystemExit) as failure:
                    terminal.prepare(self.folder, "claude", 80, 24)
                self.assertEqual(failure.exception.code, 81)
            c.execute("DELETE FROM turns")
            remote.put(c, "close", True)
            with self.assertRaises(SystemExit):
                terminal.prepare(self.folder, "claude", 80, 24)
        c.close()

    @unittest.skipUnless(shutil.which("tmux"), "requires a local tmux executable")
    def test_truecolor_input_resize_detach_and_resume(self):
        tmux = shutil.which("tmux")
        socket = str(self.folder / "terminal.sock")
        self.addCleanup(lambda: subprocess.run([tmux, "-S", socket, "kill-server"],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        cli = self.folder / "fixture-cli"
        cli.write_text("#!" + sys.executable + "\n" + """import os
from pathlib import Path
def show():
    print('PROFILE=' + (Path.home() / 'fixture-theme').read_text() + ' ' + os.environ['COLORTERM'], flush=True)
print('\\x1b[38;2;13;123;211mREADY\\x1b[0m', flush=True)
show()
for line in __import__('sys').stdin:
    if line.strip() == 'exit': break
    size = os.get_terminal_size()
    Path('typed').write_text(line.strip() + ' ' + str(size.columns) + 'x' + str(size.lines))
    print('APPLIED', flush=True)
""")
        cli.chmod(0o700)
        (self.folder / "fixture-theme").write_text("violet")
        runner = ("import sys,pathlib,terminal_session as t;"
                  "folder=pathlib.Path(sys.argv.pop(1));t.TMUX=sys.argv.pop(1);"
                  "t.official=lambda a:str(folder/'fixture-cli');t.task=lambda s:folder;t.main()")

        def attach(agent):
            child = subprocess.Popen([sys.executable, "-B", "-c", runner, str(self.folder), tmux,
                                      "0"*32, agent, "80", "24"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env=dict(os.environ, HOME=str(self.folder), LC_ALL="en_US.UTF-8"))
            def close():
                child.stdin.close()
                if child.poll() is None:
                    try:
                        child.wait(3)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                child.stdout.close()
            self.addCleanup(close)
            return child

        def wait_output(child, marker):
            buf = bytearray()
            until = time.monotonic() + 8
            while marker not in buf and time.monotonic() < until:
                if select.select([child.stdout], [], [], 0.1)[0]:
                    data = os.read(child.stdout.fileno(), 8192)
                    if not data:
                        break
                    buf.extend(data)
            self.assertIn(marker, buf)
            return buf

        def send(child, frame):
            child.stdin.write(json.dumps(frame).encode() + b"\n")
            child.stdin.flush()

        def enter(child, text):
            send(child, {"input": base64.b64encode((text + "\r").encode()).decode()})

        first = attach("claude")
        output = wait_output(first, b"violet truecolor")
        self.assertIn(b"VPSDESK-CLI claude\n", output)
        self.assertIn(b"38;2;13;123;211", output)
        first.stdin.close()
        self.assertEqual(first.wait(4), 0)
        second = attach("agy")
        self.assertIn(b"VPSDESK-CLI claude\n", wait_output(second, b"violet truecolor"))
        with patch.object(terminal, "TMUX", tmux):
            with self.assertRaisesRegex(ValueError, "CLI"):
                remote.rpc("send", self.folder, {"id": "1"*32, "agent": "claude", "text": "wait"})
            with self.assertRaisesRegex(ValueError, "Сеанс CLI изменился"):
                remote.rpc("end-cli", self.folder, {"instance": "f"*32})
            self.assertTrue(terminal.active(self.folder))
        send(second, {"size": [94, 31]})
        until = time.monotonic() + 4
        while time.monotonic() < until:
            pane = subprocess.check_output([tmux, "-S", socket, "display", "-p", "#{pane_width}x#{pane_height}"])
            if pane.strip() == b"94x31":
                break
            time.sleep(0.05)
        enter(second, "Привет")
        wait_output(second, b"APPLIED")
        self.assertEqual((self.folder/"project"/"typed").read_text(), "Привет 94x31")
        con = remote.db(self.folder)
        instance = remote.get(con, "terminalInstance")
        con.close()
        with patch.object(terminal, "TMUX", tmux):
            remote.rpc("end-cli", self.folder, {"instance": instance})
        self.assertEqual(second.wait(4), 0)
        with patch.object(terminal, "TMUX", tmux):
            self.assertFalse(terminal.active(self.folder))


if __name__ == "__main__":
    unittest.main()
