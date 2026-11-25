"""Helpers for chapter 10 tests: a wrapper for the index commands and a model of indexed tables.

The model knows only what the book guarantees: a row is addressed by the RID `.insert` returned and keeps it
across `.update`; `.lookup` returns every row whose leading index columns equal the given values (NULL never
equals anything), in index order (the columns in order, NULL first, then RID); a unique index refuses a second row
with equal non-NULL columns; a primary key refuses NULL; `.index stats` counts one entry per live row.
It knows nothing about pages.
"""
import re

from . import gen
from .assertions import TestFailure, cells_equal
from .heapmodel import expect, trunc
from .btreemodel import height_bound, leaf_capacity
from .tablemodel import Tables, ref_cell, lit

RID = re.compile(r"^[0-9]+:[0-9]+$")
STATS_KEYS = ["height", "nodes", "leaves", "entries"]
HASH_STATS_KEYS = ["global_depth", "buckets", "splits", "entries", "overflow_pages"]   # chapter 11
RID_BUDGET = 8          # chapter 10, Performance 1: a RID costs at most 8 bytes in an index key


def parse_rid(s):
    a, b = s.split(":")
    return int(a), int(b)


def vkey(v):
    """Sort key for one column value: NULL first, then the natural order of the type."""
    return (0, 0) if v is None else (1, v)


def col_key_bytes(typ, v):
    """Encoded key bytes (chapter 2) of one column value."""
    if v is None:
        return 1
    if typ in ("INTEGER", "REAL"):
        return 9
    if typ == "BOOLEAN":
        return 2
    b = v.encode("utf-8")
    return 3 + len(b) + b.count(0)


def entry_key_bytes(types, vals):
    """`k` of chapter 10, Performance 1: the encoded columns plus the RID budget."""
    return sum(col_key_bytes(t, v) for t, v in zip(types, vals)) + RID_BUDGET


class Ix:
    """Sends the index commands and checks the shape of each reply."""

    def __init__(self, db):
        self.db = db
        self.tables = Tables(db)

    def create(self, name, table, cols, unique=False, timeout=None, hash=False):
        """`timeout` is for builds over big tables, which legitimately take longer than one ordinary command.
        `hash` (chapter 11) adds the word `hash` after `unique`."""
        r = self.db.send(".index create %s %s %s%s%s" % (name, table, ",".join(cols), " unique" if unique else "",
                                                         " hash" if hash else ""), timeout=timeout)
        expect(r.status == "OK" and not r.rows, ".index create %s should answer OK" % name, "OK", trunc(r.text()))

    def drop(self, name):
        r = self.db.send(".index drop " + name)
        expect(r.status == "OK" and not r.rows, ".index drop %s should answer OK" % name, "OK", trunc(r.text()))

    def stats(self, name):
        r = self.db.send(".index stats " + name)
        got = [x.split("=")[0] for x in (l[2:] for l in r.rows)]
        expect(r.status == "OK" and got in (STATS_KEYS, HASH_STATS_KEYS),
               ".index stats %s: four rows height=, nodes=, leaves=, entries= (a B+tree index) or five rows "
               "global_depth=, buckets=, splits=, entries=, overflow_pages= (a hash index), then OK" % name,
               "| height=<n> | nodes=<n> | leaves=<n> | entries=<n> / OK", trunc(r.text()))
        out = {}
        for line in r.rows:
            k, _, v = line[2:].partition("=")
            expect(v.isdigit(), ".index stats %s: %s must be a number" % (name, k), "<n>", line)
            out[k] = int(v)
        return out

    def lookup_cmd(self, table, index, values):
        return ".lookup %s %s %s" % (table, index, " ".join(lit(v) for v in values))

    def lookup(self, table, index, values):
        """Run .lookup; return [(rid string, [cells])] in the order the database printed them."""
        r = self.db.send(self.lookup_cmd(table, index, values))
        return self.parse_lookup(r, table, index, values)

    def parse_lookup(self, r, table="?", index="?", values=()):
        expect(r.ok and r.status == "OK %d rows" % len(r.rows),
               ".lookup %s %s %r: the status must count the row lines" % (table, index, list(values)),
               "OK %d rows" % len(r.rows), trunc(r.text()))
        out = []
        for c in r.cells():
            expect(len(c) >= 2 and c[0] is not None and RID.match(c[0]),
                   ".lookup rows are '| <page>:<slot>|<column>|...'", "| 4:7|1|x", trunc(str(c)))
            out.append((c[0], c[1:]))
        return out

    def cost(self, cmd):
        """Run a command after `.stats reset`; return (response, disk_reads, disk_writes, heap_reads)."""
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")
        r = self.db.send(cmd)
        s = self.db.stats()
        return r, s["disk_reads"], s["disk_writes"], s.get("heap_reads")

    def warm(self, table, index):
        """The first use after a start may load the catalog; do one harmless lookup before measuring."""
        self.db.send(".lookup %s %s 0" % (table, index))


