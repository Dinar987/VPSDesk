"""Prepare bundled CPython and check macOS release archives."""
import argparse
import ast
import pprint
import sys
import zipfile
from pathlib import Path


PREFIX_MARKER = "@VPSDESK_PYTHON_PREFIX@"
HOME_PREFIXES = tuple("/users/".encode(enc) for enc in ("ascii", "utf-16le", "utf-16be"))


def relocate_sysconfig(stdlib):
    configs = list(stdlib.glob("_sysconfigdata_*.py"))
    if not configs:
        raise ValueError("Missing CPython sysconfig data")
    for config in configs:
        tree = ast.parse(config.read_text(encoding="utf-8"))
        values, = [ast.literal_eval(node.value) for node in tree.body
                   if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                   and any(isinstance(t, ast.Name) and t.id == "build_time_vars" for t in node.targets)]
        prefix = values["prefix"]
        if prefix == PREFIX_MARKER:
            continue
        if not isinstance(prefix, str) or not prefix.startswith("/") or prefix == "/":
            raise ValueError("Unexpected CPython build prefix")
        for key, value in values.items():
            if isinstance(value, str):
                values[key] = value.replace(prefix, PREFIX_MARKER)
        config.write_text(
            "# Resolve bundled CPython paths from its current location.\n"
            "import sys\n\nbuild_time_vars = " + pprint.pformat(values) + "\n\n"
            "for key, value in build_time_vars.items():\n"
            "    if isinstance(value, str):\n"
            f"        build_time_vars[key] = value.replace({PREFIX_MARKER!r}, sys.base_prefix)\n",
            encoding="utf-8",
        )


def has_home_path(data):
    # CPython includes this Windows example in ntpath.py and its frozen bytecode.
    data = data.replace(b"splitroot('C:/Users/Barney')", b"").lower()
    return any(prefix in data for prefix in HOME_PREFIXES)


def check_archive(archive):
    problems = []
    with zipfile.ZipFile(archive) as release:
        if has_home_path(release.comment):
            problems.append("archive comment")
        for item in release.infolist():
            if has_home_path(("/" + item.filename).encode()):
                problems.append("entry name (redacted)")
            elif item.filename.startswith("__MACOSX/") or Path(item.filename).name.startswith("._"):
                problems.append("macOS resource fork")
            elif has_home_path(item.extra) or has_home_path(item.comment) or has_home_path(release.read(item)):
                problems.append(item.filename)
    if problems:
        raise ValueError("Release contains a home path or macOS metadata:\n" + "\n".join(problems))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["relocate-sysconfig", "check-zip"])
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "relocate-sysconfig":
            relocate_sysconfig(args.path)
        else:
            check_archive(args.path)
            print("ZIP passed the macOS home path check.")
    except (ValueError, zipfile.BadZipFile) as error:
        sys.exit(str(error))
