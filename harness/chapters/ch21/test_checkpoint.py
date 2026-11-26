"""Chapter 21: checkpoints (Project P.3, P.4, P.5): what `.checkpoint` writes and logs, how it bounds recovery and the size of the log, the
automatic checkpoint, and the full-page image that follows one."""
import os

from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import bad_pages, last_of, recovery_stats, wal_dir_bytes
from dbtest.walmodel import Log, Table, run_batch, wal_files

SEGMENT = 1048576


def _db(ctx, flags):
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    return db, t


def test_a_checkpoint_writes_the_dirty_pages_and_logs_its_two_ends(ctx):
    """P.4.1, P.4.2: `.checkpoint` answers OK, writes every dirty frame (so a following `.pool flush` has nothing to do), and appends CKPT_BEGIN
    then CKPT_END, the last two records, flushed."""
    flags = ["--page-size", "1024", "--pool-size", "64"]
    db, t = _db(ctx, flags)
    run_batch(db, t, ctx.rng, 40)
    log = Log(db)
    before = log.stats()
    w0 = db.stats()["dirty_writes"]
    r = db.send(".checkpoint")
    expect(r.status == "OK" and not r.rows, ".checkpoint answers a bare OK", "OK", trunc(r.text()))
    st = db.stats()
    expect(st["dirty_writes"] > w0, "a checkpoint writes the dirty pages", "dirty_writes grows", (w0, st["dirty_writes"]))
    r = db.send(".pool flush")
    expect(r.status == "OK 0", "after a checkpoint no frame is dirty", "OK 0", r.status)
    recs = log.dump()
    tail = recs[-2:]
    expect([x[1] for x in tail] == ["CKPT_BEGIN", "CKPT_END"], "the log ends with CKPT_BEGIN and CKPT_END", ["CKPT_BEGIN", "CKPT_END"], tail)
    expect(tail[0][2] is None and tail[1][2] is None, "they name no page", "-", tail)
    after = log.stats()
    expect(after["lsn"] == after["flushed_lsn"] and after["lsn"] >= before["lsn"] + 2, "both are on disk", "flushed_lsn = lsn", after)
    t.check(db, "after a checkpoint", ctx.rng)
    db.send("INSERT INTO t VALUES (100000, 1, 'z')")
    t.rows[100000] = (1, "z")
    db.crash(flags)
    t.check(db, "after a checkpoint and a crash", ctx.rng)
    db.stop()


def test_recovery_starts_at_the_last_checkpoint(ctx):
    """P.5.1: `start_lsn` is the LSN of the last complete CKPT_BEGIN, and redo looks at no record before it: the records examined are
    at most those written since."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "32"]
    db, t = _db(ctx, flags)
    run_batch(db, t, rng, 150, text_max=80)
    log = Log(db)
    db.crash(flags)
    full = recovery_stats(db)
    expect(full["redo_records"] + full["redo_skipped"] > 300, "without a checkpoint redo reads the whole retained log", "> 300 records", full)
    expect(full["start_lsn"] <= 1, "and starts at its first record", "<= 1", full)
    run_batch(db, t, rng, 150, text_max=80)
    expect(db.send(".checkpoint").status == "OK", ".checkpoint")
    begin = last_of(log.dump(), "CKPT_BEGIN")[0]
    run_batch(db, t, rng, 12, text_max=80)
    end_lsn = log.stats()["lsn"]
    db.crash(flags)
    st = recovery_stats(db)
    expect(st["start_lsn"] == begin, "redo starts at the CKPT_BEGIN of the last checkpoint", begin, st)
    examined = st["redo_records"] + st["redo_skipped"]
    expect(examined <= end_lsn - begin, "redo examined only records after the checkpoint", "<= %d" % (end_lsn - begin), (examined, st))
    expect(examined >= 12, "the statements after the checkpoint were redone or skipped", ">= 12", st)
    t.check(db, "after recovery from a checkpoint", rng)
    db.stop()


def test_a_checkpoint_without_its_end_is_not_a_checkpoint(ctx):
    """P.5.1: a CKPT_BEGIN whose CKPT_END never reached the log (cut by hand) does not move the starting point of redo."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "32"]
    db, t = _db(ctx, flags)
    run_batch(db, t, rng, 40)
    db.send(".checkpoint")
    log = Log(db)
    first = last_of(log.dump(), "CKPT_BEGIN")[0]
    run_batch(db, t, rng, 20)
    db.send(".checkpoint")
    recs = log.dump()
    second = last_of(recs, "CKPT_BEGIN")[0]
    end = last_of(recs, "CKPT_END")
    db.kill()
    path = None
    for name, size in reversed(wal_files(db)):
        if size:
            path = os.path.join(db.data_dir, "wal", name)
            break
    with open(path, "r+b") as f:
        f.truncate(os.path.getsize(path) - end[3])      # the CKPT_END is the last record of the newest segment
    db.start(flags)
    st = recovery_stats(db)
    expect(st["start_lsn"] == first, "recovery starts at the last COMPLETE checkpoint, not at the unfinished one at %d" % second, first, st)
    t.check(db, "after recovery past an unfinished checkpoint", rng)
    db.stop()


