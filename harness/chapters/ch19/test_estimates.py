"""Chapter 19, P.3: the `rows=<n>` estimates of EXPLAIN against the truth. After ANALYZE every plan line carries `rows=<n>`, the number of
rows the operator is expected to return; the harness requires each estimate to be within a factor of 2 of the actual count (counting
both as at least 1), on uniform data, on skewed data (a few heavy values and a uniform tail), for conjunctions of conditions on
independent columns, for joins and for groups. It also checks that estimates come from the *stored* statistics (they go stale until the
next ANALYZE) and that a statement is planned by cost only when every table of it has statistics.

The estimator is yours to design (histograms, most-common-value lists, ...). The conditions here keep every actual count at 20 rows or
more, so that sampling noise in the data cannot make a good estimator fail."""
from dbtest import planmodel as PM
from dbtest import statsmodel as S
from dbtest.heapmodel import expect

UNIFORM = [
    "a = 17", "a < 30", "a >= 70", "a BETWEEN 20 AND 39", "a > 90 AND a <= 99", "40 > a", "a <> 5", "a IN (1, 2, 3)",
    "b < 100", "b BETWEEN 400 AND 799", "b >= 950", "a = 5 AND b < 500", "a < 50 AND b >= 500", "a < 50 AND a >= 10", "a > 60 AND a < 70", "b > 300 AND b <= 400",
    "n = 3", "n IS NULL", "n IS NOT NULL", "n < 5", "r < 25.5", "r >= 90", "r BETWEEN 10 AND 20", "s = 'w07'", "s < 'w10'",
    "s >= 'w30'", "f = true", "f = false", "a = 5 OR a = 6", "NOT (a < 90)", "a < 10 OR b < 50", "id < 1000", "id = 77",
    "id >= 5000", "a < 50 AND n = 4 AND f = true",
]
NO_STATISTIC = ["a + 0 < 30", "s LIKE 'w1%'", "a < b"]


def uniform_rows(rng, n):
    out = []
    for i in range(n):
        out.append("(%d, %d, %d, %s, %.2f, 'w%02d', %s)" % (
            i, rng.randrange(100), rng.randrange(1000), "NULL" if rng.random() < .3 else rng.randrange(10),
            rng.random() * 100, rng.randrange(40), "true" if rng.random() < .25 else "false"))
    return out


def estimate_of(db, table, cond):
    """The rows= estimate of the operator that returns the rows of `SELECT id FROM table WHERE cond`."""
    tree = PM.explain(db, "SELECT id FROM %s WHERE %s" % (table, cond))
    return S.est(S.below_project(tree))


def test_uniform_data(ctx):
    """P.3.3: 35 conditions (equality, ranges, BETWEEN, flipped operands, <>, IN, NULL tests, OR, NOT, conjunctions of
    independent columns, REAL and TEXT and BOOLEAN columns) on 6,000 uniform rows; each estimate within 2x of the count. Three conditions
    no statistic describes (an expression over a column, LIKE, a comparison of two columns) get a default guess: between 2% and 90% of
    the table."""
    rng = ctx.rng
    db = ctx.new_db()
    expect(db.send("CREATE TABLE u (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, n INTEGER, r REAL, s TEXT, f BOOLEAN)").ok, "create")
    expect(db.send("CREATE INDEX u_a ON u (a)").ok, "index")
    S.load(db, "u", uniform_rows(rng, 6000))
    expect(db.send("ANALYZE u").ok, "analyze")
    for cond in UNIFORM:
        actual = S.count(db, "u WHERE " + cond)
        e = estimate_of(db, "u", cond)
        if cond == "id = 77":     # P.3.3: fewer than 20 rows, so only the annotation is required
            expect(e is not None, "[seed %d] WHERE %s has a rows= estimate" % (ctx.seed, cond), "rows=<n>", None)
            continue
        expect(actual >= 20, "[test data] the condition %r should match 20 rows or more" % cond, ">= 20", actual)
        S.check_estimate("[seed %d] WHERE %s" % (ctx.seed, cond), e, actual)
    for cond in NO_STATISTIC:
        e = estimate_of(db, "u", cond)
        expect(e is not None and 120 <= e <= 5400, "[seed %d] a condition no statistic describes (%s) is a default guess: neither 0 nor the whole table"
               % (ctx.seed, cond), "between 2% and 90% of 6000", e)


