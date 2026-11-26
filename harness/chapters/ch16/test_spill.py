"""Chapter 16, Performance and Project P.7 to P.9: memory budgets and temp pages.

`temp_pages_written` is checked against bounds derived from the formulas of the chapter (all in units of pages):
  payload   a row's payload is 8 bytes per INTEGER or REAL, 1 per BOOLEAN, its UTF-8 length per TEXT, 0 per NULL;
  M         the budget, work_mem * page_size bytes of payload;
  sort      N = ceil(total payload / P) pages; R = ceil(N / B) runs; m = ceil(log_{B-1} R) merge passes;
            temp pages written = N * m (the final pass goes to the client).
The harness allows the encoding of your temp file to be up to twice the payload, runs up to 1/(B-2) shorter than B pages,
and a fan-in of B - 2, so any reasonable design stays inside. The lower bounds (P.10) need an encoding at least as large as
the payload, so every INTEGER of `big` is at least BASE = 2^50, which a zigzag varint (chapter 2) also stores in 8 bytes.
"""
import math
import os

from dbtest.heapmodel import expect

PAGE = 4096
N = 41000            # rows of `big`; the sort row (id, k, pad) has a payload of 8 + 8 + 24 = 40 bytes: 1.64 MB = 400 pages
PAD = 24
INFLATE = 2.0        # a temp record may be up to twice its payload
MUL = 7919           # k - BASE = i * MUL mod N is a permutation of 0..N-1 (7919 is prime and does not divide N)
BASE = 1 << 50       # added to id, k and g; a group's sum(k) of 4,100 rows still fits in 64 bits


def pad(i):
    return "%024d" % i


def load_big(db, n=N, batch=1000):
    expect(db.send("CREATE TABLE big (id INTEGER, k INTEGER, g INTEGER, pad TEXT)").ok, "create")
    for lo in range(0, n, batch):
        hi = min(n, lo + batch)
        sql = "INSERT INTO big VALUES " + ", ".join("(%d, %d, %d, '%s')" % (BASE + i, BASE + i * MUL % n, BASE + i % 10, pad(i)) for i in range(lo, hi))
        r = db.send(sql, timeout=60)
        expect(r.status == "OK %d" % (hi - lo), "bulk INSERT", "OK %d" % (hi - lo), r.status)
    expect(db.send(".pool flush").ok, "flush")


def sort_bound(n_pages, B):
    """The most temp pages a sort of n_pages pages of payload may write with a budget of B pages."""
    n = math.ceil(INFLATE * n_pages)
    fan = max(2, B - 2)
    runs = math.ceil(n / max(1, B - 2))
    passes = 1 if runs <= 1 else max(1, math.ceil(math.log(runs) / math.log(fan) - 1e-9))
    return n * passes + runs + 2


def spill_bound(in_pages, state_pages, B):
    """Hash aggregation or DISTINCT: input pages (of the rows that reach the table) and state pages of all groups."""
    fan = max(2, B - 2)
    levels = max(1, math.ceil(math.log(max(1.0, state_pages / B)) / math.log(fan) - 1e-9))
    return math.ceil(INFLATE * in_pages) * levels + fan * levels * 2 + 4


def cold(db, sql, timeout=120):
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    r = db.send(sql, timeout=timeout)
    return r, db.stats()


def tmp_files(db):
    d = os.path.join(db.data_dir, "tmp")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def warm(db):
    expect(db.send("SELECT id FROM big LIMIT 0").ok, "warm the catalog")


def table_pages(db):
    r, st = cold(db, "SELECT id FROM big WHERE id < 0")
    expect(r.status == "OK 0 rows", "baseline scan", "OK 0 rows", r.status)
    return st["disk_reads"]


def pages_of(rows, payload_per_row):
    return math.ceil(rows * payload_per_row / PAGE)


