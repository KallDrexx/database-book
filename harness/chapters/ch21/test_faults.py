"""Chapter 21: the fault-injection flags (Project P.7). Each stops the process at an exact point, as if by SIGKILL; recovery must
then give the state after the last acknowledged statement, with the statement that was running whole or absent."""
from dbtest.driver import DBExited
from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import bad_pages, outcome, run_until_death, send_until_death
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "4"]


def _fresh(ctx, flags=FLAGS):
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    return db, t


def test_the_flags_are_accepted_and_do_nothing_when_out_of_reach(ctx):
    """P.7: a count the run never reaches changes nothing; 0 means off; the flags may appear in any combination."""
    rng = ctx.rng
    for extra in (["--crash-after-page-writes", "100000"], ["--crash-after-wal-flushes", "100000"], ["--torn-write-at", "100000"],
                  ["--crash-after-page-writes", "0", "--crash-after-wal-flushes", "0", "--torn-write-at", "0"],
                  ["--crash-after-page-writes", "100000", "--crash-after-wal-flushes", "100000", "--torn-write-at", "100000"]):
        db, t = _fresh(ctx, FLAGS + extra)
        run_batch(db, t, rng, 20)
        t.check(db, "flags %s" % extra, rng)
        db.restart(FLAGS + extra)
        t.check(db, "after a graceful restart with %s" % extra, rng)
        db.stop()


def test_bad_flag_values_are_refused_at_start(ctx):
    """P.1.1: the four new flags take non-negative decimal integers; anything else makes the process exit non-zero without answering."""
    for flag in ("--checkpoint-bytes", "--crash-after-wal-flushes", "--crash-after-page-writes", "--torn-write-at"):
        for bad in ("-1", "1.5", "x"):
            db = ctx.new_db([], data_dir=ctx.tmpdir(), start=False)
            db.start(FLAGS + [flag, bad], ping=False)
            code = db.wait_exit(timeout=10)
            expect(code not in (0, None), "%s %s is refused at start" % (flag, bad), "a non-zero exit", code)
            expect(db._q.empty() or db._q.get_nowait() is None, "%s %s: a refused start prints no protocol output" % (flag, bad),
                   "nothing on stdout", "output")


def test_crash_after_wal_flushes_stops_at_that_flush(ctx):
    """P.7: `--crash-after-wal-flushes N` kills the process right after the N-th log flush, counted from process start. No statement
    needs fewer than one flush, so at most N statements are acknowledged, and recovery gives acknowledged statements plus at most the one running."""
    for n in (1, 2, 3, 5, 8):
        db = ctx.new_db(FLAGS + ["--crash-after-wal-flushes", str(n)], data_dir=ctx.tmpdir())
        sent = 0
        died = False
        for sql in ("CREATE TABLE u (id INTEGER PRIMARY KEY)",) + tuple("INSERT INTO u VALUES (%d)" % i for i in range(1, 12)):
            if send_until_death(db, sql):
                died = True
                break
            sent += 1
        expect(died, "with --crash-after-wal-flushes %d the process dies within 12 changing statements" % n, "death", "no death")
        expect(sent <= n, "at most %d statements were acknowledged" % n, "<= %d" % n, sent)
        db.kill()
        db.start(FLAGS)
        r = db.send("SELECT id FROM u ORDER BY id")
        have = [int(c[0]) for c in r.cells()] if r.kind == "OK" else []
        acked_inserts = max(0, sent - 1)
        expect(r.kind == "OK" or sent == 0, "the table of acknowledged statements exists", "OK", trunc(r.text()))
        expect(have in (list(range(1, acked_inserts + 1)), list(range(1, acked_inserts + 2))),
               "the rows are the acknowledged ones plus at most the one that was running", "1..%d or 1..%d" % (acked_inserts, acked_inserts + 1), have)
        db.stop()


