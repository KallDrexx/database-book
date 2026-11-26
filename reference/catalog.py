"""Chapter 7: the system catalog and typed tables.

Two system tables live in ordinary heaps, found through two root pointers in page 0:
  offset 36: u32 directory page of sys_tables   (id INTEGER, name TEXT, root INTEGER)
  offset 40: u32 directory page of sys_columns  (table_id INTEGER, ordinal INTEGER, name TEXT, type TEXT)
Both are 0 in a database that has never held a table (lazy bootstrap: the file stays one page long).
Each user table is a heap of rows in the chapter 2 row encoding, rooted at the page `root`.
The whole catalog is cached in memory after the first use and updated together with the pages.
"""
import re

import codec
import heap as heapmod

TABLES_OFF, COLUMNS_OFF = 36, 40
T_TYPES = ["INTEGER", "TEXT", "INTEGER"]
C_TYPES = ["INTEGER", "INTEGER", "TEXT", "TEXT"]
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
MAX_NAME = 64


class Table:
    def __init__(self, tid, name, root, cols):
        self.id, self.name, self.root, self.cols = tid, name, root, cols
        self.pk = []          # primary-key column names (chapter 10), in column order
        self.notnull = set()  # names of columns declared NOT NULL (chapter 15; a primary key column is one too)
        self.heap = None
        self.row_rid = None
        self.col_rids = []

    @property
    def types(self):
        return [t for _n, t in self.cols]


class Catalog:
    def __init__(self, pool):
        self.pool = pool
        self.sys_tables = heapmod.Heap(pool, root_off=TABLES_OFF)
        self.sys_columns = heapmod.Heap(pool, root_off=COLUMNS_OFF)
        self.tables = None
        self.stats = None      # chapter 19: the statistics store, set by the server
        self.wrap = None       # chapter 26: with mvcc, the function that puts the transaction rules around a table's heap

    def load(self):
        if self.tables is not None:
            return
        by_id = {}
        for rid, data in self.sys_tables.scan():
            tid, name, root = codec.dec_row(T_TYPES, data)
            t = Table(tid, name, root, [])
            t.row_rid = rid
            by_id[tid] = t
        cols = {}
        for rid, data in self.sys_columns.scan():
            tid, ordinal, name, typ = codec.dec_row(C_TYPES, data)
            cols.setdefault(tid, []).append((ordinal, name, typ, rid))
        for tid, t in by_id.items():
            for ordinal, name, typ, rid in sorted(cols.get(tid, [])):
                typ, _sep, flag = typ.partition(":")
                if flag == "pk":
                    t.pk.append(name)
                    t.notnull.add(name)
                elif flag == "nn":
                    t.notnull.add(name)
                t.cols.append((name, typ))
                t.col_rids.append(rid)
        self.tables = {t.name: t for t in by_id.values()}
        if self.stats is not None:
            self.stats.load()

    @staticmethod
    def check_ident(name, what):
        if not IDENT.match(name) or len(name) > MAX_NAME:
            raise codec.syntax("%s must be 1 to %d letters, digits or underscores, not starting with a digit"
                               % (what, MAX_NAME))

    def get(self, name):
        self.load()
        t = self.tables.get(name)
        if t is None:
            raise codec.CodecError("name", "no such table: %s" % name[:60])
        if t.heap is None:
            t.heap = heapmod.Heap(self.pool, root=t.root)
            if self.wrap is not None:
                t.heap = self.wrap(t.heap)
        return t

    def names(self):
        self.load()
        return sorted(self.tables, key=lambda n: n.encode("utf-8"))

    def create(self, name, cols, pk=(), notnull=()):
        self.load()
        self.check_ident(name, "a table name")
        if name.lower().startswith("sys_"):
            raise codec.CodecError("name", "names starting with sys_ are reserved")
        if name in self.tables:
            raise codec.CodecError("name", "table %s already exists" % name)
        seen = set()
        for cname, _t in cols:
            self.check_ident(cname, "a column name")
            if cname in seen:
                raise codec.CodecError("name", "duplicate column %s" % cname)
            seen.add(cname)
        tid = max([t.id for t in self.tables.values()], default=0) + 1
        h = heapmod.Heap.create(self.pool)
        t = Table(tid, name, h.root, list(cols))
        t.pk = [c for c, _t in cols if c in pk]
        t.notnull = set(t.pk) | {c for c, _t in cols if c in notnull}
        t.heap = h if self.wrap is None else self.wrap(h)
        for i, (cname, typ) in enumerate(cols):
            stored = typ + ":pk" if cname in pk else typ + ":nn" if cname in notnull else typ
            t.col_rids.append(self.sys_columns.insert(codec.enc_row(C_TYPES, [tid, i, cname, stored])))
        t.row_rid = self.sys_tables.insert(codec.enc_row(T_TYPES, [tid, name, h.root]))
        self.tables[name] = t
        return t

    def drop(self, name):
        t = self.get(name)
        if self.stats is not None:
            self.stats.drop(t.id)
        self.sys_tables.delete(t.row_rid)
        for rid in t.col_rids:
            self.sys_columns.delete(rid)
        del self.tables[name]
        t.heap.destroy()

    # -- tuples -------------------------------------------------------------------------
    def check_row(self, t, lits):
        if len(lits) != len(t.cols):
            raise codec.type_err("table %s has %d columns, got %d values" % (t.name, len(t.cols), len(lits)))
        return self.check_not_null(t, [codec.coerce(typ, lit, True) for (_n, typ), lit in zip(t.cols, lits)])

    @staticmethod
    def check_not_null(t, vals):
        for (n, _ty), v in zip(t.cols, vals):
            if v is None and n in t.notnull:
                raise codec.CodecError("constraint", "column %s of %s may not be NULL" % (n, t.name))
        return vals

    def insert(self, t, lits):
        vals = self.check_row(t, lits)
        return t.heap.insert(codec.enc_row(t.types, vals))

    def scan(self, t):
        types = t.types
        return [[codec.fmt_cell(ty, v) if v is not None else "\\N" for ty, v in zip(types, codec.dec_row(types, d))]
                for _rid, d in t.heap.scan()]
