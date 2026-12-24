"""A fake `hf` (its bucket commands, as hf 2.1.1 answers them) on a folder, `$FAKE_HF`:

    bucket/<user>/<name>/…   the buckets' files
    calls                    each call's arguments, one JSON list a line
    settings.json            {"private": …, "user": …, "fail": {"<command>": "<stderr>"}}
    hang                     while it's there, a `sync` or `cp` that sends copies one file, then
                             waits
"""

import datetime
import fnmatch
import json
import os
import shutil
import sys
import time
from pathlib import Path

root = Path(os.environ["FAKE_HF"])
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\n")
settings = {"private": True, "user": "you", "fail": {}}
if (root / "settings.json").exists():
    settings.update(json.loads((root / "settings.json").read_text()))
if "HF_TOKEN" in " ".join(args):
    sys.exit("a token on the command line")
command = args[1]
flags = [a for a in args[2:] if a.startswith("-")]
plain = [a for i, a in enumerate(args[2:]) if not a.startswith("-")
         and args[i + 1] != "--filter-from"]
if command in settings["fail"]:
    print(settings["fail"][command], file=sys.stderr)
    sys.exit(1)


def local(where):
    return root / "bucket" / where.removeprefix("hf://buckets/")


def stamp(file):
    when = datetime.datetime.fromtimestamp(file.stat().st_mtime, datetime.UTC)
    return when.isoformat()


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    while (root / "hang").exists() and target.is_relative_to(root):
        time.sleep(0.05)


if args[0] == "auth":
    if not settings["user"]:
        sys.exit("Error: Not logged in")
    print(json.dumps({"user": settings["user"], "orgs": [], "endpoint": "https://example.com"}))
elif command == "create":
    assert "--private" in flags and "--exist-ok" in flags
    local(plain[0]).mkdir(parents=True, exist_ok=True)
elif command == "info":
    if not local(plain[0]).is_dir():
        sys.exit("Error: 404 Not Found")
    print(json.dumps({"id": plain[0], "private": settings["private"], "size": 0}))
elif command == "list":
    bucket = root / "bucket" / Path(*Path(plain[0].removeprefix("hf://buckets/")).parts[:2])
    folder = local(plain[0])
    found = sorted(folder.rglob("*") if "-R" in flags else folder.glob("*")) \
        if folder.is_dir() else []
    entries = [{"type": "file", "path": f.relative_to(bucket).as_posix(),
                "size": f.stat().st_size, "mtime": stamp(f), "xet_hash": "x",
                "uploaded_at": stamp(f)} if f.is_file()
               else {"type": "directory", "path": f.relative_to(bucket).as_posix()}
               for f in found if f.is_file() or "-R" not in flags]
    if entries:
        print(json.dumps(entries))
elif command == "cp":
    ends = [local(p) if p.startswith("hf://") else Path(p) for p in plain]
    if not ends[0].is_file():
        sys.exit("Error: 404 Not Found")
    copy(*ends)
elif command == "sync":
    assert "--no-delete" in flags
    source, target = (local(p) if p.startswith("hf://") else Path(p) for p in plain)
    rules = []
    if "--filter-from" in args:
        rules = [line.split(" ", 1) for line in
                 Path(args[args.index("--filter-from") + 1]).read_text().splitlines()]
    for file in sorted(f for f in source.rglob("*") if f.is_file()):
        path = file.relative_to(source).as_posix()
        if next((r for r, pattern in rules if fnmatch.fnmatch(path, pattern)), "+") == "-":
            continue
        there = target / path
        if there.exists() and there.stat().st_size == file.stat().st_size \
                and file.stat().st_mtime <= there.stat().st_mtime + 1:
            continue
        copy(file, there)
elif command == "remove":
    assert "--yes" in flags
    target = local(plain[0])
    if target.is_dir():
        assert "--recursive" in flags
        shutil.rmtree(target)
    else:
        target.unlink()
else:
    sys.exit(f"No such command '{command}'")
