"""File boundary shared by the snapshot producer and receiver. No links or repository metadata."""

import difflib
import hashlib
import os
import re
import stat
import sys
import subprocess
import tempfile
import unicodedata
import zipfile
from pathlib import Path

MAX_FILE = 48 * 1024**2
MAX_TOTAL = 240 * 1024**2
MAX_COUNT = 16000
MAX_WIRE = MAX_TOTAL + 16 * 1024**2
SKIP = {
    ".git",
    ".hg",
    ".svn",
    ".ssh",
    ".aws",
    ".gnupg",
    ".codex",
    ".claude",
    ".gemini",
    ".config",
    ".kube",
    ".docker",
    ".secrets",
    "secrets",
    ".terraform",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".ds_store",
    ".next",
    ".cache",
    ".idea",
    ".trash",
    ".gradle",
    ".build",
    "dist",
    "build",
    "target",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".envrc",
    ".git-credentials",
    ".htpasswd",
    "credentials",
    "credentials.json",
    "authorized_keys",
    "known_hosts",
    ".mcp.json",
    "mcp.json",
    ".gitmodules",
}
PRIVATE_EXT = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".keychain-db",
    ".tfstate",
    ".tfstate.backup",
    ".mobileprovision",
)
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----|(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-(?:ant-|proj-)[A-Za-z0-9_-]{30,}|AKIA[A-Z0-9]{16})"
)
GEN = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock", "go.sum", "uv.lock"}


def valid(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name.encode("utf8", errors="surrogatepass")) > 2800
        or name.startswith("/")
        or "\\" in name
        or ":" in name
    ):
        return False
    for part in name.split("/"):
        n = unicodedata.normalize("NFKC", part).casefold()
        if (
            not n
            or n in {".", ".."}
            or n.endswith((" ", "."))
            or len(part.encode("utf8", errors="surrogatepass")) > 255
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in part)
            or n in SKIP
            or n.startswith((".env", "._", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "vpsdesk-tmp-"))
            or n.endswith(PRIVATE_EXT)
            or n.startswith(("service-account", "service_account", "client_secret"))
        ):
            return False
    return True


def key(name):
    return unicodedata.normalize("NFC", name).casefold()


def collisions(names):
    seen = {}
    files = set(names)
    for name in files:
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            k = key(p)
            if (k in seen and seen[k] != p) or (i < len(parts) and p in files):
                raise ValueError("Конфликт имён файлов: " + p)
            seen[k] = p


def git(root, *args, ok=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0"
    )
    return subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.untrackedCache=false",
            *args,
        ],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=ok,
        timeout=50,
    )


def anchored(root, name):
    if not valid(name):
        raise ValueError("Недопустимый путь")
    p = root
    for part in name.split("/")[:-1]:
        p = p / part
        if p.is_symlink() or (p.exists() and not p.is_dir()):
            raise ValueError("Папка заменена или является ссылкой: " + name)
    return root / name


def read_file(root, name):
    p = anchored(root, name)
    try:
        st = p.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
        raise ValueError("Неподдерживаемый тип или размер: " + name)
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        a = os.fstat(f.fileno())
        if not stat.S_ISREG(a.st_mode):
            raise ValueError("Файл изменил тип: " + name)
        b = f.read(MAX_FILE + 1)
        z = os.fstat(f.fileno())
    if len(b) > MAX_FILE or (a.st_dev, a.st_ino, a.st_mtime_ns, a.st_size) != (
        z.st_dev,
        z.st_ino,
        z.st_mtime_ns,
        z.st_size,
    ):
        raise ValueError("Файл меняется во время чтения: " + name)
    return b, bool(a.st_mode & 0o111)


