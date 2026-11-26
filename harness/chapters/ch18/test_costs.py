"""Chapter 18, Performance and Project P.8: what the rewrites save, measured with `.stats` after `.pool clear` and `.stats reset`, with the
catalog warm, against the formulas of the chapter (all in pages):
  point lookup or search condition on an index   h + 1 + ceil(m / floor(c/2)) + m   (chapter 10's bound: a descent, the leaves that hold m
                                                  entries, one heap read per match), with c = floor((P - 32) / (k + 16)), k = key bytes + 8
  unique equality                                 at most h + 2
  a scan of the whole table                       at most `pages` (and about that many when the plan is a SeqScan)
  Empty                                           0
  hash index equality                             at most 2 + m (chapter 11)
  a hash join whose build side exceeds 2W spills; a filter pushed below the join shrinks the build side under W / 2 and nothing spills."""
import math

from dbtest.btreemodel import leaf_capacity
from dbtest.heapmodel import expect
from dbtest.indexmodel import RID_BUDGET

PAGE = 4096
INT_KEY = 9 + RID_BUDGET
PAD = "p" * 24


def load(db, table, rows, make, batch=1000):
    for lo in range(0, rows, batch):
        hi = min(rows, lo + batch)
        r = db.send("INSERT INTO %s VALUES %s" % (table, ", ".join(make(i) for i in range(lo, hi))), timeout=60)
        expect(r.status == "OK %d" % (hi - lo), "bulk INSERT into " + table, "OK %d" % (hi - lo), r.status)


def cold(db, sql, timeout=60):
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    r = db.send(sql, timeout=timeout)
    return r, db.stats()


def height(db, index):
    r = db.send(".index stats " + index)
    expect(r.ok, ".index stats " + index, "OK", r.text())
    return int(dict(c[0].split("=") for c in r.cells())["height"])


