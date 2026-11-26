"""Chapter 27, Performance 2 and Project P.7, P.9: what a cursor costs, measured with `.stats` after `.pool clear` and `.stats reset`
on a table of 100,000 rows, with --pool-size 16 (all in pages; r = rows per heap page, h = height of the index, c = leaf capacity):
  FETCH of k rows from a table scan            ceil(k / r) + 6          (a scan reads each heap page once, wherever it is suspended)
  the whole table in F FETCH commands          at most as many reads as one SELECT of the table + F
  FETCH of k rows through an index (ordered)   h + 1 + ceil(k / floor(c/2)) + k   (a descent, the leaves, one heap read per row)
  cursors hold no pin between commands         `pinned_frames` is 0 after every command, however many cursors are open
  a cursor that sorts                          reads its input and writes its temp pages in its first FETCH; later FETCHes read no table
                                               page and write no temp page; `ORDER BY ... LIMIT` and an ordered index scan write none."""
import atexit
import math
import os
import random
import shutil
import tempfile

from dbtest.btreemodel import leaf_capacity
from dbtest.heapmodel import expect
from dbtest.indexmodel import RID_BUDGET
from dbtest.lockmodel import ok

PAGE = 4096
INT_KEY = 9 + RID_BUDGET
N = 100_000
PAD = "p" * 24
MUL = 7919           # k = i * MUL mod N is a permutation of 0..N-1 (7919 is prime and does not divide N)
FLAGS = ["--pool-size", "16", "--work-mem", "8"]


_TEMPLATES = {}


def _template(ctx, n):
    """Load the table once per run into a data directory that every test then copies (100,000 inserts are slow in some languages)."""
    if n not in _TEMPLATES:
        d = tempfile.mkdtemp(prefix="byodb-ch27-")
        atexit.register(shutil.rmtree, d, True)
        db = ctx.new_db(FLAGS, data_dir=d)
        ok(db, "CREATE TABLE big (id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)")
        ids = list(range(n))
        random.Random(27).shuffle(ids)                         # the index order is not the heap order
        for lo in range(0, n, 1000):
            vals = ", ".join("(%d, %d, '%s')" % (i, i * MUL % n, PAD) for i in ids[lo:lo + 1000])
            r = db.send("INSERT INTO big VALUES " + vals, timeout=120)
            expect(r.status == "OK %d" % len(ids[lo:lo + 1000]), "bulk INSERT", "OK 1000", r.status)
        ok(db, ".pool flush", "OK*")
        db.stop()
        _TEMPLATES[n] = d
    return _TEMPLATES[n]


def load(ctx, flags=FLAGS, n=N):
    dst = ctx.data_dir
    shutil.copytree(_template(ctx, n), dst, dirs_exist_ok=True)
    db = ctx.new_db(flags, data_dir=dst)
    ok(db, "SELECT id FROM big WHERE id = 0", "OK 1 rows")        # warm the catalog and the index
    return db


def cold(db):
    ok(db, ".pool clear", "OK*")
    ok(db, ".stats reset")


def reads(db):
    return db.stats()["disk_reads"]


def table_pages(db):
    """Pages a scan of the table reads (chapter 15's way of measuring it)."""
    cold(db)
    ok(db, "SELECT id FROM big WHERE id + 0 < 0", "OK 0 rows")
    return reads(db)


def height(db, index):
    r = ok(db, ".index stats " + index)
    return int(dict(c[0].split("=") for c in r.cells())["height"])


