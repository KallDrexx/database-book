"""Chapter 20 helpers: `.wal` / `.page lsn` wrappers, the wal/ directory, and a model of a random SQL workload.

The model knows only what the book guarantees: after a statement answered OK, its effect is in the table, whatever
crashes come next. It knows nothing about the log's layout, only the observable replies of Chapter 20, P.3 to P.6.
"""
import os
import re

from . import gen
from .assertions import TestFailure
from .heapmodel import expect, trunc

TYPES = {"PAGE", "ALLOC", "FREE", "COMMIT", "FPI", "CLR", "ABORT", "CKPT_BEGIN", "CKPT_END", "TIMELINE", "BEGIN"}   # TIMELINE: chapter 23, BEGIN: chapter 24
NO_PAGE = {"COMMIT", "ABORT", "CKPT_BEGIN", "CKPT_END", "TIMELINE", "BEGIN"}      # records that name no page: `-` in the dump
STATS_KEYS = ["lsn", "flushed_lsn", "records", "bytes", "flushes"]


class Log:
    """Wraps a DB: parses `.wal stats`, `.wal dump` and `.page lsn`, checking the shape of every reply."""

    def __init__(self, db):
        self.db = db

    def stats(self):
        r = self.db.send(".wal stats")
        expect(r.kind == "OK" and r.status == "OK", ".wal stats should answer a bare OK", "OK", trunc(r.text()))
        out = {}
        for row in r.rows:
            m = re.fullmatch(r"\| ([a-z_]+)=([0-9]+)", row)
            expect(m is not None, ".wal stats rows are `key=value` with a decimal value", "| lsn=0", trunc(row))
            out[m.group(1)] = int(m.group(2))
        expect(list(out) == STATS_KEYS, ".wal stats prints exactly these keys, in this order", STATS_KEYS, list(out))
        return out

    def dump(self, n=None):
        r = self.db.send(".wal dump" if n is None else ".wal dump %d" % n, timeout=max(self.db.timeout, 30.0))
        expect(r.kind == "OK", ".wal dump should succeed", "OK <n> rows", trunc(r.text()))
        recs = []
        for row in r.rows:
            m = re.fullmatch(r"\| ([0-9]+)\|([A-Z_]+)\|(-|[0-9]+)\|([0-9]+)", row)
            expect(m is not None, ".wal dump rows are `| <lsn>|<TYPE>|<page or ->|<bytes>`",
                   "| 12|PAGE|5|88", trunc(row))
            lsn, typ, page, size = int(m.group(1)), m.group(2), m.group(3), int(m.group(4))
            expect(typ in TYPES, "record type must be one of %s" % sorted(TYPES), sorted(TYPES), typ)
            expect((typ in NO_PAGE) == (page == "-"), "BEGIN, COMMIT, ABORT, TIMELINE and checkpoint records show `-` as the page, the others a page id",
                   "COMMIT|-", row)
            recs.append((lsn, typ, None if page == "-" else int(page), size))
        expect(r.status == "OK %d rows" % len(recs), ".wal dump counts its rows", "OK %d rows" % len(recs), r.status)
        return recs

    def page_lsn(self, pid):
        r = self.db.send(".page lsn %d" % pid)
        expect(r.kind == "OK" and not r.rows and re.fullmatch(r"OK [0-9]+", r.status),
               ".page lsn answers OK <lsn>", "OK <lsn>", trunc(r.text()))
        return int(r.detail)

    def page_count(self):
        return int(self.db.send(".page count").detail)


def wal_files(db_or_dir):
    """[(name, size)] of the files in DATA_DIR/wal/, sorted by name."""
    d = os.path.join(getattr(db_or_dir, "data_dir", db_or_dir), "wal")
    if not os.path.isdir(d):
        return []
    return [(n, os.path.getsize(os.path.join(d, n))) for n in sorted(os.listdir(d))]


def newest_wal_file(db_or_dir):
    d = os.path.join(getattr(db_or_dir, "data_dir", db_or_dir), "wal")
    files = [n for n in sorted(os.listdir(d)) if os.path.getsize(os.path.join(d, n)) > 0]
    return os.path.join(d, files[-1]) if files else None


