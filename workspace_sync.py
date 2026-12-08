"""Persistent project folders and one-way, compare-before-write updates to selected files."""
import ctypes
import fcntl
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

from fileset import MAX_COUNT, MAX_FILE, MAX_TOTAL, SECRET, anchored, atomic_write, collisions, content, git, inspect_archive, inventory, read_file, signature, valid


def relative_folder(value):
    if not isinstance(value, str):
        raise ValueError("Укажи папку относительно домашнего каталога на VPS")
    name = value.removeprefix("~/")
    if not valid(name) or any(part.startswith((".", "~")) for part in name.split("/")):
        raise ValueError("Укажи папку внутри домашнего каталога VPS, например projects/WB")
    return name


def project(task):
    binding = task / "workspace.json"
    if not binding.exists():
        return task / "project"
    name, device, inode = json.loads(binding.read_text())
    root = Path.home() / relative_folder(name)
    if root.resolve(strict=True) != root or (root.stat().st_dev, root.stat().st_ino) != (device, inode):
        raise ValueError("Рабочую папку на VPS переместили или заменили")
    return root


@contextmanager
def directory_lock(root):
    # All VPS Desk sessions pointing at this checkout serialize their file updates.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def link_project(task, archive, name, names):
    root = Path.home() / relative_folder(name)
    if root.resolve() != root:
        raise ValueError("Выбери рабочую папку без символических ссылок")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with directory_lock(root):
        st = root.stat()
        for binding in task.parent.glob("*/workspace.json"):
            if len(binding.parent.name) != 32:
                continue
            try:
                owner = json.loads(binding.read_text())
            except FileNotFoundError:
                continue
            if owner[1:] == [st.st_dev, st.st_ino]:
                raise ValueError("Эта папка уже подключена. Открой её чат или заверши прежний сеанс.")
        # An Antigravity bridge link can outlive its tmpfs session after a reboot.
        cleanup_bridge(root, task.parent)
        if not any(root.iterdir()):
            git(root, "init", "-q", "--template=")
        else:
            top = git(root, "rev-parse", "--show-toplevel", ok=False)
            if top.returncode or Path(os.fsdecode(top.stdout.rstrip(b"\n"))) != root:
                raise ValueError("Выбери корень Git-репозитория или пустую папку на VPS")
        deleted = set(os.fsdecode(git(root, "ls-files", "-z", "--deleted").stdout).split("\0"))
        mismatches = []
        with zipfile.ZipFile(archive) as z:
            for n in names:
                value = content(z, n)
                try:
                    current = read_file(root, n)
                except (ValueError, OSError):
                    mismatches.append(n)
                    continue
                if current is None and n not in deleted:
                    atomic_write(root, n, value, expected=None)
                elif current != value:
                    mismatches.append(n)
        (task / "workspace.json").write_text(json.dumps([name, st.st_dev, st.st_ino]))
    return mismatches


def cleanup_bridge(root, tasks, owner=None):
    """Remove only a link created by VPS Desk for this session or an expired one."""
    try:
        fd = os.open(root / ".agents", os.O_DIRECTORY | os.O_NOFOLLOW)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        try:
            target = Path(os.readlink("mcp_config.json", dir_fd=fd))
        except (FileNotFoundError, OSError):
            return
        sid = target.parent.name
        if (len(sid) == 32 and all(ch in "0123456789abcdef" for ch in sid)
                and target == tasks / sid / "terminal-mcp.json"
                and (target.parent == owner or not target.parent.exists())):
            os.unlink("mcp_config.json", dir_fd=fd)
    finally:
        os.close(fd)


def release_project(task):
    if (task / "workspace.json").exists():
        try:
            root = project(task)
            with directory_lock(root):
                cleanup_bridge(root, task.parent, owner=task)
        except (ValueError, OSError):
            pass  # The checkout may have moved. Its next connection also cleans stale links.