def test_sort_of_fifty_times_the_budget(ctx):
    """ORDER BY on a table 50 times larger than --work-mem 8 is correct, reads the table once, never writes the data file,
    spills within the pass-count bound, and leaves DATA_DIR/tmp empty."""
    db = ctx.new_db(["--work-mem", "8"])
    load_big(db)
    db.restart()
    warm(db)
    pages = table_pages(db)
    n_pages = pages_of(N, 8 + 8 + PAD)
    expect(n_pages == 401 or n_pages == 400, "the sort row is 40 bytes of payload per row", 400, n_pages)
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k")
    expect(r.status == "OK %d rows" % N, "all rows are returned", "OK %d rows" % N, r.status)
    ids = sorted(range(N), key=lambda i: i * MUL % N)
    want = ["| %d|%d|%s" % (BASE + i, BASE + i * MUL % N, pad(i)) for i in ids]
    if r.rows != want:
        bad = next(j for j, (a, b) in enumerate(zip(r.rows, want)) if a != b)
        expect(False, "row %d of the sorted result is wrong" % bad, want[bad], r.rows[bad])
    expect(st["disk_reads"] <= pages, "the table is read once (a sort does not re-read its input)", "<= %d" % pages, st["disk_reads"])
    expect(st["disk_writes"] == 0 and st["dirty_writes"] == 0, "temp pages are not data-file writes", 0, st)
    t = st["temp_pages_written"]
    lo, hi = n_pages - 2 * 8, sort_bound(n_pages, 8)
    expect(t >= lo, "50x the budget cannot be sorted without writing the data to temp pages at least once", ">= %d" % lo, t)
    expect(t <= hi, "temp pages written by an external sort of %d pages with B = 8" % n_pages, "<= %d" % hi, t)
    expect(tmp_files(db) == [], "temp files are deleted when the statement ends", [], tmp_files(db))
    # DESC and a second sort of the same data: same bound, same cleanup
    r, st = cold(db, "SELECT id, k FROM big ORDER BY k DESC")
    expect(r.status == "OK %d rows" % N and r.rows[0] == "| %d|%d" % (BASE + ids[-1], BASE + N - 1), "descending", ids[-1], r.rows[:1])
    expect(st["temp_pages_written"] <= sort_bound(pages_of(N, 16), 8), "DESC sort within the bound", "", st["temp_pages_written"])
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))


def test_merge_passes_follow_the_formula(ctx):
    """With --work-mem 32 and data 5 times the budget a single merge pass suffices (even runs of half the budget leave fewer
    runs than the fan-in): the data is written to temp pages about once, not 'log N' times. With --work-mem 3 (fan-in 2) the
    same query needs many passes and stays within the bound."""
    n = 16400                                         # 40 bytes of payload per row: 656,000 bytes = 160 pages
    db = ctx.new_db(["--work-mem", "32"])
    load_big(db, n)
    db.restart(["--work-mem", "32"])
    warm(db)
    n_pages = pages_of(n, 40)
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k")
    expect(r.status == "OK %d rows" % n, "rows", n, r.status)
    t = st["temp_pages_written"]
    lo, hi = n_pages - 2 * 32, sort_bound(n_pages, 32)
    expect(lo <= t <= hi, "5x the budget, fan-in at least 30: one merge pass, the data is written once", "%d..%d" % (lo, hi), t)
    db.restart(["--work-mem", "3"])
    warm(db)
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k")
    expect(r.status == "OK %d rows" % n, "rows with work-mem 3", n, r.status)
    t3 = st["temp_pages_written"]
    expect(t3 <= sort_bound(n_pages, 3), "work-mem 3 (two-way merges)", "<= %d" % sort_bound(n_pages, 3), t3)
    expect(t3 >= 2 * t, "a budget of 3 pages needs more merge passes than a budget of 16", ">= %d" % (2 * t), t3)
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))


