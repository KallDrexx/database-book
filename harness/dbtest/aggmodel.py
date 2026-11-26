"""Chapter 16 helpers: a model of ORDER BY, DISTINCT, GROUP BY, HAVING and the aggregates, and generators of random queries.

The model implements exactly the rules of chapter 16 (Project P.3 to P.6) and nothing the book leaves open:
  * NULL is smaller than every value, so NULLs come first for ASC and last for DESC; values compare as in chapter 15;
  * ties are broken by scan order (the sort is stable), so `ORDER BY ... LIMIT n` is fully determined;
  * COUNT(*) counts rows, COUNT(e) the non-NULL values; SUM, MIN, MAX and AVG ignore NULLs and are NULL over no values;
    SUM of INTEGER is exact and must fit in 64 bits, AVG is REAL; a query without GROUP BY has exactly one group;
  * DISTINCT, GROUP BY treat NULLs as equal; HAVING keeps the groups for which it is true.

A query is built as a tree that knows its SQL text and its value for a row (a dict), like chapter 15's generators, so the
expected answer comes from construction and not from a second parser.
"""
from . import gen
from . import sqlmodel as M

INT_MIN, INT_MAX = M.INT_MIN, M.INT_MAX

# ------------------------------------------------------------------------------------------- ordering


def sort_key(v):
    """NULL first; otherwise the value itself (all values of a column have one type)."""
    return (0, 0) if v is None else (1, v)


def stable_sort(rows, specs):
    """rows: list of tuples in scan order. specs: [(column index, descending)]. A stable sort, last key first."""
    out = list(rows)
    for idx, desc in reversed(specs):
        out.sort(key=lambda r: sort_key(r[idx]), reverse=desc)     # reverse=True keeps equal rows in their order
    return out


# ------------------------------------------------------------------------------------------- aggregates

def aggregate(fn, vals):
    """vals: the argument values of one group (for count_star, any list with one entry per row)."""
    if fn == "count*":
        return len(vals)
    nn = [v for v in vals if v is not None]
    if fn == "count":
        return len(nn)
    if not nn:
        return None
    if fn == "min":
        return min(nn)
    if fn == "max":
        return max(nn)
    s = sum(nn)
    if fn == "sum":
        if isinstance(s, int) and not INT_MIN <= s <= INT_MAX:
            raise M.SqlError("type", "integer overflow")
        return s
    return float(s) / len(nn)


def group_rows(rows, keyfns):
    """Group rows (dicts) by the values of keyfns. Returns [(key tuple, [rows])] in first-seen order; no keys: one group."""
    if not keyfns:
        return [((), rows)]
    groups = {}
    for r in rows:
        groups.setdefault(tuple(f(r) for f in keyfns), []).append(r)
    return list(groups.items())


# ------------------------------------------------------------------------------------------- the test table

COLS = [("id", "INTEGER"), ("a", "INTEGER"), ("b", "INTEGER"), ("r", "REAL"), ("s", "TEXT"), ("f", "BOOLEAN")]
CREATE = "CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, r REAL, s TEXT, f BOOLEAN)"
WORDS = ["", "a", "ab", "abc", "B", "Z", "z", "é", "éa", "x y", "a|b", "q'r", "alpha", "beta", "gamma", "AB", "0", "10", "9"]


def make_rows(rng, n, null_p=0.12):
    rows = []
    for i in range(n):
        def maybe(v):
            return None if rng.random() < null_p else v
        rows.append({"id": i, "a": maybe(rng.randint(-3, 3)), "b": maybe(rng.randint(0, 100)),
                     "r": maybe(rng.randint(-40, 40) / 4.0), "s": maybe(rng.choice(WORDS)), "f": maybe(rng.random() < .5)})
    return rows


def insert_sql(rows, lo, hi):
    return "INSERT INTO t VALUES " + ", ".join(
        "(" + ", ".join(gen.literal(r[c]) for c, _t in COLS) + ")" for r in rows[lo:hi])


def load(db, rows, batch=100):
    for lo in range(0, len(rows), batch):
        r = db.send(insert_sql(rows, lo, lo + batch))
        if not r.ok:
            raise AssertionError("load failed: " + r.text())