def bound(h, m, page_size=PAGE, k=INT_KEY):
    """chapter 10 / chapter 18 P.8: h + 1 + ceil(m / floor(c/2)) + m"""
    half = max(1, leaf_capacity(page_size, k) // 2)
    return h + 1 + -(-m // half) + m


def test_search_conditions_read_a_handful_of_pages(ctx):
    """P.8 on 100,000 rows: an equality on the primary key reads at most h + 2 pages (under 1% of the table); a range of m rows at most
    h + 1 + ceil(m / floor(c/2)) + m; an equality on a non-unique index the same bound; a LIMIT stops an index range early. A condition
    that is not a search condition (`id + 0 = k`) or the optimizer turned off reads about the whole table, which is the cost of
    chapter 15's plans: the chapter's rewrite is worth two orders of magnitude here."""
    n = 100_000
    db = ctx.new_db()
    expect(db.send("CREATE TABLE big (id INTEGER PRIMARY KEY, grp INTEGER, v INTEGER, pad TEXT)").ok, "create")
    expect(db.send("CREATE INDEX big_grp ON big (grp)").ok, "create index")
    load(db, "big", n, lambda i: "(%d, %d, %d, '%s')" % (i, i % 1000, i * 7, PAD))
    expect(db.send(".pool flush").ok, "flush")
    db.restart()
    for sql in ("SELECT id FROM big WHERE id = 0", "SELECT id FROM big WHERE grp = 0"):        # warm the catalog and open both indexes
        expect(db.send(sql).ok, "warm: " + sql)
    # the size of the table, measured as chapter 15's tests measure it: a scan that no index can serve
    r, st = cold(db, "SELECT id FROM big WHERE id + 0 < 0")
    pages = st["disk_reads"]
    expect(r.status == "OK 0 rows" and pages > 500, "the table should span over five hundred pages", "> 500", pages)
    h_pk, h_grp = height(db, "big_pk"), height(db, "big_grp")

    r, st = cold(db, "SELECT id, v FROM big WHERE id = 54321")
    expect(r.cells() == [["54321", str(54321 * 7)]], "answer", [["54321", "380247"]], r.cells())
    expect(st["disk_reads"] <= h_pk + 2, "a primary key lookup reads h + 2 pages (h = %d)" % h_pk, "<= %d" % (h_pk + 2), st["disk_reads"])
    expect(st["disk_reads"] * 100 < pages, "under 1%% of the table's %d pages" % pages, "< %d" % (pages // 100), st["disk_reads"])
    expect(st["disk_writes"] == 0, "a SELECT writes nothing", 0, st["disk_writes"])
    for sql in ["SELECT id FROM big WHERE 54321 = id", "SELECT id FROM big WHERE id = 54320 + 1", "SELECT id FROM big x WHERE x.id = 54321 AND v > 0"]:
        r, st = cold(db, sql)
        expect(r.status == "OK 1 rows" and st["disk_reads"] <= h_pk + 2, "%s reads at most h + 2" % sql, "<= %d" % (h_pk + 2), st["disk_reads"])
    r, st = cold(db, "SELECT id FROM big WHERE id = 100000")
    expect(r.status == "OK 0 rows" and st["disk_reads"] <= h_pk + 2, "an absent key costs no more", "<= %d" % (h_pk + 2), st["disk_reads"])

    # sargability: the same row, found three other ways
    for sql in ["SELECT id FROM big WHERE id + 0 = 54321", "SELECT id FROM big WHERE -id = -54321", "SELECT id FROM big WHERE id * 1 = 54321 AND v >= 0"]:
        r, st = cold(db, sql)
        expect(r.ok and st["disk_reads"] <= pages, "%s reads each page once at most" % sql, "<= %d" % pages, st["disk_reads"])
        expect(st["disk_reads"] * 2 >= pages, "%s is not a search condition: it reads the table" % sql, ">= %d" % (pages // 2), st["disk_reads"])
    expect(db.send(".set opt off").ok, "set")
    r, st = cold(db, "SELECT id FROM big WHERE id = 54321")
    expect(r.status == "OK 1 rows" and pages // 2 <= st["disk_reads"] <= pages, "optimizer off: the lookup is a full scan", "%d..%d" % (pages // 2, pages), st["disk_reads"])
    expect(db.send(".set opt on").ok, "set")

    # a range of 100 rows by primary key; the rows are consecutive in the heap, and the bound allows one heap read per row
    m = 100
    r, st = cold(db, "SELECT id FROM big WHERE id BETWEEN 40000 AND 40099")
    expect(r.status == "OK %d rows" % m, "answer", "OK 100 rows", r.status)
    hi = bound(h_pk, m)
    expect(st["disk_reads"] <= hi, "range of %d rows: h + 1 + ceil(m / floor(c/2)) + m" % m, "<= %d" % hi, st["disk_reads"])
    expect(st["disk_reads"] * 10 < pages, "far below a scan", "< %d" % (pages // 10), st["disk_reads"])
    r, st = cold(db, "SELECT id FROM big WHERE id >= 99950 AND id < 99990")
    expect(r.status == "OK 40 rows" and st["disk_reads"] <= bound(h_pk, 40), "two bounds on the same column are one range", "<= %d" % bound(h_pk, 40), st["disk_reads"])

    # a non-unique secondary index: grp = 17 matches 100 rows, each in a different part of the table
    r, st = cold(db, "SELECT id FROM big WHERE grp = 17")
    expect(r.status == "OK 100 rows", "answer", "OK 100 rows", r.status)
    hi = bound(h_grp, 100)
    expect(st["disk_reads"] <= hi, "equality on a non-unique index, m = 100", "<= %d" % hi, st["disk_reads"])
    r, st = cold(db, "SELECT id FROM big WHERE grp >= 17 AND grp < 19 AND v < 1000000")
    expect(r.ok and st["disk_reads"] <= bound(h_grp, 200), "a range on the secondary index with a residual filter", "<= %d" % bound(h_grp, 200), st["disk_reads"])

    # LIMIT stops an index range after the rows it needs: it does not pay for the whole range
    r, st = cold(db, "SELECT id FROM big WHERE id >= 1000 LIMIT 5")
    expect(r.status == "OK 5 rows", "answer", "OK 5 rows", r.status)
    expect(st["disk_reads"] <= h_pk + 1 + 5 + 2, "LIMIT 5 over an open range reads a descent and a few rows", "<= %d" % (h_pk + 8), st["disk_reads"])
    r, st = cold(db, "SELECT id FROM big WHERE grp >= 0 LIMIT 3")
    expect(r.status == "OK 3 rows" and st["disk_reads"] <= h_grp + 1 + 3 + 2, "LIMIT 3 over the whole secondary index", "<= %d" % (h_grp + 6), st["disk_reads"])

    # a range of every row is allowed to cost what the bound says (a lookup per row): the upper bound is all P.8 promises
    r, st = cold(db, "SELECT count(*) FROM big WHERE grp >= 0", timeout=120)
    expect(r.cells() == [[str(n)]], "answer", [[str(n)]], r.cells())
    expect(st["disk_reads"] <= bound(h_grp, n), "an unselective range stays within the bound", "<= %d" % bound(h_grp, n), st["disk_reads"])

    # UPDATE and DELETE find their rows the same way
    r, st = cold(db, "UPDATE big SET v = v + 1 WHERE id = 777")
    lim = (h_pk + 2) + 2 * (max(h_pk, h_grp) + 2) + 4
    expect(r.status == "OK 1" and st["disk_reads"] <= lim, "UPDATE by primary key", "<= %d" % lim, st["disk_reads"])
    expect(st["disk_reads"] * 20 < pages, "UPDATE by primary key reads under 5% of the table", "< %d" % (pages // 20), st["disk_reads"])
    r, st = cold(db, "DELETE FROM big WHERE id = 888")
    expect(r.status == "OK 1" and st["disk_reads"] <= lim, "DELETE by primary key", "<= %d" % lim, st["disk_reads"])
    r, st = cold(db, "UPDATE big SET v = 0 WHERE grp = 5 AND id >= 90000")
    expect(r.status == "OK 10" and st["disk_reads"] <= bound(h_grp, 100) + 10 * (h_pk + h_grp + 4), "UPDATE through the secondary index", "OK 10", (r.status, st["disk_reads"]))
    r, st = cold(db, "UPDATE big SET v = v + 1 WHERE 1 = 2")
    expect(r.status == "OK 0" and st["disk_reads"] == 0, "an UPDATE whose WHERE is never true reads no page", 0, st["disk_reads"])


def test_empty_and_constant_conditions_read_nothing(ctx):
    """P.3: a condition that is false for every row makes the source Empty, which reads no page whatever the table's size; a condition
    that is always true costs the scan alone. With the optimizer off the same statements scan the table."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER, pad TEXT)").ok, "create")
    load(db, "t", 6000, lambda i: "(%d, %d, '%s')" % (i, i % 10, PAD * 2))
    expect(db.send(".pool flush").ok, "flush")
    db.restart()
    expect(db.send("SELECT id FROM t LIMIT 0").ok, "warm")
    r, st = cold(db, "SELECT id + 0 FROM t WHERE x = 3 AND x = 3 AND id + 0 < 0")
    pages = st["disk_reads"]
    expect(pages > 50, "the table spans many pages", "> 50", pages)
    for sql, status in [("SELECT * FROM t WHERE 1 = 2", "OK 0 rows"), ("SELECT * FROM t WHERE false", "OK 0 rows"), ("SELECT * FROM t WHERE x = 3 AND 1 > 2", "OK 0 rows"),
                        ("SELECT * FROM t a JOIN t b ON a.id = b.id AND 2 < 1", "OK 0 rows"), ("SELECT count(*) FROM t WHERE NULL = NULL", "OK 1 rows"),
                        ("SELECT x, count(*) FROM t WHERE 1 = 2 GROUP BY x ORDER BY x", "OK 0 rows"), ("DELETE FROM t WHERE 1 = 2", "OK 0")]:
        r, st = cold(db, sql)
        expect(r.status == status and st["disk_reads"] == 0 and st["disk_writes"] == 0, "%s reads and writes no page" % sql, "0 reads", (r.status, st["disk_reads"], st["disk_writes"]))
    expect(db.send(".set opt off").ok, "set")
    r, st = cold(db, "SELECT * FROM t WHERE 1 = 2")
    expect(r.status == "OK 0 rows" and st["disk_reads"] >= pages // 2, "optimizer off: the false condition is tested on every row", ">= %d" % (pages // 2), st["disk_reads"])
    expect(db.send(".set opt on").ok, "set")
    r, st = cold(db, "SELECT count(*) FROM t WHERE 1 = 1")
    expect(r.cells() == [["6000"]] and st["disk_reads"] <= pages, "a true condition costs just the scan", "<= %d" % pages, st["disk_reads"])


def _two_tables(db, n_o, n_i, groups):
    """o(id pk, k, pad) with n_o rows; i(id pk, k, g, pad) with n_i rows whose g takes `groups` values; keys match 1:n."""
    expect(db.send("CREATE TABLE o (id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)").ok, "create o")
    expect(db.send("CREATE TABLE i (id INTEGER PRIMARY KEY, k INTEGER, g INTEGER, pad TEXT)").ok, "create i")
    load(db, "o", n_o, lambda j: "(%d, %d, '%s')" % (j, j * 3, "o" * 24))
    load(db, "i", n_i, lambda j: "(%d, %d, %d, '%s')" % (j, j % (n_o * 3), j % groups, "i" * 40))
    expect(db.send(".pool flush").ok, "flush")


def test_a_pushed_filter_shrinks_the_build_side(ctx):
    """P.5.3 and Performance: a condition on the inner table is applied before the join builds its hash table. Without the rewrite the
    whole inner table is the build side, over 2W, and the join spills (temp pages >= n_b - 2B); with it the build side is a twentieth
    of the table, under W / 2, and nothing spills. The rows are the same, and the join still reads each table once."""
    flags = ["--work-mem", "8", "--pool-size", "16"]
    db = ctx.new_db(flags)
    _two_tables(db, 200, 3000, 20)
    db.restart(flags)
    expect(db.send("SELECT o.id FROM o JOIN i ON o.k = i.k LIMIT 0").ok, "warm")
    expect(db.send(".set join hash").ok, "set")
    r, st = cold(db, "SELECT o.id FROM o WHERE o.id + 0 < 0")
    M = st["disk_reads"]
    r, st = cold(db, "SELECT i.id FROM i WHERE i.id + 0 < 0")
    N = st["disk_reads"]
    sql = "SELECT o.id, i.id FROM o JOIN i ON o.k = i.k WHERE i.g = 3"
    r, st = cold(db, sql)
    on_rows = sorted(map(tuple, r.cells()))
    expect(r.ok and len(on_rows) > 0, "answer", "some rows", r.status)
    expect(st["temp_pages_written"] == 0, "the filtered build side (150 rows, about 11 KB) fits in half the %d-byte budget: no temp page" % (8 * PAGE), 0, st["temp_pages_written"])
    expect(st["disk_reads"] <= M + N, "a hash join reads each table once", "<= %d" % (M + N), st["disk_reads"])
    expect(db.send(".set opt off").ok, "set")
    r, st = cold(db, sql)
    expect(sorted(map(tuple, r.cells())) == on_rows, "the same rows without the rewrite", len(on_rows), len(r.cells()))
    build = 3000 * (8 + 8 + 8 + 40) // PAGE
    expect(st["temp_pages_written"] >= build - 16, "optimizer off: the whole inner table (about %d pages of payload) is the build side and spills" % build, ">= %d" % (build - 16), st["temp_pages_written"])
    expect(db.send(".set opt on").ok, "set")
    # the same filter under a block nested loop: fewer rows held, the same pages read
    expect(db.send(".set join block").ok, "set")
    r, st = cold(db, sql)
    expect(sorted(map(tuple, r.cells())) == on_rows and st["temp_pages_written"] == 0, "block nested loop: same rows, no temp page", 0, st["temp_pages_written"])


def test_an_outer_row_found_by_key_makes_the_join_a_probe(ctx):
    """P.6.3: with `.set join auto`, an outer input of at most one row and an index on the inner join column give an index nested loop join:
    reads at most (h_o + 2) + (h_i + 1 + m_i) where m_i matches are fetched, against a hash join's M + N."""
    db = ctx.new_db(["--pool-size", "16"])
    expect(db.send("CREATE TABLE d (id INTEGER PRIMARY KEY, name TEXT)").ok, "create")
    expect(db.send("CREATE TABLE e (id INTEGER PRIMARY KEY, dept INTEGER, pad TEXT)").ok, "create")
    expect(db.send("CREATE INDEX e_dept ON e (dept)").ok, "index")
    load(db, "d", 2000, lambda i: "(%d, '%s')" % (i, "d" * 30))
    load(db, "e", 8000, lambda i: "(%d, %d, '%s')" % (i, i % 2000, "e" * 30))
    expect(db.send(".pool flush").ok, "flush")
    db.restart(["--pool-size", "16"])
    for sql in ("SELECT d.name FROM e JOIN d ON e.dept = d.id WHERE e.id = 0", "SELECT e.id FROM d JOIN e ON e.dept = d.id WHERE d.id = 0"):
        expect(db.send(sql).ok, "warm: " + sql)
    h_d, h_e, h_dept = height(db, "d_pk"), height(db, "e_pk"), height(db, "e_dept")
    r, st = cold(db, "SELECT d.name FROM e JOIN d ON e.dept = d.id WHERE e.id = 4321")
    expect(r.status == "OK 1 rows", "answer", "OK 1 rows", r.status)
    hi = (h_e + 2) + (h_d + 2)
    expect(st["disk_reads"] <= hi, "one key lookup of the outer row, one probe of the inner index (auto)", "<= %d" % hi, st["disk_reads"])
    r, st = cold(db, "SELECT e.id FROM d JOIN e ON e.dept = d.id WHERE d.id = 77")
    expect(r.status == "OK 4 rows", "answer", "OK 4 rows", r.status)
    hi = (h_d + 2) + bound(h_dept, 4)
    expect(st["disk_reads"] <= hi, "one outer row by key, four matches through the secondary index", "<= %d" % hi, st["disk_reads"])
    r, st = cold(db, "SELECT id FROM d WHERE id + 0 < 0")
    N = st["disk_reads"]
    expect(db.send(".set join hash").ok, "set")
    r, st = cold(db, "SELECT d.name FROM e JOIN d ON e.dept = d.id WHERE e.id = 4321")
    expect(r.status == "OK 1 rows" and st["disk_reads"] >= N, "a hash join reads the whole inner table (%d pages) to answer the same query" % N, ">= %d" % N, st["disk_reads"])


def test_hash_index_equality_reads_two_pages(ctx):
    """P.4.4 with chapter 11's cost: an equality on every column of a hash index reads at most 2 + m pages (the directory, a bucket, and
    the heap rows), here 3 for a unique key; it is chosen over a B+tree on the same column; a range on that column cannot use it."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE hh (id INTEGER PRIMARY KEY, h INTEGER, pad TEXT)").ok, "create")
    expect(db.send("CREATE INDEX hh_h ON hh (h) USING HASH").ok, "hash index")
    load(db, "hh", 20_000, lambda i: "(%d, %d, '%s')" % (i, i * 7, PAD))
    expect(db.send(".pool flush").ok, "flush")
    db.restart()
    expect(db.send("SELECT id FROM hh LIMIT 0").ok, "warm")
    expect(db.send("SELECT id FROM hh WHERE h = 7").ok, "load the registry")
    r, st = cold(db, "SELECT id FROM hh WHERE h = %d" % (777 * 7))
    expect(r.cells() == [["777"]], "answer", [["777"]], r.cells())
    expect(st["disk_reads"] <= 3, "hash equality: directory, bucket, heap row", "<= 3", st["disk_reads"])
    r, st = cold(db, "SELECT id FROM hh WHERE h = 5")
    expect(r.status == "OK 0 rows" and st["disk_reads"] <= 2, "an absent key", "<= 2", st["disk_reads"])
    expect(db.send("CREATE INDEX hh_btree ON hh (h)").ok, "a B+tree on the same column")
    r, st = cold(db, "SELECT id FROM hh WHERE h = %d" % (777 * 7))
    expect(r.cells() == [["777"]] and st["disk_reads"] <= 3, "the hash index is still the one chosen", "<= 3", st["disk_reads"])
    r, st = cold(db, "SELECT id FROM hh WHERE h BETWEEN %d AND %d" % (7000, 7070))
    expect(r.status == "OK 11 rows" and st["disk_reads"] <= bound(height(db, "hh_btree"), 11), "a range uses the B+tree", "OK 11 rows", (r.status, st["disk_reads"]))
