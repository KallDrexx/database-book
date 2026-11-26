"""Chapter 15: the cost of running SQL (Performance 6, Project P.9): LIMIT stops the scan, a scan reads each page once,
refused statements cost nothing, INSERT pays for its indexes like `.insert` does."""
from dbtest.heapmodel import expect

BIG_ROWS = 100_000
PAD = "p" * 24


def _load(db, table, rows, make, batch=1000):
    """Insert `rows` rows built by make(i) -> 'values' text with multi-row INSERT statements, pipelined."""
    for lo in range(0, rows, batch):
        hi = min(rows, lo + batch)
        r = db.send("INSERT INTO %s VALUES %s" % (table, ", ".join(make(i) for i in range(lo, hi))), timeout=60)
        expect(r.status == "OK %d" % (hi - lo), "bulk INSERT of %d rows" % (hi - lo), "OK %d" % (hi - lo), r.status)


def _cold(db, sql):
    """Run one statement with an empty pool and zeroed counters; return (response, stats)."""
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    r = db.send(sql, timeout=60)
    return r, db.stats()


def _warm_catalog(db, table):
    expect(db.send("SELECT * FROM %s LIMIT 0" % table).ok, "warm the catalog")


def test_limit_stops_the_scan_early(ctx):
    """Performance 2 and P.9: `SELECT ... LIMIT k OFFSET m` on a 100,000-row table reads about (m + k) / r pages, not the
    table; a WHERE that matches early stops early too; LIMIT 0 reads no table page; a full scan reads each page once."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE big (id INTEGER, grp INTEGER, pad TEXT)").ok, "create")
    _load(db, "big", BIG_ROWS, lambda i: "(%d, %d, '%s')" % (i, i % 10, PAD))
    expect(db.send(".pool flush").ok, "flush")
    pages = int(db.send(".page count").detail)
    expect(pages > 500, "the table should span more than five hundred pages", "> 500", pages)
    db.restart()
    _warm_catalog(db, "big")
    # r of Performance 2: rows per heap page. Take the smaller of a generous layout bound (56 bytes per row and slot) and
    # what this database achieved (the file's pages include the catalog, so BIG_ROWS / pages underestimates r).
    r_min = min((4096 - 64) // (4 + 4 + 4 + len(PAD) + 8 + 12), BIG_ROWS // pages)

    def reads(sql, expect_status):
        r, st = _cold(db, sql)
        expect(r.status == expect_status, "answer of %r" % sql, expect_status, r.status)
        expect(st["disk_writes"] == 0 and st["dirty_writes"] == 0, "a SELECT writes no page", 0, st)
        return st["disk_reads"], r

    n, r = reads("SELECT * FROM big LIMIT 10", "OK 10 rows")
    bound = -(-10 // r_min) + 6
    expect(1 <= n <= bound, "LIMIT 10 reads about one heap page", "<= %d reads (table: %d pages)" % (bound, pages), n)
    expect(n * 100 < pages, "LIMIT 10 reads under 1%% of the table's %d pages" % pages, "< %d" % (pages // 100), n)
    n, _ = reads("SELECT id, pad FROM big WHERE grp = 3 LIMIT 5", "OK 5 rows")
    expect(n <= -(-60 // r_min) + 6, "a WHERE that matches every tenth row finds 5 rows within the first page or two", "<= %d" % (-(-60 // r_min) + 6), n)
    off = 20_000
    n, _ = reads("SELECT id FROM big LIMIT 10 OFFSET %d" % off, "OK 10 rows")
    bound = -(-(off + 10) // r_min) + 6
    expect(n <= bound, "OFFSET %d skips about %d pages' worth of rows and then stops" % (off, off // r_min), "<= %d" % bound, n)
    expect(n < pages // 2, "OFFSET 20000 is well short of a full scan", "< %d" % (pages // 2), n)
    n, _ = reads("SELECT id FROM big LIMIT 0", "OK 0 rows")
    expect(n <= 2, "LIMIT 0 needs no table page (it may read the table's directory)", "<= 2", n)
    n, _ = reads("SELECT id FROM big WHERE grp = 99999", "OK 0 rows")
    expect(n <= pages, "a full scan reads each page at most once", "<= %d" % pages, n)
    expect(n >= pages * 0.9, "a scan that finds nothing must have read the whole table", ">= %d" % (pages * 0.9), n)
    n, _ = reads("SELECT id FROM big WHERE grp = 99999 LIMIT 1", "OK 0 rows")
    expect(n >= pages * 0.9, "LIMIT cannot stop a scan that never finds a row", ">= %d" % (pages * 0.9), n)
    n, _ = reads("SELECT id FROM big WHERE id = 99999", "OK 1 rows")
    expect(n >= pages * 0.9, "no index and no ORDER BY: the row is found by reading the table (id = 99999 is on the last page)", ">= %d" % (pages * 0.9), n)
    n, _ = reads("SELECT id FROM big WHERE id = 3", "OK 1 rows")
    expect(n <= pages, "a scan never reads a page twice", "<= %d" % pages, n)


def test_a_where_on_an_indexed_column_reads_each_page_at_most_once(ctx):
    """P.9: a SELECT on the primary key column finds its row and reads no page twice. Chapter 15 requires only a SeqScan
    (choosing the index is chapter 18), so the bound is the table's pages; an optional IndexScan also passes."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE k (id INTEGER PRIMARY KEY, pad TEXT)").ok, "create")
    _load(db, "k", 20_000, lambda i: "(%d, '%s')" % (i, PAD))
    expect(db.send(".pool flush").ok, "flush")
    pages = int(db.send(".page count").detail)
    db.restart()
    _warm_catalog(db, "k")
    r, st = _cold(db, "SELECT pad FROM k WHERE id = 19999")
    expect(r.status == "OK 1 rows", "the SELECT finds the row", "OK 1 rows", r.status)
    expect(st["disk_writes"] == 0, "a SELECT writes no page", 0, st["disk_writes"])
    expect(st["disk_reads"] <= pages, "and never reads a page twice", "<= %d" % pages, st["disk_reads"])