def test_top_n_does_not_spill(ctx):
    """ORDER BY ... LIMIT keeps only the rows it may return: a bounded heap, so no temp page when LIMIT + OFFSET rows fit in
    half the budget, whatever the size of the table. A LIMIT too big for the budget still gives the right answer."""
    db = ctx.new_db(["--work-mem", "8"])
    load_big(db)
    db.restart(["--work-mem", "8"])
    warm(db)
    pages = table_pages(db)
    inv = {i * MUL % N: i for i in range(N)}
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k DESC LIMIT 10 OFFSET 5")
    want = ["| %d|%d|%s" % (BASE + inv[k], BASE + k, pad(inv[k])) for k in range(N - 6, N - 16, -1)]
    expect(r.rows == want and r.status == "OK 10 rows", "rows 6 to 15 of the descending order", want[:2], r.rows[:2])
    expect(st["temp_pages_written"] == 0, "top-10 of 41,000 rows needs no temp page", 0, st["temp_pages_written"])
    expect(st["disk_reads"] <= pages and st["disk_writes"] == 0, "one scan, no data-file write", "<= %d" % pages, st)
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k LIMIT 300")      # 300 rows * 40 bytes = 12,000 <= M / 2
    expect(r.status == "OK 300 rows" and r.rows[0] == "| %d|%d|%s" % (BASE + inv[0], BASE, pad(inv[0])), "first of 300", "OK 300 rows", r.status)
    expect(st["temp_pages_written"] == 0, "a heap of 300 rows (12,000 bytes) fits in half of 8 pages", 0, st["temp_pages_written"])
    r, st = cold(db, "SELECT id, k, pad FROM big ORDER BY k LIMIT 5000 OFFSET 7")
    want = ["| %d|%d|%s" % (BASE + inv[k], BASE + k, pad(inv[k])) for k in range(7, 5007)]
    expect(r.status == "OK 5000 rows" and r.rows == want, "a LIMIT whose rows exceed the budget is still correct", want[:2], r.rows[:2])
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))
    r, st = cold(db, "SELECT id FROM big ORDER BY k LIMIT 0")
    expect(r.status == "OK 0 rows" and st["disk_reads"] <= 2, "LIMIT 0 reads no table page", "<= 2", st["disk_reads"])


def test_a_sort_that_fits_never_spills(ctx):
    """With the default budget (--work-mem 64, 256 KiB of payload) 3,000 rows of 40 bytes (120,000 bytes, under half) are sorted
    and aggregated without a temp page, and ORDER BY on a table of 3,000 rows needs one scan."""
    db = ctx.new_db([])
    load_big(db, 3000)
    db.restart([])
    warm(db)
    pages = table_pages(db)
    for sql, rows in [("SELECT id, k, pad FROM big ORDER BY k", 3000), ("SELECT DISTINCT k FROM big ORDER BY k DESC", 3000),
                      ("SELECT id, count(*), sum(k) FROM big GROUP BY id", 3000), ("SELECT g, count(*) FROM big GROUP BY g ORDER BY g", 10)]:
        for mode in ("hash", "sort"):
            expect(db.send(".set agg " + mode).ok, "set")
            r, st = cold(db, sql)
            expect(r.status == "OK %d rows" % rows, "%s [%s]" % (sql, mode), "OK %d rows" % rows, r.status)
            if mode == "hash" or "GROUP BY" not in sql:
                expect(st["temp_pages_written"] == 0, "%s [%s] fits in memory" % (sql, mode), 0, st["temp_pages_written"])
            expect(st["disk_reads"] <= pages and st["disk_writes"] == 0, "%s [%s]: one scan" % (sql, mode), "<= %d" % pages, st)


