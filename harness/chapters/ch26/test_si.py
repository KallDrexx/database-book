"""Chapter 26 (Project P.3 to P.9; Validation): randomized transactions of several sessions against a model of snapshot isolation. Every
answer (rows, counts, ERR constraint, ERR conflict) must equal the model's, the table and its numbers of live and dead versions must
equal the model's when the transactions have ended, VACUUM must remove exactly the dead versions, and nothing may change over a restart
or over a crash (a crash is a rollback of every open transaction)."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok
from dbtest.simodel import SI, check_table, run_random

CONFIGS = [
    # flags, sessions, transactions per session, keys, secondary index on g
    (["--concurrency", "mvcc"], 3, 10, 8, False),
    (["--concurrency", "mvcc", "--page-size", "1024", "--pool-size", "8"], 4, 8, 14, True),
]


def _setup(ctx, flags, with_index):
    rng = ctx.rng
    db = ctx.new_db(flags)
    ok(db, "CREATE TABLE acct (id INTEGER PRIMARY KEY, v INTEGER, g INTEGER)")
    if with_index:
        ok(db, "CREATE INDEX acct_g ON acct (g)")
    return db, rng


def test_random_transactions_match_snapshot_isolation(ctx):
    """P.3 to P.6: the answers, the final table and the numbers of versions equal the model's, and a conflict or a constraint error
    never changes anything."""
    saw = {"conflict": 0, "constraint": 0}
    for flags, nsess, ntxn, keys, with_index in CONFIGS:
        db, rng = _setup(ctx, flags, with_index)
        init = {k: (rng.randrange(100), rng.randrange(3)) for k in range(1, keys // 2 + 1)}
        ok(db, "INSERT INTO acct VALUES " + ", ".join("(%d, %d, %d)" % (k, v, g) for k, (v, g) in init.items()), "OK %d" % len(init))
        model = SI(init)
        run_random(db, model, rng, nsess, ntxn, keys)
        ok(db, ".session 1")
        dead = check_table(db, model, "after the workload")
        for line in db.transcript:
            if line[1].startswith("ERR conflict"):
                saw["conflict"] += 1
            elif line[1].startswith("ERR constraint"):
                saw["constraint"] += 1
        # VACUUM removes exactly the dead versions
        r = ok(db, "VACUUM", "OK*")
        expect(r.status == "OK %d" % dead, "VACUUM removes the %d dead versions" % dead, "OK %d" % dead, r.status)
        for k in list(model.versions):
            model.versions[k] = [v for v in model.versions[k] if v.xmax is None]
            if not model.versions[k]:
                del model.versions[k]
        check_table(db, model, "after VACUUM")
        db.restart(flags)
        check_table(db, model, "after a restart")
        if with_index:   # the index agrees with the table: every group, through the index
            for g in range(3):
                want = sorted(k for k, (v, gg) in model.table().items() if gg == g)
                r = ok(db, "SELECT id FROM acct WHERE g = %d" % g, "OK*")
                got = sorted(int(c[0]) for c in r.cells())
                expect(got == want, "index lookup g = %d after VACUUM" % g, want, got)
    expect(saw["conflict"] > 0, "the workloads produced conflicts", "> 0", saw)
    expect(saw["constraint"] > 0, "the workloads produced constraint errors", "> 0", saw)


def test_random_crashes_roll_back_open_transactions(ctx):
    """P.10: after a SIGKILL every transaction that had not committed is gone, with its versions and its deleter marks; the committed
    ones are all there. Three crashes in a row, the workload going on after each."""
    flags = ["--concurrency", "mvcc", "--page-size", "1024", "--pool-size", "8"]
    db, rng = _setup(ctx, flags, True)
    init = {k: (rng.randrange(100), rng.randrange(3)) for k in range(1, 7)}
    ok(db, "INSERT INTO acct VALUES " + ", ".join("(%d, %d, %d)" % (k, v, g) for k, (v, g) in init.items()), "OK %d" % len(init))
    model = SI(init)
    for round_ in range(3):
        sent = run_random(db, model, rng, 3, 6, 10, stop_after=rng.randrange(8, 40))
        open_now = len(model.open)
        db.crash(flags)
        model.crash()
        check_table(db, model, "after crash %d (%d transactions were open)" % (round_ + 1, open_now))
    # the recovered database is an ordinary one: finish a workload on it, and compare again
    run_random(db, model, rng, 3, 5, 10)
    check_table(db, model, "after the workload on the recovered database")
    r = ok(db, "VACUUM", "OK*")
    db.restart(flags)
    for k in list(model.versions):
        model.versions[k] = [v for v in model.versions[k] if v.xmax is None]
    check_table(db, model, "after VACUUM and a restart")
