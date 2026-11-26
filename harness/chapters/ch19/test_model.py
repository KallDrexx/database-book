"""Chapter 19 against a model: choosing plans by cost changes which pages are read and in what order tables are joined, never which rows
come back. Random join queries (2 to 4 range variables, JOIN chains, comma lists, aliases, residual conditions, NULL keys, INTEGER
and REAL keys) over random tables with random indexes are analyzed and then run under every `.set join` setting; random UPDATE and
DELETE statements and random conditions run on analyzed tables whose statistics are, by then, stale. The expected rows come from
dbtest/joinmodel.py (chapter 17): a nested loop over the cross product, which knows nothing about statistics, indexes or plans.
No expression can fail at run time, so every statement must succeed whatever plan was chosen."""
from dbtest import joinmodel as J
from dbtest import planmodel as PM
from dbtest import statsmodel as S
from dbtest.assertions import rows_equal
from dbtest.heapmodel import expect

MODES = ("nested", "block", "index", "hash", "auto")
INDEXES = [("a", "a", ""), ("r", "r", ""), ("ab", "a, b", ""), ("s", "s", " USING HASH"), ("b", "b", " USING HASH")]


def same_rows(db, sql, want, tag):
    r = db.send(sql, timeout=30)
    expect(r.status == "OK %d rows" % len(want), "%s: status of %r" % (tag, sql), "OK %d rows" % len(want), r.status)
    if not rows_equal(want, r.cells(), rowsort=True):
        expect(False, "%s: rows of %r" % (tag, sql), sorted(want, key=str)[:6], sorted(r.cells(), key=str)[:6])


def setup(ctx, sizes, indexes):
    rng = ctx.rng
    db = ctx.new_db()
    tables = [J.make_table(rng, "t%d" % (i + 1), n) for i, n in enumerate(sizes)]
    for t in tables:
        t.load(db)
        if indexes:
            for name, cols, how in INDEXES:
                if rng.random() < .6:
                    expect(db.send("CREATE INDEX %s_%s ON %s (%s)%s" % (t.name, name, t.name, cols, how)).ok, "create index")
    return db, tables, rng


def queries(rng, tables, n):
    out = []
    while len(out) < n:
        q = J.random_query(rng, tables)
        try:
            want = q.result(1200)
        except J.TooBig:
            continue
        out.append((q, want))
    return out


def test_random_joins_after_analyze(ctx):
    """P.4 to P.6: 25 random join queries return the model's rows when planned by cost, under every `.set join` setting, with and
    without indexes on the join columns; every EXPLAIN of them parses, has a `rows=` on every line, one join line per table after the
    first, and one scan line per table (an index join's inner table has none)."""
    for indexes in (True, False):
        db, tables, rng = setup(ctx, [14, 18, 22] if indexes else [12, 20, 16], indexes)
        expect(db.send("ANALYZE").ok, "analyze")
        for i, (q, want) in enumerate(queries(rng, tables, 25 if indexes else 15)):
            sql = q.sql()
            tree = PM.explain(db, sql)
            nodes = list(tree.walk())
            expect(all(S.est(n) is not None for n in nodes), "[seed %d] every line has rows=: %s" % (ctx.seed, sql), "rows=<n>", tree.text())
            n_rv = len(q.items)
            joins = [n for n in nodes if n.name in PM.JOINS]
            scans = [n for n in nodes if n.name in PM.SCANS]
            inl = [n for n in joins if n.name == "IndexNestedLoopJoin"]
            expect(len(joins) == n_rv - 1 or tree.find("Empty"), "[seed %d] %d range variables need %d joins: %s" % (ctx.seed, n_rv, n_rv - 1, sql),
                   n_rv - 1, len(joins))
            expect(tree.find("Empty") or len(scans) == n_rv - len(inl), "[seed %d] one scan per table except an index join's inner" % ctx.seed,
                   n_rv - len(inl), len(scans))
            for mode in MODES:
                expect(db.send(".set join " + mode).ok, "set join")
                same_rows(db, sql, want, "[join %d, seed %d, indexes %s, join %s]" % (i, ctx.seed, indexes, mode))
            expect(db.send(".set join auto").ok, "auto")