def test_skewed_data(ctx):
    """P.3.3 on skewed data: column h has six heavy values (16%, 10%, 7%, 5%, 4% and 3% of the rows) over a uniform tail of 100 values.
    An estimator that assumes every value is equally common is off by 10x on the heavy values. Equality on every heavy value, on 12 tail
    values, ranges across heavy and tail, <>, IN, and a conjunction with an independent column: each within 2x."""
    rng = ctx.rng
    n = 8000
    heavy = [3, 17, 29, 41, 53, 67]
    db = ctx.new_db()
    expect(db.send("CREATE TABLE k (id INTEGER PRIMARY KEY, h INTEGER, u INTEGER)").ok, "create")
    rows = [(i, S.skewed_value(rng, heavy, 100, 100), rng.randrange(50)) for i in range(n)]
    S.load(db, "k", ["(%d, %d, %d)" % r for r in rows])
    expect(db.send("ANALYZE k").ok, "analyze")
    conds = ["h = %d" % v for v in heavy] + ["h = %d" % v for v in rng.sample(range(100, 200), 12)]
    conds += ["h < 100", "h BETWEEN 100 AND 149", "h >= 150", "h > 3 AND h < 30", "h <= 17", "h >= 17 AND h <= 53", "h <> 3",
              "h IN (3, 17, 120)", "h = 17 AND u < 25", "h < 100 AND u >= 10", "h = 3 OR h = 17"]
    for cond in conds:
        actual = S.count(db, "k WHERE " + cond)
        expect(actual >= 20, "[test data] %r matches %d rows" % (cond, actual), ">= 20", actual)
        S.check_estimate("[seed %d] WHERE %s" % (ctx.seed, cond), estimate_of(db, "k", cond), actual)
    # the heavy values really are heavy in this data, so the check above does exercise the skew
    top = S.count(db, "k WHERE h = 3")
    expect(top > 8 * (n * 0.55 / 100), "[test data] the heaviest value is far above the uniform average", "> %d" % int(8 * n * 0.0055), top)


def make_join_tables(db, rng):
    for s in ("CREATE TABLE d (id INTEGER PRIMARY KEY, g INTEGER, name TEXT)",
              "CREATE TABLE f (id INTEGER PRIMARY KEY, did INTEGER, v INTEGER)",
              "CREATE TABLE e (id INTEGER PRIMARY KEY, tag TEXT)"):
        expect(db.send(s).ok, s)
    S.load(db, "d", ["(%d, %d, 'd%03d')" % (i, i % 10, i) for i in range(400)])
    S.load(db, "e", ["(%d, 'x%d')" % (i, i) for i in range(10)])
    S.load(db, "f", ["(%d, %s, %d)" % (i, "NULL" if rng.random() < .1 else rng.randrange(400), rng.randrange(100)) for i in range(6000)])
    expect(db.send("ANALYZE").ok, "analyze all")


def test_join_and_group_estimates(ctx):
    """P.3.3: a join's estimate is rows(outer) x rows(inner) x selectivity, with a key condition x = y worth
    (1 - nulls_x)(1 - nulls_y) / max(distinct_x, distinct_y). Foreign-key joins with and without filters on either side, a three-way
    chain, a join with a residual condition, GROUP BY, DISTINCT, an aggregate without GROUP BY, and LIMIT: every line within 2x of the
    rows it returns. (The plan's shape is not asserted here: the harness only reads the estimate of each operator it recognizes.)"""
    rng = ctx.rng
    db = ctx.new_db()
    make_join_tables(db, rng)
    joins = [
        ("SELECT * FROM f JOIN d ON f.did = d.id", "f JOIN d ON f.did = d.id"),
        ("SELECT * FROM f JOIN d ON f.did = d.id WHERE d.g = 3", "f JOIN d ON f.did = d.id WHERE d.g = 3"),
        ("SELECT * FROM f JOIN d ON f.did = d.id WHERE f.v < 10", "f JOIN d ON f.did = d.id WHERE f.v < 10"),
        ("SELECT * FROM f JOIN d ON f.did = d.id WHERE d.g < 5 AND f.v >= 50", "f JOIN d ON f.did = d.id WHERE d.g < 5 AND f.v >= 50"),
        ("SELECT * FROM f, d, e WHERE f.did = d.id AND d.g = e.id AND e.tag = 'x3'",
         "f, d, e WHERE f.did = d.id AND d.g = e.id AND e.tag = 'x3'"),
        ("SELECT * FROM d JOIN e ON d.g = e.id", "d JOIN e ON d.g = e.id"),
    ]
    for sql, frm in joins:
        actual = S.count(db, frm)
        tree = PM.explain(db, sql)
        node = S.below_project(tree)
        S.check_estimate("[seed %d] %s" % (ctx.seed, sql), S.est(node), actual)
        for n in tree.walk():
            expect(S.est(n) is not None, "every line of a plan over analyzed tables has rows=", "rows=<n>", repr(n))
    # one table's scans
    tree = PM.explain(db, "SELECT id FROM f WHERE v < 10")
    S.check_estimate("scan of f with v < 10", S.est(S.below_project(tree)), S.count(db, "f WHERE v < 10"))
    # groups, distinct, aggregates, limit
    cases = [("SELECT g, count(*) FROM d GROUP BY g", 10), ("SELECT DISTINCT g FROM d", 10), ("SELECT count(*) FROM f", 1),
             ("SELECT did, count(*) FROM f GROUP BY did", None), ("SELECT id FROM f LIMIT 7", 7),
             ("SELECT id FROM f ORDER BY v LIMIT 25", 25), ("SELECT id FROM d ORDER BY name", 400)]
    for sql, want in cases:
        r = db.send(sql, timeout=30)
        actual = len(r.rows)
        if want is not None:
            expect(actual == want, "[test data] " + sql, want, actual)
        S.check_estimate("[seed %d] root of %s" % (ctx.seed, sql), S.est(PM.explain(db, sql)), actual)


