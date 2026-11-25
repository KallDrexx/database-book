"""Helpers for chapter 7 tests: a wrapper for the table commands and a model of the user tables.

The model knows only what chapter 7 promises: a table has an ordered list of (column, TYPE); a row is
addressed by the RID `.insert` returned; `.scan` returns every live row once, in no promised order.
"""
import re

from . import assertions as A
from . import gen
from .assertions import TestFailure
from .heapmodel import expect, trunc

RID = re.compile(r"^[0-9]+:[0-9]+$")


def ref_cell(typ, v):
    """The cell text a correct database prints for a value (None for NULL), as parsed by protocol."""
    if v is None:
        return None
    if typ == "BOOLEAN":
        return "true" if v else "false"
    if typ == "REAL":
        return repr(float(v))
    return v if typ == "TEXT" else str(v)


def lit(v):
    return gen.meta_literal(v)


class Tables:
    """Sends the table commands and checks the shape of each reply."""

    def __init__(self, db):
        self.db = db

    def create(self, name, cols):
        r = self.db.send(".table create %s %s" % (name, " ".join("%s:%s" % c for c in cols)))
        expect(r.status == "OK" and not r.rows, ".table create %s should answer OK" % name, "OK", trunc(r.text()))

    def drop(self, name):
        r = self.db.send(".table drop " + name)
        expect(r.status == "OK" and not r.rows, ".table drop %s should answer OK" % name, "OK", trunc(r.text()))

    def names(self):
        r = self.db.send(".table list")
        expect(r.ok and r.status == "OK %d rows" % len(r.rows), ".table list: status should count the rows",
               "OK %d rows" % len(r.rows), r.status)
        return [c[0] for c in r.cells()]

    def describe(self, name):
        r = self.db.send(".table describe " + name)
        expect(r.ok and r.status == "OK %d rows" % len(r.rows), ".table describe %s" % name,
               "| <column>|<TYPE> ... / OK <n> rows", trunc(r.text()))
        return [tuple(c) for c in r.cells()]

    def insert(self, name, values):
        r = self.db.send(".insert %s %s" % (name, " ".join(lit(v) for v in values)))
        expect(r.kind == "OK" and not r.rows and RID.match(r.detail),
               ".insert into %s should answer OK <page>:<slot>" % name, "OK <page>:<slot>", trunc(r.text()))
        return r.detail

    def scan(self, name):
        r = self.db.send(".scan " + name)
        expect(r.ok and r.status == "OK %d rows" % len(r.rows), ".scan %s: status should count the rows" % name,
               "OK %d rows" % len(r.rows), trunc(r.status))
        return r.cells()

    def page_count(self):
        r = self.db.send(".page count")
        expect(r.kind == "OK" and r.detail.isdigit(), ".page count", "OK <n>", r.status)
        return int(r.detail)

    def cost(self, cmd):
        """Run a command after `.stats reset`; return (response, disk_reads, disk_writes)."""
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")
        r = self.db.send(cmd)
        s = self.db.stats()
        return r, s["disk_reads"], s["disk_writes"]


class TableModel:
    """name -> schema, and the live rows of each table as {rid: tuple of Python values}."""

    def __init__(self):
        self.schema = {}
        self.rows = {}

    def create(self, name, cols):
        self.schema[name] = list(cols)
        self.rows[name] = {}

    def drop(self, name):
        del self.schema[name]
        del self.rows[name]

    def add(self, name, rid, values):
        expect(rid not in self.rows[name], "%s: .insert returned the live RID %s" % (name, rid), "a fresh RID", rid)
        self.rows[name][rid] = tuple(values)

    def expected_cells(self, name):
        types = [t for _n, t in self.schema[name]]
        return [[ref_cell(t, v) for t, v in zip(types, row)] for row in self.rows[name].values()]

    def check_table(self, tables, name, what):
        got = tables.scan(name)
        exp = self.expected_cells(name)
        if not A.rows_equal(exp, got, rowsort=True):
            key = lambda r: [("\x00" if c is None else "\x01" + c) for c in r]
            e, g = sorted(exp, key=key), sorted(got, key=key)
            first = next((i for i, (x, y) in enumerate(zip(e, g)) if not A.rows_equal([x], [y])), min(len(e), len(g)))
            raise TestFailure("%s: .scan %s differs from the model (%d rows expected, %d returned)"
                              % (what, name, len(e), len(g)),
                              trunc("first difference at sorted row %d: %s" % (first, e[first:first + 1]), 300),
                              trunc(str(g[first:first + 1]), 300))

    def check_catalog(self, tables, what):
        got = tables.names()
        exp = sorted(self.schema, key=lambda n: n.encode("utf-8"))
        expect(got == exp, "%s: .table list" % what, exp, got)
        for name, cols in self.schema.items():
            d = tables.describe(name)
            expect(d == [(n, t) for n, t in cols], "%s: .table describe %s" % (what, name),
                   [(n, t) for n, t in cols], d)

    def check_all(self, tables, what):
        self.check_catalog(tables, what)
        for name in self.schema:
            self.check_table(tables, name, what)


def rand_value(rng, typ, null_p=0.15):
    if rng.random() < null_p:
        return None
    if typ == "TEXT":
        return gen.rand_unicode_text(rng, 30)
    return gen.rand_value(rng, typ)


def rand_schema(rng):
    n = rng.randint(1, 6)
    return [("c%d" % i, rng.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"])) for i in range(n)]