def inventory(root, baseline=None, *, managed_links=None, skip=()):
    exporting = baseline is not None
    baseline = set(baseline or ())
    tracked = set()
    candidates = set()
    if git(root, "rev-parse", "--is-inside-work-tree", ok=False).stdout.strip() == b"true":
        for args, target in [(("--cached",), tracked), (("--others", "--exclude-standard"), candidates)]:
            data = git(root, "ls-files", "-z", *args, "--", ".").stdout
            target.update(os.fsdecode(x) for x in data.split(b"\0") if x)
        candidates.update(tracked)
    else:
        for parent, dirs, names in os.walk(root, followlinks=False):
            rel = Path(parent).relative_to(root)
            dirs[:] = [d for d in dirs if valid((rel / d).as_posix()) and not (Path(parent) / d).is_symlink()]
            candidates.update((rel / n).as_posix() for n in names)
            if len(candidates) > MAX_COUNT * 3:
                raise ValueError("Выбери более узкую папку проекта")
    candidates.update(baseline)
    files = []
    for n in sorted(candidates.difference(skip)):
        if not valid(n):
            continue
        try:
            s = anchored(root, n).lstat()
        except FileNotFoundError:
            continue
        except ValueError:
            if n in baseline:
                raise
            continue
        if (managed_links and n not in baseline and n in managed_links and stat.S_ISLNK(s.st_mode)
                and os.readlink(root / n) == str(managed_links[n])):
            continue
        if stat.S_ISREG(s.st_mode) and s.st_size <= MAX_FILE:
            files.append({"path": n, "size": s.st_size, "selected": n in tracked, "tracked": n in tracked})
        elif n in baseline or exporting:
            raise ValueError("Снимок поддерживает обычные файлы до 48 МиБ. Проверь файл на VPS: " + n)
    if len(files) > MAX_COUNT:
        raise ValueError("Слишком много файлов. Выбери подпапку.")
    collisions([x["path"] for x in files])
    return files


def signature(data, ex):
    return [hashlib.sha256(data).hexdigest(), bool(ex), len(data)]


class FileReviewRequired(ValueError):
    def __init__(self, flagged):
        self.flagged = flagged
        super().__init__("Обнаружен формат закрытого ключа или токена: " + next(iter(flagged)))


REVIEW_MARK = b"vpsdesk-reviewed-sha256:"


def pack(root, names, out, *, approvals=None, returning=()):
    if len(names) > MAX_COUNT:
        raise ValueError("Слишком много файлов")
    collisions(names)
    total = 0
    manifest = {}
    flagged = {}
    approvals = approvals or {}
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
        for n in sorted(names):
            v = read_file(root, n)
            if v is None:
                raise ValueError("Файл удалён во время создания снимка: " + n)
            b, ex = v
            total += len(b)
            if total > MAX_TOTAL:
                raise ValueError("Снимок превышает 240 МиБ. Выбери меньше файлов.")
            info = zipfile.ZipInfo(n)
            sig = signature(b, ex)
            if SECRET.search(b) and n not in returning:
                if approvals.get(n) != sig[0]:
                    flagged[n] = sig[0]
                    continue
                info.comment = REVIEW_MARK + sig[0].encode("ascii")
            info.create_system = 3
            info.external_attr = (0o100755 if ex else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, b)
            manifest[n] = sig
    if flagged:
        raise FileReviewRequired(flagged)
    return manifest


def inspect_archive(archive, extract=None, *, initial_reviews=None, returning=()):
    if Path(archive).stat().st_size > MAX_WIRE:
        raise ValueError("Слишком большой архив")
    manifest = {}
    total = 0
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        if len(infos) > MAX_COUNT:
            raise ValueError("Слишком много файлов")
        for i in infos:
            n = i.filename
            mode = i.external_attr >> 16
            total += i.file_size
            if (
                n != i.orig_filename
                or not valid(n)
                or n in manifest
                or stat.S_IFMT(mode) != stat.S_IFREG
                or i.file_size > MAX_FILE
                or total > MAX_TOTAL
            ):
                raise ValueError("Снимок содержит недопустимую запись")
            b = z.read(i)
            ex = bool(mode & 0o111)
            manifest[n] = signature(b, ex)
            if SECRET.search(b) and n not in returning:
                # Only the initial archive sent by the Mac can register a decision.
                if initial_reviews is None or i.comment != REVIEW_MARK + manifest[n][0].encode("ascii"):
                    raise ValueError("В снимке обнаружен формат секрета: " + n)
                initial_reviews.add(n)
            if extract:
                p = anchored(extract, n)
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("xb") as f:
                    f.write(b)
                p.chmod(0o700 if ex else 0o600)
        collisions(manifest)
    return manifest


