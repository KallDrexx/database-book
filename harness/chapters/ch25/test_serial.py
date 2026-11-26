"""Chapter 25 (Project P.3, P.5, P.6; Validation): randomized interleavings of several sessions. The transactions that commit must behave as if
they ran one after another in the order their COMMITs were acknowledged: every answer they got, and the final table, equal a serial
replay on a dictionary. Deadlock victims and rolled-back transactions leave nothing behind."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import Model, check_serial, ok, run_interleaved

CONFIGS = [
    (["--page-size", "4096"], 3, 8, 8),
    (["--page-size", "1024", "--pool-size", "8"], 4, 6, 20),
    (["--lock-escalation", "3"], 3, 8, 10),
]


def test_commit_order_is_a_serial_order(ctx):
    rng = ctx.rng
    total_waits = 0
    for flags, nsess, ntxn, keys in CONFIGS:
        db = ctx.new_db(flags)
        ok(db, "CREATE TABLE acct (id INTEGER PRIMARY KEY, v INTEGER, g INTEGER)")
        init = {k: (rng.randrange(100), rng.randrange(3)) for k in range(1, keys // 2 + 1)}
        ok(db, "INSERT INTO acct VALUES " + ", ".join("(%d, %d, %d)" % (k, v, g) for k, (v, g) in init.items()), "OK %d" % len(init))
        order, all_txns = run_interleaved(db, rng, nsess, ntxn, keys=keys)
        ok(db, ".session 1")
        r = ok(db, "SELECT id, v, g FROM acct ORDER BY id", "OK*")
        check_serial(order, init, r.cells())
        expect(len(order) > 0, "some transactions committed", "> 0", len(order))
        st = db.stats()
        total_waits += st["lock_waits"]
        # nothing is left locked once every transaction has ended
        rows = ok(db, ".locks").rows
        expect(rows == [], "after the last transaction ended no lock is held", "no rows", rows)
        # and the database is as the serial run says after a restart, too
        db.restart(flags)
        r2 = ok(db, "SELECT id, v, g FROM acct ORDER BY id", "OK*")
        expect(r2.cells() == r.cells(), "the table survives a restart unchanged", r.cells()[:5], r2.cells()[:5])
    expect(total_waits > 0, "the workloads were contended: some statement waited", "> 0", total_waits)
