"""Chapter 24: transactions and replicas (Project P.10). A secondary applies a transaction only when its COMMIT or ABORT has arrived, so it never
shows uncommitted data, even when the primary's log has flushed part of the transaction; with --sync-commit the wait moves to COMMIT; a primary
sends no snapshot while a transaction that has logged records is open; a secondary accepts BEGIN for reading."""
import time

from dbtest import gen
from dbtest.failover import status, stats
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import repl_stats, same_pages, same_rows, status as rstatus, sync, wait_for
from dbtest.txnmodel import TxTable, ok, txn_status
from dbtest.walmodel import Log

FLAGS = ["--page-size", "1024", "--pool-size", "8"]


def _pair(ctx, primary_flags=()):
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary(flags=list(primary_flags))
    s = cl.start_secondary("s1")
    t = TxTable()
    t.create(p.db)
    return cl, p, s, t


def _load(p, t, rng, n=30):
    for _ in range(n):
        sql, want = t.op(rng)
        ok(p.db, sql, want)
    t.committed = dict(t.rows)


def _wait_received(s, lsn):
    wait_for(lambda: rstatus(s.db)["received_lsn"] >= lsn, "the secondary to receive LSN %d" % lsn, 20)


def test_a_secondary_never_shows_an_open_transaction(ctx):
    """P.10.1: the primary's log flushes part of a big transaction (the pool is small), the secondary receives it and still shows the old state;
    after COMMIT it shows all of it; after ROLLBACK its state is what it was, and its pages match the primary's."""
    rng = ctx.rng
    cl, p, s, t = _pair(ctx)
    _load(p, t, rng)
    sync(cl)
    for ending in ("COMMIT", "ROLLBACK", "COMMIT", "ROLLBACK"):
        applied0 = rstatus(s.db)["applied_lsn"]
        t.begin(p.db)
        for _ in range(35):
            sql, want = t.op(rng, text_max=200)
            ok(p.db, sql, want)
        lsn = Log(p.db).stats()["flushed_lsn"]
        expect(lsn > applied0 + 10, "the primary's log flushed part of the transaction (flushed_lsn %d)" % lsn, "> %d" % (applied0 + 10), lsn)
        _wait_received(s, lsn)
        st = rstatus(s.db)
        expect(st["received_lsn"] > applied0 and st["applied_lsn"] == applied0,
               "%s: the secondary holds records of the open transaction but applied none of them" % ending, "applied_lsn == %d" % applied0, st)
        got = ok(s.db, "SELECT id, v, s FROM t ORDER BY id", "OK*", timeout=30).cells()
        expect(got == [[str(i), str(v), x] for i, (v, x) in sorted(t.committed.items())],
               "%s: a read on the secondary sees the committed state only" % ending, "%d rows" % len(t.committed), "%d rows" % len(got))
        expect(txn_status(s.db)["active"] is False, "the secondary has no transaction of its own", "active=false", txn_status(s.db))
        if ending == "COMMIT":
            t.commit(p.db)
        else:
            t.rollback(p.db)
        sync(cl)
        got = ok(s.db, "SELECT id, v, s FROM t ORDER BY id", "OK*", timeout=30).cells()
        expect(got == t.expected_rows(), "after %s the secondary shows %s" % (ending, "all of it" if ending == "COMMIT" else "the old state"),
               "%d rows" % len(t.rows), "%d rows" % len(got))
        same_pages(p.db, s.db, "after " + ending)
    t.check(s.db, "the secondary at the end", rng)


