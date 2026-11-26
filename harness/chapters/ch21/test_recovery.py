"""Chapter 21: the three phases of recovery seen from outside: redo skips what the data file already has, undo writes compensation
records, and a crash in the middle of recovery changes nothing (Project P.5, P.6)."""
import shutil

from dbtest.driver import DBExited
from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import (bad_pages, outcome, recovery_stats, rows_of, send_until_death)
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "4"]


def _big_statement(t, rng, n=200):
    rows, vals = {}, []
    for _ in range(n):
        i = t.next_id
        t.next_id += 1
        rows[i] = (rng.randint(0, 40), "row %d %s" % (i, "z" * rng.randint(10, 60)))
        vals.append("(%d, %d, '%s')" % (i, rows[i][0], rows[i][1]))
    return "INSERT INTO t VALUES " + ", ".join(vals), rows


def test_redo_skips_what_the_data_file_already_has(ctx):
    """P.5: redo applies a record only if the page's page-LSN is lower. After `.pool flush` every page is current, so a crash gives
    redo_records = 0 and redo_skipped > 0; without the flush (and a pool big enough never to write) the records must be applied."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "256"]
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    db.restart(flags)                 # a clean start: no log, and every later change is logged after this point
    run_batch(db, t, rng, 40)
    db.crash(flags)
    st = recovery_stats(db)
    expect(st["redo_records"] >= 10, "nothing was ever written to the data file: every page change must be redone", ">= 10", st)
    expect(st["undo_records"] == 0 and st["torn_pages"] == 0, "no unfinished statement, no torn page", "undo 0, torn 0", st)
    t.check(db, "after redo", rng)
    db.send(".pool flush")
    db.crash(flags)
    st = recovery_stats(db)
    expect(st["redo_records"] == 0 and st["redo_skipped"] >= 10,
           "after .pool flush every page has its changes: redo skips every record", "redo_records=0, redo_skipped >= 10", st)
    t.check(db, "after a crash that only skipped", rng)
    run_batch(db, t, rng, 10)
    db.send(".pool flush")
    run_batch(db, t, rng, 5)
    db.crash(flags)
    st = recovery_stats(db)
    expect(st["redo_records"] >= 1 and st["redo_skipped"] >= 1, "a mix: some pages were written, some were not", "both >= 1", st)
    t.check(db, "after a mixed redo", rng)
    db.stop()


def test_recovery_stats_after_a_clean_start_are_zero(ctx):
    flags = ["--page-size", "1024", "--pool-size", "16"]
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 30)
    db.restart(flags)
    st = recovery_stats(db)
    expect(st == {"redo_records": 0, "redo_skipped": 0, "undo_records": 0, "start_lsn": 0, "torn_pages": 0},
           "a graceful shutdown retired the log: there is nothing to recover", "all zero", st)
    db.stop()


def _crashed_state(ctx, kind, k_of):
    """A data directory in which a big statement was interrupted by a fault, with stolen pages on disk. Returns (dir, model, before, after)."""
    rng = ctx.rng
    db = ctx.new_db(FLAGS, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    run_batch(db, t, rng, 25)
    db.stop()
    before = dict(t.rows)
    stmt, rows = _big_statement(t, rng)
    after = dict(before)
    after.update(rows)
    dry_dir = ctx.tmpdir()
    shutil.rmtree(dry_dir)
    shutil.copytree(db.data_dir, dry_dir)
    dry = ctx.new_db(FLAGS, data_dir=dry_dir)
    dry.send(".stats reset")
    dry.send(stmt)
    total = {"flush": Log(dry).stats()["flushes"], "write": dry.stats()["disk_writes"]}[kind]
    dry.stop()
    k = k_of(total)
    flag = {"flush": "--crash-after-wal-flushes", "write": "--crash-after-page-writes"}[kind]
    crash = ctx.new_db(FLAGS + [flag, str(k)], data_dir=db.data_dir)
    expect(send_until_death(crash, stmt), "the statement is interrupted at %s %d of %d" % (kind, k, total), "death", "OK")
    crash.kill()
    return db.data_dir, t, before, after


def test_undo_writes_compensation_records(ctx):
    """P.6: undo walks the unfinished statement backwards, logs one CLR for each record it reverts, then an ABORT. `undo_records` counts
    them. Redo still repeats history first, including the statement's own records."""
    d, t, before, after = _crashed_state(ctx, "write", lambda total: total * 2 // 3)
    db = ctx.new_db(FLAGS, data_dir=d)
    st = recovery_stats(db)
    expect(st["undo_records"] >= 3, "the interrupted statement left several changes to revert", ">= 3", st)
    expect(st["redo_records"] + st["redo_skipped"] >= st["undo_records"], "redo saw the statement's records too", ">= undo_records", st)
    outcome(db, t, before, after, "after undo", ctx.rng, allow=("before",))
    recs = Log(db).dump()
    tail = recs[-(st["undo_records"] + 1):]
    expect([r[1] for r in tail] == ["CLR"] * st["undo_records"] + ["ABORT"],
           "the log ends with one CLR per undone record and then an ABORT", "CLR x %d, ABORT" % st["undo_records"], [r[1] for r in tail])
    page_changes = [r for r in recs if r[1] in ("PAGE", "ALLOC", "FREE")]
    last_commit = max([i for i, r in enumerate(recs) if r[1] == "COMMIT"] or [-1])
    n_loser = len([r for r in recs[last_commit + 1:] if r[1] in ("PAGE", "ALLOC", "FREE")])
    expect(n_loser == st["undo_records"], "every page-changing record after the last COMMIT was undone, once", n_loser, st)
    # compensation records are redo-only: they themselves are never undone, so a second recovery has nothing to do
    lsn = Log(db).stats()["lsn"]
    db.crash(FLAGS)
    st2 = recovery_stats(db)
    expect(st2["undo_records"] == 0 and Log(db).stats()["lsn"] == lsn, "a second crash: nothing to undo, nothing logged", "undo 0", st2)
    outcome(db, t, before, after, "after the second recovery", ctx.rng, allow=("before",))
    db.stop()
    expect(not bad_pages(db), "every page intact after a clean shutdown", "none", bad_pages(db))


def _crash_in_recovery(ctx, kind, state_kind, k_of, flag):
    rng = ctx.rng
    d, t, before, after = _crashed_state(ctx, state_kind, k_of)
    ref_dir = ctx.tmpdir()
    shutil.rmtree(ref_dir)
    shutil.copytree(d, ref_dir)
    ref = ctx.new_db(FLAGS, data_dir=ref_dir)
    which = outcome(ref, t, before, after, "reference recovery (no crash in it)", rng)
    ref_rows = ref.send("SELECT id, v, s FROM t ORDER BY id").cells()
    ref_count = ref.send(".page count").status
    ref.stop()
    db = ctx.new_db(FLAGS, data_dir=d, start=False)
    deaths = 0
    schedule = [1, 2, 3, 4, 6, 8, 11, 15, 20, 28, 40, 60, 90, 130, 200, 300, 500, 800]
    for j in schedule:
        try:
            db.start(FLAGS + [flag, str(j)])
        except DBExited:
            deaths += 1
            db.kill()
            continue
        break
    else:
        raise AssertionError("recovery never finished")
    expect(deaths >= 1, "%s: the first attempts die in the middle of recovery (%s 1..)" % (kind, flag), ">= 1 death", deaths)
    db.kill()                                      # the fault is still armed in this process: leave it, and recover once more
    db.start(FLAGS)
    got = db.send("SELECT id, v, s FROM t ORDER BY id").cells()
    expect(got == ref_rows, "%s: after %d interrupted recoveries the table is what an uninterrupted recovery gives" % (kind, deaths),
           "%d rows" % len(ref_rows), "%d rows" % len(got))
    expect(db.send(".page count").status == ref_count, "%s: and so is the page count" % kind, ref_count, db.send(".page count").status)
    outcome(db, t, before, after, "%s: the state is one of the two legal ones" % kind, rng, allow=(which,))
    recs = Log(db).dump()
    commits = [i for i, r in enumerate(recs) if r[1] == "COMMIT"]
    tail = recs[(commits[-1] + 1) if commits else 0:]
    n_changes = len([r for r in tail if r[1] in ("PAGE", "ALLOC", "FREE")])
    n_clrs = len([r for r in tail if r[1] == "CLR"])
    expect(n_clrs == n_changes and tail[-1][1] == "ABORT",
           "%s: after %d interrupted recoveries every record of the statement was reverted exactly once (one CLR each) and the log ends with ABORT"
           % (kind, deaths), "%d CLR, ABORT last" % n_changes, "%d CLR, last %s" % (n_clrs, tail[-1][1]))
    lsn = Log(db).stats()["lsn"]
    db.crash(FLAGS)
    expect(recovery_stats(db)["undo_records"] == 0 and Log(db).stats()["lsn"] == lsn,
           "%s: once recovery has finished, recovering again does nothing" % kind, "undo 0", recovery_stats(db))
    db.stop()
    expect(not bad_pages(db), "%s: every page intact after a clean shutdown" % kind, "none", bad_pages(db))
    return deaths


def test_a_crash_during_recovery_changes_nothing(ctx):
    """P.7: the fault flags count from process start, recovery included. Recover the same crashed directory again and again, killing the
    process at the j-th log flush, the j-th page write or a torn j-th page write of recovery itself, with j growing until recovery
    finishes: the end state equals that of an uninterrupted recovery."""
    for state_kind, k_of in (("write", lambda total: total * 2 // 3), ("flush", lambda total: max(1, total - 3))):
        for flag in ("--crash-after-wal-flushes", "--crash-after-page-writes", "--torn-write-at"):
            _crash_in_recovery(ctx, "%s state, %s" % (state_kind, flag), state_kind, k_of, flag)