def remove_linked(tasks, sid, binding):
    """Remove only the checkout identified at connection, including after a lost reply."""
    name, device, inode = binding
    root = Path.home() / relative_folder(name)
    if type(device) is not int or type(inode) is not int or root.parent.resolve() != root.parent:
        raise ValueError("Папку на VPS заменили или переместили.")
    tasks.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tasks.is_symlink() or tasks.stat().st_uid != os.getuid() or tasks.stat().st_mode & 0o077:
        raise ValueError("Недопустимый каталог сеансов VPS Desk.")
    with directory_lock(tasks):
        # Linked-session creation holds this same lock until its binding is published.
        for saved in tasks.glob("*/workspace.json"):
            try:
                linked = Path.home() / relative_folder(json.loads(saved.read_text())[0])
            except FileNotFoundError:
                continue
            if root == linked or root in linked.parents or linked in root.parents:
                raise ValueError("Постоянная папка ещё используется другим сеансом VPS Desk.")
        # Pin the parent with no-follow opens, then isolate the exact inode before removal.
        fd = os.open(Path.home(), os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in Path(name).parts[:-1]:
                try:
                    child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    return
                os.close(fd)
                fd = child
            staged = ".vpsdesk-remove-" + sid
            def check(leaf):
                try:
                    st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (device, inode):
                    raise ValueError("Папку на VPS заменили. Удаление остановлено.")
                return True
            if not check(staged):
                if not check(root.name):
                    return
                check_mounts(root)
                rename_new(fd, root.name, staged)
                try:
                    check(staged)
                except ValueError:
                    # An editor replaced the directory just before rename.
                    rename_new(fd, staged, root.name)
                    raise
            if check(staged):
                check_mounts(root.with_name(staged))
                shutil.rmtree(staged, dir_fd=fd)
        finally:
            os.close(fd)


def rename_new(fd, src, dst):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rc = libc.renameatx_np(fd, os.fsencode(src), fd, os.fsencode(dst), 4)  # RENAME_EXCL
    else:
        rc = libc.renameat2(fd, os.fsencode(src), fd, os.fsencode(dst), 1)  # RENAME_NOREPLACE
    if rc:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def check_mounts(root):
    # A Git checkout may contain mounted storage, including a same-device bind mount.
    if sys.platform.startswith("linux"):
        import re
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            field = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
            mount = Path(field)
            if mount == root or root in mount.parents:
                raise ValueError("В папке VPS есть точка монтирования. Удаление остановлено.")


def exchange(first, second):
    # Linux RENAME_EXCHANGE and macOS RENAME_SWAP both use flag 2.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rc = libc.renamex_np(os.fsencode(first), os.fsencode(second), 2)
    else:
        rc = libc.renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 2)
    if rc:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def replace_shared(root, name, old, new):
    """Check the file actually displaced by the write, including a racing editor save."""
    if old is None:
        try:
            atomic_write(root, name, new, expected=None)
        except (FileExistsError, ValueError):
            return False
        return True
    path = anchored(root, name)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        return False
    with tempfile.NamedTemporaryFile(prefix="vpsdesk-tmp-", dir=path.parent, delete=False) as f:
        spare = Path(f.name)
        keep = False
        try:
            f.write(new[0])
            f.flush()
            execute = (mode & 0o111) or ((mode & 0o444) >> 2) or 0o100
            os.fchmod(f.fileno(), (mode & 0o666) | (execute if new[1] else 0))
            os.fsync(f.fileno())
            try:
                exchange(spare, path)
            except FileNotFoundError:
                return False
            keep = True  # A crash or error must preserve the displaced version.
            st = spare.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_size == len(old[0]) and bool(st.st_mode & 0o111) == old[1]:
                with os.fdopen(os.open(spare, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as prior:
                    if prior.read(MAX_FILE + 1) == old[0]:
                        keep = False
                        return True
            # Restore the racing save while protecting any subsequent editor replacement.
            if path.exists() and os.path.samestat(path.lstat(), os.fstat(f.fileno())):
                exchange(spare, path)
                if os.path.samestat(spare.lstat(), os.fstat(f.fileno())) and spare.read_bytes() == new[0]:
                    keep = False
            return False
        finally:
            if not keep:
                spare.unlink(missing_ok=True)


# Automatic enrollment is for project sources and documentation. Other files
# keep the explicit picker workflow, including exports and connection settings.
PROJECT_FILENAMES = {"Dockerfile", "Makefile", "CMakeLists.txt", "package.json", "tsconfig.json", "pyproject.toml", "Cargo.toml", "go.mod"}
SOURCE_EXTENSIONS = set("""
.c .cc .cpp .cs .css .dart .go .h .hpp .html .java .js .jsx .kt .kts .m .md
.mjs .cjs .mm .php .py .rb .rs .rst .scala .scss .sh .sql .svelte .swift .ts
.tsx .vue .zsh
""".split())


def discoverable(name):
    path = Path(name)
    source = path.name in PROJECT_FILENAMES or path.suffix.lower() in SOURCE_EXTENSIONS
    return source and all(not p.startswith(".") for p in path.parts)


def receive(task, archive, selected, *, session_copy=False):
    binding = task / "workspace.json"
    if session_copy:
        root = task / "project"
        if binding.exists() or root.is_symlink() or not root.is_dir():
            raise ValueError("Рабочая копия чата на VPS недоступна")
    else:
        if not binding.is_file():
            raise ValueError("Нет подключённой постоянной папки")
        root = project(task)
    manifest = inspect_archive(archive)
    existing = set(selected)
    conflicts = []
    with directory_lock(root), zipfile.ZipFile(archive) as z:
        previous = {}
        for name in manifest:
            marker = json.loads(z.getinfo(name).comment)
            enrolling = isinstance(marker, dict) and set(marker) == {"enroll"}
            if name not in existing and not (enrolling and discoverable(name)):
                raise ValueError("В обновлении есть невыбранные файлы")
            previous[name] = marker["enroll"] if enrolling else marker
        combined = existing.union(manifest)
        if len(combined) > MAX_COUNT:
            raise ValueError("Слишком много файлов")
        collisions(combined)
        for name, desired in manifest.items():
            try:
                value = read_file(root, name)
            except (ValueError, OSError):
                conflicts.append(name)
                continue
            actual = signature(*value) if value is not None else None
            if actual == desired:
                continue  # Including replay after a lost SSH reply.
            if actual != previous[name]:
                conflicts.append(name)
                continue
            if not replace_shared(root, name, value, content(z, name)):
                conflicts.append(name)
    selected.extend(sorted(manifest.keys() - existing - set(conflicts)))
    return conflicts


NO_BASE = object()


def entry(z, name, data, executable, previous=NO_BASE):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (0o100755 if executable else 0o100644) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    if previous is not NO_BASE:
        info.comment = json.dumps(previous).encode()
    z.writestr(info, data)


def baseline(db, sid, initial, target):
    """Freeze both sides of a review even if the user saves again while it is open."""
    manifest = {}
    with zipfile.ZipFile(initial) as before, zipfile.ZipFile(target, "w") as after:
        enrolled = (row[0] for row in db.execute("SELECT path FROM sync_base WHERE sid=?", (sid,)))
        for name in sorted(set(before.namelist()).union(enrolled)):
            row = db.execute("SELECT data,ex FROM sync_base WHERE sid=? AND path=?", (sid, name)).fetchone()
            data, ex = (row[0], bool(row[1])) if row else content(before, name)
            if data is None:  # An accepted deletion.
                continue
            entry(after, name, data, ex)
            manifest[name] = signature(data, ex)
    return manifest


def send_changes(db, sid, root, folder, initial, state, cache, upload, *, exclude=None):
    pending = folder / "pending-sync.zip"
    problems = dict(state.get("problems", {}))
    if pending.exists():
        # A previous connection may have dropped after the server wrote the files.
        deliver(db, sid, pending, problems, upload)
        cache.clear()
        return problems
    shared = dict(initial)
    for name, sig in db.execute("SELECT path,sig FROM sync_base WHERE sid=?", (sid,)):
        shared[name] = json.loads(sig)
    enrolled = set(shared)
    if exclude is not None:
        for item in inventory(root, skip=enrolled.union(exclude)):
            if discoverable(item["path"]):
                shared[item["path"]] = None
        problems = {n: reason for n, reason in problems.items() if n in shared}
    accepted = {n: (json.loads(sig), parts == "null") for n, sig, parts in
                db.execute("SELECT path,sig,parts FROM accepted WHERE sid=?", (sid,))}
    sent = {}
    total = 0
    with tempfile.SpooledTemporaryFile(max_size=1024**2, dir=folder) as archive:
        with zipfile.ZipFile(archive, "w") as z:
            for name, previous in shared.items():
                try:
                    # Only read content through read_file, which verifies the full path and type.
                    st = (root / name).lstat()
                    stamp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size, st.st_mode)
                    cached = cache.get(name)
                    if cached and cached[0] == stamp and time.monotonic() < cached[1]:
                        continue
                    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
                        raise ValueError("type")
                    value = read_file(root, name)
                    if value is None:
                        raise FileNotFoundError()
                    sig = signature(*value)
                    accepted_sig, whole = accepted.get(name, (None, False))
                    needs_check = problems.get(name) == "conflict"
                    if name in enrolled and (sig == accepted_sig or (sig == previous and not needs_check and name not in accepted)):
                        problems.pop(name, None)
                    elif SECRET.search(value[0]):
                        problems[name] = "sensitive"
                    else:
                        if sent and total + len(value[0]) > min(16 * 1024**2, MAX_TOTAL):
                            break
                        expected = accepted_sig if whole else previous
                        if name not in enrolled:
                            expected = {"enroll": expected}
                        entry(z, name, *value, previous=expected)
                        sent[name] = (stamp, sig)
                        total += len(value[0])
                        continue
                    cache[name] = (stamp, float("inf"))
                except FileNotFoundError:
                    cache.pop(name, None)
                    if previous is None or accepted.get(name) == (None, True):
                        problems.pop(name, None)
                    else:
                        problems[name] = "missing"
                except (ValueError, OSError):
                    cache.pop(name, None)
                    problems[name] = "unreadable"
        if sent:
            archive.seek(0)
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stage:
                try:
                    shutil.copyfileobj(archive, stage)
                    stage.flush()
                    os.replace(stage.name, pending)
                finally:
                    Path(stage.name).unlink(missing_ok=True)
            deliver(db, sid, pending, problems, upload)
            for name, (stamp, _) in sent.items():
                retry = time.monotonic() + 60 if name in problems else float("inf")
                cache[name] = (stamp, retry)
    return problems


def deliver(db, sid, archive, problems, upload):
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        conflicts = set(upload(str(archive))["conflicts"])
        if not conflicts <= set(names):
            raise ValueError("Некорректный ответ при отправке файлов")
        db.execute("BEGIN IMMEDIATE")
        try:
            for name in names:
                if name in conflicts:
                    problems[name] = "conflict"
                    continue
                data, ex = content(z, name)
                record_base(db, sid, name, (data, ex))
                db.execute("DELETE FROM accepted WHERE sid=? AND path=?", (sid, name))
                problems.pop(name, None)
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    archive.unlink()


def record_base(db, sid, name, value):
    data, ex = value if value is not None else (None, False)
    sig = signature(data, ex) if data is not None else None
    db.execute("INSERT OR REPLACE INTO sync_base VALUES(?,?,?,?,?)", (sid, name, json.dumps(sig), data, ex))
