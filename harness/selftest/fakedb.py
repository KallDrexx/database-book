#!/usr/bin/env python3
"""Tiny fake database used only to test the harness runner itself."""
import os
import sys

args = sys.argv[1:]
data = args[args.index("--data-dir") + 1] if "--data-dir" in args else "."
os.makedirs(data, exist_ok=True)
path = os.path.join(data, "kv.log")
reads = 0
session, lock_owner, waiters = 1, None, []


def load():
    d = {}
    if os.path.exists(path):
        for l in open(path, encoding="utf-8"):
            k, _, v = l.rstrip("\n").partition("\t")
            d[k] = v
    return d


def out(*ls):
    sys.stdout.write("".join(l + "\n" for l in ls))
    sys.stdout.flush()


for raw in sys.stdin:
    line = raw.rstrip("\n")
    if not line.strip():
        continue
    cmd, _, rest = line.partition(" ")
    if cmd == ".ping":
        out("OK pong")
    elif cmd == ".exit":
        break
    elif cmd == ".echo":
        out("| " + rest.replace("\\", "\\\\").replace("|", "\\|"), "OK")
    elif cmd == ".put":
        k, _, v = rest.partition(" ")
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s\t%s\n" % (k, v))
            f.flush()
            os.fsync(f.fileno())
        out("OK")
    elif cmd == ".rows":
        d = load()
        out(*["| %s|%s" % (k, v) for k, v in d.items()], "OK %d rows" % len(d))
    elif cmd == ".flags":
        # the driver adds "--fsync off" on its own (chapter 20); the script's own flags are what this shows
        skip = ("--data-dir", "--fsync")
        shown = [a for i, a in enumerate(args) if a not in skip and (i == 0 or args[i - 1] not in skip)]
        out(*["| " + a for a in shown], "OK")
    elif cmd == ".nulls":
        out("| 1|\\N", "| 2|2.50", "OK 2 rows")
    elif cmd == ".fail":
        out("ERR %s: nope" % (rest or "name"))
    elif cmd == ".stats":
        reads += 1
        out("| disk_reads=%d" % reads, "| disk_writes=0", "OK")
    elif cmd == ".session":
        session = int(rest)
        out("OK")
    elif cmd == ".lock":
        if lock_owner is None or lock_owner == session:
            lock_owner = session
            out("OK")
        else:
            waiters.append(session)
            out("WAIT")
    elif cmd == ".unlock":
        lock_owner = None
        out("OK")
        if waiters:
            lock_owner = waiters.pop(0)
            out("[s%d] | got-lock" % lock_owner, "[s%d] OK 1 rows" % lock_owner)
    else:
        out("ERR syntax: unknown command")
