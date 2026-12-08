"""Install the project-owned workers in the login user's home on ai-vps."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORKERS = ("fileset.py", "project_logs.py", "project_mcp.py", "providers.py", "quota.py", "remote.py", "terminal_session.py", "workspace_sync.py")
SSH = [
    "/usr/bin/ssh",
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ConnectTimeout=8",
    "ai-vps",
]


def version(files):
    return "1.0-" + hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]


def install(files, release, *, configure_agent=True):
    import os
    import shutil
    import tempfile

    if tuple(sorted(files)) != WORKERS or release != version(files):
        raise ValueError("Invalid release manifest")
    os.umask(0o077)
    base = Path.home() / ".local/share/vps-desk"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = base / release
    if not target.exists():
        tmp = Path(tempfile.mkdtemp(dir=base, prefix=".install-"))
        try:
            for name, data in files.items():
                compile(data, name, "exec")
                (tmp / name).write_text(data)
            try:
                tmp.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    if target.is_symlink() or any((target / name).read_text() != data for name, data in files.items()):
        raise ValueError("Existing release differs from manifest")
    if not configure_agent:
        return
    # Reserve only the application's two unique read-tool names in Antigravity.
    # An existing user configuration always takes precedence.
    settings = Path.home() / ".gemini/antigravity-cli/settings.json"
    rules = ["mcp(vpsdesk_project_logs/read_logs)", "mcp(vpsdesk_project_logs/log_result)"]
    settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with settings.open("x") as f:
            json.dump({"permissions": {"allow": rules}}, f, indent=2)
    except FileExistsError:
        pass
    print(json.dumps({"installed": release, "health": True}))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--receiver":
        payload = json.load(sys.stdin)
        install(payload["files"], payload["release"], configure_agent=payload.get("configure_agent", True))
        return
    files = {name: (ROOT / name).read_text() for name in WORKERS}
    release = version(files)
    if sys.argv[1:] == ["--version-file"]:
        (ROOT / "release").write_text(release + "\n")
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: python3 deploy.py [--version-file]")
    send(SSH)


def send(ssh, *, update_only=False):
    files = {name: (ROOT / name).read_text() for name in WORKERS}
    release = version(files)
    if (ROOT / "release").read_text().strip() != release:
        raise ValueError("Refresh the local release file before installation")
    import shlex

    # Send source code and payload on separate channels of a single SSH command.
    receiver = (ROOT / "deploy.py").read_text()
    runner = (
        "import sys;from pathlib import Path;__file__='deploy.py';sys.argv=['deploy.py','--receiver'];exec("
        + repr(receiver)
        + ")"
    )
    subprocess.run(
        ssh + ["/usr/bin/python3 -E -s -c " + shlex.quote(runner)],
        input=json.dumps({"files": files, "release": release, "configure_agent": not update_only}),
        text=True,
        capture_output=update_only,
        check=True,
        timeout=60,
    )


if __name__ == "__main__":
    main()