def test_hash_aggregation_memory_follows_the_groups(ctx):
    """Hash aggregation needs memory for its groups, not its input: 10 groups over 41,000 rows write no temp page at
    --work-mem 8, while 41,000 groups spill (hybrid partitioning) within the bound. Sort aggregation sorts all its input,
    so it spills in both cases."""
    db = ctx.new_db(["--work-mem", "8"])
    load_big(db)
    db.restart(["--work-mem", "8"])
    warm(db)
    pages = table_pages(db)
    expect(db.send(".set agg hash").ok, "set")
    r, st = cold(db, "SELECT g, count(*), sum(k), min(id), max(id) FROM big GROUP BY g")
    want = sorted("| %d|%d|%d|%d|%d" % (BASE + g, N // 10, sum(BASE + i * MUL % N for i in range(g, N, 10)), BASE + g, BASE + N - 10 + g)
                  for g in range(10))
    expect(sorted(r.rows) == want and r.status == "OK 10 rows", "10 groups", want[:2], sorted(r.rows)[:2])
    expect(st["temp_pages_written"] == 0, "10 groups fit in memory, whatever the size of the input", 0, st["temp_pages_written"])
    expect(st["disk_reads"] <= pages and st["disk_writes"] == 0, "one scan", "<= %d" % pages, st)
    r, st = cold(db, "SELECT id, count(*), sum(k) FROM big GROUP BY id")
    want = sorted("| %d|1|%d" % (BASE + i, BASE + i * MUL % N) for i in range(N))
    expect(r.status == "OK %d rows" % N and sorted(r.rows) == want, "41,000 groups of one row each", want[:2], sorted(r.rows)[:2])
    t = st["temp_pages_written"]
    in_pages, state_pages = pages_of(N, 16), pages_of(N, 8 + 16)
    expect(t >= 0.5 * in_pages, "groups of 41,000 x 24 bytes do not fit in 32 KiB: most rows must have been partitioned", ">= %d" % (0.5 * in_pages), t)
    expect(t <= spill_bound(in_pages, state_pages, 8), "partitions written (input %d pages, state %d pages)" % (in_pages, state_pages),
           "<= %d" % spill_bound(in_pages, state_pages, 8), t)
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))
    expect(db.send(".set agg sort").ok, "set")
    r, st = cold(db, "SELECT g, count(*), sum(k) FROM big GROUP BY g")
    expect(r.status == "OK 10 rows", "sort aggregate, 10 groups", "OK 10 rows", r.status)
    expect(sorted(r.rows) == sorted("| %d|%d|%d" % (BASE + g, N // 10, sum(BASE + i * MUL % N for i in range(g, N, 10))) for g in range(10)),
           "sort aggregate, sums", "", r.rows[:2])
    t = st["temp_pages_written"]
    in_pages = pages_of(N, 16)
    lo, hi = in_pages - 2 * 8, sort_bound(in_pages, 8)
    expect(lo <= t <= hi, "sort aggregation sorts the whole input even for 10 groups", "%d..%d" % (lo, hi), t)
    r, st = cold(db, "SELECT id, count(*), sum(k) FROM big GROUP BY id")
    expect(r.status == "OK %d rows" % N and sorted(r.rows) == want, "sort aggregate, 41,000 groups", want[:2], sorted(r.rows)[:2])
    expect(st["temp_pages_written"] <= sort_bound(in_pages, 8), "sort aggregate within the sort bound", "<= %d" % sort_bound(in_pages, 8), st["temp_pages_written"])
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))


