#!/usr/bin/env python3
"""Private reference implementation of ByoDB. Python 3 stdlib only.

Chapter 1: process skeleton, flag parsing, line protocol, .ping/.echo/.exit.
Chapter 2: value, row and key codecs (.encode, .decode, .encode_row, .decode_row, .encode_key).
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codec  # noqa: E402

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
        if name in self.CODEC_COMMANDS:
            try:
                rows = getattr(self, self.CODEC_COMMANDS[name])(rest if sep else "")
            except codec.CodecError as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, "OK")
        return self.syntax("unknown command: %s" % name[:60])

    CODEC_COMMANDS = {".encode": "cmd_encode", ".decode": "cmd_decode",
                      ".encode_row": "cmd_encode_row", ".decode_row": "cmd_decode_row",
                      ".encode_key": "cmd_encode_key"}

    @staticmethod
    def _args(rest, n):
        toks = codec.tokenize(rest)
        if len(toks) != n:
            raise codec.syntax("expected %d arguments, got %d" % (n, len(toks)))
        return toks

    def cmd_encode(self, rest):
        t, lit = self._args(rest, 2)
        lit = codec.parse_literal(lit)
        if t == "VARINT":
            if lit[0] != "int" or not 0 <= lit[1] < 2**64:
                raise codec.type_err("VARINT needs an integer in 0 .. 2^64-1")
            return ["| " + codec.enc_value(t, lit[1]).hex()]
        if "," in t:
            raise codec.type_err("one type expected")
        codec.parse_types(t)
        return ["| " + codec.enc_value(t, codec.coerce(t, lit, False)).hex()]

    def cmd_decode(self, rest):
        t, h = self._args(rest, 2)
        if t != "VARINT":
            if "," in t:
                raise codec.type_err("one type expected")
            codec.parse_types(t)
        buf = codec.parse_hex(h)
        v, pos = codec.dec_value(t, buf)
        if pos != len(buf):
            raise codec.type_err("trailing bytes after value")
        return ["| " + codec.fmt_cell("INTEGER" if t == "VARINT" else t, v)]

    def _typed_literals(self, rest, allow_null):
        toks = codec.tokenize(rest)
        if len(toks) < 2:
            raise codec.syntax("expected <types> <literals...>")
        types = codec.parse_types(toks[0])
        lits = [codec.parse_literal(x) for x in toks[1:]]
        if len(lits) != len(types):
            raise codec.type_err("%d types but %d literals" % (len(types), len(lits)))
        return types, [codec.coerce(t, l, allow_null) for t, l in zip(types, lits)]

    def cmd_encode_row(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_row(types, vals).hex()]

    def cmd_decode_row(self, rest):
        t, h = self._args(rest, 2)
        types = codec.parse_types(t)
        vals = codec.dec_row(types, codec.parse_hex(h))
        return ["| " + "|".join(codec.fmt_cell(a, b) for a, b in zip(types, vals))]

    def cmd_encode_key(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_key(types, vals).hex()]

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
