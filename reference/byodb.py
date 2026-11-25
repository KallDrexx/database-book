#!/usr/bin/env python3
"""Private reference implementation of ByoDB (skeleton). Python 3 stdlib only."""
import argparse
import sys

VALUE_FLAGS = ["--data-dir", "--page-size", "--pool-size", "--eviction", "--work-mem",
               "--fsync", "--group-commit-us", "--listen", "--replicate-from",
               "--concurrency", "--crash-after-page-writes", "--crash-after-wal-flushes",
               "--torn-write-at"]
SWITCH_FLAGS = ["--sync-commit"]


def parse_args(argv):
    ap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for f in VALUE_FLAGS:
        ap.add_argument(f, default=None)
    for f in SWITCH_FLAGS:
        ap.add_argument(f, action="store_true")
    ns, extra = ap.parse_known_args(argv)  # unknown flags: accepted and ignored
    return ns


def escape(s):
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


class Server:
    def __init__(self, args, out):
        self.args, self.out = args, out
        self.done = False

    def emit(self, *lines):
        self.out.write("".join(l + "\n" for l in lines))
        self.out.flush()

    def handle(self, line):
        if line.startswith("."):
            cmd, _, rest = line.partition(" ")
            if cmd == ".ping":
                return self.emit("OK pong")
            if cmd == ".echo":
                return self.emit("| " + escape(rest), "OK")
            if cmd == ".exit":
                self.done = True
                return None
        self.emit("ERR syntax: unrecognized input: %s" % line[:60])

    def run(self, stdin):
        for raw in stdin:
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            self.handle(line.strip() if not line.startswith(".echo") else line)
            if self.done:
                break


def main():
    args = parse_args(sys.argv[1:])
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    Server(args, sys.stdout).run(sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