def row_cells(vals):
    return [None if v is None else cell(v) for v in vals]


def cell(v):
    """A value as a row cell is printed (chapter 15, P.6.5). REALs are compared with a tolerance by the harness."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return repr(v)
    return str(v)


# ------------------------------------------------------------------------------------------- scalar expressions

def _add(x, y):
    return None if x is None or y is None else x + y


# (sql, function of a row dict). Integer expressions never overflow on the table above.
SCALARS = [("a", lambda r: r["a"]), ("b", lambda r: r["b"]), ("r", lambda r: r["r"]), ("s", lambda r: r["s"]),
           ("f", lambda r: r["f"]), ("id", lambda r: r["id"]),
           ("a + b", lambda r: _add(r["a"], r["b"])),
           ("b % 7", lambda r: None if r["b"] is None else r["b"] % 7),
           ("a * 2", lambda r: None if r["a"] is None else r["a"] * 2),
           ("b / 10", lambda r: None if r["b"] is None else r["b"] // 10)]
CONDS = [("b > 30", lambda r: None if r["b"] is None else r["b"] > 30),
         ("a >= 0", lambda r: None if r["a"] is None else r["a"] >= 0),
         ("s <> 'a'", lambda r: None if r["s"] is None else r["s"] != "a"),
         ("f", lambda r: r["f"]), ("NOT f", lambda r: None if r["f"] is None else not r["f"]),
         ("r IS NOT NULL", lambda r: r["r"] is not None), ("a = b % 3", lambda r: None if r["a"] is None or r["b"] is None else r["a"] == r["b"] % 3)]


def where_clause(rng, rows):
    if rng.random() < .35:
        return "", rows
    sql, fn = rng.choice(CONDS)
    return " WHERE " + sql, [r for r in rows if fn(r) is True]


# ------------------------------------------------------------------------------------------- random queries

def order_query(rng, rows, scan_ids):
    """SELECT items FROM t [WHERE] ORDER BY keys [LIMIT n [OFFSET m]]. Returns (sql, expected rows, exact order?)."""
    pos = {i: p for p, i in enumerate(scan_ids)}
    base = sorted(rows, key=lambda r: pos[r["id"]])
    where, kept = where_clause(rng, base)
    items = rng.sample(SCALARS, rng.randint(1, 3))
    keys = [(rng.choice(SCALARS), rng.random() < .4) for _ in range(rng.randint(1, 3))]
    shown = [(i, sql) for i, (sql, _f) in enumerate(items)]
    # the sort row of the model: the items, then one cell per key (the harness never reads the hidden ones back)
    table = [tuple(f(r) for _s, f in items) + tuple(k[1](r) for (k, _d) in keys) for r in kept]
    n = len(items)
    specs = [(n + i, d) for i, (_k, d) in enumerate(keys)]
    out = [t[:n] for t in stable_sort(table, specs)]
    sql = "SELECT %s FROM t%s ORDER BY %s" % (", ".join(s for s, _f in items), where,
                                              ", ".join(k[0] + (" DESC" if d else rng.choice(["", " ASC"])) for k, d in keys))
    if rng.random() < .6:
        lim, off = rng.choice([0, 1, 5, 17, 60, 1000]), 0
        sql += " LIMIT %d" % lim
        if rng.random() < .5:
            off = rng.choice([0, 3, 40])
            sql += " OFFSET %d" % off
        out = out[off:off + lim]
    return sql, out


def distinct_query(rng, rows):
    where, kept = where_clause(rng, rows)
    items = rng.sample(SCALARS[:5] + SCALARS[6:], rng.randint(1, 2))
    seen = {}
    for r in kept:
        seen.setdefault(tuple(f(r) for _s, f in items), None)
    out = list(seen)
    sql = "SELECT DISTINCT %s FROM t%s" % (", ".join(s for s, _f in items), where)
    exact = rng.random() < .6
    if exact:
        specs = [(i, rng.random() < .4) for i in range(len(items))]
        out = stable_sort(out, specs)        # each output row is unique, so the order is fully determined
        sql += " ORDER BY " + ", ".join(items[i][0] + (" DESC" if d else "") for i, d in specs)
        if rng.random() < .5:
            lim = rng.choice([1, 2, 5])
            sql += " LIMIT %d" % lim
            out = out[:lim]
    return sql, out, exact


AGGS = [("count(*)", "count*", None), ("count(a)", "count", "a"), ("count(s)", "count", "s"), ("sum(a)", "sum", "a"),
        ("sum(b)", "sum", "b"), ("sum(r)", "sum", "r"), ("min(b)", "min", "b"), ("max(b)", "max", "b"), ("min(s)", "min", "s"),
        ("max(s)", "max", "s"), ("min(f)", "min", "f"), ("max(r)", "max", "r"), ("avg(b)", "avg", "b"), ("avg(r)", "avg", "r"),
        ("avg(a)", "avg", "a"), ("sum(a * 2 + 1)", "sum", lambda r: None if r["a"] is None else r["a"] * 2 + 1),
        ("count(b % 7)", "count", lambda r: None if r["b"] is None else r["b"] % 7)]
GROUPS = [[], [("a", lambda r: r["a"])], [("f", lambda r: r["f"])], [("s", lambda r: r["s"])],
          [("b % 5", lambda r: None if r["b"] is None else r["b"] % 5)],
          [("a", lambda r: r["a"]), ("f", lambda r: r["f"])], [("s", lambda r: r["s"]), ("a", lambda r: r["a"])]]


def _arg(spec, r):
    return spec(r) if callable(spec) else (None if spec is None else r[spec])


def agg_query(rng, rows):
    """Aggregates over groups. Returns (sql, expected rows, exact order?, error category or None)."""
    where, kept = where_clause(rng, rows)
    keys = rng.choice(GROUPS)
    aggs = rng.sample(AGGS, rng.randint(1, 4))
    groups = group_rows(kept, [f for _s, f in keys])
    having = ""
    pred = None
    if keys and rng.random() < .4:      # the grammar has HAVING only after GROUP BY
        k = rng.choice([0, 3, 10])
        v = rng.choice([0, 50, 400])
        having, pred = rng.choice([
            ("count(*) > %d" % k, lambda grp: len(grp) > k),
            ("sum(b) > %d" % v, lambda grp: (lambda s: s is not None and s > v)(aggregate("sum", [r["b"] for r in grp]))),
            ("max(a) IS NOT NULL", lambda grp: aggregate("max", [r["a"] for r in grp]) is not None)])
        having = " HAVING " + having
    out = []
    for key, grp in groups:
        if pred is not None and not pred(grp):
            continue
        vals = [aggregate(fn, [1 if arg is None else _arg(arg, r) for r in grp]) for _s, fn, arg in aggs]
        out.append(tuple(key) + tuple(vals))
    sql = "SELECT %s FROM t%s" % (", ".join([k[0] for k in keys] + [a[0] for a in aggs]), where)
    if keys:
        sql += " GROUP BY " + ", ".join(k[0] for k in keys)
    sql += having
    exact = bool(keys) and rng.random() < .6
    if exact:
        specs = [(i, rng.random() < .4) for i in range(len(keys))]
        out = stable_sort(out, specs)
        sql += " ORDER BY " + ", ".join(keys[i][0] + (" DESC" if d else "") for i, d in specs)
        if rng.random() < .4:
            lim = rng.choice([1, 3, 7])
            sql += " LIMIT %d" % lim
            out = out[:lim]
    return sql, out, exact


def check_model(db, sql, expected, exact, what=""):
    """Run sql and compare it with the expected tuples. Exact order, or as a multiset."""
    from . import assertions as A
    r = db.send(sql, timeout=60)
    if not r.ok:
        raise A.TestFailure("%s%r failed" % (what, sql), "OK %d rows" % len(expected), r.text())
    got = r.cells()
    want = [row_cells(t) for t in expected]
    if r.status != "OK %d rows" % len(want) or not A.rows_equal(want, got, rowsort=not exact):
        raise A.TestFailure("%s%r returned the wrong rows%s" % (what, sql, "" if exact else " (compared as a multiset)"),
                            A.fmt_rows(want[:12]) + ("\n..." if len(want) > 12 else ""),
                            A.fmt_rows(got[:12]) + ("\n..." if len(got) > 12 else "") + "\n" + r.status)
