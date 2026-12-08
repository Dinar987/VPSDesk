"""Offline checks for SSH trust, credential handling and recoverable setup state."""

import base64
import hashlib
import io
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import clipboard_key
import clipboard_setup
import provision
import provision_guest


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="VPS Desk check ")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.host = provision.endpoint("vps.example", 2222, "ubuntu")
        self.raw = b"fixture public key"
        self.key = base64.b64encode(self.raw).decode()

    def scan(self, key=None):
        out = "vps.example ssh-ed25519 " + (key or self.key) + "\n"
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=out)):
            return provision.scan(self.root, "vps.example", 2222, "ubuntu")

    def test_address_validation(self):
        self.assertEqual(provision.endpoint("2001:db8::1", "2200", "root")["port"], 2200)
        for host, port, user in [
            ("-oProxyCommand=foo", 22, "root"),
            ("ok", 22, "root@host"),
            ("ok", True, "root"),
            ("a..b", 22, "root"),
            ("a/b", 22, "root"),
            ("ok", 65536, "root"),
        ]:
            with self.subTest(host=host, port=port, user=user), self.assertRaises(ValueError):
                provision.endpoint(host, port, user)

    def test_fingerprint_pin_and_one_time_confirmation(self):
        challenge = self.scan()
        expected = "SHA256:" + base64.b64encode(hashlib.sha256(self.raw).digest()).decode().rstrip("=")
        self.assertEqual(challenge["fingerprint"], expected)
        with patch("subprocess.run") as launch:
            provision.begin(self.root, challenge["token"])
            self.assertEqual(launch.call_args.args[0][:3], ["/usr/bin/open", "-a", "Terminal"])
        self.assertEqual(provision.status(self.root)["state"], "queued")
        with self.assertRaises(ValueError):
            provision.begin(self.root, challenge["token"])
        with self.assertRaisesRegex(ValueError, "изменился"):
            self.scan(base64.b64encode(b"different fixture key").decode())
        self.assertIsNone(provision.profile(self.root))

    def test_setup_language_is_kept_for_terminal(self):
        for language, launcher_name, stage in [
            ("en", "Set up VPS.command", "SSH key on this Mac"),
            ("zh-Hans", "设置 VPS.command", "Mac 上的 SSH 密钥"),
        ]:
            with self.subTest(language=language), patch("subprocess.run") as launch:
                challenge = self.scan()
                provision.begin(self.root, challenge["token"], language)
                self.assertEqual(pathlib.Path(launch.call_args.args[0][-1]).name, launcher_name)
                request = provision.read(self.root / "setup-request.json")
                self.assertEqual(request["language"], language)
                self.assertEqual(provision.terminal_text(provision.STEPS[0], language), stage)
                (self.root / "setup-state.json").unlink()

    def test_localized_guest_messages_keep_dynamic_values(self):
        with patch.object(provision_guest, "LANGUAGE", "zh-Hans"):
            message = provision_guest.text("Неожиданная учётная запись: {value}")
            self.assertEqual(message.format(value="fixture_user"), "发现意外账户：fixture_user")

    def test_roles_and_spaces(self):
        args = provision.connection(self.root, self.host, provision.RUN)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("ForwardAgent=no", args)
        self.assertIn("ClearAllForwardings=yes", args)
        self.assertIn("BatchMode=yes", args)
        self.assertIn("PreferredAuthentications=publickey", args)
        self.assertIn('UserKnownHostsFile="' + str(provision.pinned(self.root, self.host)) + '"', args)
        self.assertEqual(args[-4:], ["-l", provision.RUN, "--", "vps.example"])
        initial = provision.connection(self.root, self.host, "ubuntu", interactive=True, initial=True)
        self.assertNotIn("BatchMode=yes", initial)
        self.assertNotIn(str(provision.keyfile(self.host)), initial)
        self.assertIn("-tt", initial)

    def test_closed_terminal_and_unfinished_profile(self):
        provision.save(
            self.root / "setup-state.json", {"state": "running", "host": "vps.example", "step": 3}
        )
        self.assertEqual(provision.status(self.root)["state"], "error")
        self.assertIsNone(provision.profile(self.root))
        with self.assertRaisesRegex(ValueError, "устарела"):
            provision.run_setup(self.root, "bad")

    def test_viewer_uses_the_port_of_each_new_or_reused_tunnel(self):
        shortcut = self.root / "Desktop/Экран VPS.command"
        shortcut.parent.mkdir()
        shortcut.touch(mode=0o700)
        for profile, destination in ((None, "/run/ai-vps-screen.sock"), (self.host, "127.0.0.1:5919")):
            with self.subTest(profile=profile), patch.object(pathlib.Path, "home", return_value=self.root), \
                    patch.object(provision, "enable_shortcuts") as refresh, patch("socket.socket") as local, patch("socket.create_connection") as probe, \
                    patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
                local.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 41025)
                probe.return_value.__enter__.return_value.makefile.return_value = io.BytesIO(b"RFB ")
                provision.screen(self.root, profile, self.root)
                tunnel, viewer = [call.args[0] for call in run.call_args_list]
                self.assertEqual(tunnel[tunnel.index("-L") + 1], "127.0.0.1:41025:" + destination)
                self.assertEqual(tunnel[-1], self.host["host"] if profile else "ai-vps")
                self.assertEqual(viewer, ["/usr/bin/open", "-n", "-b", "com.tigervnc.tigervnc", "--args",
                                          "-Shared", "-SendClipboard=1", "-AcceptClipboard=1", "127.0.0.1::41025"])
                run.reset_mock()
                provision.screen(self.root, profile, self.root)
                check, reopened = [call.args[0] for call in run.call_args_list]
                self.assertEqual(check[check.index("-O") + 1], "check")
                self.assertEqual(reopened, viewer)
                self.assertEqual(refresh.call_count, 2)
                refresh.assert_called_with(self.root, profile, refresh_only=True)

    def test_expired_timer_cannot_revert_another_attempt(self):
        state = self.root / "rollback.json"
        provision.save(state, {"attempt": "aabbcc"})
        with patch.object(provision_guest, "PENDING", state), patch.object(provision_guest, "cmd") as run:
            provision_guest.rollback("previous")
        run.assert_not_called()
        self.assertEqual(provision.read(state), {"attempt": "aabbcc"})

    def test_shortcuts_use_desktop_identity_for_both_connection_types(self):
        shortcut = self.root / "Desktop/Экран VPS.command"
        shortcut.parent.mkdir()
        shortcut.touch()
        with patch.object(pathlib.Path, "home", return_value=self.root), patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"message":"ok"}')
            for profile, display in ((self.host, ":19"), (None, ":0")):
                self.assertEqual(provision.enable_shortcuts(self.root, profile), {"message": "ok"})
                args = run.call_args.args[0]
                self.assertEqual(args[-1], "/usr/bin/python3 -I - " + display)
                self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertIn(provision.VIEW if profile else "ai-vps", args)
                compile(run.call_args.kwargs["input"], "remote-setup", "exec")
            run.return_value = subprocess.CompletedProcess([], 1, stdout=b'{"error":"conflict"}')
            with self.assertRaisesRegex(ValueError, "conflict"):
                provision.enable_shortcuts(self.root, self.host)

    def test_shortcuts_preserve_conflicts_and_can_be_applied_twice(self):
        base = self.root / "clipboard"
        base.mkdir()
        conflict = "/commands/custom/<Alt>Cyrillic_em"
        props = {"/commands/custom/override": "true", conflict: "my-command"}
        def fake_run(args, **kw):
            output = ""
            if args[-1] == "-l":
                output = "\n".join(props)
            elif "-s" in args:
                props[args[args.index("-p") + 1]] = args[-1]
            return subprocess.CompletedProcess(args, 0, stdout=output)
        with patch.object(pathlib.Path, "home", return_value=self.root), \
                patch.object(clipboard_setup, "BASE", base), patch.object(clipboard_setup, "ensure_tools") as tools, \
                patch("subprocess.run", side_effect=fake_run) as run, \
                patch("subprocess.check_output", side_effect=lambda args, **kw: props[args[-1]]):
            with self.assertRaisesRegex(ValueError, "Cyrillic_em"):
                clipboard_setup.configure(b"fixture")
            tools.assert_not_called()
            self.assertEqual(props.pop(conflict), "my-command")
            clipboard_setup.configure(b"fixture")
            for mod in ("Alt", "Super"):
                for key, action in clipboard_setup.KEYS.items():
                    self.assertTrue(props[f"/commands/custom/<{mod}>{key}"].endswith(" " + action))
            self.assertTrue((self.root / ".config/autostart/vpsdesk-clipboard.desktop").is_file())
            run.reset_mock()
            clipboard_setup.configure(b"fixture")
            self.assertFalse(any("-s" in call.args[0] for call in run.call_args_list))

    def test_refresh_does_not_enable_shortcuts_on_existing_servers(self):
        base = self.root / "clipboard"
        with patch.object(clipboard_setup, "BASE", base), patch.object(clipboard_setup, "attach_session") as attach:
            clipboard_setup.main(":0", b"fixture", refresh_only=True)
            attach.assert_not_called()
            self.assertFalse(base.exists())

    def test_keymap_preserves_physical_keys_and_reclaims_stale_vnc_slots(self):
        layout = b"""<ALT> = 204;
<REAL> = 54;
key <ALT> { [ NoSymbol, Alt_L ] };
key <REAL> { [ c, C ] };"""
        mapping = ("keycode 8 = Cyrillic_i Cyrillic_I\nkeycode 9 = F23\n"
                   "keycode 54 = c C\nkeycode 103 = U044B U042B\n"
                   "keycode 202 = U043C U041C\nkeycode 204 = Cyrillic_i Cyrillic_I\n"
                   "keycode 248 = Cyrillic_es Cyrillic_ES")
        with patch("subprocess.check_output", side_effect=[b"rules", layout, mapping, "mod1 Cyrillic_i (0xcc)"]), \
                patch("subprocess.run") as run:
            clipboard_key.prepare_keymap()
        self.assertEqual(run.call_args.args[0], ["xmodmap", "-e", "keycode 204 = Alt_L Alt_L",
                        "-e", "keycode 202 = Cyrillic_em Cyrillic_EM", "-e", "keycode 103 = ", "-e", "keycode 8 = "])

    def test_clean_keymap_allocates_only_two_unused_slots(self):
        mapping = "keycode 8 =\nkeycode 9 = Escape\nkeycode 32 =\nkeycode 103 =\n"
        with patch("subprocess.check_output", side_effect=[b"rules", b"", mapping, ""]), \
                patch("subprocess.run") as run:
            clipboard_key.prepare_keymap()
        self.assertEqual(run.call_args.args[0], ["xmodmap", "-e", "keycode 103 = Cyrillic_es Cyrillic_ES",
                                                 "-e", "keycode 32 = Cyrillic_em Cyrillic_EM"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
