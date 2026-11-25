"""Chapter 8: height, space and I/O costs (Performance, Project P.6)."""
from dbtest.btreemodel import (Tree, height_bound, leaf_bound, leaf_capacity, max_children, new_model,
                               rand_keys)
from dbtest.heapmodel import expect


def _build(ctx, page_size, n, flags=(), name="t"):
    db = ctx.new_db(["--page-size", str(page_size)] + list(flags), data_dir=ctx.tmpdir())
    t, m = Tree(db, name, "INTEGER").create(), new_model()
    keys = list(range(n))
    ctx.rng.shuffle(keys)
    t.bulk_insert(m, [(k, k + 1) for k in keys])
    return db, t, m


def test_height_and_leaf_count_obey_the_fanout_formulas(ctx):
    """30,000 random keys at three page sizes: height <= ceil(log_{f/2} N) + 1 and leaves <= N / floor(c/2)."""
    heights = []
    for ps in (1024, 4096, 16384):
        db, t, m = _build(ctx, ps, 30_000)
        st = t.check_all(m, 9, ps, "page size %d" % ps)
        heights.append(st["height"])
        expect(st["leaves"] <= leaf_bound(ps, 9, 30_000), "page size %d: leaves" % ps,
               "<= %d (leaf capacity %d)" % (leaf_bound(ps, 9, 30_000), leaf_capacity(ps, 9)), st["leaves"])
        expect(st["height"] <= height_bound(ps, 9, 30_000), "page size %d: height (f = %d)" % (ps, max_children(ps, 9)),
               "<= %d" % height_bound(ps, 9, 30_000), st["height"])
        db.stop()
    expect(heights[0] >= heights[1] >= heights[2] and heights[0] > heights[2],
           "height at page sizes 1024, 4096, 16384: a bigger page means a higher fanout",
           "non-increasing, 16384 strictly shorter than 1024", heights)


def test_a_cold_point_lookup_reads_at_most_height_pages(ctx):
    """After .pool clear and .stats reset, .btree get costs <= height reads, for present and absent keys."""
    for ps in (1024, 4096):
        db, t, m = _build(ctx, ps, 40_000)
        db.restart(["--page-size", str(ps)])
        t.warm()
        h = t.stats()["height"]
        expect(h >= 2, "the tree should have internal nodes", ">= 2", h)
        worst = 0
        for k in ctx.rng.sample(range(40_000), 60) + [-5, 40_000, 99_999]:
            expect(db.send(".pool clear").ok, ".pool clear")
            r, reads, writes = t.cost(t.cmd_get(k))
            expect(r.ok, "get")
            expect(writes == 0, "a lookup writes nothing", 0, writes)
            worst = max(worst, reads)
        expect(worst <= h, "page size %d: a cold lookup reads at most `height` pages" % ps, "<= %d" % h, worst)
        expect(worst >= h - 1, "a cold lookup must really descend the tree (reads close to height)",
               ">= %d" % (h - 1), worst)
        db.stop()


def test_a_lookup_on_a_warm_pool_reads_nothing(ctx):
    """The same key twice: the second get is served by the buffer pool."""
    db, t, m = _build(ctx, 4096, 20_000)
    expect(db.send(".pool clear").ok, ".pool clear")
    t.get(1234)
    r, reads, writes = t.cost(t.cmd_get(1234))
    expect(reads == 0 and writes == 0, "a repeated lookup should cost no I/O", "0 reads, 0 writes",
           "%d reads, %d writes" % (reads, writes))


def test_the_pool_keeps_the_upper_levels_hot(ctx):
    """1,000 random lookups on a tree larger than the pool: at most one read each (the leaf) plus each internal node about once."""
    db, t, m = _build(ctx, 1024, 30_000)
    st = t.stats()
    internal = st["nodes"] - st["leaves"]
    expect(st["leaves"] > 256, "the leaves must not all fit in the default pool", "> 256 leaves", st["leaves"])
    expect(db.send(".pool clear").ok, ".pool clear")
    gets = 1000
    keys = [ctx.rng.randrange(30_000) for _ in range(gets)]
    expect(db.send(".stats reset").ok, ".stats reset")
    t.verify_gets(m, keys, "hot upper levels")
    reads = db.stats()["disk_reads"]
    bound = gets + 3 * internal
    expect(reads <= bound, "%d lookups, %d internal nodes: reads <= lookups + 3 x internal" % (gets, internal),
           "<= %d" % bound, reads)


def test_insert_costs_height_plus_a_little(ctx):
    """On a cold pool an insert reads about `height` pages: the average over 300 inserts is at most height + 1."""
    db, t, m = _build(ctx, 1024, 30_000)
    h = t.stats()["height"]
    total = n = 0
    base = 100_000
    for i in range(300):
        expect(db.send(".pool clear").ok, ".pool clear")
        r, reads, writes = t.cost(t.cmd_insert(base + ctx.rng.randrange(10 ** 6), i))
        if r.ok:
            total += reads
            n += 1
    expect(n > 0 and total / n <= h + 1, "average disk_reads of a cold insert, height %d" % h, "<= %d" % (h + 1), total / n)


def test_an_insert_into_a_resident_leaf_writes_nothing_until_flush(ctx):
    """Dirty pages are written once: after n inserts and .pool flush, at most one write per page of the tree."""
    db, t, m = _build(ctx, 4096, 5000)
    st = t.stats()
    expect(db.send(".pool flush").ok, ".pool flush")
    expect(db.send(".stats reset").ok, ".stats reset")
    for i in range(50):
        expect(t.insert(10 ** 7 + i, i).ok, "insert")
    reads_writes = db.stats()
    expect(reads_writes["disk_writes"] <= 4, "50 inserts into a warm tree with a big pool write almost nothing before a flush",
           "<= 4 writes (splits may evict nothing here)", reads_writes["disk_writes"])
    expect(db.send(".pool flush").ok, ".pool flush")
    s = db.stats()
    expect(s["disk_writes"] <= st["height"] + 6, "after the flush only the changed pages were written",
           "<= %d" % (st["height"] + 6), s["disk_writes"])


def test_sequential_inserts_stay_compact_enough(ctx):
    """Ascending inserts at page size 1024: leaves <= N / floor(c/2) even though every split is 50/50."""
    db = ctx.new_db(["--page-size", "1024"])
    t, m = Tree(db, "seq", "INTEGER").create(), new_model()
    t.bulk_insert(m, [(k, k) for k in range(15_000)])
    st = t.stats()
    expect(st["leaves"] <= leaf_bound(1024, 9, 15_000), "leaves after ascending inserts",
           "<= %d" % leaf_bound(1024, 9, 15_000), st["leaves"])