def test_statements_that_fail_before_running_cost_nothing(ctx):
    """P.8.2 and P.9: syntax, name and type errors read and write no page once the catalog is loaded; every counter stays 0."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, s TEXT)").ok, "create")
    _load(db, "t", 3000, lambda i: "(%d, %d, 'row %d')" % (i, i % 7, i))
    _warm_catalog(db, "t")
    expect(db.send(".pool clear").ok, "clear")
    expect(db.send(".stats reset").ok, "reset")
    bad = ["select", "select a from", "selec a from t", "select nope from t", "select a from nope", "select a + s from t",
           "select a from t where a", "insert into t values (1)", "insert into t values (1, 'x', 'y')", "update t set nope = 1",
           "update t set a = 'x'", "delete from nope", "create table t (a integer)", "create index i on t (nope)", "drop table nope",
           "insert into t (id, id) values (1, 2)", "select a from t limit 9223372036854775808", "hello world"]
    for _ in range(10):
        for sql in bad:
            r = db.send(sql)
            expect(r.kind == "ERR" and not r.rows, "%r should fail" % sql, "ERR", r.text())
    st = db.stats()
    expect(all(v == 0 for v in st.values()), "180 refused statements must touch no page", "every counter 0", st)


def test_a_statement_that_fails_while_running_writes_nothing(ctx):
    """Concepts 5: INSERT, UPDATE and DELETE evaluate and check everything before they change a page. A failure in the last
    row, found after reading the whole table, leaves no dirty page behind: the next `.pool flush` has nothing to write."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, s TEXT NOT NULL)").ok, "create")
    _load(db, "t", 5000, lambda i: "(%d, %d, 'row %d')" % (i, i + 1, i))
    expect(db.send(".pool flush").ok, "flush")
    failing = ["UPDATE t SET a = 1000 / (4999 - id)", "UPDATE t SET s = NULL WHERE id = 4999", "UPDATE t SET id = 7 WHERE id = 4999",
               "DELETE FROM t WHERE 1000 / (4999 - id) > 0", "INSERT INTO t VALUES (6000, 1, 'a'), (6001, 1, NULL)",
               "INSERT INTO t VALUES (6000, 1, 'a'), (6001, 1 / 0, 'b')", "INSERT INTO t VALUES (6000, 1, 'a'), (6000, 1, 'b')",
               "INSERT INTO t VALUES (6000, 1, 'a'), (5, 1, 'b')"]
    for sql in failing:
        r = db.send(sql, timeout=30)
        expect(r.kind == "ERR" and not r.rows, "%r should fail" % sql, "ERR", r.text())
        r = db.send(".pool flush")
        expect(r.status == "OK 0", "%r must leave no dirty page behind" % sql, "OK 0", r.status)
    expect(db.send("SELECT id FROM t WHERE id > 4990").status == "OK 9 rows", "the table is intact", "OK 9 rows")


def test_insert_pays_for_each_index_like_dot_insert(ctx):
    """P.9: a multi-row INSERT costs, per row, what `.insert` costs (chapter 10): at most 2 + sum(height_j + 1) reads cold,
    and about 2 + 1.5 i page writes after the flush, for i indexes."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE w (id INTEGER PRIMARY KEY, g INTEGER, pad TEXT)").ok, "create")
    expect(db.send("CREATE INDEX w_g ON w (g)").ok, "index")
    _load(db, "w", 30_000, lambda i: "(%d, %d, '%s')" % (i * 2, i % 500, PAD))
    expect(db.send(".pool flush").ok, "flush")
    db.restart()
    _warm_catalog(db, "w")
    heights = [int(db.send(".index stats %s" % ix).rows[0].split("=")[1]) for ix in ("w_pk", "w_g")]
    n = 200
    r, st = _cold(db, "INSERT INTO w VALUES " + ", ".join("(%d, %d, '%s')" % (i * 2 + 1, i % 500, PAD) for i in range(0, n * 100, 100)))
    expect(r.status == "OK %d" % n, "insert", "OK %d" % n, r.text())
    bound = n * (2 + sum(h + 1 for h in heights))
    expect(st["disk_reads"] <= bound, "reads of a 200-row INSERT with 2 indexes (heights %s)" % heights, "<= %d" % bound, st["disk_reads"])
    expect(db.send(".stats reset").ok, "reset")
    expect(db.send(".pool flush").ok, "flush")
    writes = db.stats()["disk_writes"]
    expect(writes <= n * (2 + 1.5 * 2), "pages written for 200 rows and 2 indexes", "<= %d" % (n * 5), writes)
