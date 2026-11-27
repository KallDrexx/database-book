"""Chapter 23: failover (Project P.4, P.5). `.promote` turns a secondary into a primary on the next timeline; the other secondaries can
follow the new primary; a node whose history is not a prefix of the new primary's is refused rather than overwritten."""
import os
import shutil

from dbtest.failover import expect_no_reply, finish_command, pause, resume, start_command, stats, status, wait_follows
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import same_log, same_pages, same_rows, sync, wait_for
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]


def _cluster(ctx, secondaries=2, preload=40, primary_flags=(), secondary_flags=()):
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary(flags=primary_flags)
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, ctx.rng, preload)
    for i in range(secondaries):
        cl.start_secondary("s%d" % (i + 1), flags=secondary_flags)
    sync(cl)
    return cl, p, t


def _promote(db):
    r = db.send(".promote", timeout=30)
    expect(r.status == "OK" and not r.rows, ".promote answers a bare OK", "OK", trunc(r.text()))


def _is_diverged(db, what):
    """P.5.5: the process says so in `.replication status`, and answers every command that touches the database with ERR replication."""
    st = status(db)
    expect(st["diverged"] and not st["connected"] and st["role"] == "secondary", "%s reports diverged=true, connected=false" % what,
           "diverged", st)
    for sql in ("SELECT id FROM t", "INSERT INTO t VALUES (888001, 1, 'x')", ".scan t", ".table list", ".stats", ".page count"):
        r = db.send(sql)
        expect(r.kind == "ERR" and r.category == "replication", "%s: %s" % (what, sql), "ERR replication", trunc(r.text()))
    for sql in (".ping", ".replication status", ".replication stats", ".wal stats", ".recovery stats"):
        r = db.send(sql)
        expect(r.kind == "OK", "%s still answers %s" % (what, sql), "OK", trunc(r.text()))
    r = db.send(".promote")
    expect(r.kind == "ERR" and r.category == "replication", "%s: a diverged secondary is not promoted" % what, "ERR replication", trunc(r.text()))


def test_promote_makes_a_primary_on_the_next_timeline(ctx):
    """P.4.1: after the primary is killed, `.promote` on a secondary answers OK, it reports role=primary and timeline=2, holds everything
    it had applied, takes writes, and its log shows the TIMELINE record that starts the new history."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 1)
    s = cl.db("s1")
    expect(status(s)["timeline"] == 1 and status(p.db)["timeline"] == 1, "a new database is on timeline 1", 1, status(s))
    old_lsn = status(s)["applied_lsn"]
    cl.kill("primary")
    st = status(s)
    expect(not st["connected"], "the secondary sees the primary go", "connected=false", st)
    _promote(s)
    st = status(s)
    expect(st["role"] == "primary" and st["timeline"] == 2 and not st["connected"] and st["secondaries"] == 0 and not st["diverged"],
           "after .promote: role=primary, timeline=2, nobody connected", "primary, 2", st)
    expect(st["primary_lsn"] == st["received_lsn"] == st["applied_lsn"] == old_lsn + 1 and st["lag"] == 0,
           "the new history starts with one record after the old one: LSN %d" % (old_lsn + 1), old_lsn + 1, st)
    log = Log(s).dump()
    tail = [r for r in log if r[0] > old_lsn]
    expect(len(tail) == 1 and tail[0][1] == "TIMELINE" and tail[0][2] is None and tail[0][0] == old_lsn + 1,
           "the log gets exactly one TIMELINE record, at LSN %d, naming no page" % (old_lsn + 1), "[%d|TIMELINE|-]" % (old_lsn + 1), tail)
    t.check(s, "the promoted secondary holds what the primary had acknowledged", rng)
    run_batch(s, t, rng, 25)
    t.check(s, "and takes writes", rng)
    st = status(s)
    expect(st["primary_lsn"] > old_lsn + 1 and st["timeline"] == 2, "its LSN goes on from the TIMELINE record", "> %d" % (old_lsn + 1), st)
    r = s.send(".promote")
    expect(r.kind == "ERR" and r.category == "replication", "a primary is not promoted again", "ERR replication", trunc(r.text()))
    r = s.send(".promote now")
    expect(r.kind == "ERR" and r.category == "syntax", ".promote takes no argument", "ERR syntax", trunc(r.text()))


def test_a_promoted_node_restarted_as_primary_keeps_its_timeline(ctx):
    """P.4.4: the timeline is remembered across a graceful restart (which retires the log) and across a crash."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 1)
    s = cl.db("s1")
    cl.kill("primary")
    _promote(s)
    run_batch(s, t, rng, 10)
    lsn = status(s)["primary_lsn"]
    s.stop()
    cl.reconfigure("s1")                              # same data directory, now with no --replicate-from: an ordinary primary
    st = status(s)
    expect(st["role"] == "primary" and st["timeline"] == 2 and st["primary_lsn"] == lsn,
           "after a graceful restart: primary, timeline 2, same LSN", "primary, 2, %d" % lsn, st)
    t.check(s, "after the restart", rng)
    run_batch(s, t, rng, 10)
    lsn = status(s)["primary_lsn"]
    cl.kill("s1")
    cl.reconfigure("s1")
    st = status(s)
    expect(st["role"] == "primary" and st["timeline"] == 2 and st["primary_lsn"] == lsn, "after a crash: still timeline 2", "2", st)
    t.check(s, "after the crash", rng)


