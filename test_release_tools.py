import runpy
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from release_tools import check_archive, relocate_sysconfig


class ReleaseTests(unittest.TestCase):
    def test_build_paths_follow_the_installed_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp, "_sysconfigdata_test.py")
            config.write_text("build_time_vars = {'prefix': '/Users/builder/python', "
                              "'LIBDIR': '/Users/builder/python/lib', 'number': 42}")
            relocate_sysconfig(config.parent)
            relocate_sysconfig(config.parent)
            self.assertNotIn("/Users/", config.read_text())
            for location in ["/Applications/VPS Desk.app/runtime", "/Volumes/other/runtime"]:
                with patch.object(sys, "base_prefix", location):
                    variables = runpy.run_path(str(config))["build_time_vars"]
                    self.assertEqual(variables["LIBDIR"], location + "/lib")
                    self.assertEqual(variables["number"], 42)

    def test_binary_paths_and_archive_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp, "release.zip")
            for encoding in ["ascii", "utf-16le", "utf-16be"]:
                path = "/Users/example/desk".encode(encoding)
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as release:
                    release.writestr("libpython.dylib", b"\x00\xff" + path)
                    release.comment = path
                with self.assertRaises(ValueError) as found:
                    check_archive(archive)
                self.assertIn("libpython.dylib", str(found.exception))
                self.assertIn("archive comment", str(found.exception))
                self.assertNotIn("example", str(found.exception))
            with zipfile.ZipFile(archive, "w") as release:
                release.writestr("resources/Users/example/key", b"")
            with self.assertRaisesRegex(ValueError, "entry name .redacted."):
                check_archive(archive)

    def test_clean_zip_with_cpython_windows_example(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp, "release.zip")
            with zipfile.ZipFile(archive, "w") as release:
                release.writestr("ntpath.py", b"splitroot('C:/Users/Barney')")
            check_archive(archive)