class Table:
    """A model of `t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)` with a secondary index `iv` on `v`."""

    def __init__(self):
        self.rows = {}
        self.next_id = 1

    def create(self, db):
        for sql in ("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)", "CREATE INDEX iv ON t (v)"):
            r = db.send(sql)
            expect(r.status == "OK", sql, "OK", trunc(r.text()))

    # -- random statements: each returns (sql, expected status) and applies itself to the model ------------------
    def op(self, rng, text_max=60):
        kind = rng.choices(["insert", "insert_big", "dup", "update_v", "update_s", "delete_range", "delete_v"],
                           [28, 6, 4, 18, 14, 12, 6])[0]
        if kind in ("insert", "insert_big"):
            n = rng.randint(1, 6 if kind == "insert" else 3)
            vals = []
            for _ in range(n):
                i = self.next_id
                self.next_id += 1
                s = gen.rand_text(rng, text_max if kind == "insert" else 700)
                v = rng.randint(0, 40)
                self.rows[i] = (v, s)
                vals.append("(%d, %d, %s)" % (i, v, gen.sql_quote(s)))
            return "INSERT INTO t VALUES " + ", ".join(vals), "OK %d" % n
        if kind == "dup" and self.rows:
            i = rng.choice(sorted(self.rows))
            return "INSERT INTO t VALUES (%d, 1, 'dup')" % i, "ERR constraint"
        if kind == "update_v" and self.rows:
            lo = rng.choice(sorted(self.rows))
            hi = lo + rng.randint(0, 8)
            d = rng.randint(1, 5)
            hit = [i for i in self.rows if lo <= i <= hi]
            for i in hit:
                self.rows[i] = (self.rows[i][0] + d, self.rows[i][1])
            return "UPDATE t SET v = v + %d WHERE id BETWEEN %d AND %d" % (d, lo, hi), "OK %d" % len(hit)
        if kind == "update_s" and self.rows:
            i = rng.choice(sorted(self.rows))
            s = gen.rand_text(rng, rng.choice([5, 200, 900]))
            self.rows[i] = (self.rows[i][0], s)
            return "UPDATE t SET s = %s WHERE id = %d" % (gen.sql_quote(s), i), "OK 1"
        if kind == "delete_range" and self.rows:
            lo = rng.choice(sorted(self.rows))
            hi = lo + rng.randint(0, 10)
            hit = [i for i in self.rows if lo <= i <= hi]
            for i in hit:
                del self.rows[i]
            return "DELETE FROM t WHERE id BETWEEN %d AND %d" % (lo, hi), "OK %d" % len(hit)
        if kind == "delete_v" and self.rows:
            v = rng.randint(0, 40)
            hit = [i for i, (vv, _) in self.rows.items() if vv == v]
            for i in hit:
                del self.rows[i]
            return "DELETE FROM t WHERE v = %d" % v, "OK %d" % len(hit)
        i = self.next_id
        self.next_id += 1
        self.rows[i] = (0, "x")
        return "INSERT INTO t VALUES (%d, 0, 'x')" % i, "OK 1"

    def expected_rows(self):
        return [[str(i), str(v), s] for i, (v, s) in sorted(self.rows.items())]

    def check(self, db, what, rng=None):
        """The table equals the model; the secondary index agrees with the table."""
        r = db.send("SELECT id, v, s FROM t ORDER BY id", timeout=max(db.timeout, 30.0))
        expect(r.kind == "OK", "%s: SELECT failed" % what, "OK", trunc(r.text()))
        got = r.cells()
        want = self.expected_rows()
        if got != want:
            gs, ws = {c[0]: c for c in got}, {c[0]: c for c in want}
            missing = sorted(set(ws) - set(gs), key=int)[:5]
            extra = sorted(set(gs) - set(ws), key=int)[:5]
            differ = [k for k in ws if k in gs and ws[k] != gs[k]][:5]
            raise TestFailure("%s: the table differs from the model (%d rows expected, %d found)" % (what, len(want), len(got)),
                              "missing ids %s, wrong ids %s" % (missing, differ), "extra ids %s" % extra)
        for v in (rng.sample(range(0, 46), 4) if rng else (0, 7, 20)):
            r = db.send("SELECT id FROM t WHERE v = %d" % v, timeout=max(db.timeout, 30.0))
            want_ids = sorted(str(i) for i, (vv, _) in self.rows.items() if vv == v)
            expect(r.kind == "OK" and sorted(c[0] for c in r.cells()) == want_ids,
                   "%s: lookup of v = %d through the secondary index" % (what, v), want_ids,
                   trunc([c[0] for c in r.cells()] if r.kind == "OK" else r.text()))


def run_batch(db, model, rng, n, pipelined=False, text_max=60):
    """Send n random statements (one by one, or all at once), check each reply against the model's expectation."""
    ops = [model.op(rng, text_max) for _ in range(n)]
    if pipelined:
        replies = db.send_pipelined([s for s, _ in ops], timeout=max(db.timeout, 30.0))
    else:
        replies = [db.send(s, timeout=max(db.timeout, 30.0)) for s, _ in ops]
    for (sql, want), r in zip(ops, replies):
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 90), want, trunc(r.text()))
    return ops