def test_crash_after_page_writes_stops_at_that_write(ctx):
    """P.7: `--crash-after-page-writes N` kills the process right after the N-th write of a page image to db.byo."""
    rng = ctx.rng
    for n in (1, 2, 3, 5, 9):
        db, t = _fresh(ctx)
        run_batch(db, t, rng, 10)
        db.stop()
        db.start(FLAGS + ["--crash-after-page-writes", str(n)])
        d = run_until_death(db, t, rng, 60)
        expect(d.died, "with --crash-after-page-writes %d the process dies within 60 statements (a 4-frame pool writes pages all the time)" % n,
               "death", "no death")
        db.kill()
        db.start(FLAGS)
        outcome(db, t, d.before, d.after, "after a crash at page write %d" % n, rng)
        db.stop()


def test_crash_at_every_log_flush_of_one_big_statement(ctx):
    """P.7, P.4: a statement of many rows flushes the log several times (the WAL rule makes room in a small pool). Dying after any flush
    but the last leaves the statement entirely absent, whatever reached the data file; dying after the last (it holds the COMMIT) leaves
    it entirely present. The page count returns to what it was."""
    rng = ctx.rng
    db, t = _fresh(ctx)
    run_batch(db, t, rng, 30)
    db.stop()
    base = db.data_dir
    before = dict(t.rows)
    rows, vals = {}, []
    for _ in range(260):
        i = t.next_id
        t.next_id += 1
        rows[i] = (rng.randint(0, 40), "row %d %s" % (i, "x" * rng.randint(10, 60)))
        vals.append("(%d, %d, '%s')" % (i, rows[i][0], rows[i][1]))
    stmt = "INSERT INTO t VALUES " + ", ".join(vals)
    after = dict(before)
    after.update(rows)
    # a dry run on a copy: how many flushes does the statement take, and how many pages does the file have afterwards?
    import shutil
    shutil.copytree(base, base + "_dry")
    dry = ctx.new_db(FLAGS, data_dir=base + "_dry")
    count0 = int(dry.send(".page count").detail)
    expect(dry.send(stmt).status == "OK 260", "the big statement", "OK 260", "other")
    flushes = Log(dry).stats()["flushes"]
    dry.stop()
    expect(flushes >= 4, "a 260-row insert into a 4-frame pool flushes the log several times (the WAL rule)", ">= 4", flushes)
    ks = list(range(1, flushes + 1))
    if len(ks) > 30:
        ks = sorted(set([1, 2, 3, flushes - 2, flushes - 1, flushes] + rng.sample(ks, 24)))
    undone = 0
    for k in ks:
        d = base + "_k%d" % k
        shutil.copytree(base, d)
        db = ctx.new_db(FLAGS + ["--crash-after-wal-flushes", str(k)], data_dir=d)
        died = send_until_death(db, stmt)
        expect(died, "the process dies after log flush %d of %d" % (k, flushes), "death", "OK")
        db.kill()
        db.start(FLAGS)
        which = outcome(db, t, before, after, "died after log flush %d of %d" % (k, flushes), rng,
                        allow=("after",) if k == flushes else ("before",))
        st = recovery_stats_of(db)
        if k < flushes:
            expect(int(db.send(".page count").detail) == count0, "flush %d: the pages the statement allocated are gone again" % k,
                   count0, db.send(".page count").status)
        if st["undo_records"]:
            undone += 1
            recs = Log(db).dump()
            clrs = [r for r in recs if r[1] == "CLR"]
            expect(recs[-1][1] == "ABORT" and len(clrs) == st["undo_records"],
                   "flush %d: undo logged one CLR per record undone, then an ABORT" % k, "%d CLR + ABORT" % st["undo_records"],
                   "%d CLR, last %s" % (len(clrs), recs[-1][1]))
        # a second crash finds nothing left to do, and logs nothing
        lsn = Log(db).stats()["lsn"]
        db.crash(FLAGS)
        st2 = recovery_stats_of(db)
        expect(st2["undo_records"] == 0 and Log(db).stats()["lsn"] == lsn,
               "flush %d: recovering a recovered database undoes nothing and logs nothing" % k, "undo 0, lsn %d" % lsn, (st2, Log(db).stats()))
        outcome(db, t, before if which == "before" else after, after if which == "after" else before, "second recovery, flush %d" % k, rng)
        db.stop()
        expect(not bad_pages(db), "flush %d: after a clean shutdown every page is intact" % k, "none", bad_pages(db))
    expect(undone >= 1, "at least one of the crashes needed an undo (records of the statement were in the log)", ">= 1", undone)