def test_a_checkpoint_drops_the_old_log(ctx):
    """P.4.3: the segments that hold only records older than the checkpoint are deleted; LSNs go on; the log of one checkpoint cycle
    is bounded by a segment (1 MiB) plus what was written since."""
    rng = ctx.rng
    flags = ["--page-size", "4096", "--pool-size", "64"]
    db, t = _db(ctx, flags)
    sizes = []
    for cycle in range(4):
        while Log(db).stats()["lsn"] < 1 or _written(db) < (cycle + 1) * int(1.6 * SEGMENT):
            run_batch(db, t, rng, 30, pipelined=True, text_max=700)
        n_before = len(wal_files(db))
        lsn = Log(db).stats()["lsn"]
        expect(db.send(".checkpoint").status == "OK", ".checkpoint")
        sizes.append(wal_dir_bytes(db))
        files = wal_files(db)
        expect(len(files) < n_before or n_before <= 2, "cycle %d: old segments were deleted" % cycle, "fewer than %d files" % n_before, files)
        expect(sizes[-1] <= SEGMENT + 64 * 1024, "cycle %d: after a checkpoint the log is at most one segment" % cycle,
               "<= %d" % (SEGMENT + 65536), sizes[-1])
        st = Log(db).stats()
        expect(st["lsn"] > lsn and st["bytes"] == sizes[-1], "cycle %d: numbering continues and `bytes` counts the files" % cycle, "bytes = %d" % sizes[-1], st)
    t.check(db, "after four checkpoint cycles", rng)
    db.crash(flags)
    t.check(db, "after a crash following them", rng)
    db.stop()


def _written(db):
    """Bytes of log written so far in this run, counting what checkpoints deleted: LSN is not bytes, so add up the dump sizes lazily."""
    key = "_written"
    st = Log(db).stats()
    prev = getattr(db, key, (0, 0, 0))               # (lsn seen, bytes seen at that lsn, total)
    lsn_seen, total = prev[0], prev[2]
    if st["lsn"] > lsn_seen:
        recs = Log(db).dump(st["lsn"] - lsn_seen)
        total += sum(r[3] for r in recs)
    setattr(db, key, (st["lsn"], st["bytes"], total))
    return total


