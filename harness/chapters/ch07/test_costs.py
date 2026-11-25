"""Chapter 7: space and I/O costs (Performance, Project P.6)."""
from dbtest.heapmodel import expect
from dbtest.tablemodel import Tables, TableModel

HEADER_BUDGET, ENTRY_BUDGET = 64, 8     # the overhead budget of chapter 4
SLACK = 8       # page 0, two catalog heaps of two pages each, the table's directory, one partly filled page


def _encoded_size(db, types, lits):
    r = db.send(".encode_row %s %s" % (",".join(types), " ".join(lits)))
    expect(r.ok and len(r.rows) == 1, ".encode_row (chapter 2)", "| <hex>", r.text())
    return len(r.rows[0][2:]) // 2


def test_rows_pack_into_pages_within_15_percent(ctx):
    """N rows of s encoded bytes need at most 1.15 x ideal + slack pages, ideal from the chapter 4 budget."""
    cases = [(4096, 40), (4096, 120), (1024, 40), (16384, 300)]
    for ps, text_len in cases:
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        tb = Tables(db)
        tb.create("t", [("id", "INTEGER"), ("s", "TEXT")])
        text = "x" * text_len
        size = _encoded_size(db, ["INTEGER", "TEXT"], ["1000", "'%s'" % text])
        per_page = (ps - HEADER_BUDGET) // (size + ENTRY_BUDGET)
        n = 30 * per_page
        for i in range(n):
            tb.insert("t", [1000 + i % 7000, text])  # ids 1000..7999 encode in as many bytes as 1000
        ideal = -(-n // per_page)
        bound = int(1.15 * ideal) + SLACK
        got = tb.page_count()
        expect(got <= bound, "%d rows of %d encoded bytes at page size %d (ideal %d data pages)" % (n, size, ps, ideal),
               "page count <= %d" % bound, got)
        db.stop()


def test_dropping_a_table_returns_its_pages(ctx):
    """Create, fill, drop, repeat: the file stops growing after the first round."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    tb = Tables(db)
    counts = []
    for rnd in range(12):
        name = "cycle%d" % (rnd % 3)
        tb.create(name, [("id", "INTEGER"), ("s", "TEXT")])
        for i in range(150):
            tb.insert(name, [i, "y" * rng.randint(5, 80)])
        tb.insert(name, [-1, "z" * 20_000])           # an overflow chain
        tb.drop(name)
        counts.append(tb.page_count())
    expect(max(counts[1:]) <= counts[0] + 4, "the page count must stop growing across create/fill/drop cycles",
           "<= %d after the first round" % (counts[0] + 4), counts)
    db.restart(["--page-size", "1024"])
    tb.create("again", [("id", "INTEGER"), ("s", "TEXT")])
    for i in range(150):
        tb.insert("again", [i, "y" * rng.randint(5, 80)])
    tb.insert("again", [-1, "z" * 20_000])
    tb.drop("again")
    expect(tb.page_count() <= counts[0] + 6, "the page count after a restart and another cycle",
           "<= %d" % (counts[0] + 6), tb.page_count())


def test_dropped_pages_are_reused_by_other_tables(ctx):
    """Pages freed by one table's drop are taken by the next table before the file grows."""
    db = ctx.new_db()
    tb = Tables(db)
    tb.create("big", [("id", "INTEGER"), ("s", "TEXT")])
    for i in range(2000):
        tb.insert("big", [i, "w" * 60])
    full = tb.page_count()
    tb.drop("big")
    tb.create("other", [("id", "INTEGER"), ("s", "TEXT")])
    for i in range(2000):
        tb.insert("other", [i, "w" * 60])
    expect(tb.page_count() <= full + 2, "a second table of the same size should reuse the first one's pages",
           "<= %d" % (full + 2), tb.page_count())


def test_catalog_reads_cost_no_io_once_warm(ctx):
    """After the first catalog command since start, list and describe never touch the file, even on a cold pool."""
    db = ctx.new_db()
    tb = Tables(db)
    for i in range(30):
        tb.create("t%02d" % i, [("a", "INTEGER"), ("b", "TEXT")])
    db.restart()
    tb.names()                                         # the warm-up: loads the catalog
    expect(db.send(".pool clear").ok, ".pool clear")
    for cmd in (".table list", ".table describe t07", ".table describe t29", ".table describe nope",
                ".insert nope 1", ".scan nope", ".table drop nope"):
        r, reads, writes = tb.cost(cmd)
        expect(reads == 0 and writes == 0, "%s on a warm catalog and a cold pool should cost no I/O" % cmd,
               "0 reads, 0 writes", "%d reads, %d writes" % (reads, writes))


def test_insert_and_scan_costs_on_a_cold_pool(ctx):
    """One cold insert reads at most 2 pages; a cold scan reads each page of the table at most once."""
    db = ctx.new_db(["--page-size", "1024"])
    tb = Tables(db)
    for i in range(10):
        tb.create("noise%d" % i, [("a", "INTEGER")])
    before = tb.page_count()
    tb.create("t", [("id", "INTEGER"), ("s", "TEXT")])
    for i in range(1500):
        tb.insert("t", [i, "q" * 30])
    owned = tb.page_count() - before
    db.restart(["--page-size", "1024"])
    tb.names()
    tb.scan("t")                                       # warm-up of this table's bookkeeping
    expect(db.send(".pool clear").ok, ".pool clear")
    r, reads, writes = tb.cost(".scan t")
    expect(r.status == "OK 1500 rows", ".scan t", "OK 1500 rows", r.status)
    expect(reads <= owned and writes == 0, "a cold scan reads each page of the table at most once and writes nothing",
           "<= %d reads (the table owns %d pages), 0 writes" % (owned, owned), "%d reads, %d writes" % (reads, writes))
    r, reads2, writes2 = tb.cost(".scan t")
    expect(reads2 == 0 and writes2 == 0, "a second scan of a table that fits in the pool should cost no I/O",
           "0 reads, 0 writes", "%d reads, %d writes" % (reads2, writes2))
    worst = 0
    for i in range(20):
        expect(db.send(".pool clear").ok, ".pool clear")
        r, reads, writes = tb.cost(".insert t 7 'cold'")
        expect(r.ok, ".insert")
        worst = max(worst, reads)
    expect(worst <= 2, "a cold insert reads at most 2 pages (a heap page and, rarely, a directory page)",
           "<= 2 reads", worst)


def test_drop_cost_is_proportional_to_the_table(ctx):
    """Dropping a table touches each of its pages a bounded number of times."""
    db = ctx.new_db(["--page-size", "1024"])
    tb = Tables(db)
    tb.create("warmup", [("a", "INTEGER")])
    before = tb.page_count()
    tb.create("t", [("id", "INTEGER"), ("s", "TEXT")])
    for i in range(800):
        tb.insert("t", [i, "d" * 40])
    tb.insert("t", [-1, "z" * 30_000])
    owned = tb.page_count() - before
    expect(db.send(".pool clear").ok, ".pool clear")
    r, reads, writes = tb.cost(".table drop t")
    expect(r.status == "OK", ".table drop", "OK", r.text())
    expect(reads + writes <= 5 * owned + 12, "dropping a table of %d pages should cost at most 5 I/Os per page" % owned,
           "<= %d" % (5 * owned + 12), "%d reads + %d writes" % (reads, writes))