def recovery_stats_of(db):
    from dbtest.recmodel import recovery_stats
    return recovery_stats(db)


def test_crash_at_every_page_write_of_one_big_statement(ctx):
    """P.7: stolen pages. The statement's dirty pages are written to the data file before it commits, so a crash at page write k leaves
    uncommitted bytes in the file. Recovery removes them: the statement is absent (or, if the implementation writes pages after the
    COMMIT, whole)."""
    import shutil
    rng = ctx.rng
    db, t = _fresh(ctx)
    run_batch(db, t, rng, 30)
    db.stop()
    base = db.data_dir
    before = dict(t.rows)
    rows, vals = {}, []
    for _ in range(200):
        i = t.next_id
        t.next_id += 1
        rows[i] = (rng.randint(0, 40), "row %d %s" % (i, "y" * rng.randint(10, 60)))
        vals.append("(%d, %d, '%s')" % (i, rows[i][0], rows[i][1]))
    stmt = "INSERT INTO t VALUES " + ", ".join(vals)
    after = dict(before)
    after.update(rows)
    shutil.copytree(base, base + "_dry")
    dry = ctx.new_db(FLAGS, data_dir=base + "_dry")
    dry.send(".stats reset")
    dry.send(stmt)
    writes = dry.stats()["disk_writes"]
    dry.stop()
    expect(writes >= 20, "the statement writes many pages through a 4-frame pool", ">= 20", writes)
    ks = sorted(set([1, 2, 3, writes - 1, writes] + rng.sample(range(1, writes + 1), min(25, writes))))
    absent = undone = 0
    for k in ks:
        d = base + "_w%d" % k
        shutil.copytree(base, d)
        db = ctx.new_db(FLAGS + ["--crash-after-page-writes", str(k)], data_dir=d)
        expect(send_until_death(db, stmt), "the process dies at page write %d of %d" % (k, writes), "death", "OK")
        db.kill()
        db.start(FLAGS)
        which = outcome(db, t, before, after, "died at page write %d of %d" % (k, writes), rng)
        absent += which == "before"
        undone += recovery_stats_of(db)["undo_records"] > 0
        db.stop()
        expect(not bad_pages(db), "page write %d: after a clean shutdown every page is intact" % k, "none", bad_pages(db))
    expect(absent >= len(ks) // 2, "most crashes before the commit leave the statement absent", ">= %d" % (len(ks) // 2), absent)
    expect(undone >= 1, "stolen pages had to be undone at least once", ">= 1", undone)


def test_a_torn_page_write_is_detected_and_repaired(ctx):
    """P.7, P.2: `--torn-write-at N` writes only the first half of the N-th page image, then dies. If the page then fails its checksum,
    recovery counts it in `torn_pages` and repairs it from the full-page image in the log. Whatever page was torn, the result is a legal
    state, and after a clean shutdown every page is intact."""
    rng = ctx.rng
    seen_bad = 0
    for n in range(1, 41):
        db, t = _fresh(ctx)
        run_batch(db, t, rng, 25)
        db.stop()
        db.start(FLAGS + ["--torn-write-at", str(n)])
        d = run_until_death(db, t, rng, 80)
        db.kill()
        bad = bad_pages(db)
        db.start(FLAGS)
        which = outcome(db, t, d.before, d.after, "after a torn write at page write %d" % n, rng) if d.died else None
        st = recovery_stats_of(db)
        if bad:
            seen_bad += 1
            expect(st["torn_pages"] >= 1, "write %d tore a page (checksum fails on disk): recovery must notice" % n, ">= 1", st)
        else:
            expect(st["torn_pages"] == 0, "no page fails its checksum, so recovery reports none", 0, st)
        if not d.died:
            t.check(db, "survived", rng)
        db.stop()
        expect(not bad_pages(db), "write %d: after recovery and a clean shutdown every page is intact" % n, "none", bad_pages(db))
    expect(seen_bad >= 3, "the injected tears produce pages with a bad checksum in at least three of the 40 runs", ">= 3", seen_bad)
