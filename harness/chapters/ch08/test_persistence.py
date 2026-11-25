"""Chapter 8: trees survive restarts and a crash after a flush (Project P.3), and key limits (P.2)."""
from dbtest.btreemodel import Tree, new_model, rand_keys
from dbtest.heapmodel import expect


def test_trees_survive_graceful_restarts_while_they_grow(ctx):
    """Insert, restart, insert more, restart again: the tree, its height and every key are intact each time."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "16"]
    db = ctx.new_db(flags)
    trees = {"ints": (Tree(db, "ints", "INTEGER").create(), new_model(), 9),
             "words": (Tree(db, "words", "TEXT").create(), new_model(), 3 + 28 * 4)}
    for rnd in range(4):
        for name, (t, m, kb) in trees.items():
            typ = t.typ
            t.bulk_insert(m, [(k, rng.randint(0, 10 ** 6)) for k in rand_keys(rng, typ, 2500)])
            t.check_all(m, kb, 1024, "%s before restart %d" % (name, rnd))
        before = {n: t.stats() for n, (t, m, kb) in trees.items()}
        db.restart(flags)
        for name, (t, m, kb) in trees.items():
            expect(t.stats() == before[name], "%s: .btree stats after restart %d" % (name, rnd), before[name], t.stats())
            t.check_all(m, kb, 1024, "%s after restart %d" % (name, rnd), probes=rng.sample(sorted(m.d), 500))
    for name, (t, m, kb) in trees.items():
        t.verify_gets(m, sorted(m.d), name + " final")


def test_flushed_work_survives_a_crash(ctx):
    """After .pool flush a kill -9 loses nothing (the same promise as chapters 5 to 7)."""
    rng = ctx.rng
    flags = ["--page-size", "1024"]
    db = ctx.new_db(flags)
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    t.bulk_insert(m, [(k, k) for k in rand_keys(rng, "INTEGER", 4000)])
    expect(db.send(".pool flush").ok, ".pool flush")
    db.crash(flags)
    t.check_all(m, 9, 1024, "after the crash", probes=sorted(m.d))


def test_an_empty_database_with_no_trees_owns_one_page(ctx):
    """Asking about trees that do not exist allocates nothing."""
    db = ctx.new_db()
    for cmd in (".btree get nope 1", ".btree stats nope", ".btree check nope", ".btree insert nope 1 1"):
        expect(db.send(cmd).category == "name", cmd + " on a missing tree is ERR name", "ERR name")
    expect(db.send(".page count").status == "OK 1", "no pages were allocated", "OK 1")


def test_key_size_limits(ctx):
    """Keys up to P/8 encoded bytes are accepted; keys over P/4 are refused with ERR capacity and change nothing."""
    for ps in (1024, 4096):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        t, m = Tree(db, "t", "TEXT").create(), new_model()
        small = ps // 8 - 3          # an ASCII TEXT key of n bytes encodes to n + 3
        keys = ["k%05d" % i + "x" * (small - 6) for i in range(200)]
        keys += ["a" * small, "b" * small]
        t.bulk_insert(m, [(k, i) for i, k in enumerate(keys)])
        t.check_all(m, small + 3, ps, "keys of the maximum guaranteed size", probes=keys)
        before = t.stats()
        for n in (ps // 4 + 1, ps // 2, 3 * ps):
            r = t.insert("z" * n, 1)
            expect(r.kind == "ERR" and r.category == "capacity", "page size %d: a %d-byte key" % (ps, n),
                   "ERR capacity", r.text())
        expect(t.stats() == before, "a refused key changes nothing", before, t.stats())
        r = db.send(t.cmd_get("z" * (ps // 4 + 1)))
        expect(r.status == "OK 0 rows" and not r.rows, "a .btree get of an oversized key finds nothing (P.2.6)",
               "OK 0 rows", r.text())
        t.check("after the refusals")
        db.restart(["--page-size", str(ps)])
        t.warm()
        expect(db.send(".pool clear").ok, ".pool clear")
        for cmd in (t.cmd_insert("z" * (ps // 4 + 1), 1), ".btree get nope 1", ".btree insert t NULL 1",
                    ".btree insert t 'k' 1.5", ".btree insert t"):
            r, reads, writes = t.cost(cmd)
            expect(r.kind == "ERR" and reads == 0 and writes == 0,
                   "a command refused before the tree is consulted costs no I/O: " + cmd[:40], "ERR, 0 reads, 0 writes",
                   "%s, %d reads, %d writes" % (r.status, reads, writes))
        db.stop()