def test_the_other_secondary_follows_the_new_primary(ctx):
    """P.4.2, P.5.6: a secondary that was following the dead primary is restarted with --replicate-from pointing at the promoted node.
    It resumes without a snapshot, is on timeline 2 and keeps following. A promoted node accepts secondaries only through its --listen."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 2)
    cl.kill("primary")
    s1, s2 = cl.db("s1"), cl.db("s2")
    expect(status(s1)["applied_lsn"] == status(s2)["applied_lsn"], "the two secondaries were equal", "equal", (status(s1), status(s2)))
    _promote(s1)
    run_batch(s1, t, rng, 20)
    s2.stop()
    cl.reconfigure("s2", follow="s1")
    wait_follows(cl, "s2", "s1")
    st = status(s2)
    expect(st["role"] == "secondary" and st["timeline"] == 2 and st["connected"], "s2 follows s1 on timeline 2", "timeline 2", st)
    expect(stats(s2)["snapshots_installed"] == 0 and stats(s1)["snapshots_sent"] == 0, "no snapshot: the log served it", 0, (stats(s2), stats(s1)))
    expect(status(s1)["secondaries"] == 1 and status(s1)["connected"], "the new primary has one secondary", 1, status(s1))
    t.check(s2, "the follower", rng)
    same_rows(s1, s2, "the follower")
    same_pages(s1, s2, "the follower")
    same_log(s1, s2, "the follower")
    run_batch(s1, t, rng, 20)
    wait_follows(cl, "s2", "s1")
    t.check(s2, "the follower keeps following", rng)
    r = s2.send("INSERT INTO t VALUES (888002, 1, 'x')")
    expect(r.kind == "ERR" and r.category == "readonly", "and is still read-only", "ERR readonly", trunc(r.text()))


def test_a_returning_old_primary_without_divergent_writes_follows(ctx):
    """P.5.6: an old primary whose log is a prefix of the new primary's history is not refused: everything it had was shipped. It
    restarts as a secondary of the new primary, receives the TIMELINE record, and is on timeline 2."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 1)
    s1 = cl.db("s1")
    cl.kill("primary")
    _promote(s1)
    run_batch(s1, t, rng, 20)
    cl.reconfigure("primary", follow="s1")
    old = p.db
    wait_follows(cl, "primary", "s1")
    st = status(old)
    expect(st["role"] == "secondary" and st["timeline"] == 2 and not st["diverged"] and st["connected"],
           "the old primary is a secondary on timeline 2", "secondary, 2", st)
    expect(stats(old)["snapshots_installed"] == 0, "it needed no snapshot", 0, stats(old))
    t.check(old, "the old primary after it rejoined", rng)
    same_rows(s1, old, "the old primary after it rejoined")
    same_log(s1, old, "the old primary after it rejoined")
    r = old.send("INSERT INTO t VALUES (888003, 1, 'x')")
    expect(r.kind == "ERR" and r.category == "readonly", "and it is read-only now", "ERR readonly", trunc(r.text()))


