"""Transfer selected browser downloads on a background worker; only publish complete files."""

import errno
import json
import os
import selectors
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import download_source


LOCAL_FOLDER = Path.home() / "Downloads" / "VPS Desk"
REMOTE_COMMAND = "/usr/bin/python3 -I -c " + shlex.quote(Path(download_source.__file__).read_text())


def publish(folder, temp, name):
    base, suffix = os.path.splitext(name)
    maximum = os.fpathconf(folder, "PC_NAME_MAX")
    number = 1
    while True:
        tail = "" if number == 1 else f" ({number})"
        # Leave space for the suffix even when the original name fills NAME_MAX.
        extension = suffix if len(suffix.encode()) + len(tail) < maximum else ""
        stem = base if extension else name
        available = maximum - len(tail) - len(extension.encode())
        candidate = stem.encode()[:available].decode("utf-8", "ignore") + tail + extension
        try:
            os.link(temp, candidate, src_dir_fd=folder, dst_dir_fd=folder)
            return candidate
        except FileExistsError:
            number += 1


def validate_catalog(raw):
    entries = json.loads(raw)
    if not isinstance(entries, list) or len(entries) > download_source.MAX_FILES:
        raise ValueError("VPS вернул некорректный список файлов.")
    names = set()
    for e in entries:
        if not (isinstance(e, dict) and download_source.filename(e.get("name"))
                and len(e["name"].encode()) <= 255 and e["name"] not in names
                and all(type(e.get(k)) is int for k in ("size", "mtime", "ctime", "ino", "dev"))
                and abs(e["mtime"]) <= 2**64 and 0 <= e["size"] < 2**53):
            raise ValueError("VPS вернул некорректные данные файла.")
        names.add(e["name"])
    return entries


class Downloads:
    def __init__(self, destination=LOCAL_FOLDER):
        self.destination = destination
        self.lock = threading.RLock()
        self.thread = None
        self.process = None
        self.closing = False
        self.command = None
        self.catalog = ""
        self.files = []
        self.state = {"phase": "idle", "saved": {}}

    def status(self, known=""):
        with self.lock:
            result = dict(self.state, catalog=self.catalog, saved=self.state["saved"].copy())
            if self.catalog and known != self.catalog:
                result["files"] = [dict(name=e["name"], size=e["size"], modified=e["mtime"] // 10**9)
                                   for e in self.files]
            return result

    def launch(self, phase, work, *args):
        if self.state["phase"] in ("listing", "saving") or self.closing:
            raise ValueError("Дождись завершения текущей операции.")
        self.state.update(phase=phase, error="", received=0, total=0, current=None)

        def run():
            try:
                work(*args)
            except Exception as exc:
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    message = "На Mac закончилось место."
                elif isinstance(exc, PermissionError):
                    message = "Проверь доступ VPS Desk к папке «Загрузки» в настройках macOS."
                elif isinstance(exc, (ValueError, RuntimeError)):
                    message = str(exc)
                else:
                    message = "Не удалось получить файлы. Проверь подключение и доступ к папке загрузок."
                with self.lock:
                    self.state.update(phase="error", error=message)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def refresh(self, command):
        with self.lock:
            self.launch("listing", self.read_catalog, tuple(command))
            self.catalog, self.files, self.command = "", [], None
            self.state["saved"] = {}
            return self.status()

    def chunks(self, command, entry):
        with self.lock:
            if self.closing:
                raise RuntimeError("Приложение закрывается.")
            p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, bufsize=0)
            self.process = p
        try:
            try:
                p.stdin.write(json.dumps(entry).encode("ascii"))
                p.stdin.close()
            except BrokenPipeError:
                pass
            with selectors.DefaultSelector() as selector:
                selector.register(p.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(75):
                        raise ValueError("VPS перестал передавать данные. Проверь SSH и повтори.")
                    chunk = os.read(p.stdout.fileno(), 256 * 1024)
                    if not chunk:
                        break
                    yield chunk
            code = p.wait(timeout=8)
            if code == 5:
                raise ValueError("В папке больше 10 000 файлов. Перемести часть файлов в подпапку на VPS.")
            if code == 3:
                raise ValueError("Файл или папка загрузок на VPS изменились либо недоступны. Обнови список.")
            if code:
                raise ValueError("Соединение с VPS прервано. Проверь SSH и повтори.")
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
            p.stdin.close()
            with self.lock:
                self.process = None

    def read_catalog(self, command):
        raw = bytearray()
        stream = self.chunks(command, None)
        try:
            for block in stream:
                raw.extend(block)
                if len(raw) > 12 * 1024**2:
                    raise ValueError("Список файлов слишком велик.")
        finally:
            stream.close()
        entries = validate_catalog(raw)
        with self.lock:
            self.files, self.command = entries, command
            self.catalog = uuid.uuid4().hex
            self.state["phase"] = "ready"

    def start(self, command, catalog, indexes):
        with self.lock:
            if not self.catalog or catalog != self.catalog or tuple(command) != self.command:
                raise ValueError("Обнови список файлов этого VPS.")
            if (not isinstance(indexes, list) or not indexes or len(indexes) > len(self.files)
                    or not all(type(i) is int and 0 <= i < len(self.files) for i in indexes)
                    or len(set(indexes)) != len(indexes) or any(i in self.state["saved"] for i in indexes)):
                raise ValueError("Выбери файлы из текущего списка.")
            self.launch("saving", self.save_batch, self.command, indexes)
            self.state["total"] = sum(self.files[i]["size"] for i in indexes)
            return self.status(catalog)

    def save_batch(self, command, indexes):
        self.destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = os.open(self.destination, download_source.DIR_FLAGS)
        try:
            for i in indexes:
                with self.lock:
                    self.state["current"] = i
                saved_as = self.save_file(command, folder, self.files[i])
                with self.lock:
                    self.state["saved"][i] = saved_as
        finally:
            os.close(folder)
        with self.lock:
            self.state.update(phase="done", current=None)

    def save_file(self, command, folder, entry):
        temp = ".vpsdesk-" + uuid.uuid4().hex + ".part"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
        try:
            received = 0
            with os.fdopen(fd, "wb") as target:
                stream = self.chunks(command, entry)
                try:
                    for block in stream:
                        received += len(block)
                        if received > entry["size"]:
                            raise ValueError("Размер файла на VPS изменился. Обнови список.")
                        target.write(block)
                        with self.lock:
                            self.state["received"] += len(block)
                finally:
                    stream.close()
            if received != entry["size"]:
                raise ValueError("Файл получен не полностью. Повтори скачивание.")
            if sys.platform == "darwin":
                # Preserve Finder's normal downloaded-file checks when a user later opens this file.
                tag = f"0081;{int(time.time()):x};VPS Desk;{uuid.uuid4()}"
                subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine", tag, self.destination / temp],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return publish(folder, temp, entry["name"])
        finally:
            os.unlink(temp, dir_fd=folder)

    def close(self):
        with self.lock:
            self.closing = True
            if self.process and self.process.poll() is None:
                self.process.kill()
            thread = self.thread
        if thread:
            thread.join(3)
