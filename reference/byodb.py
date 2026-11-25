#!/usr/bin/env python3
"""Private reference implementation of ByoDB. Python 3 stdlib only.

Chapter 1: process skeleton, flag parsing, line protocol, .ping/.echo/.exit.
"""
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
    ns, _extra = ap.parse_known_args(argv)  # unknown flags: accepted and ignored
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

    def syntax(self, msg):
        self.emit("ERR syntax: " + msg)

    def handle(self, line):
        """Dispatch one non-blank request line (no line terminator)."""
        if not line.startswith("."):
            return self.syntax("not a meta-command: %s" % line[:60].replace("\n", " "))
        name, sep, rest = line.partition(" ")
        if name == ".ping":
            if sep:
                return self.syntax(".ping takes no arguments")
            return self.emit("OK pong")
        if name == ".echo":
            return self.emit("| " + escape(rest), "OK")
        if name == ".exit":
            if sep:
                return self.syntax(".exit takes no arguments")
            self.done = True
            return self.emit("OK")
        return self.syntax("unknown command: %s" % name[:60])

    def run(self, stdin):
        for raw in stdin:
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.syntax("request is not valid UTF-8")
                continue
            if not line.strip(" \t"):
                continue
            self.handle(line)
            if self.done:
                break


def main():
    args = parse_args(sys.argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    Server(args, sys.stdout).run(sys.stdin.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