def test_divergent_histories_are_refused_not_overwritten(ctx):
    """P.5: an old primary with writes that never left it (its only secondary was down when they were made), and a secondary that is
    ahead of the node that was promoted, both report ERR replication: diverged. Neither is changed, neither receives a snapshot, and
    the new primary does not change."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 2)
    cl.kill("s1")                                          # s1 will be the one that is promoted: it is behind
    wait_for(lambda: status(p.db)["secondaries"] == 1, "the primary to notice s1 left", 10)
    run_batch(p.db, t, rng, 25)                            # shipped to s2 only
    sync(cl, ["s2"])
    lost = Table()
    lost.rows, lost.next_id = dict(t.rows), t.next_id      # what the old primary, and s2, hold
    old_lsn = status(p.db)["primary_lsn"]
    cl.kill("primary")
    cl.start("s1")                                         # the old flags: a secondary of a primary that is gone
    s1 = cl.db("s1")
    expect(status(s1)["applied_lsn"] < old_lsn, "s1 is behind the old primary", "< %d" % old_lsn, status(s1))
    cl.kill("s2")                                          # s2 stays down until s1 is the primary
    _promote(s1)
    keep = Table()
    keep.rows = {int(c[0]): (int(c[1]), c[2]) for c in s1.send("SELECT id, v, s FROM t").cells()}
    keep.next_id = lost.next_id
    run_batch(s1, keep, rng, 12)
    new_lsn = status(s1)["primary_lsn"]
    counters = stats(s1)
    # (a) the old primary comes back as a secondary of s1
    cl.reconfigure("primary", follow="s1")
    old = p.db
    wait_for(lambda: status(old)["diverged"], "the old primary to be refused", 20)
    old_log = Log(old).dump()
    _is_diverged(old, "the old primary")
    # (b) so does s2, which received more than s1 had
    cl.reconfigure("s2", follow="s1")
    wait_for(lambda: status(cl.db("s2"))["diverged"], "s2 to be refused", 20)
    s2_log = Log(cl.db("s2")).dump()
    _is_diverged(cl.db("s2"), "s2")
    expect(Log(old).dump() == old_log, "a diverged node writes nothing while it runs: the old primary's log is as it was", "unchanged",
           "changed")
    expect(Log(cl.db("s2")).dump() == s2_log, "nor does s2's", "unchanged", "changed")
    # nothing was sent to them, and the new primary is untouched
    ps = stats(s1)
    expect(ps == counters, "nothing (no record, no snapshot) was sent to a diverged node: the new primary's counters did not change",
           counters, ps)
    expect(status(s1)["primary_lsn"] == new_lsn and status(s1)["secondaries"] == 0, "the new primary is as it was", new_lsn, status(s1))
    keep.check(s1, "the new primary", rng)
    # the refusal is not forgotten at a restart, and it does not let the node write
    old.stop()
    cl.reconfigure("primary", follow="s1")
    wait_for(lambda: status(old)["diverged"], "the old primary to be refused again", 20)
    expect(Log(old).dump() == old_log, "stopping a diverged node gracefully did not retire its log: the records after the fork are still there",
           "unchanged", "changed")
    # repair: a diverged node starts again from an empty data directory and is fed like any new secondary
    old.stop()
    d = old.data_dir
    for name in os.listdir(d):
        path = os.path.join(d, name)
        shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
    cl.reconfigure("primary", follow="s1")
    wait_follows(cl, "primary", "s1", timeout=60)
    st = status(old)
    expect(not st["diverged"] and st["timeline"] == 2, "an empty data directory follows", "timeline 2, not diverged", st)
    keep.check(old, "the repaired node", rng)
    same_rows(s1, old, "the repaired node")


def test_timelines_are_numbered_without_gaps_or_repeats(ctx):
    """P.5.2, P.5.3: each promotion starts the next timeline. The numbering is remembered through restarts (the log forgets, the timeline does
    not) and travels in a snapshot, so a node that joined by snapshot and is promoted later is on timeline 3, never 2 again."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 2)
    cl.kill("primary")
    s1, s2 = cl.db("s1"), cl.db("s2")
    _promote(s1)                                           # timeline 2
    run_batch(s1, t, rng, 10)
    s2.stop()
    cl.reconfigure("s2", follow="s1")
    wait_follows(cl, "s2", "s1")
    s2.restart()                                           # graceful: s2's log is retired, the TIMELINE record is gone from it
    wait_follows(cl, "s2", "s1")
    expect(status(s2)["timeline"] == 2, "s2 still knows it is on timeline 2", 2, status(s2))
    # a new node joins s1 by snapshot (s1's log is retired by a graceful restart first)
    s1.stop()
    cl.reconfigure("s1")
    expect(status(s1)["timeline"] == 2 and Log(s1).stats()["records"] == 0, "s1 restarted: timeline 2, no log", 2, status(s1))
    cl.start_secondary("s3", primary="s1")
    wait_follows(cl, "s3", "s1", timeout=60)
    expect(stats(cl.db("s3"))["snapshots_installed"] == 1 and status(cl.db("s3"))["timeline"] == 2, "s3 joined by snapshot on timeline 2", 2,
           (stats(cl.db("s3")), status(cl.db("s3"))))
    s2.stop()
    cl.reconfigure("s2", follow="s1")
    wait_follows(cl, "s2", "s1")
    cl.kill("s1")
    _promote(cl.db("s3"))
    st = status(cl.db("s3"))
    expect(st["role"] == "primary" and st["timeline"] == 3, "promoting the snapshot-bootstrapped node starts timeline 3", 3, st)
    run_batch(cl.db("s3"), t, rng, 10)
    # s2 had everything s1 had; s3 had everything too, so s2 follows the new primary
    cl.db("s2").stop()
    cl.reconfigure("s2", follow="s3")
    wait_follows(cl, "s2", "s3")
    st = status(cl.db("s2"))
    expect(st["timeline"] == 3 and not st["diverged"], "s2 follows s3 on timeline 3", 3, st)
    # and the first node returns: it was a primary on timeline 2 and everything it wrote was shipped before it stopped
    cl.reconfigure("s1", follow="s3")
    wait_follows(cl, "s1", "s3")
    expect(status(cl.db("s1"))["timeline"] == 3, "the timeline-2 primary follows the timeline-3 primary", 3, status(cl.db("s1")))
    for n in ("s1", "s2"):
        t.check(cl.db(n), n, rng)
        same_rows(cl.db("s3"), cl.db(n), n)