def content(z, n):
    if n not in z.NameToInfo:
        return None
    i = z.getinfo(n)
    return z.read(i), bool(i.external_attr >> 16 & 0o111)


def diff_parts(before, after):
    a = before[0] if before else b""
    b = after[0] if after else b""
    if max(len(a), len(b)) > 2 * 1024**2 or b"\0" in a or b"\0" in b:
        return None
    try:
        old = a.decode("utf8").splitlines(True)
        new = b.decode("utf8").splitlines(True)
    except UnicodeDecodeError:
        return None
    groups = list(difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(3))
    return old, new, groups


def hunk_text(old, new, group):
    def displayed(line):
        if line.endswith("\r\n"):
            return line[:-2] + " ⟨CRLF⟩"
        if line.endswith("\n"):
            return line[:-1]
        return line + " ⟨без перевода строки⟩"

    lines = []
    for op, a, b, c, d in group:
        if op in ("equal", "delete", "replace"):
            lines.extend((" " if op == "equal" else "-") + displayed(line) for line in old[a:b])
        if op in ("insert", "replace"):
            lines.extend("+" + displayed(line) for line in new[c:d])
    return {
        "oldStart": group[0][1] + 1,
        "newStart": group[0][3] + 1,
        "at": "−%s  +%s" % (group[0][1] + 1, group[0][3] + 1),
        "lines": lines,
    }


def partial(before, after, indices):
    if indices is None:
        return after
    parts = diff_parts(before, after)
    if before is None or after is None or parts is None:
        raise ValueError("Доступна только приёмка целого файла")
    old, new, groups = parts
    if not indices or any(type(i) != int or not 0 <= i < len(groups) for i in indices):
        raise ValueError("Недопустимый фрагмент")
    result = list(old)
    for i in sorted(set(indices), reverse=True):
        g = groups[i]
        result[g[0][1] : g[-1][2]] = new[g[0][3] : g[-1][4]]
    return "".join(result).encode(), before[1]


_ANY = object()


def atomic_write(root, name, value, expected=_ANY):
    p = anchored(root, name)

    def check():
        if expected is not _ANY and read_file(root, name) != expected:
            raise ValueError("Файл изменился на Mac: " + name)

    if value is None:
        check()
        p.unlink()
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    anchored(root, name)
    current = p.lstat().st_mode if p.exists() else 0o644
    if p.is_symlink():
        raise ValueError("Ссылка в месте назначения")
    fd, tmp = tempfile.mkstemp(prefix="vpsdesk-tmp-", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(value[0])
            f.flush()
            os.fsync(f.fileno())
            if sys.platform == "darwin" and p.exists():
                # Preserve ACLs and extended attributes, including cloud-storage metadata.
                import ctypes

                native = ctypes.CDLL(None, use_errno=True)
                oldfd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    if native.fcopyfile(oldfd, f.fileno(), None, 1 | 4) != 0:
                        raise OSError(ctypes.get_errno(), "Не удалось сохранить атрибуты файла")
                finally:
                    os.close(oldfd)
            execute = (current & 0o111) or ((current & 0o444) >> 2) or 0o100
            os.fchmod(f.fileno(), (current & 0o666) | (execute if value[1] else 0))
        check()
        if expected is None:
            os.link(tmp, p, follow_symlinks=False)
        else:
            os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