def idx_bound(h, k):
    half = max(1, leaf_capacity(PAGE, INT_KEY) // 2)
    return h + 1 + -(-k // half) + k


def test_a_scan_cursor_reads_pages_in_proportion_to_the_rows_fetched(ctx):
    """P.9.2: the first FETCH 10 of a 100,000-row table reads about one heap page; each later FETCH of k rows reads about k / r pages;
    fetching rows one at a time reads each page once; the whole table in slices reads no more than one SELECT plus one page per
    FETCH; no FETCH writes a page; `pinned_frames` is 0 after each."""
    db = load(ctx)
    pages = table_pages(db)
    expect(pages > 500, "the table should span more than five hundred pages", "> 500", pages)
    r_min = min((PAGE - 64) // (4 + 4 + 4 + len(PAD) + 8 + 12), N // pages)
    ok(db, "BEGIN")
    cold(db)
    ok(db, "DECLARE c CURSOR FOR SELECT * FROM big")
    ok(db, "FETCH 10 FROM c", "OK 10 rows")
    st = db.stats()
    bound = -(-10 // r_min) + 6
    expect(1 <= st["disk_reads"] <= bound, "DECLARE and FETCH 10 read about one heap page", "<= %d reads (table: %d pages)" % (bound, pages), st["disk_reads"])
    expect(st["disk_reads"] * 100 < pages, "under 1%% of the table's %d pages" % pages, "< %d" % (pages // 100), st["disk_reads"])
    expect(st["disk_writes"] == 0 and st["dirty_writes"] == 0, "a cursor writes no page", 0, st)
    expect(st["pinned_frames"] == 0, "no frame stays pinned between commands", 0, st["pinned_frames"])
    expect(st["cursors_open"] == 1 and st["cursor_rows"] == 10, "cursors_open=1 and cursor_rows=10", (1, 10), (st["cursors_open"], st["cursor_rows"]))
    # one at a time: 200 more rows cost about 200 / r pages, not 200
    cold(db)
    for _ in range(200):
        ok(db, "FETCH 1 FROM c", "OK 1 rows")
    st = db.stats()
    bound = -(-200 // r_min) + 4
    expect(st["disk_reads"] <= bound, "200 single-row FETCHes read each page once (no re-read at each resume)", "<= %d" % bound, st["disk_reads"])
    expect(st["pinned_frames"] == 0, "still no pin", 0, st["pinned_frames"])
    cold(db)
    ok(db, "FETCH 5000 FROM c", "OK 5000 rows")
    st = db.stats()
    bound = -(-5000 // r_min) + 4
    expect(st["disk_reads"] <= bound, "FETCH 5000 reads about 5000 / r pages", "<= %d" % bound, st["disk_reads"])
    expect(st["disk_reads"] * 4 >= 5000 // max(1, N // pages) , "and it does read them (rows come from pages)", ">= %d" % (5000 // max(1, N // pages) // 4), st["disk_reads"])
    ok(db, "CLOSE c")
    # the whole table in slices of 500 costs a SELECT's reads plus at most one page per FETCH
    ok(db, "COMMIT")
    cold(db)
    ok(db, "SELECT * FROM big", "OK %d rows" % N)
    select_reads = reads(db)
    ok(db, "BEGIN")
    ok(db, "DECLARE c CURSOR FOR SELECT * FROM big")
    cold(db)
    f, total = 0, 0
    while True:
        r = ok(db, "FETCH 500 FROM c", "OK*")
        f += 1
        total += len(r.rows)
        if len(r.rows) < 500:
            break
    expect(total == N, "the slices add up to the table", N, total)
    got = reads(db)
    expect(got <= select_reads + f, "the table through %d FETCHes costs a SELECT (%d) plus one page per FETCH" % (f, select_reads),
           "<= %d" % (select_reads + f), got)
    expect(db.stats()["pinned_frames"] == 0, "no pin at the end", 0, db.stats()["pinned_frames"])
    ok(db, "COMMIT")


def test_an_ordered_cursor_streams_through_the_index(ctx):
    """P.7, P.9.2, P.9.3: `ORDER BY id` over a table 50 times larger than --work-mem 8 is answered by the primary key's index: every FETCH of k
    rows reads at most h + 1 + ceil(k / floor(c/2)) + k pages, writes no temp page, and the rows come in key order; the same
    query as a SELECT sorts and spills."""
    db = load(ctx)
    h = height(db, "big_pk")
    ok(db, "BEGIN")
    cold(db)
    ok(db, "DECLARE c CURSOR FOR SELECT id, pad FROM big ORDER BY id")
    seen = 0
    for k in (10, 1, 100, 1000, 5, 2500):
        cold(db)
        r = ok(db, "FETCH %d FROM c" % k, "OK %d rows" % k)
        want = ["| %d|%s" % (seen + i, PAD) for i in range(k)]
        expect(r.rows == want, "FETCH %d returns the next keys in order" % k, want[:2], r.rows[:2])
        seen += k
        st = db.stats()
        b = idx_bound(h, k)
        expect(st["disk_reads"] <= b, "FETCH %d through the index reads at most h + 1 + ceil(k / half) + k = %d pages (h = %d)" % (k, b, h),
               "<= %d" % b, st["disk_reads"])
        expect(st["temp_pages_written"] == 0, "an ordered cursor writes no temp page", 0, st["temp_pages_written"])
        expect(st["pinned_frames"] == 0, "no frame stays pinned", 0, st["pinned_frames"])
    ok(db, "CLOSE c")
    cold(db)
    ok(db, "SELECT id, pad FROM big ORDER BY id", "OK %d rows" % N)
    expect(db.stats()["temp_pages_written"] > 0, "the same ORDER BY as a SELECT spills (it is 50 times the work memory)", "> 0", db.stats()["temp_pages_written"])
    ok(db, "COMMIT")


def sort_bounds(n_rows, payload, B):
    """Chapter 16's bounds: the temp pages of an external sort of n_rows rows of `payload` bytes with a budget of B pages."""
    n_pages = math.ceil(n_rows * payload / PAGE)
    n = math.ceil(2.0 * n_pages)
    fan = max(2, B - 2)
    runs = math.ceil(n / max(1, B - 2))
    passes = 1 if runs <= 1 else max(1, math.ceil(math.log(runs) / math.log(fan) - 1e-9))
    return n_pages - 2 * B, n * passes + runs + 2


def test_a_sorting_cursor_pays_in_its_first_fetch(ctx):
    """P.9.3, P.5.4: a cursor whose plan sorts (ORDER BY a column without an index) reads the whole table and writes its temp pages in the
    first FETCH, however few rows that FETCH asks for; every later FETCH reads no table page and writes no temp page; CLOSE (or the end
    of the transaction) leaves DATA_DIR/tmp empty. `ORDER BY ... LIMIT` keeps ten rows and spills nothing."""
    db = load(ctx)
    pages = table_pages(db)
    tmp = os.path.join(db.data_dir, "tmp")
    ok(db, "BEGIN")
    cold(db)
    ok(db, "DECLARE s CURSOR FOR SELECT id, k, pad FROM big ORDER BY k")
    st = db.stats()
    expect(st["disk_reads"] <= 8 and st["temp_pages_written"] == 0, "DECLARE does not sort", "no table read, no temp page", (st["disk_reads"], st["temp_pages_written"]))
    r = ok(db, "FETCH 1 FROM s", "OK 1 rows")
    expect(r.rows == ["| %d|0|%s" % (0, PAD)], "the smallest k first", "| 0|0|...", r.rows)
    st = db.stats()
    lo, hi = sort_bounds(N, 8 + 8 + len(PAD), 8)
    expect(st["disk_reads"] >= pages * 0.9, "the first FETCH reads the whole table (a sort needs all its input)", ">= %d" % (pages * 0.9), st["disk_reads"])
    expect(lo <= st["temp_pages_written"] <= hi, "and writes the sort's temp pages (chapter 16's bounds)", "%d..%d" % (lo, hi), st["temp_pages_written"])
    base_writes = st["temp_pages_written"]
    ok(db, ".stats reset")
    for k in (1, 10, 1000):
        r = ok(db, "FETCH %d FROM s" % k, "OK %d rows" % k)
    st = db.stats()
    expect(st["disk_reads"] == 0, "later FETCHes read no table page", 0, st["disk_reads"])
    expect(st["temp_pages_written"] == 0, "later FETCHes write no temp page", 0, st["temp_pages_written"])
    expect(st["pinned_frames"] == 0, "no pin", 0, st["pinned_frames"])
    ok(db, "CLOSE s")
    expect(os.listdir(tmp) == [], "CLOSE removes the temp files", [], os.listdir(tmp))
    # the end of the transaction does the same for a cursor that was not closed
    ok(db, "DECLARE s CURSOR FOR SELECT id, k, pad FROM big ORDER BY k")
    ok(db, "FETCH 3 FROM s", "OK 3 rows")
    ok(db, "COMMIT")
    expect(os.listdir(tmp) == [], "COMMIT removes the temp files of a cursor that was left open", [], os.listdir(tmp))
    ok(db, "BEGIN")
    # TopN: ten rows are kept in memory
    cold(db)
    ok(db, "DECLARE t CURSOR FOR SELECT id, k FROM big ORDER BY k LIMIT 10")
    r = ok(db, "FETCH 4 FROM t", "OK 4 rows")
    ok(db, "FETCH 20 FROM t", "OK 6 rows")
    st = db.stats()
    expect(st["temp_pages_written"] == 0, "ORDER BY ... LIMIT 10 spills nothing", 0, st["temp_pages_written"])
    ok(db, "COMMIT")


def test_many_cursors_need_no_frames(ctx):
    """P.9.1: a suspended cursor holds no pinned frame, so forty cursors over big tables work with a pool of 16 frames, and
    `pinned_frames` is 0 after every command."""
    db = load(ctx, n=20000)
    ok(db, "BEGIN")
    names = ["c%d" % i for i in range(40)]
    for i, name in enumerate(names):
        if i % 3 == 0:
            ok(db, "DECLARE %s CURSOR FOR SELECT id, pad FROM big WHERE k >= %d" % (name, i))
        elif i % 3 == 1:
            ok(db, "DECLARE %s CURSOR FOR SELECT id, k FROM big ORDER BY id" % name)
        else:
            ok(db, "DECLARE %s CURSOR FOR SELECT b1.id FROM big b1 JOIN big b2 ON b1.id = b2.id WHERE b1.k > %d" % (name, i))
    expect(db.stats()["cursors_open"] == 40, "forty cursors are open", 40, db.stats()["cursors_open"])
    for rnd in range(3):
        for name in names:
            ok(db, "FETCH 5 FROM %s" % name, "OK 5 rows")
        expect(db.stats()["pinned_frames"] == 0, "no frame is pinned after round %d" % rnd, 0, db.stats()["pinned_frames"])
    r = ok(db, ".cursors")
    expect(len(r.rows) == 40 and all(row.split("|")[2] == "15" for row in r.rows), ".cursors counts the rows each one returned", "40 x 15", r.rows[:3])
    ok(db, "COMMIT")
    expect(db.stats()["cursors_open"] == 0, "COMMIT closed them", 0, db.stats()["cursors_open"])