def test_sync_commit_goes_on_after_a_promotion(ctx):
    """P.3.5: a process started with --sync-commit that is promoted waits for a secondary, like any synchronous primary. With nobody
    following it a write waits; it completes when a secondary has applied it."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 2, secondary_flags=("--sync-commit",))
    cl.kill("primary")
    s1 = cl.db("s1")
    _promote(s1)
    st = status(s1)
    expect(st["sync_commit"] == "on", "the promoted node reports sync_commit=on", "on", st)
    sql = "INSERT INTO t VALUES (666001, 1, 'waits')"
    start_command(s1, sql)
    expect_no_reply(s1, sql)
    cl.db("s2").stop()
    cl.reconfigure("s2", follow="s1", flags=("--sync-commit",))
    r = finish_command(s1, sql, timeout=30)
    expect(r.status == "OK 1", "the write is answered once s2 follows and applies it", "OK 1", trunc(r.text()))
    t.rows[666001] = (1, "waits")
    t.check(cl.db("s2"), "the secondary that released the write", rng)
    expect(stats(s1)["sync_waits"] >= 1, "the wait is counted", ">= 1", stats(s1))


def test_lag_is_reported_and_drains(ctx):
    """P.6: `lag` is primary_lsn - applied_lsn. A secondary that is stopped (its connection stays open) makes the primary's lag grow with
    every write; when it runs again, lag goes back to 0 on both sides once the writes have stopped."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 2)
    st = status(p.db)
    expect(st["lag"] == 0 and st["secondaries"] == 2, "caught up: lag 0, two secondaries", "lag 0", st)
    pause(cl.db("s2"))
    try:
        seen = []
        for _ in range(4):
            run_batch(p.db, t, rng, 5)
            st = status(p.db)
            seen.append(st["lag"])
            expect(st["connected"] and st["secondaries"] == 2, "a stopped secondary is still connected", "2", st)
        expect(seen[0] > 0 and seen == sorted(seen) and seen[-1] > seen[0], "the primary's lag grows with the writes", "increasing", seen)
    finally:
        resume(cl.db("s2"))
    wait_for(lambda: status(p.db)["lag"] == 0 and status(cl.db("s2"))["lag"] == 0, "the lag to drain", 60)
    for n in ("s1", "s2"):
        st = status(cl.db(n))
        expect(st["lag"] == 0 and st["applied_lsn"] == st["primary_lsn"], "%s: lag 0 once writes stopped" % n, 0, st)
        t.check(cl.db(n), n, rng)