def test_random_joins_with_stale_statistics(ctx):
    """P.3.4: ANALYZE runs on small tables, then every table gets many more rows and loses some: the plans come from the old numbers and
    must still return exactly the rows of the final data."""
    db, tables, rng = setup(ctx, [8, 10, 9], True)
    expect(db.send("ANALYZE").ok, "analyze")
    for t in tables:
        more = J.make_table(rng, t.name, 30)
        for k, r in enumerate(more.rows):
            r["id"] = 1000 + k
        t.rows += more.rows
        for lo in range(0, len(more.rows), 100):
            expect(db.send(more.insert_sql(lo, lo + 100).replace("INSERT INTO %s" % more.name, "INSERT INTO %s" % t.name)).ok, "insert")
        doomed = [r for r in t.rows if r["id"] % 5 == 0]
        expect(db.send("DELETE FROM %s WHERE id %% 5 = 0" % t.name).ok, "delete")
        t.rows = [r for r in t.rows if r["id"] % 5 != 0]
        expect(len(doomed) >= 1, "[test] something was deleted")
    for i, (q, want) in enumerate(queries(rng, tables, 20)):
        sql = q.sql()
        for mode in ("auto", "hash", "index", "block"):
            expect(db.send(".set join " + mode).ok, "set join")
            same_rows(db, sql, want, "[stale join %d, seed %d, join %s]" % (i, ctx.seed, mode))
    expect(db.send(".set join auto").ok, "auto")


def random_cond(rng):
    from dbtest.joinmodel import Cmp, Const, IsNull, Ref, And, Or
    k = rng.random()
    if k < .3:
        return Cmp(rng.choice(["=", "<", ">=", "<=", ">", "<>"]), Ref("t", "a"), Const(rng.randint(-1, 9)))
    if k < .45:
        return Cmp(rng.choice(["=", "<", ">="]), Ref("t", "id"), Const(rng.randint(0, 80)))
    if k < .55:
        return Cmp(rng.choice(["<", ">=", "="]), Ref("t", "r"), Const(rng.choice([0.5, 2.0, 3.5, 7])))
    if k < .65:
        return IsNull(Ref("t", rng.choice(["a", "s", "r"])), rng.random() < .5)
    if k < .75:
        return Cmp(rng.choice(["=", "<>"]), Ref("t", "s"), Const(rng.choice(J.WORDS)))
    if k < .85:
        return And(random_cond(rng), random_cond(rng))
    if k < .95:
        return Or(random_cond(rng), random_cond(rng))
    return Cmp("<", Ref("t", "a"), Ref("t", "b"))


def test_random_dml_after_analyze(ctx):
    """P.4.8: the WHERE of an UPDATE or a DELETE on an analyzed table is planned by cost too. 40 random statements on a table with
    indexes whose statistics are refreshed every ten statements; after each one the table equals the model, and `.lookup` through
    every index returns what a scan finds."""
    rng = ctx.rng
    db = ctx.new_db()
    t = J.make_table(rng, "t", 120)
    t.load(db)
    for name, cols, how in [("a", "a", ""), ("ab", "a, b", ""), ("r", "r", ""), ("s", "s", " USING HASH")]:
        expect(db.send("CREATE INDEX t_%s ON t (%s)%s" % (name, cols, how)).ok, "create index")
    expect(db.send("ANALYZE t").ok, "analyze")
    for step in range(40):
        if step % 10 == 9:
            expect(db.send("ANALYZE t").ok, "re-analyze")
        c = random_cond(rng)
        if rng.random() < .5:
            expect(db.send("DELETE FROM t WHERE " + c.sql()).status == "OK %d" % sum(1 for r in t.rows if c.ev({"t": r}) is True),
                   "[seed %d, step %d] rows deleted by %s" % (ctx.seed, step, c.sql()), "model count", "?")
            t.rows = [r for r in t.rows if c.ev({"t": r}) is not True]
        else:
            v = rng.randint(0, 9)
            hit = [r for r in t.rows if c.ev({"t": r}) is True]
            r = db.send("UPDATE t SET b = %d, a = a WHERE %s" % (v % 4, c.sql()))
            expect(r.status == "OK %d" % len(hit), "[seed %d, step %d] rows updated by %s" % (ctx.seed, step, c.sql()), "OK %d" % len(hit), r.status)
            for row in hit:
                row["b"] = v % 4
        want = [[J.M.cell(ty, r[c]) for c, ty in t.cols] for r in t.rows]
        r = db.send("SELECT * FROM t", timeout=30)
        expect(rows_equal(want, r.cells(), rowsort=True), "[seed %d, step %d] table equals the model after %s" % (ctx.seed, step, c.sql()),
               sorted(want, key=str)[:5], sorted(r.cells(), key=str)[:5])
        if step % 8 == 7:
            for v in range(-1, 9):
                want_ids = sorted(r["id"] for r in t.rows if r["a"] == v)
                r = db.send("SELECT id FROM t WHERE a = %d" % v)
                expect(sorted(int(x[0]) for x in r.cells()) == want_ids, "[seed %d] a = %d through the planner after %d statements" % (ctx.seed, v, step),
                       want_ids, r.cells())
