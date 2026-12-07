"""Read Firefox's download directory over an existing SSH session. No files are installed on the VPS."""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path


PARTIAL = (".part", ".crdownload", ".download", ".tmp")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_FILES = 10000


def filename(name):
    return (isinstance(name, str) and bool(name) and not name.startswith(".")
            and "/" not in name and name.isprintable()
            and not name.lower().endswith(PARTIAL))


def browser_directory():
    home = Path.home()
    relative = Path("Downloads")
    if Path("/usr/bin/xdg-user-dir").is_file():
        result = subprocess.run(["/usr/bin/xdg-user-dir", "DOWNLOAD"], capture_output=True, timeout=4)
        path = Path(os.fsdecode(result.stdout).rstrip("\n"))
        if result.returncode == 0 and path.is_relative_to(home) and path != home:
            relative = path.relative_to(home)
    if ".." in relative.parts:
        raise ValueError("Invalid downloads directory")
    fd = os.open(home, DIR_FLAGS)
    try:
        for component in relative.parts:
            child = os.open(component, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def record(name, info):
    return dict(name=name, size=info.st_size, mtime=info.st_mtime_ns, ctime=info.st_ctime_ns,
                ino=info.st_ino, dev=info.st_dev)


def list_files(folder):
    entries = []
    pending = set()
    with os.scandir(folder) as files:
        for entry in files:
            if entry.name.lower().endswith(PARTIAL):
                pending.add(entry.name.rsplit(".", 1)[0])
                continue
            if not filename(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                entries.append(record(entry.name, info))
                if len(entries) > MAX_FILES:
                    return 5
    # Firefox can reserve a zero-length target next to a randomly named .part.
    entries = [e for e in entries if e["name"] not in pending and (e["size"] or not pending)]
    entries.sort(key=lambda e: (-e["mtime"], e["name"]))
    json.dump(entries, sys.stdout, ensure_ascii=True)
    return 0


def read_file(folder, entry):
    name = entry["name"]
    if not filename(name):
        return 3
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder), "rb") as src:
        def matches(info):
            return stat.S_ISREG(info.st_mode) and record(name, info) == entry

        if not matches(os.fstat(src.fileno())):
            return 3
        shutil.copyfileobj(src, sys.stdout.buffer, length=256 * 1024)
        sys.stdout.buffer.flush()
        return 0 if matches(os.stat(name, dir_fd=folder, follow_symlinks=False)) else 3


def main():
    request = json.load(sys.stdin)
    try:
        directory = browser_directory()
    except FileNotFoundError:
        if request is None:
            sys.stdout.write("[]")
            return 0
        return 3
    try:
        return list_files(directory) if request is None else read_file(directory, request)
    finally:
        os.close(directory)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        sys.exit(3)