class IndexedTable:
    """A table with indexes, kept in step with the database operation by operation."""

    def __init__(self, ix, name, cols, pk=()):
        self.ix, self.db, self.name = ix, ix.db, name
        self.cols = list(cols)                       # [(name, TYPE)]
        self.pos = {n: i for i, (n, _t) in enumerate(self.cols)}
        self.types = [t for _n, t in self.cols]
        self.rows = {}                               # rid string -> tuple of Python values
        self.indexes = {}                            # name -> (column names, unique)
        self.hashes = set()                          # names of the hash indexes (chapter 11)
        self.pk = list(pk)
        if self.pk:
            self.indexes[name + "_pk"] = (self.pk, True)

    def create(self):
        spec = " ".join("%s:%s%s" % (n, t, ":pk" if n in self.pk else "") for n, t in self.cols)
        r = self.db.send(".table create %s %s" % (self.name, spec))
        expect(r.status == "OK", ".table create %s" % self.name, "OK", trunc(r.text()))
        return self

    def add_index(self, name, cols, unique=False, hash=False):
        self.ix.create(name, self.name, cols, unique, hash=hash)
        self.indexes[name] = (list(cols), unique)
        if hash:
            self.hashes.add(name)

    def drop_index(self, name):
        self.ix.drop(name)
        del self.indexes[name]
        self.hashes.discard(name)

    # -- model rules ------------------------------------------------------------------------
    def colvals(self, row, cols):
        return [row[self.pos[c]] for c in cols]

    def violation(self, row, own=None):
        """Name of the first index that would refuse `row`, or None. `own` is the RID being replaced."""
        for name in sorted(self.indexes):
            cols, unique = self.indexes[name]
            vals = self.colvals(row, cols)
            if name == self.name + "_pk" and any(v is None for v in vals):
                return name
            if unique and all(v is not None for v in vals):
                for rid, other in self.rows.items():
                    if rid != own and self.colvals(other, cols) == vals:
                        return name
        return None

    def expected_lookup(self, index, values):
        cols, _u = self.indexes[index]
        if any(v is None for v in values):
            return []
        hits = [(rid, row) for rid, row in self.rows.items() if self.colvals(row, cols[:len(values)]) == list(values)]
        if index in self.hashes:     # chapter 11: equal on every column, so the order is the RID
            hits.sort(key=lambda h: parse_rid(h[0]))
        else:
            hits.sort(key=lambda h: ([vkey(v) for v in self.colvals(h[1], cols)], parse_rid(h[0])))
        return [(rid, [ref_cell(t, v) for t, v in zip(self.types, row)]) for rid, row in hits]

    # -- operations ----------------------------------------------------------------------------
    def insert(self, row, what=""):
        """Insert through the database and update the model; predict a refusal."""
        bad = self.violation(row)
        r = self.db.send(".insert %s %s" % (self.name, " ".join(lit(v) for v in row)))
        if bad:
            expect(r.kind == "ERR" and r.category == "constraint",
                   "%s.insert %r must be refused by %s with ERR constraint" % (what, trunc(row), bad),
                   "ERR constraint", trunc(r.text()))
            return None
        expect(r.kind == "OK" and RID.match(r.detail), "%s.insert %r should answer OK <page>:<slot>" % (what, trunc(row)),
               "OK <page>:<slot>", trunc(r.text()))
        expect(r.detail not in self.rows, "%s.insert returned the live RID %s" % (what, r.detail), "a fresh RID", r.detail)
        self.rows[r.detail] = tuple(row)
        return r.detail

    def update(self, rid, row, what=""):
        bad = self.violation(row, own=rid)
        r = self.db.send(".update %s %s %s" % (self.name, rid, " ".join(lit(v) for v in row)))
        if bad:
            expect(r.kind == "ERR" and r.category == "constraint",
                   "%s.update %s to %r must be refused by %s with ERR constraint" % (what, rid, trunc(row), bad),
                   "ERR constraint", trunc(r.text()))
            return False
        expect(r.status == "OK", "%s.update %s should answer OK" % (what, rid), "OK", trunc(r.text()))
        self.rows[rid] = tuple(row)
        return True

    def delete(self, rid):
        r = self.db.send(".delete %s %s" % (self.name, rid))
        expect(r.status == "OK", ".delete %s %s should answer OK" % (self.name, rid), "OK", trunc(r.text()))
        del self.rows[rid]

    # -- verification ----------------------------------------------------------------------------
    def check_lookup(self, index, values, what):
        got = self.ix.lookup(self.name, index, values)
        exp = self.expected_lookup(index, values)
        ok = len(got) == len(exp) and all(
            g[0] == e[0] and len(g[1]) == len(e[1]) and all(cells_equal(x, y) for x, y in zip(e[1], g[1]))
            for g, e in zip(got, exp))
        if not ok:
            raise TestFailure("%s: .lookup %s %s %r differs from the model (%d rows expected, %d returned; "
                              "order is key order, then RID)" % (what, self.name, index, list(values), len(exp), len(got)),
                              trunc(str(exp[:3]), 300), trunc(str(got[:3]), 300))

    def probes(self, rng, index, n):
        """Lookup value lists for an index: full and prefix keys of live rows, plus absent keys."""
        cols, _u = self.indexes[index]
        rows = list(self.rows.values())
        out = []
        for _ in range(n):
            if rows and rng.random() < 0.8:
                row = rng.choice(rows)
                j = len(cols) if index in self.hashes else rng.randint(1, len(cols))
                out.append(self.colvals(row, cols[:j]))
            else:
                j = len(cols) if index in self.hashes else rng.randint(1, len(cols))
                out.append([self.random_value(rng, self.types[self.pos[c]]) for c in cols[:j]])
        return out

    @staticmethod
    def random_value(rng, typ):
        return {"INTEGER": lambda: rng.randint(-5, 15), "TEXT": lambda: rng.choice(["", "a", "ab", "zz", "q"]),
                "REAL": lambda: rng.choice([0.0, 1.5, -2.5, 99.0]), "BOOLEAN": lambda: rng.random() < .5}[typ]()

    def check_all(self, rng, what, probes=12):
        """The table scan, every index's entry count and a sample of lookups against the model."""
        got = self.ix.tables.scan(self.name)
        exp = [[ref_cell(t, v) for t, v in zip(self.types, row)] for row in self.rows.values()]
        key = lambda r: [("\x00" if c is None else "\x01" + c) for c in r]
        if len(got) != len(exp) or any(len(a) != len(b) or not all(cells_equal(x, y) for x, y in zip(a, b))
                                       for a, b in zip(sorted(got, key=key), sorted(exp, key=key))):
            raise TestFailure("%s: .scan %s differs from the model (%d rows expected, %d returned)"
                              % (what, self.name, len(exp), len(got)))
        for index in sorted(self.indexes):
            st = self.ix.stats(index)
            expect(st["entries"] == len(self.rows), "%s: .index stats %s: one entry per live row" % (what, index),
                   "entries=%d" % len(self.rows), "entries=%d" % st["entries"])
            if index in self.hashes:
                expect(st["buckets"] == st["splits"] + 1 and 2 ** st["global_depth"] >= st["buckets"],
                       "%s: .index stats %s: buckets = splits + 1 and 2^global_depth >= buckets" % (what, index),
                       "buckets=%d" % (st["splits"] + 1), st)
            for values in self.probes(rng, index, probes):
                self.check_lookup(index, values, what)

    def index_k(self, index):
        """`k` for the widest key of this index among live rows: bytes of its columns plus the RID budget."""
        cols, _u = self.indexes[index]
        types = [self.types[self.pos[c]] for c in cols]
        return max(entry_key_bytes(types, self.colvals(r, cols)) for r in self.rows.values())

    def height_limit(self, index, page_size):
        return height_bound(page_size, self.index_k(index), max(1, len(self.rows)))
