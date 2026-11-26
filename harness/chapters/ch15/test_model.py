"""Chapter 15: SQL against a model. Expression values, WHERE, LIMIT/OFFSET, and random INSERT/UPDATE/DELETE workloads
with indexes, all checked against dbtest.sqlmodel (the semantics of Concepts 3 to 5 and Project P.4 to P.8)."""
from collections import Counter

from dbtest import sqlmodel as M
from dbtest.assertions import rows_equal
from dbtest.heapmodel import expect, trunc
from dbtest.protocol import format_row

COLS = [("a", "INTEGER"), ("b", "INTEGER"), ("x", "REAL"), ("s", "TEXT"), ("f", "BOOLEAN")]


def _lit(typ, v):
    return M.Lit(typ, v).sql()


def _rand_value(rng, typ, null_p=0.12):
    if rng.random() < null_p:
        return None
    if typ == "INTEGER":
        return rng.choice([rng.randint(-9, 9), rng.randint(-9, 9), rng.randint(-100, 100), 0, M.INT_MAX, M.INT_MIN]
                          if rng.random() < 0.05 else [rng.randint(-9, 9), rng.randint(-100, 100)])
    if typ == "REAL":
        return round(rng.uniform(-30, 30), 3)
    if typ == "TEXT":
        return rng.choice(M.ExprGen.TEXTS)
    return rng.random() < 0.5


def _row_sql(model, row):
    return "(" + ", ".join(_lit(t, row[n]) for n, t in model.cols) + ")"


def _run(db, sql):
    return db.send(sql, timeout=max(db.timeout, 30.0))


def _expect_same(db, sql, model_fn, what):
    """Run `sql`; model_fn() returns the expected cell rows or raises SqlError. Compare (as multisets)."""
    r = _run(db, sql)
    try:
        want = model_fn()
    except M.SqlError as e:
        expect(r.kind == "ERR" and r.category == e.category and not r.rows,
               "%s: the model predicts ERR %s" % (what, e.category), "ERR %s, no rows" % e.category, trunc(r.text()))
        return None
    expect(r.kind == "OK", "%s: the model predicts %d rows" % (what, len(want)), "OK %d rows" % len(want), trunc(r.text()))
    got = r.cells()
    expect(r.status == "OK %d rows" % len(got), "%s: status must count the rows" % what, "OK %d rows" % len(got), r.status)
    expect(rows_equal(want, got, True), "%s: wrong rows" % what,
           trunc("\n".join(format_row(w) for w in want), 600), trunc("\n".join(format_row(g) for g in got), 600))
    return got


def _plain_plans(db):
    """These tests assert exactly which statements fail at run time, so they run the plans of this chapter: from chapter 18 on the
    optimizer may fold a constant or skip rows through an index, and a statement may then succeed that failed before (chapter 18, P.3.4).
    A database that has not reached chapter 18 answers ERR syntax, which is fine."""
    db.send(".set opt off")


def _make_expr_table(ctx, rows=40):
    db = ctx.new_db()
    _plain_plans(db)
    expect(_run(db, "CREATE TABLE e (a INTEGER, b INTEGER, x REAL, s TEXT, f BOOLEAN)").status == "OK", "create e")
    model = M.Model("e", COLS)
    rng = ctx.rng
    data = [{n: _rand_value(rng, t) for n, t in COLS} for _ in range(rows)]
    for i in range(0, len(data), 10):
        chunk = data[i:i + 10]
        r = _run(db, "INSERT INTO e VALUES " + ", ".join(_row_sql(model, row) for row in chunk))
        expect(r.status == "OK %d" % len(chunk), "load e", "OK %d" % len(chunk), r.text())
    model.rows = [{n: M.widen(t, v) for (n, t), v in zip(COLS, [row[c] for c, _ in COLS])} for row in data]
    return db, model


