"""Chapter 16 against a model: random ORDER BY / LIMIT, DISTINCT and GROUP BY / HAVING / aggregate queries over a table of
NULL-rich data, checked against dbtest/aggmodel.py. The same battery runs with the default memory budget and with budgets
so small that every sort and every hash table spills (--work-mem 3 on 1 KiB and 2 KiB pages), and the aggregate queries run
with `.set agg hash`, `sort` and `auto`: the answer must not depend on the algorithm or on whether it spilled."""
from dbtest import aggmodel as A
from dbtest.heapmodel import expect

ROWS = 800


def _setup(ctx, flags):
    rng = ctx.rng
    db = ctx.new_db(flags)
    expect(db.send(A.CREATE).ok, "create")
    rows = A.make_rows(rng, ROWS)
    A.load(db, rows)
    r = db.send("SELECT id FROM t")
    expect(r.ok and len(r.rows) == ROWS, "scan", ROWS, r.status)
    return db, rows, [int(c[0]) for c in r.cells()], rng


def _battery(ctx, flags, n_order=70, n_distinct=40, n_agg=45, must_spill=False):
    db, rows, scan_ids, rng = _setup(ctx, flags)
    if must_spill:       # about 32 bytes of payload per row, 25 KB in all: more than twice the budget
        r = db.send(".stats reset")
        r = db.send("SELECT id, a, b, r, s FROM t ORDER BY s, id")
        expect(r.status == "OK %d rows" % ROWS, "sort", ROWS, r.status)
        expect(db.stats()["temp_pages_written"] > 0, "25 KB of payload must spill under this budget", "> 0", db.stats())
    spilled = 0
    for i in range(n_order):
        sql, out = A.order_query(rng, rows, scan_ids)
        A.check_model(db, sql, out, True, "[order %d, seed %d] " % (i, ctx.seed))
    for i in range(n_distinct):
        sql, out, exact = A.distinct_query(rng, rows)
        A.check_model(db, sql, out, exact, "[distinct %d, seed %d] " % (i, ctx.seed))
    for i in range(n_agg):
        sql, out, exact = A.agg_query(rng, rows)
        for mode in ("auto", "hash", "sort"):
            expect(db.send(".set agg " + mode).ok, ".set agg " + mode)
            A.check_model(db, sql, out, exact, "[agg %d, mode %s, seed %d] " % (i, mode, ctx.seed))
    expect(db.send(".set agg auto").ok, "reset")
    return db


def test_random_queries_default_memory(ctx):
    """70 ORDER BY (with LIMIT/OFFSET), 40 DISTINCT and 45 GROUP BY queries (each in three modes) match the model."""
    _battery(ctx, [])


def test_random_queries_spilling_2k_pages(ctx):
    """The same with --work-mem 3 --page-size 2048: a 6 KiB budget that 800 rows overflow, so sorts write runs and hash tables
    partition."""
    _battery(ctx, ["--work-mem", "3", "--page-size", "2048"], must_spill=True)


def test_random_queries_spilling_1k_pages(ctx):
    """And with --page-size 1024 --work-mem 3 (a 3 KiB budget: many runs, several merge passes)."""
    _battery(ctx, ["--page-size", "1024", "--work-mem", "3"], 50, 30, 30, must_spill=True)
