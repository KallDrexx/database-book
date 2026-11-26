"""Chapter 23: synchronous commit (Project P.3). With --sync-commit a primary does not answer a command that logged records until a
connected secondary has applied them ("remote apply"). Asynchronous commit (no flag) answers at once."""
import time

from dbtest.failover import expect_no_reply, finish_command, pause, resume, start_command, stats, status
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import same_log, same_pages, sync, wait_for
from dbtest.walmodel import Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]


def _sync_cluster(ctx, secondaries, preload=20):
    """A --sync-commit primary and `secondaries` secondaries; the secondaries come first, because the primary's first writes wait for one."""
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary(flags=["--sync-commit"])
    for i in range(secondaries):
        cl.start_secondary("s%d" % (i + 1))
    wait_for(lambda: status(p.db)["secondaries"] == secondaries, "the secondaries to connect", 20)
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, ctx.rng, preload)
    return cl, p, t


def test_a_commit_is_visible_on_the_secondary_when_the_primary_answers(ctx):
    """P.3.2: with --sync-commit and one secondary, the row is there the moment OK arrives: no polling, no waiting, on every statement."""
    rng = ctx.rng
    cl, p, t = _sync_cluster(ctx, 1)
    s = cl.db("s1")
    expect(status(p.db)["sync_commit"] == "on", "the primary reports sync_commit=on", "on", status(p.db))
    expect(status(s)["sync_commit"] == "off", "a secondary reports sync_commit=off", "off", status(s))
    waits0 = stats(p.db)["sync_waits"]
    changed = 0
    for i in range(45):
        sql, want = t.op(rng)
        r = p.db.send(sql, timeout=30)
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 80), want, trunc(r.text()))
        if r.kind == "OK" and r.status != "OK 0":
            changed += 1                     # it changed a row, so it logged records and had to wait
        got = s.send("SELECT id, v, s FROM t ORDER BY id", timeout=30)         # at once, no polling
        expect(got.kind == "OK" and got.cells() == t.expected_rows(),
               "statement %d (%s): the secondary shows the state the primary just acknowledged" % (i, trunc(sql, 60)),
               "%d rows" % len(t.rows), "%d rows" % len(got.rows))
    waits = stats(p.db)["sync_waits"] - waits0
    expect(changed <= waits <= 45, "every write that changed rows waited once, and no command waited twice (P.3.6)",
           "%d..45" % changed, waits)
    st = status(p.db)
    expect(st["applied_lsn"] >= status(s)["applied_lsn"] and st["lag"] == 0, "the primary knows the secondary applied everything", "lag 0", st)
    same_pages(p.db, s, "after synchronous commits")
    same_log(p.db, s, "after synchronous commits")


def test_asynchronous_commit_does_not_wait(ctx):
    """P.3: without --sync-commit no command waits, even with a secondary that is paused; sync_waits stays 0."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    s = cl.start_secondary("s1")
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, rng, 15)
    sync(cl)
    pause(s.db)
    try:
        t0 = time.monotonic()
        run_batch(p.db, t, rng, 20)
        expect(time.monotonic() - t0 < 5.0, "20 statements with a paused secondary answered at once", "< 5 s", "slow")
        expect(status(p.db)["lag"] > 0, "the paused secondary is behind", "lag > 0", status(p.db))
    finally:
        resume(s.db)
    sync(cl)
    expect(stats(p.db)["sync_waits"] == 0, "an asynchronous primary never waits", 0, stats(p.db))
    t.check(s.db, "after the secondary woke up", rng)


def test_a_commit_waits_for_a_secondary_that_is_down(ctx):
    """P.3.2: with the only secondary gone, a write is not answered; it is answered once a secondary is back and has applied it. The write
    is in the primary's log meanwhile, reads still work, and nothing is lost."""
    rng = ctx.rng
    cl, p, t = _sync_cluster(ctx, 1)
    s = cl.db("s1")
    expect(p.db.send("INSERT INTO t VALUES (500001, 1, 'before')", timeout=30).status == "OK 1", "a write with a secondary connected", "OK 1", "?")
    t.rows[500001] = (1, "before")
    waits0 = stats(p.db)["sync_waits"]
    cl.kill("s1")
    sql = "INSERT INTO t VALUES (500002, 2, 'during')"
    start_command(p.db, sql)
    expect_no_reply(p.db, sql)
    t.rows[500002] = (2, "during")
    cl.start("s1")                                   # the secondary comes back (same flags, same data directory)
    r = finish_command(p.db, sql, timeout=30)
    expect(r.status == "OK 1", "the write is answered once a secondary has applied it", "OK 1", trunc(r.text()))
    got = cl.db("s1").send("SELECT id FROM t WHERE id = 500002")
    expect(got.rows == ["| 500002"], "and the secondary has the row at that moment", "| 500002", trunc(got.text()))
    expect(stats(p.db)["sync_waits"] == waits0 + 1, "the wait is counted", waits0 + 1, stats(p.db))
    t.check(p.db, "the primary", rng)
    t.check(cl.db("s1"), "the secondary", rng)
    # a read does not wait, even when no secondary is connected
    cl.kill("s1")
    r = p.db.send("SELECT COUNT(*) FROM t", timeout=5)
    expect(r.kind == "OK" and r.rows == ["| %d" % len(t.rows)], "a read is answered while no secondary is connected", "OK", trunc(r.text()))
    r = p.db.send(".replication status", timeout=5)
    expect(r.kind == "OK", "so is .replication status", "OK", trunc(r.text()))
    st = status(p.db)
    expect(not st["connected"] and st["secondaries"] == 0, "the primary reports no secondary", "secondaries=0", st)


