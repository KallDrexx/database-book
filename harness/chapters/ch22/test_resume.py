"""Chapter 22: connections that break and processes that restart (Project P.4): where a secondary resumes, what it shows of a statement
whose primary died, and what a primary's restart does to its secondaries."""
import time

from dbtest.driver import DBExited
from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import send_until_death
from dbtest.replmodel import repl_stats, same_log, same_pages, same_rows, status, sync, wait_for
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]


def _cluster(ctx, flags=FLAGS, secondaries=1, preload=40):
    cl = ctx.cluster(flags)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, ctx.rng, preload)
    for i in range(secondaries):
        cl.start_secondary("s%d" % (i + 1))
    sync(cl)
    return cl, p, t


def _down_and_up(ctx, how):
    """A secondary that is stopped (`how` = crash or graceful) while the primary goes on writing, then started again: it resumes."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx)
    s = cl.db("s1")
    lsn0 = status(p.db)["primary_lsn"]
    before = repl_stats(p.db)
    expect(before["records_sent"] == lsn0, "all records so far were sent once", lsn0, before)
    if how == "crash":
        cl.kill("s1")
    else:
        s.stop()
    wait_for(lambda: not status(p.db)["connected"], "the primary to notice that its secondary left", 10)
    run_batch(p.db, t, rng, 35)
    lsn1 = status(p.db)["primary_lsn"]
    cl.start("s1")
    sync(cl)
    st = status(s)
    expect(st["applied_lsn"] == lsn1, "the secondary applied up to the primary's LSN", lsn1, st)
    expect(st["received_lsn"] >= lsn0, "its LSN numbering continued, it did not start over", ">= %d" % lsn0, st)
    r = repl_stats(s)
    expect(r["snapshots_installed"] == 0, "it resumed from its last applied LSN: no snapshot", 0, r)
    expect(r["records_applied"] <= lsn1 - lsn0 + 64, "it applied only about what it missed (not the whole log again)",
           "<= %d" % (lsn1 - lsn0 + 64), r)
    after = repl_stats(p.db)
    expect(after["snapshots_sent"] == 0, "the primary sent no snapshot", 0, after)
    expect(lsn1 - lsn0 <= after["records_sent"] - before["records_sent"] <= lsn1 - lsn0 + 64,
           "the primary sent about the records the secondary missed", "about %d" % (lsn1 - lsn0), after["records_sent"] - before["records_sent"])
    t.check(s, "after the secondary came back (%s)" % how, rng)
    same_rows(p.db, s, "after the secondary came back (%s)" % how)
    same_pages(p.db, s, "after the secondary came back (%s)" % how)
    run_batch(p.db, t, rng, 10)
    sync(cl)
    t.check(s, "and keeps following (%s)" % how, rng)


def test_a_killed_secondary_resumes_where_it_stopped(ctx):
    """P.3.5, P.4.5: a secondary killed with SIGKILL and started again on its data directory goes on from its own last applied LSN."""
    _down_and_up(ctx, "crash")


def test_a_stopped_secondary_resumes_where_it_stopped(ctx):
    """P.3.5, P.4.5: the same after a graceful stop (the secondary's log is retired, its LSN numbering is not)."""
    _down_and_up(ctx, "graceful")


def test_secondaries_reconnect_after_the_primary_restarts(ctx):
    """P.4.5, P.4.6: a primary stopped gracefully, and one killed, come back on the same port and data directory; the secondaries report connected=false
    meanwhile, connect again by themselves, and go on without a snapshot. Writes after the restart reach them."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, secondaries=2)
    for how in ("graceful", "crash"):
        run_batch(p.db, t, rng, 15)
        sync(cl)
        if how == "graceful":
            p.db.stop()
        else:
            p.db.kill()
        for n in ("s1", "s2"):
            wait_for(lambda n=n: not status(cl.db(n))["connected"], "%s to notice that the primary is gone" % n, 10)
            expect(status(cl.db(n))["role"] == "secondary", "a secondary stays a secondary", "secondary", status(cl.db(n)))
            t.check(cl.db(n), "%s reads while the primary is down (%s)" % (n, how), rng)
        p.db.start()
        for n in ("s1", "s2"):
            wait_for(lambda n=n: status(cl.db(n))["connected"], "%s to connect again (%s)" % (n, how), 20)
        run_batch(p.db, t, rng, 15)
        sync(cl)
        for n in ("s1", "s2"):
            t.check(cl.db(n), "%s after a %s primary restart" % (n, how), rng)
            expect(repl_stats(cl.db(n))["snapshots_installed"] == 0, "%s: no snapshot after a %s primary restart" % (n, how), 0, "?")
    same_pages(p.db, cl.db("s1"), "s1 at the end")


def _big_insert(first, n):
    return "INSERT INTO t VALUES " + ", ".join("(%d, 1, '%s')" % (first + i, "x" * 100) for i in range(n))


def test_a_statement_the_primary_never_finished_is_never_shown(ctx):
    """P.3.2, P.3.5: the primary is killed (by --crash-after-wal-flushes) in the middle of a big statement, after it has flushed, and so can have
    sent, part of its records. The secondaries never show any of it, not while the primary is down, not after one of them is killed and restarted, and
    not after the primary recovers (its undo is replicated: the statement ends up absent from all three)."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "4"]
    setup = ["CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)", "CREATE INDEX iv ON t (v)",
             "INSERT INTO t VALUES (1, 1, 'a'), (2, 2, 'b'), (3, 3, 'c')"]
    big = _big_insert(100, 400)
    dry = ctx.new_db(flags, data_dir=ctx.tmpdir())
    for sql in setup:
        dry.send(sql)
    f0 = Log(dry).stats()["flushes"]
    dry.send(big)
    f1 = Log(dry).stats()["flushes"]
    dry.stop()
    expect(f1 - f0 >= 4, "the big statement flushes the log several times with a pool of 4 frames", ">= 4", f1 - f0)
    die = f0 + (f1 - f0) // 2

    cl = ctx.cluster(flags)
    p = cl.start_primary(flags=["--crash-after-wal-flushes", str(die)])
    for sql in setup:
        p.db.send(sql)
    cl.start_secondary("s1")
    cl.start_secondary("s2")
    sync(cl)
    died = send_until_death(p.db, big)
    expect(died, "the primary dies in the middle of the big statement", "death", "no death")
    for n in ("s1", "s2"):
        wait_for(lambda n=n: not status(cl.db(n))["connected"], "%s to notice the death" % n, 10)
        st = status(cl.db(n))
        expect(st["applied_lsn"] <= st["received_lsn"], "%s: applied_lsn <= received_lsn" % n, "ordered", st)
        r = cl.db(n).send("SELECT COUNT(*) FROM t")
        expect(r.rows == ["| 3"], "%s shows none of the unfinished statement" % n, "| 3", trunc(r.rows))
    applied_before = status(cl.db("s1"))["applied_lsn"]
    cl.kill("s1")
    cl.start("s1")
    st = status(cl.db("s1"))
    expect(st["received_lsn"] == st["applied_lsn"] == applied_before,
           "a secondary that restarts cuts the unfinished statement from its log (no undo, no records of its own)", applied_before, st)
    expect(cl.db("s1").send("SELECT COUNT(*) FROM t").rows == ["| 3"], "and shows none of it", "| 3", "?")
    p.db.start([f for i, f in enumerate(p.db.flags) if f != "--crash-after-wal-flushes" and (i == 0 or p.db.flags[i - 1] != "--crash-after-wal-flushes")])
    sync(cl, timeout=60)
    for n in ("s1", "s2"):
        expect(cl.db(n).send("SELECT COUNT(*) FROM t").rows == ["| 3"], "%s: the statement is absent after the primary's recovery" % n, "| 3", "?")
        same_rows(p.db, cl.db(n), n)
    for n in ("s1", "s2"):
        same_log(p.db, cl.db(n), "%s after the primary's recovery" % n)
    for sql in ("INSERT INTO t VALUES (4, 4, 'd')", _big_insert(1000, 50)):
        expect(p.db.send(sql, timeout=30).kind == "OK", "the recovered primary accepts writes", "OK", "?")
    sync(cl, timeout=60)
    for n in ("s1", "s2"):
        expect(cl.db(n).send("SELECT COUNT(*) FROM t").rows == ["| 54"], "%s follows the recovered primary" % n, "| 54", "?")
        same_rows(p.db, cl.db(n), n + " at the end")
