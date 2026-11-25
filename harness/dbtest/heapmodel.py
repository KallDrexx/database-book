"""Helpers for chapter 5 tests: a command wrapper for `.heap` and a dictionary model of one heap.

The model knows only what the book guarantees (Chapter 5, Project): a record is addressed by the RID
that `.heap insert` returned, nothing about where it lives, and `.heap scan` lists every live record
once under that RID. It knows nothing about page layout, forwarding stubs or the free-space map.
"""
import re

from .assertions import TestFailure

RID = re.compile(r"^[0-9]+:[0-9]+$")


def expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def trunc(s, n=70):
    s = str(s)
    return s if len(s) <= n else s[:n] + "...(%d chars)" % len(s)


class Heap:
    """Wraps a DB: sends the .heap commands and checks the shape of every reply."""

    def __init__(self, db):
        self.db = db

    def insert(self, data):
        r = self.db.send(".heap insert " + data.hex())
        expect(r.kind == "OK" and not r.rows and RID.match(r.detail),
               ".heap insert should answer OK <page>:<slot>", "OK <page>:<slot>", trunc(r.text()))
        return r.detail

    def insert_err(self, data):
        return self.db.send(".heap insert " + data.hex())

    def get(self, rid):
        return self.db.send(".heap get " + rid)

    def read(self, rid):
        """Bytes of a record that must exist."""
        r = self.get(rid)
        expect(r.ok and len(r.rows) == 1 and r.rows[0].startswith("| "),
               ".heap get %s should return one row line and OK" % rid, "| <hex> / OK", trunc(r.text()))
        return bytes.fromhex(r.rows[0][2:])

    def update(self, rid, data):
        return self.db.send(".heap update %s %s" % (rid, data.hex()))

    def delete(self, rid):
        return self.db.send(".heap delete " + rid)

    def scan(self):
        """Parse `.heap scan` into {rid: bytes}; checks the row shape, the count and uniqueness."""
        r = self.db.send(".heap scan")
        expect(r.ok, ".heap scan failed", "OK <n> rows", trunc(r.text()))
        out = {}
        for line in r.rows:
            cells = line[2:].split("|")
            expect(len(cells) == 2 and RID.match(cells[0]), "a scan row is '| <rid>|<hex>'", "| 2:0|ab", trunc(line))
            expect(cells[0] not in out, ".heap scan listed %s twice" % cells[0], "each record once", cells[0])
            out[cells[0]] = bytes.fromhex(cells[1])
        expect(r.status == "OK %d rows" % len(out), ".heap scan status should count its rows",
               "OK %d rows" % len(out), r.status)
        return out

    def page_count(self):
        r = self.db.send(".page count")
        expect(r.kind == "OK" and r.detail.isdigit(), ".page count", "OK <n>", r.status)
        return int(r.detail)

    def cost(self, cmd):
        """Run a raw command after `.stats reset`; return (response, disk_reads, disk_writes)."""
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")
        r = self.db.send(cmd)
        s = self.db.stats()
        return r, s["disk_reads"], s["disk_writes"]

    def warm(self, rid=None):
        """First use after a start may load bookkeeping; do one harmless read before measuring."""
        self.db.send(".heap get " + (rid or "1:0"))


class HeapModel:
    def __init__(self):
        self.recs = {}            # rid -> bytes

    def pick(self, rng):
        return rng.choice(sorted(self.recs))

    def check_scan(self, heap, what):
        got = heap.scan()
        if got != self.recs:
            missing = sorted(set(self.recs) - set(got))[:3]
            extra = sorted(set(got) - set(self.recs))[:3]
            wrong = [k for k in got if k in self.recs and got[k] != self.recs[k]][:3]
            raise TestFailure("%s: .heap scan differs from the model (%d records expected, %d returned)"
                              % (what, len(self.recs), len(got)),
                              "missing %s, wrong content %s" % (missing, wrong), "unexpected %s" % extra)

    def check_all(self, heap, what):
        """Every live record reads back through `.heap get`, and the scan agrees."""
        for rid, data in self.recs.items():
            got = heap.read(rid)
            expect(got == data, "%s: .heap get %s" % (what, rid), trunc(data.hex()), trunc(got.hex()))
        self.check_scan(heap, what)


def rand_bytes(rng, n):
    return bytes(rng.randrange(256) for _ in range(n)) if n < 64 else rng.randbytes(n)