def test_distinct_streams_and_spills(ctx):
    """DISTINCT without ORDER BY returns each row the first time it is seen, so LIMIT stops the scan early; ten distinct values
    need no temp page; 41,000 distinct values at --work-mem 8 spill and are still exact."""
    db = ctx.new_db(["--work-mem", "8"])
    load_big(db)
    db.restart(["--work-mem", "8"])
    warm(db)
    pages = table_pages(db)
    r, st = cold(db, "SELECT DISTINCT g FROM big LIMIT 3")
    expect(r.status == "OK 3 rows" and len(set(r.rows)) == 3, "three distinct values", "OK 3 rows", r.text())
    expect(st["disk_reads"] <= 7, "DISTINCT ... LIMIT 3 stops early: the first ten rows (one page) hold all ten values, so 1 + 6 reads",
           "<= 7", st["disk_reads"])
    r, st = cold(db, "SELECT DISTINCT g FROM big")
    expect(sorted(r.rows) == sorted("| %d" % (BASE + g) for g in range(10)) and r.status == "OK 10 rows", "ten values", "OK 10 rows", r.status)
    expect(st["temp_pages_written"] == 0 and st["disk_reads"] <= pages, "no spill, one scan", "<= %d" % pages, st)
    r, st = cold(db, "SELECT DISTINCT g FROM big ORDER BY g LIMIT 3")
    want = ["| %d" % (BASE + g) for g in range(3)]
    expect(r.rows == want, "the three smallest", want, r.rows)
    expect(st["disk_reads"] >= 0.9 * pages, "ORDER BY is blocking: the whole table is read before the first row", ">= %d" % (0.9 * pages), st["disk_reads"])
    r, st = cold(db, "SELECT DISTINCT k FROM big")
    expect(r.status == "OK %d rows" % N and sorted(r.rows) == sorted("| %d" % (BASE + k) for k in range(N)), "41,000 distinct values", "OK %d rows" % N, r.status)
    in_pages, state_pages = pages_of(N, 8), pages_of(N, 8)
    t = st["temp_pages_written"]
    expect(t >= 0.5 * in_pages, "the distinct set (328 KB) does not fit in 32 KiB", ">= %d" % (0.5 * in_pages), t)
    expect(t <= spill_bound(in_pages, state_pages, 8), "partitions written", "<= %d" % spill_bound(in_pages, state_pages, 8), t)
    expect(tmp_files(db) == [], "temp files are deleted", [], tmp_files(db))


def test_temp_files_do_not_outlive_their_statement(ctx):
    """P.8: DATA_DIR/tmp is empty after every statement, including one that fails in the middle of a sort, and a file left by an
    earlier run (a crash) is deleted at startup."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024"])
    expect(db.send("CREATE TABLE t (id INTEGER, v INTEGER, s TEXT)").ok, "create")
    rows = ", ".join("(%d, %d, 'row number %d')" % (i, (i * 37) % 1000, i) for i in range(3000))
    expect(db.send("INSERT INTO t VALUES " + rows).status == "OK 3000", "insert")
    for sql in ["SELECT id, s FROM t ORDER BY v, id", "SELECT DISTINCT s, v FROM t", "SELECT s, count(*) FROM t GROUP BY s"]:
        for mode in ("hash", "sort"):
            expect(db.send(".set agg " + mode).ok, "set")
            r = db.send(sql)
            expect(r.ok, "%s [%s]" % (sql, mode), "OK", r.status)
            expect(tmp_files(db) == [], "after %r [%s]" % (sql, mode), [], tmp_files(db))
    st = db.stats()
    expect(st["temp_pages_written"] > 0, "these queries spill at 3 KiB", "> 0", st)
    # an error found late: id 2999 divides by zero after thousands of rows went into runs
    r = db.send("SELECT id FROM t ORDER BY v, 10 / (2999 - id)")
    expect(r.kind == "ERR" and r.category == "type" and not r.rows, "division by zero in the last row", "ERR type", r.text())
    expect(tmp_files(db) == [], "after a failed sort", [], tmp_files(db))
    r = db.send("SELECT s, sum(10 / (2999 - id)) FROM t GROUP BY s")
    expect(r.kind == "ERR" and r.category == "type", "division by zero while aggregating", "ERR type", r.text())
    expect(tmp_files(db) == [], "after a failed aggregation", [], tmp_files(db))
    db.stop()
    d = os.path.join(db.data_dir, "tmp")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "left-by-a-crash"), "wb") as f:
        f.write(b"x" * 5000)
    db.start()
    expect(db.send("SELECT count(*) FROM t").status == "OK 1 rows", "still works")
    expect(tmp_files(db) == [], "stale temp files are removed at startup", [], tmp_files(db))
