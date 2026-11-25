"""Helpers for chapter 8 tests: a wrapper for the `.btree` commands, a dictionary model, and the
fanout and height formulas of the chapter's Performance section (P.6 of the Project).

The model knows only what the book guarantees: a key maps to one INTEGER value, a duplicate key is
refused, `.btree get` finds exactly the keys inserted, and `.btree stats` reports height, nodes,
leaves and keys. It knows nothing about page layout.
"""
import math

from . import gen
from .assertions import TestFailure
from .heapmodel import expect, trunc
from .models import SortedMapModel

STATS_KEYS = ["height", "nodes", "leaves", "keys"]
NODE_HEADER_BUDGET, ENTRY_BUDGET = 32, 8   # the overhead budget of chapter 8, Concepts 4 and P.3.4
VALUE_BYTES, CHILD_BYTES = 8, 4


def key_bytes(typ, v=None, text_len=None):
    """Encoded key size (chapter 2) of one value: 9 for INTEGER and REAL, 2 for BOOLEAN, 3 + n for ASCII TEXT."""
    if typ in ("INTEGER", "REAL"):
        return 9
    if typ == "BOOLEAN":
        return 2
    n = text_len if text_len is not None else len(v.encode("utf-8")) + v.encode("utf-8").count(0)
    return 3 + n


def leaf_capacity(page_size, k):
    """Entries a leaf must be able to hold: floor((P - 32) / (k + 8 + 8))."""
    return (page_size - NODE_HEADER_BUDGET) // (k + VALUE_BYTES + ENTRY_BUDGET)


def max_children(page_size, k):
    """Children an internal node must be able to hold: floor((P - 32) / (k + 4 + 8)) + 1."""
    return (page_size - NODE_HEADER_BUDGET) // (k + CHILD_BYTES + ENTRY_BUDGET) + 1


def height_bound(page_size, k, n):
    """ceil(log_{f/2}(N)) + 1, at least 1 (AGENTS.md ch 8 validation)."""
    half = max_children(page_size, k) / 2
    h = 0
    while half ** h < n:
        h += 1
    return h + 1


