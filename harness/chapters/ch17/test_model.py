"""Chapter 17 against a model: random join queries (2 to 4 range variables, JOIN chains and comma items, ON conditions with
key conjuncts, residuals and no key at all, INTEGER keys against REAL keys, NULL keys, duplicates, self-joins) checked against
the brute-force model of dbtest/joinmodel.py. Every query runs under `.set join nested|block|index|hash|auto`, with and without
indexes on the join columns, and a second battery runs with budgets so small that block nested loops need many blocks and hash
joins partition: the answer must not depend on the algorithm or on whether it spilled (P.2.4)."""
from dbtest import joinmodel as J
from dbtest.assertions import rows_equal
from dbtest.heapmodel import expect

MODES = ("nested", "block", "index", "hash", "auto")


def _setup(ctx, flags, sizes, indexes):
    rng = ctx.rng
    db = ctx.new_db(flags)
    tables = [J.make_table(rng, "t%d" % (i + 1), n) for i, n in enumerate(sizes)]
    for t in tables:
        t.load(db)
    if indexes:
        for t in tables:
            for name, cols, how in [("a", "a", ""), ("r", "r", ""), ("ab", "a, b", ""), ("s", "s", " USING HASH"), ("b", "b", " USING HASH")]:
                if rng.random() < .6:
                    r = db.send("CREATE INDEX %s_%s ON %s (%s)%s" % (t.name, name, t.name, cols, how))
                    expect(r.ok, "create index", "OK", r.text())
    return db, tables, rng


def _check(db, q, tag, modes=MODES):
    want = q.result()
    sql = q.sql()
    for mode in modes:
        expect(db.send(".set join " + mode).ok, ".set join " + mode)
        r = db.send(sql, timeout=60)
        expect(r.status == "OK %d rows" % len(want), "%s status of %r under .set join %s" % (tag, sql, mode),
               "OK %d rows" % len(want), r.status)
        got = r.cells()
        if not rows_equal(want, got, rowsort=True):
            expect(False, "%s rows of %r under .set join %s" % (tag, sql, mode), sorted(want, key=str)[:5], sorted(got, key=str)[:5])


def _pick(rng, tables, cap=1500):
    """A random query whose answer has at most `cap` rows (the cost of the test is mostly reading answers back)."""
    while True:
        q = J.random_query(rng, tables)
        try:
            q.result(cap)
        except J.TooBig:
            continue
        return q


