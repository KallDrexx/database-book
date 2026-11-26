"""Chapter 22: base snapshots (Project P.4.2, P.5): when a secondary is sent the data file instead of the log, and what it holds afterwards."""
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import repl_stats, same_pages, same_rows, status, sync, wait_for
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]
SEGMENT = 1048576


def _insert(first, n, width):
    return "INSERT INTO t VALUES " + ", ".join("(%d, %d, '%s')" % (first + i, (first + i) % 41, "y" * width) for i in range(n))


def test_a_secondary_bootstraps_when_the_log_was_retired(ctx):
    """P.5: after a graceful stop the primary's log is gone (chapter 20), so a new secondary cannot be fed from it: it is sent a snapshot of
    the data file. The snapshot holds `page count` pages, the secondary's log starts after the snapshot's LSN, and streaming goes on from there."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, rng, 60)
    p.db.restart()
    lsn = status(p.db)["primary_lsn"]
    expect(Log(p.db).stats()["records"] == 0, "after a graceful restart the primary retains no log", 0, "?")
    pages = int(p.db.send(".page count").detail)
    s = cl.start_secondary("s1")
    sync(cl)
    ps, ss = repl_stats(p.db), repl_stats(s.db)
    expect(ps["snapshots_sent"] == 1 and ss["snapshots_installed"] == 1, "exactly one snapshot, sent and installed", "1 and 1", (ps, ss))
    expect(ps["snapshot_pages_sent"] == pages, "the snapshot is the whole data file: `page count` pages", pages, ps)
    expect(ps["records_sent"] == 0, "nothing was sent from the log (there was none)", 0, ps)
    t.check(s.db, "right after the snapshot", rng)
    same_rows(p.db, s.db, "right after the snapshot")
    same_pages(p.db, s.db, "right after the snapshot")
    first = Log(s.db).dump()
    expect(all(r[0] > lsn for r in first), "the secondary's log holds only records after the snapshot's LSN", "> %d" % lsn, trunc(first[:3]))
    run_batch(p.db, t, rng, 30)
    sync(cl)
    t.check(s.db, "streaming after a snapshot", rng)
    same_pages(p.db, s.db, "streaming after a snapshot")
    expect(repl_stats(s.db)["snapshots_installed"] == 1, "still the one snapshot", 1, "?")
    s.db.restart()                       # a graceful restart of the secondary: still no second snapshot
    sync(cl)
    expect(repl_stats(s.db)["snapshots_installed"] == 0, "the restarted secondary resumed without a snapshot", 0, repl_stats(s.db))
    t.check(s.db, "after restarting a snapshotted secondary", rng)


def test_secondaries_that_the_log_cannot_serve_get_a_snapshot(ctx):
    """P.3.6, P.5: a primary that has checkpointed and deleted old log segments cannot serve a new secondary from LSN 1, nor one that stopped before the
    oldest record it still holds. Both are sent a snapshot; the one that was only slightly behind is not."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, rng, 20)
    cl.start_secondary("lag")
    cl.start_secondary("near")
    sync(cl)
    cl.kill("lag")
    first = 100000
    for i in range(36):                                  # about 2.5 MiB of log: three segments
        r = p.db.send(_insert(first + i * 40, 40, 1500), timeout=60)
        expect(r.status == "OK 40", "the bulk insert %d" % i, "OK 40", trunc(r.text()))
        for k in range(40):
            t.rows[first + i * 40 + k] = ((first + i * 40 + k) % 41, "y" * 1500)
    t.next_id = first + 36 * 40
    sync(cl, ["near"], timeout=60)
    for _ in range(2):
        expect(p.db.send(".checkpoint", timeout=60).status == "OK", ".checkpoint", "OK", "?")
    st = Log(p.db).stats()
    expect(st["records"] < st["lsn"] and st["bytes"] < 2 * SEGMENT,
           "the checkpoints deleted old segments (the primary retains %d of %d records)" % (st["records"], st["lsn"]), "records < lsn", st)
    run_batch(p.db, t, rng, 10)
    cl.start_secondary("new")
    cl.start("lag")
    sync(cl, timeout=90)
    for n, want in (("new", 1), ("lag", 1), ("near", 0)):
        got = repl_stats(cl.db(n))["snapshots_installed"]
        expect(got == want, "%s installed %d snapshot(s)" % (n, want), want, got)
    ps = repl_stats(p.db)
    expect(ps["snapshots_sent"] == 2, "the primary sent two snapshots", 2, ps)
    pages = int(p.db.send(".page count").detail)
    expect(0 < ps["snapshot_pages_sent"] <= 2 * pages, "each snapshot is at most the data file", "<= %d" % (2 * pages), ps)
    for n in ("new", "lag", "near"):
        t.check(cl.db(n), n, rng)
        same_rows(p.db, cl.db(n), n)
        same_pages(p.db, cl.db(n), n)
    run_batch(p.db, t, rng, 15)
    sync(cl, timeout=60)
    for n in ("new", "lag", "near"):
        t.check(cl.db(n), "%s keeps following after its bootstrap" % n, rng)
    # the secondaries' own logs are bounded too: after the primary's next checkpoints, they delete what they no longer need
    for _ in range(2):
        p.db.send(".checkpoint", timeout=60)
    sync(cl, timeout=60)
    for n in ("new", "lag", "near"):
        s = Log(cl.db(n)).stats()
        expect(s["bytes"] <= 2 * SEGMENT + 200 * 1024, "%s's retained log is bounded after the primary's checkpoint" % n, "<= %d" % (2 * SEGMENT + 200 * 1024), s)