def test_the_first_secondary_to_apply_releases_the_commit(ctx):
    """P.3.4: the wait is for one secondary, not for all: with one of two secondaries paused, commits are answered at once."""
    rng = ctx.rng
    cl, p, t = _sync_cluster(ctx, 2)
    pause(cl.db("s2"))
    try:
        t0 = time.monotonic()
        run_batch(p.db, t, rng, 20)
        expect(time.monotonic() - t0 < 10.0, "commits are answered while one secondary is paused", "< 10 s", "slow")
        t.check(cl.db("s1"), "the secondary that is running", rng)
        expect(status(p.db)["lag"] > 0, "the primary's applied_lsn is that of the slowest secondary", "lag > 0", status(p.db))
    finally:
        resume(cl.db("s2"))
    sync(cl, timeout=60)
    t.check(cl.db("s2"), "the secondary that was paused", rng)


def test_sync_commit_needs_secondaries_to_wait_for(ctx):
    """P.3.1: --sync-commit means something only to a process that accepts secondaries (--listen with a real port). Elsewhere it is ignored."""
    db = ctx.new_db(["--sync-commit"] + FLAGS, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 10)
    st = status(db)
    expect(st["sync_commit"] == "off", "a process that does not listen reports sync_commit=off", "off", st)
    t.check(db, "a database with --sync-commit and no --listen", ctx.rng)
    db2 = ctx.new_db(["--sync-commit", "--listen", "0"] + FLAGS, data_dir=ctx.tmpdir())    # chapter 1's flag test does this
    expect(db2.send(".ping").status == "OK pong", "--listen 0 with --sync-commit starts", "OK pong", "?")


def test_no_acknowledged_write_is_lost_when_the_primary_dies(ctx):
    """P.3.2, P.4: a statement that was answered OK by a synchronous primary is on at least one secondary. Kill the primary at once,
    promote the most advanced secondary, and every acknowledged write is there."""
    rng = ctx.rng
    cl, p, t = _sync_cluster(ctx, 2, preload=10)
    run_batch(p.db, t, rng, 40)
    cl.kill("primary")
    sts = {n: status(cl.db(n)) for n in ("s1", "s2")}
    best = max(sts, key=lambda n: sts[n]["applied_lsn"])
    r = cl.db(best).send(".promote", timeout=30)
    expect(r.status == "OK", ".promote on the most advanced secondary (%s)" % best, "OK", trunc(r.text()))
    t.check(cl.db(best), "the promoted secondary holds every acknowledged statement", rng)
    r = cl.db(best).send("INSERT INTO t VALUES (777001, 1, 'new')", timeout=30)
    expect(r.status == "OK 1", "and it takes writes", "OK 1", trunc(r.text()))