def test_the_log_stops_growing_with_automatic_checkpoints(ctx):
    """P.4.4: `--checkpoint-bytes N` makes the database checkpoint by itself once N bytes of log have been written since the last one. Over
    many times N of work the log stays below segment + N + one statement; without it the log keeps growing."""
    rng = ctx.rng
    n = 300000
    flags = ["--page-size", "4096", "--pool-size", "64", "--checkpoint-bytes", str(n)]
    db, t = _db(ctx, flags)
    top = 0
    for _ in range(150):
        run_batch(db, t, rng, 25, text_max=700)
        top = max(top, wal_dir_bytes(db))
        written = _written(db)
    expect(written > 6 * n, "the workload wrote much more log than the interval", "> %d" % (6 * n), written)
    bound = SEGMENT + n + 100 * 1024
    expect(top <= bound, "the log never exceeded segment + interval + one statement", "<= %d" % bound, top)
    recs = Log(db).dump()
    expect(any(r[1] == "CKPT_END" for r in recs), "the retained log shows a checkpoint nobody asked for", "CKPT_END present", trunc([r[1] for r in recs[-5:]]))
    t.check(db, "with automatic checkpoints", rng)
    db.crash(flags)
    st = recovery_stats(db)
    expect(st["start_lsn"] > 1, "recovery began at a checkpoint, not at the start", "> 1", st)
    t.check(db, "after a crash with automatic checkpoints", rng)
    db.stop()
    # the control: no checkpoints, the log keeps growing (a clean shutdown retires it, so look before)
    flags0 = ["--page-size", "4096", "--pool-size", "64", "--checkpoint-bytes", "0"]
    db0, t0 = _db(ctx, flags0)
    for _ in range(150):
        run_batch(db0, t0, rng, 25, text_max=700)
    expect(wal_dir_bytes(db0) > bound, "with --checkpoint-bytes 0 the same work leaves a log above that bound", "> %d" % bound, wal_dir_bytes(db0))
    db0.stop()


def test_a_full_page_image_follows_a_checkpoint(ctx):
    """P.4.5: after a checkpoint (and after a start) the first change to a page is preceded by an FPI record of at least a page; later
    changes to the same page are not; the next checkpoint starts over."""
    rng = ctx.rng
    ps = 1024
    flags = ["--page-size", str(ps), "--pool-size", "64"]
    db, t = _db(ctx, flags)
    run_batch(db, t, rng, 30)
    log = Log(db)

    def changed_since(mark):
        recs = [r for r in log.dump() if r[0] > mark]
        page_recs = {}              # page -> its PAGE records, for pages not allocated in this window (an ALLOC needs no image)
        allocated = set()
        for r in recs:
            if r[1] == "ALLOC":
                allocated.add(r[2])
            elif r[1] == "PAGE" and r[2] not in allocated:
                page_recs.setdefault(r[2], []).append(r)
        fpis = [r for r in recs if r[1] == "FPI"]
        return recs, page_recs, fpis

    for round_ in range(3):
        db.send(".checkpoint")
        mark = log.stats()["lsn"]
        ids = list(t.rows)[:5]
        for i in ids:
            t.rows[i] = (t.rows[i][0] + 1, t.rows[i][1])
            expect(db.send("UPDATE t SET v = v + 1 WHERE id = %d" % i).status == "OK 1", "update")
        recs, page_recs, fpis = changed_since(mark)
        expect(fpis, "round %d: the first changes after a checkpoint log full-page images" % round_, "some FPI", [r[1] for r in recs][:12])
        per_page = {}
        for r in fpis:
            per_page[r[2]] = per_page.get(r[2], 0) + 1
            expect(r[3] >= ps, "an FPI record holds the page (at least %d bytes)" % ps, ">= %d" % ps, r)
        expect(max(per_page.values()) == 1, "round %d: each page gets one image per checkpoint, however often it changes" % round_, "1", per_page)
        expect(page_recs, "round %d: the updates changed pages" % round_, "PAGE records", [r[1] for r in recs][:12])
        for pid, rs in page_recs.items():
            first_fpi = [f for f in fpis if f[2] == pid]
            expect(first_fpi and first_fpi[0][0] < rs[0][0],
                   "round %d: page %d changed after the checkpoint, so an FPI of it comes before its first PAGE" % (round_, pid),
                   "FPI first", (first_fpi[:1], rs[0]))
        mark2 = log.stats()["lsn"]
        for i in ids:
            db.send("UPDATE t SET v = v + 1 WHERE id = %d" % i)
            t.rows[i] = (t.rows[i][0] + 1, t.rows[i][1])
        _r, _p, more = changed_since(mark2)
        expect(not more, "round %d: changing the same pages again logs no more images" % round_, "no FPI", more)
    db.crash(flags)
    t.check(db, "after the rounds and a crash", rng)
    db.stop()