def test_with_sync_commit_the_wait_is_at_commit(ctx):
    """P.10.2: statements of a transaction on a --sync-commit primary are answered at once (nothing of them can be applied yet) and do not count
    as waits; COMMIT and ROLLBACK wait for the secondary, and the data is visible there as soon as they answer."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary(flags=["--sync-commit"])
    s = cl.start_secondary("s1")
    wait_for(lambda: status(p.db)["secondaries"] == 1, "the secondary to connect", 20)
    t = TxTable()
    t.create(p.db)
    _load(p, t, rng, 15)
    w0 = stats(p.db)["sync_waits"]
    t.begin(p.db)
    t0 = time.monotonic()
    for _ in range(25):
        sql, want = t.op(rng, text_max=150)
        ok(p.db, sql, want)
    expect(time.monotonic() - t0 < 10, "25 statements answered without waiting for the secondary", "< 10 s", time.monotonic() - t0)
    w1 = stats(p.db)["sync_waits"]
    expect(w1 == w0, "statements inside the transaction made no wait", w0, w1)
    t.commit(p.db)
    w2 = stats(p.db)["sync_waits"]
    expect(w2 == w1 + 1, "COMMIT waited once", w1 + 1, w2)
    got = ok(s.db, "SELECT id, v, s FROM t ORDER BY id", "OK*", timeout=30).cells()      # at once, no polling
    expect(got == t.expected_rows(), "the secondary shows the transaction the moment COMMIT answers", "%d rows" % len(t.rows), "%d rows" % len(got))
    t.begin(p.db)
    for _ in range(12):
        sql, want = t.op(rng, text_max=150)
        ok(p.db, sql, want)
    t.rollback(p.db)
    expect(stats(p.db)["sync_waits"] == w2 + 1, "ROLLBACK waited once", w2 + 1, stats(p.db)["sync_waits"])
    got = ok(s.db, "SELECT id, v, s FROM t ORDER BY id", "OK*", timeout=30).cells()
    expect(got == t.expected_rows(), "and the secondary shows the state after the rollback at once", "%d rows" % len(t.rows), "%d rows" % len(got))
    # a transaction that wrote nothing waits for nothing
    ok(p.db, "BEGIN")
    ok(p.db, "SELECT id FROM t", "OK*")
    ok(p.db, "COMMIT")
    expect(stats(p.db)["sync_waits"] == w2 + 1, "a read-only transaction does not wait", w2 + 1, stats(p.db)["sync_waits"])


def test_no_snapshot_while_a_transaction_is_open(ctx):
    """P.10.3: a secondary that needs a base snapshot while the primary has an open transaction with records is served after the transaction ends;
    until then the primary has sent no snapshot, and the secondary shows nothing of the transaction when it catches up."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    t = TxTable()
    t.create(p.db)
    _load(p, t, rng, 25)
    p.db.restart()                                   # a graceful stop retires the log: a new secondary cannot be fed from it (chapter 22, P.5)
    t.begin(p.db)
    for _ in range(30):
        sql, want = t.op(rng, text_max=200)
        ok(p.db, sql, want)
    ok(p.db, ".pool flush", "OK*")                 # the data file now holds pages of the open transaction
    s = cl.start_secondary("s1")                    # an empty data directory: it needs a snapshot
    time.sleep(1.5)
    ps = repl_stats(p.db)
    expect(ps["snapshots_sent"] == 0, "no snapshot was sent while the transaction was open", 0, ps)
    expect(repl_stats(s.db)["snapshots_installed"] == 0 and rstatus(s.db)["applied_lsn"] == 0,
           "the secondary has installed nothing", "applied_lsn 0", rstatus(s.db))
    t.commit(p.db)
    sync(cl, timeout=40)
    expect(repl_stats(p.db)["snapshots_sent"] >= 1, "after COMMIT the snapshot was sent", ">= 1", repl_stats(p.db))
    got = ok(s.db, "SELECT id, v, s FROM t ORDER BY id", "OK*", timeout=30).cells()
    expect(got == t.expected_rows(), "the secondary holds the committed transaction", "%d rows" % len(t.rows), "%d rows" % len(got))
    t.check(s.db, "the new secondary", rng)


def test_a_secondary_accepts_transaction_statements_for_reading(ctx):
    """P.10.4: BEGIN, COMMIT and ROLLBACK are accepted on a secondary and change nothing; a write inside it is ERR readonly."""
    rng = ctx.rng
    cl, p, s, t = _pair(ctx)
    _load(p, t, rng, 10)
    sync(cl)
    lsn = Log(s.db).stats()["lsn"]
    ok(s.db, "BEGIN")
    ok(s.db, "SELECT id FROM t", "OK*")
    r = s.db.send("INSERT INTO t VALUES (9999, 1, 'x')")
    expect(r.kind == "ERR" and r.category == "readonly", "a write inside it is refused", "ERR readonly", trunc(r.text()))
    ok(s.db, "COMMIT")
    ok(s.db, "BEGIN")
    ok(s.db, "ROLLBACK")
    expect(Log(s.db).stats()["lsn"] == lsn, "the secondary's log did not move", lsn, Log(s.db).stats())
    ok(p.db, "INSERT INTO t VALUES (9998, 1, 'y')", "OK 1")
    t.rows[9998] = (1, "y")
    sync(cl)
    t.check(s.db, "the secondary goes on following", rng)
