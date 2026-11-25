"""Helpers for chapter 8 and 9 tests: a wrapper for the `.btree` commands, a dictionary model, and the
fanout, height, fill and range-cost formulas of the chapters' Performance sections (P.6 of the Project).

The model knows only what the book guarantees: a key maps to one INTEGER value, a duplicate key is
refused, `.btree get` finds exactly the keys inserted, and `.btree stats` reports height, nodes,
leaves and keys. It knows nothing about page layout.
"""
import math

from . import gen, protocol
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


def height_bound(page_size, k, n, div=2):
    """ceil(log_{f/2}(N)) + 1, at least 1 (AGENTS.md ch 8 validation). After deletes (chapter 9) nodes
    are only guaranteed a third full, so the base is f/3 (div=3)."""
    half = max_children(page_size, k) / div
    h = 0
    while half ** h < n:
        h += 1
    return h + 1


def leaf_bound(page_size, k, n):
    """No more leaves than N / floor(c / 2) rounded up: every leaf but a lone root is at least half full."""
    return -(-n // max(1, leaf_capacity(page_size, k) // 2))


def min_leaf_entries(page_size, k):
    """Chapter 9, P.3.4: a non-root node uses at least a third of a page, so a leaf holds at least
    max(1, floor((P/3 - 32) / (k + 16))) entries."""
    return max(1, (page_size // 3 - NODE_HEADER_BUDGET) // (k + VALUE_BYTES + ENTRY_BUDGET))


def bulk_leaf_entries(page_size, k):
    """Chapter 9, P.3.5: all leaves of a bulk-loaded tree but the last two hold at least floor(0.8 c) entries."""
    return max(1, int(0.8 * leaf_capacity(page_size, k)))


def leaves_after_deletes(page_size, k, n):
    """No more leaves than ceil(N / min_leaf_entries) (a lone root leaf is the one exception)."""
    return max(1, -(-n // min_leaf_entries(page_size, k)))


def leaves_after_bulkload(page_size, k, n):
    """ceil(N / floor(0.8 c)) + 1 (chapter 9, P.3.5)."""
    return max(1, -(-n // bulk_leaf_entries(page_size, k)) + 1)


def range_read_bound(height, matches, per_leaf):
    """Chapter 9, P.5: a cold range scan reads at most height + ceil(k / m), m the fewest entries of any leaf."""
    return height + -(-matches // per_leaf)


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

    def delete(self, k):
        """Send `.btree delete`; return True if the key was present (OK 1) or False (OK 0)."""
        r = self.db.send(".btree delete %s %s" % (self.name, lit(self.typ, k)))
        return self.parse_delete(k, r)

    @staticmethod
    def parse_delete(k, r):
        expect(r.status in ("OK 0", "OK 1") and not r.rows,
               ".btree delete %s: one status line, OK 1 (removed) or OK 0 (absent)" % trunc(k),
               "OK 1 / OK 0", trunc(r.text()))
        return r.status == "OK 1"

    def cmd_delete(self, k):
        return ".btree delete %s %s" % (self.name, lit(self.typ, k))

    def cmd_range(self, lo, hi):
        f = lambda b: "*" if b is None else lit(self.typ, b)
        return ".btree range %s %s %s" % (self.name, f(lo), f(hi))

    def parse_key(self, cell):
        if self.typ == "INTEGER":
            return int(cell)
        if self.typ == "REAL":
            return float(cell)
        if self.typ == "BOOLEAN":
            expect(cell in ("true", "false"), "a BOOLEAN key prints as true or false", "true|false", cell)
            return cell == "true"
        return cell

    def parse_range(self, r, what=""):
        expect(r.ok and r.status == "OK %d rows" % len(r.rows),
               ".btree range %s: row lines then 'OK <n> rows' with n the number of rows" % what,
               "| <key>|<value> ... OK <n> rows", trunc(r.text()))
        out = []
        for line in r.rows:
            cells = protocol.parse_row(line)
            expect(len(cells) == 2 and cells[0] is not None and cells[1] is not None and
                   cells[1].lstrip("-").isdigit(), "a range row is '| <key>|<value>'", "| <key>|<int>", trunc(line))
            out.append((self.parse_key(cells[0]), int(cells[1])))
        return out

    def range(self, lo=None, hi=None):
        return self.parse_range(self.db.send(self.cmd_range(lo, hi)), "%s %s" % (trunc(lo), trunc(hi)))

    def bulkload(self, start, count):
        r = self.db.send(".btree bulkload %s %d %d" % (self.name, start, count))
        expect(r.status == "OK %d" % count and not r.rows, ".btree bulkload %d %d should answer OK %d" % (start, count, count),
               "OK %d" % count, trunc(r.text()))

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

    def bulk_delete(self, model, keys, batch=400):
        """Pipelined deletes; every answer must agree with the model."""
        for i in range(0, len(keys), batch):
            chunk = keys[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_delete(k) for k in chunk])
            for k, r in zip(chunk, resps):
                was = model.delete(k)
                got = self.parse_delete(k, r)
                expect(got == was, ".btree delete %s: OK %d expected" % (trunc(k), int(was)), "OK %d" % int(was),
                       trunc(r.text()))

    def verify_ranges(self, model, bounds, what, batch=200):
        """Every (lo, hi) pair (None = open) must return exactly the model's sorted slice."""
        for i in range(0, len(bounds), batch):
            chunk = bounds[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_range(lo, hi) for lo, hi in chunk])
            for (lo, hi), r in zip(chunk, resps):
                got = self.parse_range(r, "%s %s" % (trunc(lo), trunc(hi)))
                want = model.range(lo, hi)
                if got != want:
                    raise TestFailure("%s: .btree range %s %s %s" % (what, self.name, trunc(lit(self.typ, lo) if lo is not None else "*"),
                                                                     trunc(lit(self.typ, hi) if hi is not None else "*")),
                                      "%d rows, first %s" % (len(want), trunc(want[:2])),
                                      "%d rows, first %s" % (len(got), trunc(got[:2])))

    def check_all(self, model, k_bytes, page_size, what, probes=None, div=2):
        """check, stats against the model and the formulas, and a sample of gets."""
        self.check(what)
        st = self.stats()
        expect(st["keys"] == len(model), "%s: .btree stats keys" % what, len(model), st["keys"])
        hb = height_bound(page_size, k_bytes, len(model), div)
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