def test_expressions_in_select_items_and_where(ctx):
    """P.4 to P.6: for 600 random well-typed expressions the database prints what the model computes, or reports ERR type
    (division by zero, overflow) with no rows exactly when some evaluated row fails."""
    db, model = _make_expr_table(ctx)
    rng = ctx.rng
    eg = M.ExprGen(rng, COLS)
    errors = 0
    for n in range(600):
        items = [eg.of(rng.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"]), rng.randint(1, 4)) for _ in range(rng.randint(1, 3))]
        where = eg.boolean(rng.randint(1, 4)) if rng.random() < 0.6 else None
        sql = "SELECT %s FROM e%s" % (", ".join(i.sql() for i in items), " WHERE " + where.sql() if where else "")
        got = _expect_same(db, sql, lambda: model.select(items, where), "query %d: %s" % (n, trunc(sql, 300)))
        errors += got is None
    expect(errors < 450, "the generator should produce mostly valid queries", "< 450 errors of 600", errors)


def test_where_keeps_only_rows_for_which_the_condition_is_true(ctx):
    """Concepts 3: a condition that is false or NULL rejects the row. The count of rows matches the model for 300 conditions."""
    db, model = _make_expr_table(ctx, rows=60)
    rng = ctx.rng
    eg = M.ExprGen(rng, COLS, zero_p=0.0, edge_p=0.0)
    kept = 0
    for n in range(300):
        cond = eg.boolean(rng.randint(1, 4))
        sql = "SELECT a FROM e WHERE " + cond.sql()
        got = _expect_same(db, sql, lambda: model.select([M.Col("a", "INTEGER")], cond), "condition %d: %s" % (n, trunc(sql, 300)))
        kept += len(got or [])
    expect(kept > 300, "conditions should keep a good number of rows", "> 300", kept)


def test_limit_and_offset_slice_the_scan_order(ctx):
    """P.6.2 and P.6.3: without ORDER BY the rows come in scan order, the same order every time the table is unchanged; LIMIT n OFFSET m
    returns exactly the slice [m, m+n) of the unlimited result, with or without a WHERE."""
    db = ctx.new_db()
    expect(_run(db, "CREATE TABLE p (id INTEGER PRIMARY KEY, g INTEGER, pad TEXT)").ok, "create p")
    rng = ctx.rng
    ids = rng.sample(range(1000), 83)
    expect(_run(db, "INSERT INTO p VALUES " + ", ".join("(%d, %d, '%s')" % (i, i % 5, "x" * rng.randint(0, 40)) for i in ids)).ok, "load")
    full = [c[0] for c in _run(db, "SELECT id FROM p").cells()]
    expect(sorted(full) == sorted(str(i) for i in ids), "an unlimited SELECT returns every row once", len(ids), len(full))
    expect([c[0] for c in _run(db, "SELECT id FROM p").cells()] == full, "scan order is stable while the table is unchanged")
    odd = [c[0] for c in _run(db, "SELECT id FROM p WHERE g = 3").cells()]
    expect(odd == [i for i in full if int(i) % 5 == 3], "a WHERE keeps the scan order", "the filtered scan order", odd[:10])
    for _ in range(60):
        lim, off = rng.randint(0, 30), rng.randint(0, 100)
        for cond, seq in (("", full), (" WHERE g = 3", odd)):
            r = _run(db, "SELECT id FROM p%s LIMIT %d OFFSET %d" % (cond, lim, off))
            got = [c[0] for c in r.cells()]
            expect(r.ok and got == seq[off:off + lim] and r.status == "OK %d rows" % len(got),
                   "LIMIT %d OFFSET %d%s" % (lim, off, cond), seq[off:off + lim], got)
    pages, off = [], 0
    while True:
        got = [c[0] for c in _run(db, "SELECT id FROM p LIMIT 7 OFFSET %d" % off).cells()]
        if not got:
            break
        pages += got
        off += 7
    expect(pages == full, "successive LIMIT 7 pages concatenate to the full result", full[:10], pages[:10])
    r = _run(db, "SELECT id FROM p LIMIT 0")
    expect(r.status == "OK 0 rows" and not r.rows, "LIMIT 0", "OK 0 rows", r.text())
    r = _run(db, "SELECT id FROM p LIMIT 5 OFFSET 1000")
    expect(r.status == "OK 0 rows" and not r.rows, "OFFSET past the end", "OK 0 rows", r.text())


# ---------------------------------------------------------------------------------------------- DML workloads

DML_COLS = [("id", "INTEGER"), ("i", "INTEGER"), ("u", "INTEGER"), ("r", "REAL"), ("s", "TEXT"), ("f", "BOOLEAN")]


def _dml_setup(ctx, flags=()):
    db = ctx.new_db(flags)
    _plain_plans(db)
    expect(_run(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, i INTEGER, u INTEGER, r REAL, s TEXT NOT NULL, f BOOLEAN)").ok, "create")
    expect(_run(db, "CREATE UNIQUE INDEX by_u ON t (u)").ok, "unique index")
    expect(_run(db, "CREATE INDEX by_i ON t (i)").ok, "index")
    model = M.Model("t", DML_COLS, notnull=["id", "s"], unique=[["id"], ["u"]])
    return db, model


def _dml_statement(rng, model):
    """One random statement: (sql, apply(model) -> count, kind)."""
    eg = M.ExprGen(rng, DML_COLS, edge_p=0.01)
    eg0 = M.ExprGen(rng, [], edge_p=0.01)       # INSERT values may not mention columns
    k = rng.random()
    if k < 0.40:
        n = rng.randint(1, 4)
        rows = []
        for _ in range(n):
            ident = M.Lit("INTEGER", rng.randint(0, 60))
            vals = {"id": ident, "i": eg0.integer(1) if rng.random() < 0.3 else M.Lit("INTEGER", rng.randint(-5, 5)),
                    "u": M.Lit("INTEGER", rng.randint(0, 200)) if rng.random() < 0.8 else M.Lit("INTEGER", None),
                    "r": M.Lit("REAL", round(rng.uniform(-9, 9), 3)) if rng.random() < 0.8 else M.Lit("INTEGER", rng.randint(-3, 3)),
                    "s": M.Lit("TEXT", rng.choice(M.ExprGen.TEXTS)) if rng.random() > 0.05 else M.Lit("TEXT", None),
                    "f": M.Lit("BOOLEAN", rng.random() < 0.5) if rng.random() < 0.9 else M.Lit("BOOLEAN", None)}
            rows.append(vals)
        if rng.random() < 0.5:
            cols = [n for n, _t in DML_COLS]
        else:
            cols = [n for n, _t in DML_COLS if n in ("id", "s") or rng.random() < 0.5]
        sql = "INSERT INTO t (%s) VALUES %s" % (", ".join(cols), ", ".join("(" + ", ".join(v[c].sql() for c in cols) + ")" for v in rows))
        return sql, lambda m: m.insert(cols, [[v[c] for c in cols] for v in rows]), "insert"
    where = eg.boolean(rng.randint(1, 3)) if rng.random() < 0.9 else None
    if where is not None and rng.random() < 0.5:
        where = M.And(where, M.Cmp("<", M.Col("id", "INTEGER"), M.Lit("INTEGER", rng.randint(5, 60))))
    wsql = " WHERE " + where.sql() if where else ""
    if k < 0.55:
        return "DELETE FROM t" + wsql, lambda m: m.delete(where), "delete"
    sets = []
    pick = rng.sample(["id", "i", "u", "r", "s", "f"], rng.randint(1, 3))
    for c in pick:
        if c == "id":
            node = M.Arith("+", M.Col("id", "INTEGER"), M.Lit("INTEGER", rng.choice([0, 1, 1, 100, -1])))
        elif c == "u":
            node = rng.choice([M.Arith("*", M.Col("id", "INTEGER"), M.Lit("INTEGER", 10)), M.Lit("INTEGER", None),
                               M.Arith("+", M.Col("u", "INTEGER"), M.Lit("INTEGER", 1000)), eg.integer(1)])
        elif c == "i":
            node = eg.integer(2)
        elif c == "r":
            node = eg.real(2) if rng.random() < 0.5 else eg.integer(1)
        elif c == "s":
            node = M.Lit("TEXT", None) if rng.random() < 0.1 else eg.text(0)
        else:
            node = eg.boolean(2)
        sets.append((c, node))
    sql = "UPDATE t SET %s%s" % (", ".join("%s = %s" % (c, n.sql()) for c, n in sets), wsql)
    return sql, lambda m: m.update(sets, where), "update"


def _check_state(db, model, what):
    r = _run(db, "SELECT id, i, u, r, s, f FROM t")
    expect(r.ok, what + ": SELECT failed", "OK", r.text())
    expect(rows_equal(model.table_cells(), r.cells(), True), what + ": table differs from the model",
           trunc("\n".join(format_row(c) for c in sorted(model.table_cells(), key=str)), 500),
           trunc("\n".join(format_row(c) for c in sorted(r.cells(), key=str)), 500))
    s = _run(db, ".scan t")
    expect(rows_equal(model.table_cells(), s.cells(), True), what + ": .scan differs from the model", len(model.rows), len(s.cells()))


def _check_indexes(db, model, rng, what):
    """Cross-check the indexes with `.lookup`: they must agree with the rows (Project P.7.5, chapter 10)."""
    for index, col in (("t_pk", "id"), ("by_u", "u"), ("by_i", "i")):
        probes = {r[col] for r in model.rows if r[col] is not None}
        probes |= {rng.randint(-3, 70) for _ in range(5)}
        for v in sorted(probes)[:40]:
            want = [model.row_cells(r) for r in model.rows if r[col] == v]
            r = _run(db, ".lookup t %s %d" % (index, v))
            got = [c[1:] for c in r.cells()]
            expect(r.ok and rows_equal(want, got, True), "%s: .lookup t %s %d disagrees with the table" % (what, index, v),
                   trunc(want), trunc(got))
        total = db.send(".index stats " + index)
        entries = int(total.rows[-1].split("=")[1])
        count = len(model.rows)
        expect(entries == count, "%s: index %s must hold one entry per row (%d)" % (what, index, count), count, entries)


def test_random_insert_update_delete_with_indexes(ctx):
    """P.5 and P.7: 450 random INSERT, UPDATE and DELETE statements (valid and failing) leave table, `.scan` and three indexes
    equal to the model, and the reported counts and error categories equal the model's."""
    db, model = _dml_setup(ctx)
    rng = ctx.rng
    stats = Counter()
    for n in range(450):
        sql, apply, kind = _dml_statement(rng, model)
        try:
            want = apply(model)
            err = None
        except M.SqlError as e:
            want, err = None, e.category
        r = _run(db, sql)
        if err:
            expect(r.kind == "ERR" and r.category == err and not r.rows,
                   "statement %d (%s) must fail with ERR %s" % (n, kind, err), "ERR %s" % err, trunc(r.text() + " / " + sql, 400))
            stats[kind + " refused"] += 1
        else:
            expect(r.status == "OK %d" % want and not r.rows, "statement %d (%s): rows affected" % (n, kind),
                   "OK %d" % want, trunc(r.text() + " / " + sql, 400))
            stats[kind + " ok"] += 1
        if n % 15 == 14:
            _check_state(db, model, "after statement %d" % n)
    _check_state(db, model, "at the end")
    _check_indexes(db, model, rng, "at the end")
    for kind in ("insert ok", "update ok", "delete ok", "insert refused", "update refused"):
        expect(stats[kind] >= 8, "the workload should contain enough '%s' statements" % kind, ">= 8", dict(stats))
    db.restart()
    _check_state(db, model, "after a restart")
    _check_indexes(db, model, rng, "after a restart")
    # the same tables are still reachable through the meta-commands of the earlier chapters
    d = db.send(".table describe t")
    expect(d.ok and [tuple(c) for c in d.cells()] == DML_COLS, ".table describe sees the SQL table", DML_COLS, d.text())


def test_a_failing_statement_changes_nothing(ctx):
    """Concepts 5 (statement atomicity): a statement that fails after having 'touched' some rows leaves heap rows,
    RIDs and every index exactly as they were, whichever phase fails: evaluation, NOT NULL, or uniqueness."""
    db, model = _dml_setup(ctx)
    rng = ctx.rng
    rows = [(i, i % 4, i * 10, i / 2, "row%d" % i, i % 2 == 0) for i in range(1, 41)]
    expect(_run(db, "INSERT INTO t VALUES " + ", ".join("(%d, %d, %d, %r, '%s', %s)" % (a, b, c, d, e, str(f).lower())
                                                       for a, b, c, d, e, f in rows)).status == "OK 40", "load")

    def snapshot():
        out = {}
        for index in ("t_pk", "by_u", "by_i"):
            col = {"t_pk": "id", "by_u": "u", "by_i": "i"}[index]
            vals = range(0, 41) if col == "id" else range(0, 410, 10) if col == "u" else range(0, 4)
            for v in vals:
                out[index, v] = sorted(tuple(c) for c in _run(db, ".lookup t %s %d" % (index, v)).cells())
        out["scan"] = sorted(_run(db, ".scan t").rows)
        return out

    before = snapshot()
    failing = [
        ("UPDATE t SET i = 100 / (40 - id)", "type"),                 # divides by zero for id = 40, the last row of the scan
        ("UPDATE t SET i = 100 / (id - 1)", "type"),                  # and for id = 1, the first
        ("UPDATE t SET i = i + 1 WHERE 10 / (id - 20) > 0 OR id = 3", "type"),
        ("DELETE FROM t WHERE 10 / (id - 40) > -1", "type"),
        ("UPDATE t SET s = NULL WHERE id = 40", "constraint"),        # NOT NULL, found after every other row was evaluated
        ("UPDATE t SET u = 5 WHERE id > 20", "constraint"),           # twenty new rows with the same unique key
        ("UPDATE t SET u = 10 WHERE id = 2", "constraint"),           # collides with the row that stays
        ("UPDATE t SET id = 1 WHERE id = 40", "constraint"),
        ("INSERT INTO t VALUES (41, 0, 410, 1.0, 'a', true), (42, 0, 420, 1.0, 'b', true), (41, 0, 430, 1.0, 'c', true)", "constraint"),
        ("INSERT INTO t VALUES (41, 0, 410, 1.0, 'a', true), (42, 0, 420, 1.0, NULL, true)", "constraint"),
        ("INSERT INTO t VALUES (41, 0, 410, 1.0, 'a', true), (42, 0, 1 / 0, 1.0, 'b', true)", "type"),
        ("INSERT INTO t VALUES (41, 0, 410, 1.0, 'a', true), (NULL, 0, 420, 1.0, 'b', true)", "constraint"),
        ("INSERT INTO t VALUES (41, 0, 40, 1.0, 'a', true)", "constraint"),    # u = 40 exists (row id 4)
    ]
    for sql, cat in failing:
        r = _run(db, sql)
        expect(r.kind == "ERR" and r.category == cat and not r.rows, "%s must fail with ERR %s" % (sql, cat), "ERR " + cat, r.text())
        expect(snapshot() == before, "after the failed statement the table and indexes must be unchanged: " + sql)
    after = _run(db, "SELECT id FROM t")
    expect(after.status == "OK 40 rows", "all 40 rows are still there", "OK 40 rows", after.status)


def test_updates_keep_rids_and_the_final_state_decides_uniqueness(ctx):
    """P.7.4 and P.7.5: UPDATE keeps each row's RID (the indexes point at it); a unique key may pass through a duplicate while
    the statement runs: UPDATE t SET id = id + 1 on ids 1..n succeeds, because only the final state is checked."""
    db, model = _dml_setup(ctx)
    n = 300
    expect(_run(db, "INSERT INTO t VALUES " + ", ".join("(%d, %d, %d, 0.5, 'row', true)" % (i, i % 3, i + 10000) for i in range(1, n + 1))).ok, "load")

    def rids():
        return {int(c[1]): c[0] for k in range(3) for c in _run(db, ".lookup t by_i %d" % k).cells()}

    before = rids()
    r = _run(db, "UPDATE t SET id = id + 1")
    expect(r.status == "OK %d" % n, "every row is updated once", "OK %d" % n, r.text())
    r = _run(db, "SELECT id FROM t")
    expect(sorted(int(c[0]) for c in r.cells()) == list(range(2, n + 2)), "ids 1..n became 2..n+1", "2..%d" % (n + 1), r.cells()[:5])
    after = {k - 1: v for k, v in rids().items()}
    expect(after == before, "the rows kept their RIDs (here: found through by_i, keyed by the old id)", list(before.items())[:3], list(after.items())[:3])
    for i in (2, 17, n + 1):
        r = _run(db, ".lookup t t_pk %d" % i)
        expect(r.status == "OK 1 rows", "primary key lookup of %d after the shift" % i, "OK 1 rows", r.text())
    r = _run(db, ".lookup t t_pk 1")
    expect(r.status == "OK 0 rows", "the old key 1 is gone from the index", "OK 0 rows", r.text())
    r = _run(db, "UPDATE t SET u = 7 WHERE id <= 4")
    expect(r.kind == "ERR" and r.category == "constraint", "three rows to one unique key", "ERR constraint", r.text())
    r = _run(db, "UPDATE t SET u = 20301 - u")
    expect(r.status == "OK %d" % n, "reversing the unique keys 10001..10300 passes through duplicates and ends unique", "OK %d" % n, r.text())
    r = _run(db, ".index stats by_u")
    expect(r.ok and "| entries=%d" % n in r.rows, "by_u still holds one entry per row", "entries=%d" % n, r.text())
    _ = model
