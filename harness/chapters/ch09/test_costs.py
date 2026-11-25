"""Chapter 9: I/O and space costs of delete, range scans and bulk loading (Performance, Project P.5)."""
from dbtest.btreemodel import (Tree, bulk_leaf_entries, height_bound, leaf_capacity, leaves_after_bulkload,
                               leaves_after_deletes, min_leaf_entries, new_model, range_read_bound)
from dbtest.heapmodel import expect


def _random_tree(ctx, page_size, n, flags=(), name="t"):
    db = ctx.new_db(["--page-size", str(page_size)] + list(flags), data_dir=ctx.tmpdir())
    t, m = Tree(db, name, "INTEGER").create(), new_model()
    keys = list(range(n))
    ctx.rng.shuffle(keys)
    t.bulk_insert(m, [(k, k) for k in keys])
    return db, t, m


def _cold(db, t, cmd):
    expect(db.send(".pool clear").ok, ".pool clear")
    return t.cost(cmd)


def test_a_cold_range_scan_reads_height_plus_the_leaves_it_covers(ctx):
    """P.5 row 1 on a tree built by inserts: reads <= height + ceil(k / floor(c/2)) for ranges of many sizes."""
    ps, n = 1024, 30_000
    db, t, m = _random_tree(ctx, ps, n)
    db.restart(["--page-size", str(ps)])
    t.warm()
    h = t.stats()["height"]
    per_leaf = leaf_capacity(ps, 9) // 2
    for k in (1, 10, 100, 1000, 5000):
        for _ in range(12):
            lo = ctx.rng.randrange(0, n - k)
            r, reads, writes = _cold(db, t, t.cmd_range(lo, lo + k - 1))
            rows = t.parse_range(r)
            expect(len(rows) == k, "range of %d keys returns them all" % k, k, len(rows))
            bound = range_read_bound(h, k, per_leaf)
            expect(reads <= bound, "cold range of k=%d, height %d, floor(c/2)=%d" % (k, h, per_leaf),
                   "<= %d reads" % bound, reads)
            expect(writes == 0, "a range scan writes nothing", 0, writes)
    r, reads, _ = _cold(db, t, t.cmd_range(n + 10, n + 20))
    expect(r.status == "OK 0 rows" and reads <= h, "an empty range past the end reads only the descent", "<= %d" % h, reads)
    r, reads, _ = _cold(db, t, t.cmd_range(30, 10))
    expect(r.status == "OK 0 rows" and reads <= h, "an inverted interval costs at most a descent", "<= %d" % h, reads)


def test_a_range_scan_does_not_re_descend_for_every_leaf(ctx):
    """A full scan `* *` on a cold pool reads at most (height - 1) + leaves pages: every node once."""
    ps = 1024
    db, t, m = _random_tree(ctx, ps, 30_000)
    for label, prep in (("built by inserts", None), ("after deleting 60%", 0.6)):
        if prep:
            t.bulk_delete(m, ctx.rng.sample(sorted(m.d), int(len(m) * prep)))
        st = t.stats()
        r, reads, _ = _cold(db, t, t.cmd_range(None, None))
        rows = t.parse_range(r)
        expect(len(rows) == len(m), "%s: every key is returned" % label, len(m), len(rows))
        bound = st["height"] - 1 + st["leaves"]
        expect(reads <= bound, "%s: a full scan reads each leaf once" % label,
               "<= %d (height %d, %d leaves)" % (bound, st["height"], st["leaves"]), reads)
        expect(reads >= st["leaves"], "a full scan must read every leaf", ">= %d" % st["leaves"], reads)
    # P.5 row 2: ranges on a tree that has seen deletes are bounded by the minimum leaf fill
    keys = sorted(m.d)
    h = st["height"]
    per_leaf = min_leaf_entries(1024, 9)
    for k in (5, 60, 600, 3000):
        for _ in range(8):
            i = ctx.rng.randrange(0, len(keys) - k)
            r, reads, _w = _cold(db, t, t.cmd_range(keys[i], keys[i + k - 1]))
            expect(len(t.parse_range(r)) == k, "after deletes: range of %d keys" % k, k)
            expect(reads <= range_read_bound(h, k, per_leaf), "after deletes: cold range of k=%d, height %d, m_min=%d" % (k, h, per_leaf),
                   "<= %d" % range_read_bound(h, k, per_leaf), reads)
    # the same scan again, with the whole tree resident in the (256-frame) pool or not: never more than the bound
    r, reads, _ = t.cost(t.cmd_range(None, None))
    expect(reads <= st["height"] - 1 + st["leaves"], "a repeated scan never reads more", "<= bound", reads)