def _battery(ctx, flags, sizes, n, indexes, modes=MODES):
    db, tables, rng = _setup(ctx, flags, sizes, indexes)
    for i in range(n):
        q = _pick(rng, tables)
        _check(db, q, "[query %d, seed %d]" % (i, ctx.seed), modes)
    # aggregates and ORDER BY above a join (chapter 16's operators receive the rows of the join)
    for i in range(n // 3):
        q = _pick(rng, tables)
        rv = q.items[0][1]
        cols = [J.Ref(rv, "a"), J.Ref(q.items[-1][1], "b")]
        base = J.Query(q.items, q.where, cols)
        rows = base.result()
        groups = {}
        for a, b in rows:
            g = groups.setdefault(a, [0, 0, 0])
            g[0] += 1
            if b is not None:
                g[1] += 1
                g[2] += int(b)
        sql = "SELECT %s, count(*), count(%s), sum(%s) FROM %s%s GROUP BY %s" % (
            cols[0].sql(), cols[1].sql(), cols[1].sql(), q.from_sql(),
            (" WHERE " + " AND ".join(c.sql() for c in q.where)) if q.where else "", cols[0].sql())
        want = [[a, str(c), str(cn), None if cn == 0 else str(s)] for a, (c, cn, s) in groups.items()]
        for mode in modes:
            expect(db.send(".set join " + mode).ok, "set")
            r = db.send(sql, timeout=60)
            expect(r.status == "OK %d rows" % len(want), "[group %d, seed %d] %r under %s" % (i, ctx.seed, sql, mode), "OK %d rows" % len(want), r.status)
            if not rows_equal(want, r.cells(), rowsort=True):
                expect(False, "[group %d, seed %d] rows of %r under %s" % (i, ctx.seed, sql, mode), want[:4], r.cells()[:4])
        cnt = "SELECT count(*) FROM %s%s" % (q.from_sql(), (" WHERE " + " AND ".join(c.sql() for c in q.where)) if q.where else "")
        for mode in modes:
            expect(db.send(".set join " + mode).ok, "set")
            r = db.send(cnt, timeout=60)
            expect(r.rows == ["| %d" % len(rows)], "[count %d, seed %d] %r under %s" % (i, ctx.seed, cnt, mode), len(rows), r.rows)
        lim = "SELECT %s, %s FROM %s%s ORDER BY %s, %s LIMIT 7" % (cols[0].sql(), cols[1].sql(), q.from_sql(),
                                                                    (" WHERE " + " AND ".join(c.sql() for c in q.where)) if q.where else "",
                                                                    cols[0].sql(), cols[1].sql())
        keyf = lambda r: [(0, 0) if c is None else (1, int(c)) for c in r]
        top = sorted(rows, key=keyf)[:7]
        for mode in ("hash", "block"):
            expect(db.send(".set join " + mode).ok, "set")
            r = db.send(lim, timeout=60)
            expect(rows_equal(top, r.cells()), "[order %d, seed %d] %r under %s" % (i, ctx.seed, lim, mode), top, r.cells())
    return db


def test_random_joins_without_indexes(ctx):
    """40 random join queries over three tables of 30 to 60 rows, 5 modes each, no index but the primary keys."""
    _battery(ctx, [], (30, 45, 60), 40, indexes=False)


def test_random_joins_with_indexes(ctx):
    """The same with random B+tree, composite and hash indexes on the join columns, so `.set join index` really probes."""
    _battery(ctx, [], (30, 45, 60), 40, indexes=True)


def test_random_joins_with_tiny_budgets(ctx):
    """--work-mem 3 --page-size 1024: a 1 KiB block and a 3 KiB hash budget against tables of 70 to 110 rows (about 40 bytes of
    payload each), so block nested loops run many blocks (the nested loop, which only differs in cost from the block join, is left out: it is slow at this scale) and hash joins write and re-read partitions."""
    db = _battery(ctx, ["--work-mem", "3", "--page-size", "1024", "--pool-size", "8"], (70, 90, 110), 24, indexes=True, modes=("block", "index", "hash", "auto"))
    # the battery's tables may stay under twice the budget, where spilling is optional (P.6.2); this build side is well over it:
    # 400 rows of 26 bytes of payload (INTEGERs of at least 2^50 and 10-byte TEXT) against 2W = 6 KiB, so P.6.2 promises
    # at least ceil(10400 / 1024) - 2 * 3 = 5 temp pages
    base = 1 << 50
    expect(db.send("CREATE TABLE big (id INTEGER, k INTEGER, v TEXT)").ok, "create big")
    for lo in range(0, 400, 100):
        r = db.send("INSERT INTO big VALUES " + ", ".join("(%d, %d, 'vvvvvvvvvv')" % (base + i, base + i % 8) for i in range(lo, lo + 100)))
        expect(r.status == "OK 100", "load big", "OK 100", r.status)
    expect(db.send(".set join hash").ok, "set")
    expect(db.send(".stats reset").ok, "reset")
    r = db.send("SELECT count(*) FROM t1 JOIN big ON t1.a = big.k", timeout=60)
    expect(r.rows == ["| 0"], "no key of t1 is 2^50 or more", ["| 0"], r.rows)
    st = db.stats()
    expect(st["temp_pages_written"] >= 5, "a hash join with a build side over twice its budget partitions", ">= 5", st["temp_pages_written"])