def leaf_bound(page_size, k, n):
    """No more leaves than N / floor(c / 2) rounded up: every leaf but a lone root is at least half full."""
    return -(-n // max(1, leaf_capacity(page_size, k) // 2))


def lit(typ, v):
    return gen.meta_literal(v)


class Tree:
    """Sends the .btree commands for one tree and checks the shape of every reply."""

    def __init__(self, db, name, typ):
        self.db, self.name, self.typ = db, name, typ

    def create(self):
        r = self.db.send(".btree create %s %s" % (self.name, self.typ))
        expect(r.status == "OK" and not r.rows, ".btree create %s %s should answer OK" % (self.name, self.typ),
               "OK", trunc(r.text()))
        return self

    def cmd_insert(self, k, v):
        return ".btree insert %s %s %d" % (self.name, lit(self.typ, k), v)

    def cmd_get(self, k):
        return ".btree get %s %s" % (self.name, lit(self.typ, k))

    def insert(self, k, v):
        """Send one insert; return the response (the caller decides whether it must succeed)."""
        return self.db.send(self.cmd_insert(k, v))

    def get(self, k):
        r = self.db.send(self.cmd_get(k))
        return self.parse_get(k, r)

    def parse_get(self, k, r):
        expect(r.ok, ".btree get %s %s failed" % (self.name, trunc(k)), "OK 0 rows / OK 1 rows", trunc(r.text()))
        if r.status == "OK 0 rows":
            expect(not r.rows, "a miss has no row line", "OK 0 rows", trunc(r.text()))
            return None
        expect(r.status == "OK 1 rows" and len(r.rows) == 1 and r.rows[0].startswith("| ")
               and r.rows[0][2:].lstrip("-").isdigit(),
               ".btree get on a present key: one row line '| <value>', then OK 1 rows", "| <int>\nOK 1 rows",
               trunc(r.text()))
        return int(r.rows[0][2:])

    def stats(self):
        r = self.db.send(".btree stats " + self.name)
        expect(r.ok and not r.detail and len(r.rows) == 4, ".btree stats: four rows then OK",
               "| height=<n>\n| nodes=<n>\n| leaves=<n>\n| keys=<n>\nOK", trunc(r.text()))
        out = {}
        for want, row in zip(STATS_KEYS, r.rows):
            k, _, v = row[2:].partition("=")
            expect(k == want and v.isdigit(), ".btree stats row %d should be '| %s=<n>'" % (len(out) + 1, want),
                   "| %s=<n>" % want, trunc(row))
            out[k] = int(v)
        return out

    def check(self, what=""):
        r = self.db.send(".btree check " + self.name)
        expect(r.status == "OK" and not r.rows, "%s: .btree check %s should answer OK" % (what, self.name),
               "OK", trunc(r.text()))

    def cost(self, cmd):
        """Run a command after `.stats reset`; return (response, disk_reads, disk_writes)."""
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")
        r = self.db.send(cmd)
        s = self.db.stats()
        return r, s["disk_reads"], s["disk_writes"]

    def warm(self):
        """The first .btree command after a start may load the registry; do a harmless one before measuring."""
        self.db.send(".btree stats " + self.name)

    def bulk_insert(self, model, items, batch=400):
        """Pipelined inserts of (key, value) pairs; every answer must agree with the model."""
        for i in range(0, len(items), batch):
            chunk = items[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_insert(k, v) for k, v in chunk])
            for (k, v), r in zip(chunk, resps):
                fresh = model.insert(k, v)
                if fresh:
                    expect(r.status == "OK" and not r.rows, "insert of a new key %s should answer OK" % trunc(k),
                           "OK", trunc(r.text()))
                else:
                    expect(r.kind == "ERR" and r.category == "constraint",
                           "insert of the existing key %s should be ERR constraint" % trunc(k),
                           "ERR constraint", trunc(r.text()))

    def verify_gets(self, model, probes, what, batch=400):
        """Every key in `probes` (present or absent) must answer exactly as the model says."""
        for i in range(0, len(probes), batch):
            chunk = probes[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_get(k) for k in chunk])
            for k, r in zip(chunk, resps):
                got, want = self.parse_get(k, r), model.get(k)
                if got != want:
                    raise TestFailure("%s: .btree get %s %s" % (what, self.name, trunc(lit(self.typ, k))),
                                      "%s" % ("(no row)" if want is None else want),
                                      "%s" % ("(no row)" if got is None else got))

    def check_all(self, model, k_bytes, page_size, what, probes=None):
        """check, stats against the model and the formulas, and a sample of gets."""
        self.check(what)
        st = self.stats()
        expect(st["keys"] == len(model), "%s: .btree stats keys" % what, len(model), st["keys"])
        hb = height_bound(page_size, k_bytes, len(model))
        expect(1 <= st["height"] <= hb, "%s: height of a tree of %d keys at page size %d" % (what, len(model), page_size),
               "1 <= height <= %d" % hb, st["height"])
        expect(1 <= st["leaves"] <= st["nodes"], "%s: leaves and nodes" % what, "1 <= leaves <= nodes", st)
        if probes is not None:
            self.verify_gets(model, probes, what)
        return st


def rand_keys(rng, typ, n, space=None):
    """n distinct-ish random keys of a type (duplicates possible for small spaces)."""
    if typ == "INTEGER":
        space = space or 10 ** 9
        return [rng.randrange(-space, space) for _ in range(n)]
    if typ == "REAL":
        return [rng.choice([rng.uniform(-1e6, 1e6), float(rng.randint(-50, 50)), rng.uniform(-1, 1)]) for _ in range(n)]
    if typ == "BOOLEAN":
        return [rng.random() < .5 for _ in range(n)]
    return [gen.rand_unicode_text(rng, rng.choice([3, 12, 28])) for _ in range(n)]


def new_model():
    return SortedMapModel()