def _big_insert(first, n):
    return "INSERT INTO t VALUES " + ", ".join("(%d, 1, '%s')" % (first + i, "x" * 100) for i in range(n))


def test_promotion_drops_the_statement_the_old_primary_never_finished(ctx):
    """P.4.1.3: the primary dies in the middle of a big statement, so the secondaries hold part of its records, received but not applied.
    A secondary that is promoted starts its history at the last record that ended a batch: none of the half statement is in its table
    or its log, and the other secondary, whose restart cuts the same records, follows it without being called diverged."""
    from dbtest.recmodel import send_until_death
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
    base = status(p.db)["primary_lsn"]
    expect(send_until_death(p.db, big), "the primary dies in the middle of the big statement", "death", "no death")
    s1, s2 = cl.db("s1"), cl.db("s2")
    wait_for(lambda: not status(s1)["connected"] and not status(s2)["connected"], "both secondaries to notice", 10)
    expect(status(s1)["received_lsn"] > base, "s1 holds part of the statement in its log", "> %d" % base, status(s1))
    _promote(s1)
    st = status(s1)
    expect(st["primary_lsn"] == base + 1 and st["timeline"] == 2, "the new history starts right after the last finished statement", base + 1, st)
    log = [r for r in Log(s1).dump() if r[0] >= base]
    expect([(r[0], r[1]) for r in log] == [(base, "COMMIT"), (base + 1, "TIMELINE")],
           "nothing of the half statement is in the new primary's log: ... COMMIT, TIMELINE", [(base, "COMMIT"), (base + 1, "TIMELINE")], log)
    expect(s1.send("SELECT COUNT(*) FROM t").rows == ["| 3"], "and nothing of it in its table", "| 3", "?")
    cl.kill("s2")
    cl.reconfigure("s2", follow="s1")
    wait_follows(cl, "s2", "s1", timeout=30)
    st = status(s2)
    expect(not st["diverged"] and st["timeline"] == 2, "s2 follows: its restart cut the same half statement", "timeline 2", st)
    expect(s2.send("SELECT COUNT(*) FROM t").rows == ["| 3"], "and shows none of it", "| 3", "?")
    r = s1.send(_big_insert(1000, 20), timeout=30)
    expect(r.status == "OK 20", "the new primary takes writes", "OK 20", trunc(r.text()))
    wait_follows(cl, "s2", "s1")
    same_rows(s1, s2, "s2 after following the new primary")


def test_promote_that_cannot_listen_changes_nothing(ctx):
    """P.4.1.1: a secondary started with --listen PORT binds the port when it is promoted. If the port is taken, `.promote` answers
    ERR replication and the process is still a secondary on timeline 1 with the same log; once the port is free it promotes."""
    import socket
    rng = ctx.rng
    cl, p, t = _cluster(ctx, 1)
    s = cl.db("s1")
    cl.kill("primary")
    before = status(s)
    log = Log(s).dump()
    blocker = socket.socket()
    try:
        blocker.bind(("127.0.0.1", cl.nodes["s1"].port))
        blocker.listen(1)
        r = s.send(".promote", timeout=30)
        expect(r.kind == "ERR" and r.category == "replication", ".promote while its --listen port is taken", "ERR replication",
               trunc(r.text()))
        st = status(s)
        expect(st["role"] == "secondary" and st["timeline"] == 1 and st["applied_lsn"] == before["applied_lsn"],
               "the failed promotion changed nothing: still a secondary on timeline 1", "secondary, 1", st)
        expect(Log(s).dump() == log, "and wrote no log record", "unchanged", "changed")
        r = s.send("INSERT INTO t VALUES (888004, 1, 'x')")
        expect(r.kind == "ERR" and r.category == "readonly", "and it is still read-only", "ERR readonly", trunc(r.text()))
    finally:
        blocker.close()
    _promote(s)
    st = status(s)
    expect(st["role"] == "primary" and st["timeline"] == 2, "with the port free, .promote succeeds", "primary, 2", st)
    t.check(s, "the promoted secondary", rng)
