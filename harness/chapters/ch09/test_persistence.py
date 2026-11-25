"""Chapter 9: deletes and bulk loads survive restarts and a crash after a flush (Project P.3), and a small
pool is enough (P.3.7)."""
from dbtest.btreemodel import Tree, new_model
from dbtest.heapmodel import expect

FLAGS = ["--page-size", "1024", "--pool-size", "16"]


def test_deleted_and_loaded_trees_survive_graceful_restarts(ctx):
    """Rounds of bulk load, insert, delete and restart: the same entries and the same shape after each restart."""
    rng = ctx.rng
    db = ctx.new_db(FLAGS)
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    t.bulkload(0, 8000)
    for k in range(8000):
        m.insert(k, k)
    for rnd in range(4):
        t.bulk_delete(m, rng.sample(range(-500, 9000), 2500))
        t.bulk_insert(m, [(rng.randrange(-500, 9000), rnd) for _ in range(1500)])
        t.check_all(m, 9, 1024, "round %d" % rnd, div=3)
        before = t.stats()
        db.restart(FLAGS)
        expect(t.stats() == before, "stats after restart %d" % rnd, before, t.stats())
        t.check_all(m, 9, 1024, "round %d after restart" % rnd, div=3, probes=rng.sample(range(-500, 9000), 400))
        t.verify_ranges(m, [(None, None), (1000, 1500), (7900, None)], "round %d" % rnd)
    # emptied, restarted, bulk loaded again
    t.bulk_delete(m, sorted(m.d))
    db.restart(FLAGS)
    expect(t.stats() == {"height": 1, "nodes": 1, "leaves": 1, "keys": 0}, "an emptied tree survives a restart as one leaf")
    t.bulkload(5, 3000)
    db.restart(FLAGS)
    expect(t.range() == [(k, k) for k in range(5, 3005)], "a bulk load after emptying, after a restart")


def test_flushed_deletes_and_bulk_loads_survive_a_crash(ctx):
    """After .pool flush a kill -9 loses nothing: not the bulk load, not the deletes, not the merged pages."""
    rng = ctx.rng
    db = ctx.new_db(FLAGS)
    a, ma = Tree(db, "a", "INTEGER").create(), new_model()
    b, mb = Tree(db, "b", "TEXT").create(), new_model()
    a.bulkload(0, 6000)
    for k in range(6000):
        ma.insert(k, k)
    a.bulk_delete(ma, rng.sample(range(6000), 4500))
    b.bulk_insert(mb, [("key%05d" % rng.randrange(20000), i) for i in range(3000)])
    b.bulk_delete(mb, rng.sample(sorted(mb.d), len(mb) * 3 // 4))
    expect(db.send(".pool flush").ok, ".pool flush")
    db.crash(FLAGS)
    a.check_all(ma, 9, 1024, "a after the crash", probes=range(6000), div=3)
    b.check("b after the crash")
    b.verify_ranges(mb, [(None, None)], "b after the crash")
    a.verify_ranges(ma, [(None, None), (100, 900)], "a after the crash")


def test_refused_commands_leave_no_trace(ctx):
    """P.4: after a series of refused delete, range and bulkload commands the trees, the registry and the
    page count are exactly as before."""
    db = ctx.new_db(["--page-size", "1024"])
    t, w = Tree(db, "t", "INTEGER").create(), Tree(db, "w", "TEXT").create()
    t.bulkload(1, 700)
    w.insert("a", 1)
    pages = db.send(".page count").status
    st_t, st_w = t.stats(), w.stats()
    refused = [".btree delete t x", ".btree delete t 1.5", ".btree delete nope 1", ".btree range t * 'a'",
               ".btree range w 1 *", ".btree bulkload t 5000 3", ".btree bulkload t 1 0", ".btree bulkload w 1 3",
               ".btree bulkload t 1 -2", ".btree bulkload nope 1 1", ".btree bulkload t 9223372036854775807 2"]
    for cmd in refused:
        expect(db.send(cmd).kind == "ERR", cmd + " is refused")
    db.restart(["--page-size", "1024"])
    expect(db.send(".page count").status == pages, "page count unchanged", pages, db.send(".page count").status)
    expect(t.stats() == st_t and w.stats() == st_w, "stats unchanged", (st_t, st_w), (t.stats(), w.stats()))
    expect(t.range(1, 3) == [(1, 1), (2, 2), (3, 3)] and w.range() == [("a", 1)], "entries unchanged")


def test_delete_range_and_bulkload_work_with_eight_frames(ctx):
    """P.3.7: --pool-size 8 on a tree of height 3: every command works, and afterwards all 8 frames can be pinned."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8", "--eviction", "lru"]
    db = ctx.new_db(flags)
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    t.bulkload(0, 30_000)
    for k in range(30_000):
        m.insert(k, k)
    h = t.stats()["height"]
    expect(3 <= h <= 4, "the test wants a tree of height 3 or 4", "3..4", h)
    t.bulk_delete(m, rng.sample(range(30_000), 20_000))           # merges and borrows at every level
    t.bulk_insert(m, [(rng.randrange(30_000), 1) for _ in range(5000)])
    t.check_all(m, 9, 1024, "pool of 8", probes=rng.sample(range(30_000), 200), div=3)
    t.verify_ranges(m, [(None, None), (100, 200), (None, 50), (29_900, None)], "pool of 8")
    c = Tree(db, "c", "INTEGER").create()
    c.bulkload(0, 20_000)
    expect(c.stats()["keys"] == 20_000, "bulkload with a pool of 8 frames")
    c.check("bulkload with a pool of 8")
    for pid in range(1, 9):
        expect(db.send(".pool pin %d" % pid).ok, "all 8 frames can be pinned: no command leaked a pin")
    for pid in range(1, 9):
        db.send(".pool unpin %d" % pid)
