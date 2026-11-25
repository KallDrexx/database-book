"""Chapter 11: hash tables and hash indexes survive restarts and crashes after a flush (Project P.3)."""
from dbtest import hashmodel as H
from dbtest.heapmodel import expect
from dbtest.indexmodel import Ix, IndexedTable

COLS = [("id", "INTEGER"), ("g", "INTEGER"), ("s", "TEXT"), ("r", "REAL")]


def test_hash_tables_survive_graceful_restarts(ctx):
    """Depth, splits, entries and overflow chains come back unchanged; the table keeps working afterwards."""
    rng = ctx.rng
    ps = 1024
    flags = ["--page-size", str(ps), "--pool-size", "16"]
    db = ctx.new_db(flags)
    t, m = H.Hash(db, "t", "INTEGER").create(), H.new_model()
    s, ms = H.Hash(db, "s", "TEXT").create(), H.new_model()
    bad = H.same_bucket_ints(120, target=rng.randrange(4096))
    keys = rng.sample(range(1 << 24, 1 << 26), 4000)
    t.bulk_insert(m, [(k, k) for k in keys + bad])
    texts = ["key-%d" % i for i in range(1500)]
    s.bulk_insert(ms, [(k, i) for i, k in enumerate(texts)])
    t.bulk_delete(m, rng.sample(keys, 800))
    before_t, before_s = t.stats(), s.stats()
    expect(before_t["overflow_pages"] >= 1, "the chained keys should use overflow pages", ">= 1", before_t)
    for round_ in range(3):
        db.restart(flags)
        t.warm()
        expect(t.stats() == before_t, "round %d: the structure of t after a restart" % round_, before_t, t.stats())
        expect(s.stats() == before_s, "round %d: the structure of s after a restart" % round_, before_s, s.stats())
        t.verify_gets(m, list(m.keys)[::3] + bad + [3, 4], "round %d" % round_)
        s.verify_gets(ms, texts[::4] + ["absent"], "round %d" % round_)
        more = rng.sample(range(1 << 27, 1 << 28), 600)
        t.bulk_insert(m, [(k, 1) for k in more])
        t.bulk_delete(m, rng.sample(sorted(m.d), 200))
        before_t = t.stats()
        t.check_stats(m, ps, "round %d" % round_)


def test_a_flushed_hash_structure_survives_a_crash(ctx):
    rng = ctx.rng
    flags = ["--page-size", "1024"]
    db = ctx.new_db(flags)
    t, m = H.Hash(db, "t", "INTEGER").create(), H.new_model()
    ix = Ix(db)
    tab = IndexedTable(ix, "tab", COLS, pk=["id"]).create()
    tab.add_index("hg", ["g"], hash=True)
    tab.add_index("hu", ["s"], unique=True, hash=True)
    t.bulk_insert(m, [(k, k) for k in rng.sample(range(10**6), 3000)])
    for i in range(1000):
        tab.insert((i, rng.randint(0, 30), "s%d" % i, None))
    expect(db.send(".pool flush").ok, ".pool flush")
    db.crash(flags)
    t.warm()
    t.check_stats(m, 1024, "after the crash")
    t.verify_gets(m, list(m.keys)[::2] + [-5], "after the crash")
    tab.check_all(rng, "after the crash", probes=40)
    tab.insert((5000, 3, "s7", None))          # constraints still hold
    tab.insert((5001, 3, "fresh", None))


def test_many_tables_with_hash_and_btree_indexes_interleaved(ctx):
    """Eight tables, three kinds of index, interleaved writes, a restart, one table dropped, another restart."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "32"]
    db = ctx.new_db(flags)
    ix = Ix(db)
    tabs = []
    for i in range(8):
        t = IndexedTable(ix, "t%d" % i, COLS, pk=["id"] if i % 2 == 0 else ()).create()
        t.add_index("h%d_g" % i, ["g"], hash=True)
        t.add_index("h%d_s" % i, ["s"], unique=True, hash=True)
        t.add_index("b%d_g" % i, ["g", "s"])
        tabs.append(t)
    for n in range(2400):
        t = tabs[rng.randrange(8)]
        t.insert((n, rng.randint(0, 40), "s%d" % n, rng.choice([None, 1.0])))
    for t in tabs:
        for rid in rng.sample(sorted(t.rows), 40):
            t.delete(rid)
    db.restart(flags)
    for t in tabs:
        t.check_all(rng, t.name + " after a restart", probes=15)
    gone = tabs.pop(3)
    expect(db.send(".table drop " + gone.name).ok, ".table drop")
    r = db.send(".lookup %s h3_g 1" % gone.name)
    expect(r.kind == "ERR" and r.category == "name", "a dropped table's lookups fail", "ERR name", r.status)
    db.restart(flags)
    for t in tabs:
        t.check_all(rng, t.name + " after the drop", probes=10)
    expect(db.send(".index create h3_g %s g hash" % tabs[0].name).ok, "the dropped table's index names can be reused")
