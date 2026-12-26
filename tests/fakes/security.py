"""A fake macOS `security` that keeps its items in the JSON file `$FAKE_KEYCHAIN`, and each
call's arguments in the file beside it, `calls`. With `locked` there too, nothing can be read."""

import json
import os
import shlex
import sys
from pathlib import Path

store = Path(os.environ["FAKE_KEYCHAIN"])
with store.with_name("calls").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")


def run(args):
    items = json.loads(store.read_text()) if store.exists() else {}
    if store.with_name("locked").exists():
        return 36
    given = dict(zip(args, args[1:], strict=False))
    item = f"{given.get('-s')}/{given.get('-a')}"
    if args[0] == "find-generic-password":
        if item not in items:
            return 44
        print(items[item])
        return 0
    if args[0] == "add-generic-password" and (item not in items or "-U" in args):
        store.write_text(json.dumps({**items, item: given["-w"]}))
        return 0
    if args[0] == "delete-generic-password":
        if item not in items:
            return 44
        store.write_text(json.dumps({k: v for k, v in items.items() if k != item}))
        return 0
    return 45


if sys.argv[1:] == ["-i"]:
    for line in sys.stdin:
        run(shlex.split(line))
else:
    sys.exit(run(sys.argv[1:]))
