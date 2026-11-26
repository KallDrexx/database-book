"""Chapter 19 helpers: read `.stats table`, read the `rows=` estimates of an EXPLAIN plan, compare an estimate with the truth, and
generate the uniform and skewed tables the estimate tests use.

What the harness knows about statistics is only what the chapter specifies: the keys of `.stats table <t>` (rows, pages and, for each
column, distinct, nulls, min, max) and the `rows=<n>` annotation of an EXPLAIN line. It knows nothing about histograms or cost formulas.
"""
import re

from . import planmodel as PM
from .assertions import TestFailure
from .heapmodel import expect

ROWS = re.compile(r"(?:^|\s)rows=(\d+)\Z")


def table_stats(db, table):
    """`.stats table <t>` as a dict: {'analyzed': bool, 'rows': int, 'pages': int, 'cols': {name: {distinct, nulls, min, max}}}.
    min and max stay text (None for \\N); the other numbers are ints. Checks the exact line order of chapter 19, P.2."""
    r = db.send(".stats table " + table)
    expect(r.ok, ".stats table %s should succeed" % table, "OK", r.text())
    lines = [c[0] for c in r.cells()]
    expect(lines and lines[0] in ("analyzed=true", "analyzed=false"), "first line of .stats table is analyzed=true|false", "analyzed=...",
           lines[:1])
    if lines[0] == "analyzed=false":
        expect(len(lines) == 1, "a table without statistics prints only analyzed=false", ["analyzed=false"], lines)
        return {"analyzed": False}
    expect(len(lines) >= 3 and lines[1].startswith("rows=") and lines[2].startswith("pages="),
           "then rows= and pages=", ["rows=<n>", "pages=<n>"], lines[1:3])
    out = {"analyzed": True, "rows": int(lines[1][5:]), "pages": int(lines[2][6:]), "cols": {}}
    rest = lines[3:]
    expect(len(rest) % 4 == 0, "four lines per column: distinct, nulls, min, max", "multiple of 4", len(rest))
    for i in range(0, len(rest), 4):
        c = {}
        names = set()
        for key, line in zip(("distinct", "nulls", "min", "max"), rest[i:i + 4]):
            name, _, val = line.partition("=")
            col, _, k = name.rpartition(".")
            expect(k == key, "column lines come in the order distinct, nulls, min, max", key, line)
            names.add(col)
            c[key] = val
        expect(len(names) == 1, "four consecutive lines describe one column", "one column name", sorted(names))
        c["distinct"], c["nulls"] = int(c["distinct"]), int(c["nulls"])
        for k in ("min", "max"):
            c[k] = None if c[k] == "\\N" else c[k]
        out["cols"][names.pop()] = c
    return out


def est(node):
    """The `rows=` annotation of a plan node (an int), or None if it has none."""
    m = ROWS.search(node.note)
    return int(m.group(1)) if m else None


def below_project(tree):
    """The operator under the root Project of a plain SELECT (a scan, a Filter or a join)."""
    expect(tree.name == "Project" and len(tree.kids) == 1, "the plan of a plain SELECT is Project over one source",
           "Project(...) with one child", tree.text())
    return tree.kids[0]


def join_order(node):
    """The tables of a left-deep plan, in the order they are joined (the first table first)."""
    if node.name == "Filter":
        return join_order(node.kids[0])
    if node.name in PM.JOINS:
        left = join_order(node.kids[0])
        if node.name == "IndexNestedLoopJoin":
            return left + [node.detail.split(".")[0]]
        return left + join_order(node.kids[1])
    if node.name in PM.SCANS:
        return [node.detail.split(".")[0]]
    return []


def join_steps(node):
    """The join operators of a left-deep plan, innermost (first join) first."""
    out = []
    while node is not None:
        if node.name in PM.JOINS:
            out.insert(0, node)
            node = node.kids[0]
        elif node.name == "Filter":
            node = node.kids[0]
        else:
            break
    return out


def inner_rows(step):
    """Estimated rows of the table a join step brings in (its filtered scan; for an index join: None)."""
    if step.name == "IndexNestedLoopJoin":
        return None
    return est(step.kids[1])


def connected_order(order, edges):
    """True if every table after the first has a join condition (an edge, a pair of table names) with some earlier table."""
    seen = {order[0]}
    for t in order[1:]:
        if not any((a == t and b in seen) or (b == t and a in seen) for a, b in edges):
            return False
        seen.add(t)
    return True


def q_error(estimate, actual):
    """max(est/actual, actual/est), both counted as at least 1: 1.0 is perfect, 2.0 is the harness's tolerance."""
    e, a = max(1, estimate), max(1, actual)
    return max(e / a, a / e)


def check_estimate(label, estimate, actual, tol=2.0):
    expect(estimate is not None, "%s: the plan line has no rows= estimate" % label, "rows=<n>", None)
    expect(q_error(estimate, actual) <= tol, "%s: estimate rows=%d is not within %gx of the actual %d" % (label, estimate, tol, actual),
           "within %gx of %d" % (tol, actual), estimate)


def count(db, sql_from_where):
    r = db.send("SELECT count(*) FROM " + sql_from_where, timeout=60)
    expect(r.ok, "count query", "OK", r.text())
    return int(r.cells()[0][0])


def load(db, table, rows, batch=500):
    """INSERT the list of value-tuple strings."""
    for lo in range(0, len(rows), batch):
        chunk = rows[lo:lo + batch]
        r = db.send("INSERT INTO %s VALUES %s" % (table, ", ".join(chunk)), timeout=120)
        expect(r.status == "OK %d" % len(chunk), "bulk INSERT into " + table, "OK %d" % len(chunk), r.status)


def cold(db, sql, timeout=120):
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    r = db.send(sql, timeout=timeout)
    return r, db.stats()


def scan_pages(db, table, int_col):
    """The pages of a table as chapters 15 to 18 measure them: the disk_reads of a cold scan whose condition is not a search condition."""
    r, st = cold(db, "SELECT count(*) FROM %s WHERE %s + 0 < 0" % (table, int_col))
    expect(r.ok, "scan of " + table, "OK", r.text())
    return st["disk_reads"]


# ------------------------------------------------------------------------------------------------ data generators

HEAVY_SHARES = [0.16, 0.10, 0.07, 0.05, 0.04, 0.03]        # six heavy values, 45% of the rows together


def skewed_value(rng, heavy, tail_lo, tail_n):
    """One draw of the skewed distribution: a heavy value with its share, else one of tail_n values uniformly from tail_lo."""
    x = rng.random()
    acc = 0.0
    for v, share in zip(heavy, HEAVY_SHARES):
        acc += share
        if x < acc:
            return v
    return tail_lo + rng.randrange(tail_n)


def fail(msg, expected=None, actual=None):
    raise TestFailure(msg, expected, actual)