def test_a_range_on_a_resident_path_reads_nothing(ctx):
    db, t, m = _random_tree(ctx, 4096, 20_000)
    expect(db.send(".pool clear").ok, ".pool clear")
    t.range(1000, 1100)
    r, reads, writes = t.cost(t.cmd_range(1000, 1100))
    expect(reads == 0 and writes == 0, "a repeated small range is served by the pool", "0 reads, 0 writes",
           "%d reads, %d writes" % (reads, writes))


def test_a_cold_range_on_a_bulk_loaded_tree_follows_the_fill_factor(ctx):
    """Leaves of a bulk-loaded tree hold at least floor(0.8 c) entries, so the bound is tighter than for inserts."""
    ps, n = 1024, 40_000
    db = ctx.new_db(["--page-size", str(ps)])
    t = Tree(db, "t", "INTEGER").create()
    t.bulkload(0, n)
    h = t.stats()["height"]
    per_leaf = bulk_leaf_entries(ps, 9)
    for k in (1, 50, 500, 3000):
        for _ in range(10):
            lo = ctx.rng.randrange(0, n // 2)        # away from the last two leaves
            r, reads, _ = _cold(db, t, t.cmd_range(lo, lo + k - 1))
            expect(len(t.parse_range(r)) == k, "k=%d rows" % k, k)
            bound = range_read_bound(h, k, per_leaf)
            expect(reads <= bound, "bulk-loaded tree, k=%d, height %d, floor(0.8c)=%d" % (k, h, per_leaf),
                   "<= %d" % bound, reads)


def test_a_cold_delete_costs_height_plus_a_little(ctx):
    """P.5: on a cold pool a delete reads about `height` pages: average over 300 deletes <= height + 2; an absent
    key costs at most `height` reads and writes nothing."""
    db, t, m = _random_tree(ctx, 1024, 30_000)
    h = t.stats()["height"]
    victims = ctx.rng.sample(range(30_000), 300)
    total = 0
    for k in victims:
        r, reads, writes = _cold(db, t, t.cmd_delete(k))
        expect(r.status == "OK 1", "delete of a present key", "OK 1", r.text())
        total += reads
    expect(total / 300 <= h + 2, "average disk_reads of a cold delete, height %d" % h, "<= %d" % (h + 2), total / 300)
    for k in (-5, 30_000, 123_456):
        r, reads, writes = _cold(db, t, t.cmd_delete(k))
        expect(r.status == "OK 0" and reads <= h and writes == 0, "delete of an absent key %d" % k,
               "OK 0, <= %d reads, 0 writes" % h, "%s, %d reads, %d writes" % (r.status, reads, writes))


def test_deleting_most_keys_shrinks_the_tree(ctx):
    """P.5: after deleting 90% of the keys, leaves <= ceil(N / min entries) and the tree is at most half its old size."""
    for how in ("random", "ascending prefix"):
        ps, n = 1024, 30_000
        db, t, m = _random_tree(ctx, ps, n)
        before = t.stats()
        victims = ctx.rng.sample(range(n), n * 9 // 10) if how == "random" else list(range(n * 9 // 10))
        t.bulk_delete(m, victims)
        after = t.check_all(m, 9, ps, how, probes=sorted(m.d)[::3], div=3)
        bound = leaves_after_deletes(ps, 9, len(m))
        expect(after["leaves"] <= bound, "%s: leaves after deleting 90%% (%d keys left)" % (how, len(m)),
               "<= %d" % bound, after["leaves"])
        expect(after["leaves"] * 2 <= before["leaves"], "%s: leaves shrink with the data" % how,
               "<= %d" % (before["leaves"] // 2), after["leaves"])
        expect(after["nodes"] * 2 <= before["nodes"], "%s: nodes shrink with the data" % how,
               "<= %d" % (before["nodes"] // 2), after["nodes"])
        expect(after["height"] <= before["height"], "%s: the tree does not grow" % how,
               "<= %d" % before["height"], after["height"])
        db.stop()


def test_freed_pages_are_reused_before_the_file_grows(ctx):
    """P.3.6: delete every key, insert as many again: the page count stays within 10% + 8 of what it was."""
    ps, n = 1024, 20_000
    db, t, m = _random_tree(ctx, ps, n)
    before = int(db.send(".page count").status.split()[1])
    keys = list(range(n))
    ctx.rng.shuffle(keys)
    t.bulk_delete(m, keys)
    expect(t.stats() == {"height": 1, "nodes": 1, "leaves": 1, "keys": 0}, "an emptied tree is one leaf")
    ctx.rng.shuffle(keys)
    t.bulk_insert(m, [(k, k) for k in keys])
    after = int(db.send(".page count").status.split()[1])
    expect(after <= before * 1.1 + 8, "page count after delete-all and re-insert (was %d)" % before,
           "<= %d" % int(before * 1.1 + 8), after)
    t.check_all(m, 9, ps, "re-inserted", probes=keys[:500])


def test_bulk_loaded_leaves_follow_the_fill_factor(ctx):
    """P.5: a bulk-loaded tree of N keys has at most ceil(N / floor(0.8 c)) + 1 leaves and obeys the height bound."""
    for ps, n in ((4096, 100_000), (1024, 40_000), (16384, 100_000)):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        t, m = Tree(db, "t", "INTEGER").create(), new_model()
        t.bulkload(1, n)
        for k in range(1, n + 1):
            m.insert(k, k)
        st = t.check_all(m, 9, ps, "page size %d" % ps, probes=ctx.rng.sample(range(1, n + 1), 300) + [0, n + 1])
        bound = leaves_after_bulkload(ps, 9, n)
        expect(st["leaves"] <= bound, "page size %d: leaves of a bulk-loaded tree of %d keys (c=%d)" % (ps, n, leaf_capacity(ps, 9)),
               "<= %d" % bound, st["leaves"])
        expect(st["keys"] == n, "keys", n, st["keys"])
        expect(st["height"] <= height_bound(ps, 9, n), "height", "<= %d" % height_bound(ps, 9, n), st["height"])
        rows = t.range()
        expect(rows == [(k, k) for k in range(1, n + 1)], "a full range returns every key in order, value = key")
        db.stop()


def test_bulk_loading_writes_each_page_about_once(ctx):
    """P.5: bulkload of 100,000 keys: after the flush at most 4 x nodes + 8 writes and nodes + 8 reads in all."""
    ps, n = 4096, 100_000
    db = ctx.new_db(["--page-size", str(ps)])
    t = Tree(db, "t", "INTEGER").create()
    t.warm()
    expect(db.send(".stats reset").ok, ".stats reset")
    t.bulkload(1, n)
    expect(db.send(".pool flush").ok, ".pool flush")
    s = db.stats()
    st = t.stats()
    expect(s["disk_writes"] <= 4 * st["nodes"] + 8, "writes of a bulk load of %d keys, %d nodes" % (n, st["nodes"]),
           "<= %d" % (4 * st["nodes"] + 8), s["disk_writes"])
    expect(s["disk_reads"] <= st["nodes"] + 8, "a bulk load never searches the tree: reads", "<= %d" % (st["nodes"] + 8),
           s["disk_reads"])


def test_bulk_loading_beats_inserting_in_random_order(ctx):
    """Chapter 9, Performance: with a small pool, inserting 20,000 keys in random order costs far more
    writes than loading them: at least 4 times as many."""
    n, flags = 20_000, ["--page-size", "1024", "--pool-size", "16"]
    db = ctx.new_db(flags)
    ti, mi = Tree(db, "ins", "INTEGER").create(), new_model()
    ti.warm()
    keys = list(range(n))
    ctx.rng.shuffle(keys)
    expect(db.send(".stats reset").ok, ".stats reset")
    ti.bulk_insert(mi, [(k, k) for k in keys])
    expect(db.send(".pool flush").ok, ".pool flush")
    w_insert = db.stats()["disk_writes"]
    tb = Tree(db, "bulk", "INTEGER").create()
    tb.warm()
    expect(db.send(".stats reset").ok, ".stats reset")
    tb.bulkload(0, n)
    expect(db.send(".pool flush").ok, ".pool flush")
    w_bulk = db.stats()["disk_writes"]
    expect(w_bulk * 4 <= w_insert, "disk_writes of loading %d keys in order vs inserting them at random" % n,
           "bulk <= insert / 4", "bulk %d, insert %d" % (w_bulk, w_insert))
    expect(tb.range() == ti.range(), "both trees hold the same entries")


def test_failed_commands_cost_nothing(ctx):
    """P.5: ERR syntax, name and type do no I/O; a refused bulkload (ERR constraint) reads at most one page, writes none."""
    db = ctx.new_db(["--page-size", "1024"])
    t = Tree(db, "t", "INTEGER").create()
    t.bulkload(1, 500)
    Tree(db, "w", "TEXT").create()
    t.warm()
    pages = db.send(".page count").status
    cases = [(".btree delete t", "syntax"), (".btree delete t 1 2", "syntax"), (".btree delete t *", "syntax"),
             (".btree range t 1", "syntax"), (".btree range t abc *", "syntax"), (".btree bulkload t 1", "syntax"),
             (".btree delete nope 1", "name"), (".btree range nope * *", "name"), (".btree bulkload nope 1 1", "name"),
             (".btree delete t 'x'", "type"), (".btree delete t NULL", "type"), (".btree range t 'a' *", "type"),
             (".btree range w 1 *", "type"), (".btree bulkload w 1 5", "type"), (".btree bulkload t 1 -1", "type"),
             (".btree bulkload t 9223372036854775807 2", "type")]
    for cmd, cat in cases:
        expect(db.send(".pool clear").ok, ".pool clear")
        r, reads, writes = t.cost(cmd)
        expect(r.kind == "ERR" and r.category == cat, cmd, "ERR " + cat, r.text())
        expect(reads == 0 and writes == 0, "%s: a refused command does no I/O" % cmd, "0 reads, 0 writes",
               "%d reads, %d writes" % (reads, writes))
    expect(db.send(".pool clear").ok, ".pool clear")
    r, reads, writes = t.cost(".btree bulkload t 9000 5")
    expect(r.kind == "ERR" and r.category == "constraint", "bulkload into a non-empty tree", "ERR constraint", r.text())
    expect(reads <= 1 and writes == 0, "a refused bulkload reads at most one page", "<= 1 read, 0 writes",
           "%d reads, %d writes" % (reads, writes))
    # P.2.4: a key over a quarter page cannot be in the tree; deleting it answers OK 0 and writes nothing
    expect(db.send(".pool clear").ok, ".pool clear")
    r, reads, writes = Tree(db, "w", "TEXT").cost(".btree delete w '%s'" % ("x" * 300))
    expect(r.status == "OK 0" and not r.rows and writes == 0, "delete of a key over a quarter page",
           "OK 0, 0 writes", "%s, %d reads, %d writes" % (r.status, reads, writes))
    expect(db.send(".page count").status == pages, "no page was allocated by any refused command", pages)
