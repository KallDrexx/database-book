"""Chapter 10: indexes survive restarts and crashes after a flush (Project P.3)."""
from dbtest.heapmodel import expect
from dbtest.indexmodel import Ix, IndexedTable

COLS = [("id", "INTEGER"), ("g", "INTEGER"), ("s", "TEXT"), ("r", "REAL")]


def _build(ctx, flags, n=1200):
    rng = ctx.rng
    db = ctx.new_db(flags)
    ix = Ix(db)
    t = IndexedTable(ix, "t", COLS, pk=["id"]).create()
    t.add_index("ig", ["g"])
    t.add_index("igs", ["g", "s"], unique=True)
    for i in range(n):
        t.insert((i, rng.randint(0, 20), "s%d" % i if rng.random() < .9 else None, rng.choice([None, 1.5, -2.0])))
    for rid in rng.sample(sorted(t.rows), 150):
        t.delete(rid)
    for rid in rng.sample(sorted(t.rows), 150):
        row = t.rows[rid]
        t.update(rid, (row[0], rng.randint(0, 20), row[2], row[3]))
    return db, ix, t


def test_indexes_survive_graceful_restarts(ctx):
    flags = ["--page-size", "1024", "--pool-size", "16"]
    db, ix, t = _build(ctx, flags)
    t.check_all(ctx.rng, "before the restart", probes=20)
    db.restart(flags)
    t.check_all(ctx.rng, "after the restart", probes=40)
    # constraints survive too, and the restarted database keeps maintaining its indexes
    for rid, row in list(t.rows.items())[:20]:
        t.insert((row[0], 99, "fresh", None), "duplicate primary key after restart: ")
    for i in range(3000, 3200):
        t.insert((i, i % 21, "n%d" % i, None))
    db.restart(flags)
    t.check_all(ctx.rng, "after a second restart", probes=40)
    # a dropped index stays dropped, and its name can be reused
    t.drop_index("ig")
    db.restart(flags)
    r = db.send(".lookup t ig 1")
    expect(r.kind == "ERR" and r.category == "name", "a dropped index is gone after a restart", "ERR name", r.status)
    t.add_index("ig", ["g", "r"])
    t.check_all(ctx.rng, "with the re-created index", probes=20)


def test_flushed_indexes_survive_a_crash(ctx):
    flags = ["--page-size", "1024"]
    db, ix, t = _build(ctx, flags, n=800)
    expect(db.send(".pool flush").ok, ".pool flush")
    db.crash(flags)
    t.check_all(ctx.rng, "after the crash", probes=30)


def test_table_and_index_catalogs_with_many_indexes(ctx):
    """Several tables, each with several indexes, interleaved; everything is still there after a restart."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "32"]
    db = ctx.new_db(flags)
    ix = Ix(db)
    tables = []
    for k in range(8):
        t = IndexedTable(ix, "tab%d" % k, COLS, pk=["id"] if k % 2 == 0 else ()).create()
        t.add_index("i%d_g" % k, ["g"])
        t.add_index("i%d_sg" % k, ["s", "g"], unique=bool(k % 3 == 0))
        tables.append(t)
    for i in range(600):
        t = rng.choice(tables)
        t.insert((i, rng.randint(0, 9), "s%d" % i, None))
    db.restart(flags)
    for t in tables:
        t.check_all(rng, "after the restart", probes=15)
    # dropping one table takes its indexes with it and leaves the others alone
    victim = tables.pop(3)
    r = db.send(".table drop " + victim.name)
    expect(r.ok, ".table drop", "OK", r.text())
    for n in victim.indexes:
        r = db.send(".index stats " + n)
        expect(r.kind == "ERR" and r.category == "name", "index %s must go with its table" % n, "ERR name", r.status)
    for t in tables:
        t.check_all(rng, "after dropping a table", probes=15)
