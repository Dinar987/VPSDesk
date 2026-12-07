"""Use the real download protocol with isolated Mac and VPS directories."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import download_source
import downloads


class DownloadTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.area = Path(area.name)
        self.home = self.area / "vps"
        self.remote = self.home / "Downloads"
        self.remote.mkdir(parents=True)
        self.local = self.area / "mac" / "Downloads" / "VPS Desk"
        self.manager = downloads.Downloads(self.local)
        self.addCleanup(self.manager.close)
        self.command = ["/usr/bin/env", "HOME=" + str(self.home), "XDG_CONFIG_HOME=" + str(self.home),
                        sys.executable, "-I", "-c", Path(download_source.__file__).read_text()]

    def wait(self):
        self.manager.thread.join(8)
        self.assertFalse(self.manager.thread.is_alive())
        return self.manager.status()

    def listing(self):
        self.manager.refresh(self.command)
        result = self.wait()
        self.assertEqual(result["phase"], "ready", result)
        return result

    def save(self, listing, *names):
        keys = [e["name"] for e in listing["files"]]
        self.manager.start(self.command, listing["catalog"], [keys.index(n) for n in names])
        return self.wait()

    def test_select_download_and_filename_collisions(self):
        name = "Flow — 'лето' $(fixture).mp4"
        data = bytes(range(256)) * 3000
        (self.remote / name).write_bytes(data)
        (self.remote / "second.png").write_bytes(b"image fixture")
        (self.remote / "not selected.mov").touch()
        (self.remote / "nested").mkdir()
        (self.remote / ".hidden").touch()
        (self.remote / "link").symlink_to(self.area)
        self.local.mkdir(parents=True)
        (self.local / name).write_bytes(b"original")
        outside = self.area / "private"
        outside.write_bytes(b"preserved")
        (self.local / "second.png").symlink_to(outside)
        list_ = self.listing()
        self.assertCountEqual([e["name"] for e in list_["files"]], [name, "second.png", "not selected.mov"])
        self.assertNotIn("files", self.manager.status(list_["catalog"]))
        result = self.save(list_, name, "second.png")
        self.assertEqual(result["phase"], "done", result)
        self.assertEqual(result["received"], result["total"])
        self.assertEqual((self.local / name).read_bytes(), b"original")
        output = self.local / name.replace(".mp4", " (2).mp4")
        self.assertEqual(output.read_bytes(), data)
        self.assertEqual((self.local / "second (2).png").read_bytes(), b"image fixture")
        self.assertEqual(outside.read_bytes(), b"preserved")
        self.assertFalse((self.local / "not selected.mov").exists())
        self.assertEqual((self.remote / name).read_bytes(), data)
        if sys.platform == "darwin":
            attr = subprocess.check_output(["/usr/bin/xattr", "-p", "com.apple.quarantine", output])
            self.assertIn(b"VPS Desk", attr)

    def test_incomplete_files_and_state_changed_since_listing(self):
        (self.remote / "draft.mp4").write_bytes(b"pending")
        (self.remote / "draft.mp4.part").write_bytes(b"pending")
        (self.remote / "reserved.mp4").touch()
        (self.remote / "random.crdownload").write_bytes(b"pending")
        clip = self.remote / "finished.mov"
        clip.write_bytes(b"old")
        listing = self.listing()
        self.assertEqual([e["name"] for e in listing["files"]], ["finished.mov"])
        clip.unlink()
        clip.symlink_to(self.area)
        self.assertEqual(self.save(listing, "finished.mov")["phase"], "error")
        self.assertEqual(list(self.local.iterdir()), [])
        clip.unlink()
        clip.write_bytes(b"replaced")
        self.assertEqual(self.save(listing, "finished.mov")["phase"], "error")

    def test_interrupted_batch_keeps_completed_and_retries_remaining(self):
        for name in ("one", "two"):
            (self.remote / name).write_bytes(b"abcd")
        listing = self.listing()
        original = self.manager.chunks

        def disconnected(cmd, item):
            if item and item["name"] == "two":
                yield b"ab"
                raise ValueError("SSH interrupted")
            yield from original(cmd, item)

        with patch.object(self.manager, "chunks", disconnected):
            result = self.save(listing, "one", "two")
        self.assertEqual(result["phase"], "error")
        self.assertCountEqual(result["saved"].values(), ["one"])
        self.assertEqual([p.name for p in self.local.iterdir()], ["one"])
        self.assertEqual(self.save(listing, "two")["phase"], "done")
        self.assertCountEqual([p.name for p in self.local.iterdir()], ["one", "two"])

    def test_short_or_oversized_stream_never_commits(self):
        (self.remote / "video").write_bytes(b"1234")
        listing = self.listing()
        for size in (2, 5):
            with self.subTest(size=size), patch.object(self.manager, "chunks", lambda *_: (b"x" * size for _ in [0])):
                self.assertEqual(self.save(listing, "video")["phase"], "error")
                self.assertEqual(list(self.local.iterdir()), [])

    def test_selection_and_peer_identity(self):
        (self.remote / "flow").touch()
        listing = self.listing()
        for catalog, ids in ((listing["catalog"], [-1]), (listing["catalog"], [True]),
                             ("stale", [0]), (listing["catalog"], ["../x"])):
            with self.assertRaises(ValueError):
                self.manager.start(self.command, catalog, ids)
        with self.assertRaises(ValueError):
            self.manager.start(["another-host"], listing["catalog"], [0])
        bad = dict(name="../escape", size=1, ctime=1, mtime=1, ino=1, dev=1)
        with self.assertRaises(ValueError):
            downloads.validate_catalog(json.dumps([bad]))

    def test_uncreated_folder_and_redirected_folder(self):
        self.remote.rmdir()
        self.assertEqual(self.listing()["files"], [])
        self.remote.symlink_to(self.area)
        self.manager.refresh(self.command)
        self.assertEqual(self.wait()["phase"], "error")

    def test_offline_error_is_reported(self):
        self.manager.refresh([sys.executable, "-I", "-c", "import sys; sys.exit(255)"])
        self.assertIn("SSH", self.wait()["error"])


if __name__ == "__main__":
    unittest.main()