def test_estimates_come_from_the_stored_statistics(ctx):
    """P.3.4 and P.3.5: an estimate is computed from the statistics, not from the table: after more rows are inserted the scan's estimate
    is still the `rows` that ANALYZE stored (exactly), and ANALYZE brings it up to date. A plan has rows= on every line when every table
    of the statement has statistics and the optimizer is on, and on no line otherwise (a table never analyzed, even if another one was;
    `.set opt off`). An Empty source is 0."""
    db = ctx.new_db()
    for s in ("CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER)", "CREATE TABLE u (id INTEGER PRIMARY KEY, y INTEGER)"):
        expect(db.send(s).ok, s)
    S.load(db, "t", ["(%d, %d)" % (i, i % 5) for i in range(1000)])
    S.load(db, "u", ["(%d, %d)" % (i, i % 3) for i in range(100)])
    q = "SELECT t.x FROM t JOIN u ON t.id = u.id"

    def annotations(sql):
        return [S.est(n) for n in PM.explain(db, sql).walk()]

    expect(all(a is None for a in annotations(q)), "no statistics: no rows= annotation anywhere", "all None", annotations(q))
    expect(db.send("ANALYZE t").ok, "analyze t")
    expect(all(a is None for a in annotations(q)), "u has no statistics, so the join is planned by chapter 18's rules and has no rows=",
           "all None", annotations(q))
    expect(all(a is not None for a in annotations("SELECT x FROM t WHERE id < 10")), "a statement over t alone is planned by cost",
           "rows= on every line", annotations("SELECT x FROM t WHERE id < 10"))
    expect(db.send("ANALYZE u").ok, "analyze u")
    expect(all(a is not None for a in annotations(q)), "both analyzed: every line has rows=", "no None", annotations(q))
    expect(db.send(".set opt off").ok, "opt off")
    expect(all(a is None for a in annotations(q)), "with the optimizer off there is no rows=", "all None", annotations(q))
    expect(db.send(".set opt on").ok, "opt on")

    scan = lambda: PM.scan_of(PM.explain(db, "SELECT x FROM t"), "t")
    expect(S.est(scan()) == 1000, "the scan of t is expected to return the rows ANALYZE counted", 1000, S.est(scan()))
    S.load(db, "t", ["(%d, 1)" % i for i in range(1000, 5000)])
    expect(S.count(db, "t") == 5000, "[test] 4,000 more rows")
    expect(S.est(scan()) == 1000, "statistics are stale: the estimate does not follow the table", 1000, S.est(scan()))
    db.restart()
    expect(S.est(scan()) == 1000, "stale statistics survive a restart", 1000, S.est(scan()))
    expect(db.send("ANALYZE t").ok, "analyze again")
    expect(S.est(scan()) == 5000, "after ANALYZE the estimate is current", 5000, S.est(scan()))
    # a source that is never true
    tree = PM.explain(db, "SELECT x FROM t WHERE 1 = 2")
    expect(tree.kids[0].name == "Empty" and S.est(tree.kids[0]) == 0, "an Empty source is expected to return 0 rows", 0, tree.text())


def test_explain_with_statistics_reads_nothing(ctx):
    """P.3.5 and chapter 18 P.2.2: with the catalog and the statistics warm, EXPLAIN reads and writes no page, and prints the same plan each
    time, annotations included. (The harness warms them with one SELECT after the restart.)"""
    rng = ctx.rng
    db = ctx.new_db()
    make_join_tables(db, rng)
    db.restart()
    expect(db.send("SELECT count(*) FROM f JOIN d ON f.did = d.id").ok, "warm")
    q = "EXPLAIN SELECT f.id, d.name FROM f JOIN d ON f.did = d.id WHERE d.g = 4 AND f.v < 10"
    first = db.send(q)
    expect(first.ok and first.rows, "explain", "OK", first.text())
    r, st = S.cold(db, q)
    expect(r.rows == first.rows, "the same EXPLAIN prints the same plan and the same estimates", first.rows, r.rows)
    expect(st["disk_reads"] == 0 and st["disk_writes"] == 0 and st["pool_hits"] + st["pool_misses"] == 0,
           "EXPLAIN touches no page", 0, (st["disk_reads"], st["disk_writes"], st["pool_hits"], st["pool_misses"]))
