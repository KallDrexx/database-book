"""Chapter 19: table statistics (ANALYZE), their store in the catalog, and the selectivity of one condition on one column.

What ANALYZE keeps for a table: the row count, the page count (the pages a cold sequential scan reads), and for each column
  nulls     rows whose value is NULL
  distinct  number of different non-NULL values (exact: ANALYZE reads the whole table)
  min, max  smallest and largest non-NULL value
  mcv       the most common values with their exact counts: every value if the column has at most MCV_MAX distinct values, else
            the (at most MCV_MAX) values that occur at least twice and more than twice as often as the average value
  hist      an equi-depth histogram of the other non-NULL values: HIST_MAX buckets that hold the same number of rows, kept as
            bucket bounds
The store is a fifth catalog heap whose directory page is a 4-byte value at offset 56 of page 0 (0 until the first ANALYZE):
one row per table, (table id INTEGER, payload TEXT), the payload being the statistics as JSON text. It is read once and cached.
"""
import json
from bisect import bisect_right
from collections import Counter

import codec
import heap as heapmod

STATS_OFF = 56
S_TYPES = ["INTEGER", "TEXT"]
MCV_MAX, HIST_MAX = 16, 64


class ColStats:
    def __init__(self, typ, nulls, distinct, mn, mx, mcv, bounds, hist_rows, rows):
        self.typ, self.nulls, self.distinct, self.min, self.max = typ, nulls, distinct, mn, mx
        self.mcv, self.bounds, self.hist_rows, self.rows = mcv, bounds, hist_rows, rows

    # ---- selectivities, as fractions of ALL rows of the table (NULL rows never satisfy a comparison)
    def nonnull_frac(self):
        return (self.rows - self.nulls) / self.rows if self.rows else 0.0

    def eq(self, x):
        if not self.rows or self.distinct == 0:
            return 0.0
        for v, c in self.mcv:
            if v == x:
                return c / self.rows
        if self.min is not None and (x < self.min or x > self.max):
            return 0.0
        rest_distinct = max(1, self.distinct - len(self.mcv))
        return self.hist_rows / rest_distinct / self.rows

    def _frac_le_hist(self, x):
        b = self.bounds
        if not b or x < b[0]:
            return 0.0
        if x >= b[-1]:
            return 1.0
        k = len(b) - 1
        i = bisect_right(b, x) - 1
        lo, hi = b[i], b[i + 1]
        if isinstance(lo, str):
            t = 0.5
        else:
            t = (float(x) - float(lo)) / (float(hi) - float(lo)) if hi != lo else 0.5
        return (i + t) / k

    def le(self, x):
        if not self.rows:
            return 0.0
        n = sum(c for v, c in self.mcv if v <= x) + self.hist_rows * self._frac_le_hist(x)
        return n / self.rows

    def lt(self, x):
        return max(0.0, self.le(x) - self.eq(x))

    def range(self, lo, hi):
        """Selectivity of a range; lo and hi are (value, inclusive) or None for open."""
        top = self.nonnull_frac() if hi is None else (self.le(hi[0]) if hi[1] else self.lt(hi[0]))
        bottom = 0.0 if lo is None else (self.lt(lo[0]) if lo[1] else self.le(lo[0]))
        return max(0.0, top - bottom)

    def to_json(self):
        return {"typ": self.typ, "nulls": self.nulls, "distinct": self.distinct, "min": self.min, "max": self.max,
                "mcv": self.mcv, "bounds": self.bounds, "hist_rows": self.hist_rows}

    @classmethod
    def from_json(cls, d, rows):
        return cls(d["typ"], d["nulls"], d["distinct"], d["min"], d["max"], [tuple(x) for x in d["mcv"]], d["bounds"],
                   d["hist_rows"], rows)


class TableStats:
    def __init__(self, rows, pages, cols):
        self.rows, self.pages, self.cols = rows, pages, cols      # cols: {column name: ColStats}

    def to_text(self):
        return json.dumps({"rows": self.rows, "pages": self.pages, "cols": {n: c.to_json() for n, c in self.cols.items()}})

    @classmethod
    def from_text(cls, text):
        d = json.loads(text)
        return cls(d["rows"], d["pages"], {n: ColStats.from_json(c, d["rows"]) for n, c in d["cols"].items()})


def collect(t, rows, pages):
    """The statistics of table `t` from all its decoded rows."""
    n = len(rows)
    cols = {}
    for i, (name, typ) in enumerate(t.cols):
        vals = [r[i] for r in rows if r[i] is not None]
        counts = Counter(vals)
        nonnull = len(vals)
        distinct = len(counts)
        avg = nonnull / distinct if distinct else 0
        if distinct <= MCV_MAX:
            common = list(counts.items())              # a small domain: every value and its exact count
        else:
            common = sorted(((v, c) for v, c in counts.items() if c >= 2 and c > 2 * avg), key=lambda p: (-p[1], p[0]))[:MCV_MAX]
        mcv_vals = {v for v, _c in common}
        rest = sorted(v for v in vals if v not in mcv_vals)
        bounds = []
        if rest:
            k = min(HIST_MAX, len(rest))
            bounds = [rest[round(j * (len(rest) - 1) / k)] for j in range(k + 1)]
        cols[t.cols[i][0]] = ColStats(typ, n - nonnull, distinct, min(vals) if vals else None, max(vals) if vals else None,
                                      sorted(common, key=lambda p: p[0]), bounds, len(rest), n)
    return TableStats(n, pages, cols)


class StatsStore:
    def __init__(self, pool):
        self.heap = heapmod.Heap(pool, root_off=STATS_OFF)
        self.by_tid = None
        self.rids = {}

    def load(self):
        if self.by_tid is not None:
            return
        self.by_tid = {}
        for rid, data in self.heap.scan():
            tid, text = codec.dec_row(S_TYPES, data)
            self.by_tid[tid] = TableStats.from_text(text)
            self.rids[tid] = rid

    def get(self, t):
        self.load()
        return self.by_tid.get(t.id)

    def put(self, t, ts):
        self.load()
        data = codec.enc_row(S_TYPES, [t.id, ts.to_text()])
        if t.id in self.rids:
            self.heap.update(self.rids[t.id], data)
        else:
            self.rids[t.id] = self.heap.insert(data)
        self.by_tid[t.id] = ts

    def drop(self, tid):
        self.load()
        if tid in self.rids:
            self.heap.delete(self.rids.pop(tid))
            del self.by_tid[tid]
