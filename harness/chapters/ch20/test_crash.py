"""Chapter 20: crashes. SIGKILL right after OK, recovery by redo from the start of the log, torn log tails, segments, the clean
shutdown that retires the log, group commit (Project P.2, P.7 to P.10; Concepts 5 to 8)."""
import os
import random
import re

from dbtest.heapmodel import expect, trunc
from dbtest.walmodel import Log, Table, newest_wal_file, run_batch, wal_files


def _setup(ctx, flags):
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    return db, t


def test_every_acknowledged_statement_survives_kill(ctx):
    """P.7: kill -9 immediately after an OK; every statement acknowledged so far is there after the restart."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "16"]
    db, t = _setup(ctx, flags)
    for k in range(12):
        run_batch(db, t, rng, rng.randint(1, 12))
        db.crash(flags)
        t.check(db, "after crash %d" % (k + 1), rng)
    db.stop()


def test_crash_loops_with_assorted_settings(ctx):
    """Seeded crash loops: random INSERT, UPDATE, DELETE (with an index, long values that move rows), then SIGKILL, restart, compare
    with the model. Page size, pool size, eviction policy and group commit vary from loop to loop."""
    rng = ctx.rng
    configs = [["--page-size", "1024", "--pool-size", "4"], ["--page-size", "4096", "--pool-size", "8", "--eviction", "lru"],
               ["--page-size", "4096", "--pool-size", "256"], ["--page-size", "2048", "--pool-size", "6", "--group-commit-us", "1500"],
               ["--page-size", "16384", "--pool-size", "3"]]
    for n, flags in enumerate(configs):
        db, t = _setup(ctx, flags)
        for k in range(6):
            run_batch(db, t, rng, rng.randint(5, 25), pipelined="--group-commit-us" in flags and k % 2 == 0, text_max=80)
            if rng.random() < 0.3:
                db.send(".pool flush")
            if rng.random() < 0.2:
                db.send(".pool clear")
            db.crash(flags)
            t.check(db, "config %d, crash %d" % (n, k + 1), rng)
        db.restart(flags)
        t.check(db, "config %d after a graceful restart" % n, rng)
        db.stop()


def test_redo_is_idempotent_and_the_log_survives_recovery(ctx):
    """Crash, recover, crash again at once, recover again: the same state, the same log; the database keeps working on top of it."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _setup(ctx, flags)
    run_batch(db, t, rng, 60)
    before = Log(db).stats()
    db.crash(flags)
    log = Log(db)
    a = log.stats()
    expect(a["lsn"] == before["lsn"] and a["records"] == before["records"] and a["bytes"] == before["bytes"],
           "after a crash the whole committed log is still there", before, a)
    t.check(db, "after the first recovery", rng)
    for i in range(3):
        db.crash(flags)
        b = Log(db).stats()
        expect(b["lsn"] == a["lsn"] and b["records"] == a["records"] and b["bytes"] == a["bytes"],
               "recovering again (crash %d) changes neither the log nor its numbering" % (i + 2), a, b)
        t.check(db, "after recovery number %d" % (i + 2), rng)
    run_batch(db, t, rng, 30)
    expect(Log(db).stats()["lsn"] > a["lsn"], "new statements continue the numbering", "> %d" % a["lsn"], Log(db).stats())
    db.crash(flags)
    t.check(db, "after new work on a recovered database", rng)
    db.stop()


def test_clean_shutdown_retires_the_log_and_keeps_the_numbering(ctx):
    """P.8: a graceful exit flushes every page and the log is not needed again: `records` and `bytes` restart at 0, `lsn` does not."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _setup(ctx, flags)
    run_batch(db, t, rng, 50)
    before = Log(db).stats()
    expect(before["records"] > 50, "the log grew while the database ran", "> 50 records", before)
    db.restart(flags)
    log = Log(db)
    after = log.stats()
    expect(after["records"] == 0 and after["bytes"] == 0, "a clean restart finds nothing to replay: the log was retired",
           "records=0 bytes=0", after)
    expect(after["lsn"] == before["lsn"] and after["flushed_lsn"] == before["lsn"],
           "LSNs never go back: lsn and flushed_lsn continue where they stopped", before["lsn"], after)
    expect(sum(n for _, n in wal_files(db)) == 0, "no byte of log is left in wal/", 0, wal_files(db))
    expect(all(log.page_lsn(p) <= after["lsn"] for p in range(log.page_count())),
           "since chapter 21 the page-LSN lives in the page, so it survives the retired log, and never exceeds `lsn`", "<= %d" % after["lsn"], "some page has a larger LSN")
    t.check(db, "after the clean restart", rng)
    run_batch(db, t, rng, 5)
    recs = log.dump()
    expect(recs and recs[0][0] == before["lsn"] + 1, "the next record is numbered lsn + 1", before["lsn"] + 1, recs[:2])
    db.crash(flags)
    t.check(db, "after a crash following the clean restart", rng)
    db.stop()


def test_log_segments(ctx):
    """P.2: the log is split into files of at most 1 MiB; recovery reads all of them, in order."""
    rng = ctx.rng
    flags = ["--page-size", "4096", "--pool-size", "64"]
    db, t = _setup(ctx, flags)
    letters = "abcdefghijklmnopqrstuvwxyz0123456789"
    while Log(db).stats()["bytes"] < 3 * 1024 * 1024 + 100000:
        stmts = []
        for _ in range(40):
            i = t.next_id
            t.next_id += 1
            text = "".join(rng.choice(letters) for _ in range(900))
            t.rows[i] = (rng.randint(0, 40), text)
            stmts.append("INSERT INTO t VALUES (%d, %d, '%s')" % (i, t.rows[i][0], text))
        for r in db.send_pipelined(stmts, timeout=max(ctx.timeout, 30.0)):
            expect(r.status == "OK 1", "bulk insert", "OK 1", trunc(r.text()))
    run_batch(db, t, rng, 60)
    st = Log(db).stats()
    files = wal_files(db)
    big = [f for f in files if f[1] > 1024 * 1024]
    expect(len(files) >= 3 and not big, "%d bytes of log are split into segments of at most 1 MiB" % st["bytes"],
           ">= 3 files, each <= 1048576 bytes", files)
    expect(sum(n for _, n in files) == st["bytes"], "the segments hold exactly `bytes` bytes", st["bytes"], files)
    expect(all(re.fullmatch(r"wal-[0-9]{16}\.log", n) for n, _ in files),
           "wal/ holds only segments named wal-<first LSN as 16 digits>.log", "wal-0000000000000001.log", files)
    # each segment is named after the LSN of its first record: walk the dump, cutting it at the file sizes
    recs, k = Log(db).dump(), 0
    for name, size in files:
        if size == 0:
            continue
        expect(k < len(recs) and int(name[4:20]) == recs[k][0], "segment %s starts with the record of that LSN" % name,
               recs[k][0] if k < len(recs) else "a record", name)
        left = size
        while left > 0 and k < len(recs):
            left -= recs[k][3]
            k += 1
        expect(left == 0, "segment %s holds whole records" % name, 0, left)
    db.crash(flags)
    t.check(db, "after recovery from %d segments" % len(files), rng)
    st2 = Log(db).stats()
    expect(st2["records"] == st["records"] and st2["lsn"] == st["lsn"], "recovery read every record of every segment", st, st2)
    run_batch(db, t, rng, 20)
    db.crash(flags)
    t.check(db, "after more work on a multi-segment log", rng)
    db.stop()


def test_a_damaged_log_tail_is_cut_not_trusted(ctx):
    """P.9: bytes after the last intact record (a torn write) are ignored and removed; later records are appended after the intact
    prefix, not after the garbage."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _setup(ctx, flags)
    for k, garbage in enumerate([b"\x00" * 64, bytes(rng.randrange(256) for _ in range(150)), b"\xff" * 9, b"\x01"]):
        run_batch(db, t, rng, 15)
        db.kill()
        path = newest_wal_file(db)
        expect(path is not None, "the log has a file", "a non-empty file in wal/", wal_files(db))
        with open(path, "ab") as f:
            f.write(garbage)
        db.start(flags)
        t.check(db, "after %d garbage bytes at the end of the log" % len(garbage), rng)
        run_batch(db, t, rng, 10)
        db.crash(flags)
        t.check(db, "after new statements and another crash (garbage %d)" % k, rng)
    db.stop()


def test_a_cut_commit_record_loses_exactly_that_statement(ctx):
    """P.9: the log ends in the middle of a record. Everything before is replayed; the statement whose COMMIT was cut is gone whole,
    and the one before it is there whole."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8"]
    for cut in (1, 3, 7):
        db, t = _setup(ctx, flags)
        run_batch(db, t, rng, 25)
        t.check(db, "before the cut", rng)
        db.crash(flags)
        keep = dict(t.rows)
        i = t.next_id
        r = db.send("INSERT INTO t VALUES (%d, 3, 'cut me')" % i)
        expect(r.status == "OK 1", "the last statement", "OK 1", trunc(r.text()))
        db.kill()
        path = newest_wal_file(db)
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.truncate(size - cut)
        db.start(flags)
        recs = Log(db).dump()
        expect(recs[-1][1] in ("COMMIT", "ABORT"), "the log now ends at a statement boundary (chapter 20 cut the unfinished statement away, chapter 21 undoes it and ends with an ABORT)", "COMMIT or ABORT", recs[-3:])
        t.rows = keep
        t.check(db, "the cut statement is absent (%d bytes cut)" % cut, rng)
        t.rows[i] = (3, "cut me")
        db.stop()


def test_big_statement_with_stolen_pages_commits_whole(ctx):
    """A statement much larger than the pool: its dirty pages are written to the data file while it runs (steal), yet after the OK a
    crash loses nothing."""
    flags = ["--page-size", "1024", "--pool-size", "4"]
    db = ctx.new_db(flags)
    db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)")
    db.send("CREATE INDEX iv ON t (v)")
    rows = ", ".join("(%d, %d, 'row-%d')" % (i, i % 13, i) for i in range(1, 1501))
    r = db.send("INSERT INTO t VALUES " + rows, timeout=max(ctx.timeout, 60.0))
    expect(r.status == "OK 1500", "the big insert", "OK 1500", trunc(r.text()))
    db.crash(flags)
    r = db.send("SELECT COUNT(*), SUM(id), SUM(v) FROM t")
    want = [[str(1500), str(sum(range(1, 1501))), str(sum(i % 13 for i in range(1, 1501)))]]
    expect(r.cells() == want, "after the crash all 1500 rows and the index are there", want, r.cells())
    r = db.send("SELECT COUNT(*) FROM t WHERE v = 5")
    expect(r.cells() == [[str(len([i for i in range(1, 1501) if i % 13 == 5]))]], "the index agrees", "count", r.cells())
    r = db.send("UPDATE t SET v = v + 1")
    expect(r.status == "OK 1500", "a big update", "OK 1500", trunc(r.text()))
    db.crash(flags)
    r = db.send("SELECT SUM(v) FROM t")
    expect(r.cells() == [[str(sum(i % 13 + 1 for i in range(1, 1501)))]], "the update is there too", "sum", r.cells())


def test_meta_command_structures_survive_kill(ctx):
    """Heap, B+tree, hash index, raw pages and tables made with the meta-commands of Parts II and III are logged too."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "6"]
    db = ctx.new_db(flags)
    big = bytes(rng.randrange(256) for _ in range(30000))
    r = db.send(".heap insert " + big.hex(), timeout=max(ctx.timeout, 30.0))
    big_rid = r.detail
    small = {}
    for i in range(80):
        data = bytes(rng.randrange(256) for _ in range(rng.randint(1, 200)))
        small[db.send(".heap insert " + data.hex()).detail] = data
    for rid in rng.sample(sorted(small), 20):
        db.send(".heap delete " + rid)
        del small[rid]
    db.send(".btree create bt INTEGER")
    db.send(".hash create hs INTEGER")
    bt, hs = {}, {}
    for i in rng.sample(range(5000), 400):
        db.send(".btree insert bt %d %d" % (i, i * 3))
        bt[i] = i * 3
        db.send(".hash insert hs %d %d" % (i, i * 5))
        hs[i] = i * 5
    for i in rng.sample(sorted(bt), 120):
        db.send(".btree delete bt %d" % i)
        db.send(".hash delete hs %d" % i)
        del bt[i], hs[i]
    db.send(".table create m a:INTEGER:pk b:TEXT")
    for i in range(60):
        db.send(".insert m %d 'm%d'" % (i, i))
    p = int(db.send(".page alloc").detail)
    db.send(".page write %d 20 0badf00d" % p)
    q = int(db.send(".page alloc").detail)
    db.send(".page free %d" % q)
    count = int(db.send(".page count").detail)
    db.crash(flags)
    r = db.send(".heap get " + big_rid, timeout=max(ctx.timeout, 30.0))
    expect(r.rows == ["| " + big.hex()], "the 30,000-byte overflow record is intact", "30000 bytes", trunc(r.text()))
    r = db.send(".heap scan")
    got = {row[0]: row[1] for row in r.cells()}
    want = dict((k, v.hex()) for k, v in small.items())
    want[big_rid] = big.hex()
    expect(got == want, ".heap scan equals the model after the crash", len(want), len(got))
    expect(db.send(".btree check bt").status == "OK", ".btree check", "OK", "failed")
    r = db.send(".btree range bt * *")
    expect(r.cells() == [[str(k), str(v)] for k, v in sorted(bt.items())], "the B+tree equals the model", len(bt), len(r.rows))
    for k in rng.sample(range(5000), 60):
        r = db.send(".hash get hs %d" % k)
        expect(r.cells() == ([[str(hs[k])]] if k in hs else []), "hash get %d" % k, hs.get(k), r.cells())
    r = db.send(".scan m")
    expect(len(r.rows) == 60, "table m has its 60 rows", 60, len(r.rows))
    expect(db.send(".page read %d 20 4" % p).rows == ["| 0badf00d"], "the raw page write survived", "0badf00d", "other")
    expect(int(db.send(".page count").detail) == count, "the page count is as before", count, db.send(".page count").detail)
    r = db.send(".page alloc")
    expect(int(r.detail) == q, "the freed page is the first one reused", q, r.detail)


def test_group_commit_batches_flushes(ctx):
    """P.10: with --group-commit-us 2000, commands that are already waiting in the input share a flush; no OK precedes its flush."""
    rng = ctx.rng
    flags = ["--page-size", "4096", "--group-commit-us", "2000"]
    db, t = _setup(ctx, flags)
    log = Log(db)
    db.send(".stats reset")
    n = 300
    ops = [t.op(rng, 30) for _ in range(n)]
    replies = db.send_pipelined([s for s, _ in ops], timeout=max(ctx.timeout, 30.0))
    for (sql, want), r in zip(ops, replies):
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 80), want, trunc(r.text()))
    commits = sum(1 for _, w in ops if w.startswith("OK"))
    st = log.stats()
    expect(st["flushes"] < commits, "%d pipelined commits used fewer flushes than commits" % commits, "< %d" % commits, st)
    expect(st["flushes"] <= commits * 0.8, "group commit should save at least a fifth of the flushes", "<= %d" % int(commits * 0.8), st)
    expect(st["flushed_lsn"] == st["lsn"], "all replies were printed after their flush", "flushed_lsn = lsn", st)
    db.crash(flags)
    t.check(db, "every acknowledged commit survives the kill", rng)
    # a lone command still gets its answer (the window is a delay, not a wait for company)
    db.send(".stats reset")
    r = db.send("INSERT INTO t VALUES (%d, 1, 'lone')" % (t.next_id + 5000))
    expect(r.status == "OK 1", "a single commit is acknowledged after the window", "OK 1", trunc(r.text()))
    expect(log.stats()["flushes"] >= 1, "and it was flushed", ">= 1", log.stats())
    db.stop()


def test_without_group_commit_every_commit_flushes(ctx):
    rng = ctx.rng
    db, t = _setup(ctx, ["--page-size", "4096", "--group-commit-us", "0"])
    log = Log(db)
    db.send(".stats reset")
    ops = [t.op(rng, 20) for _ in range(120)]
    replies = db.send_pipelined([s for s, _ in ops], timeout=max(ctx.timeout, 30.0))
    commits = 0
    for (sql, want), r in zip(ops, replies):
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 80), want, trunc(r.text()))
        commits += want.startswith("OK") and not want.startswith("OK 0")
    st = log.stats()
    expect(st["flushes"] >= commits, "with no group commit every commit has its own flush (%d commits)" % commits, ">= %d" % commits, st)


def test_fsync_on_and_off(ctx):
    """P.1: --fsync on and off behave the same; both survive kill -9 (a power cut cannot be simulated here)."""
    rng = ctx.rng
    for mode in ("on", "off"):
        flags = ["--page-size", "2048", "--fsync", mode]
        db, t = _setup(ctx, flags)
        run_batch(db, t, rng, 25)
        db.crash(flags)
        t.check(db, "--fsync %s" % mode, rng)
        db.restart(flags)
        t.check(db, "--fsync %s after a graceful restart" % mode, rng)
        db.stop()


def test_alloc_and_free_are_redone(ctx):
    """Allocation changes the file header and the free list, which are not in any buffer pool frame: they are logged as well."""
    flags = ["--page-size", "1024"]
    db = ctx.new_db(flags)
    ids = [int(db.send(".page alloc").detail) for _ in range(8)]
    for i in ids[:4]:
        db.send(".page write %d 16 %02x%02x" % (i, i, i))
    for i in (ids[1], ids[5]):
        db.send(".page free %d" % i)
    count = int(db.send(".page count").detail)
    db.crash(flags)
    expect(int(db.send(".page count").detail) == count, "page count after recovery", count, db.send(".page count").detail)
    size = os.path.getsize(os.path.join(db.data_dir, "db.byo"))
    expect(size == count * 1024, "the file is page count x page size", count * 1024, size)
    for i in (ids[0], ids[2], ids[3]):
        r = db.send(".page read %d 16 2" % i)
        expect(r.rows == ["| %02x%02x" % (i, i)], "page %d keeps its bytes" % i, "%02x%02x" % (i, i), r.rows)
    got = {int(db.send(".page alloc").detail), int(db.send(".page alloc").detail)}
    expect(got == {ids[1], ids[5]}, "the two freed pages come back before the file grows", {ids[1], ids[5]}, got)
    expect(int(db.send(".page alloc").detail) == count, "then the file grows", count, "other")


def test_a_missing_or_empty_log_directory_is_fine_after_a_clean_shutdown(ctx):
    """P.7: after a graceful exit the data file is complete, so the log directory may be missing or empty."""
    import shutil
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _setup(ctx, flags)
    run_batch(db, t, rng, 40)
    db.stop()
    shutil.rmtree(os.path.join(db.data_dir, "wal"))
    db.start(flags)
    t.check(db, "with the wal/ directory removed", rng)
    st = Log(db).stats()
    expect(st["records"] == 0 and st["bytes"] == 0, "nothing to replay", "records=0 bytes=0", st)
    run_batch(db, t, rng, 10)
    db.crash(flags)
    t.check(db, "a crash after starting without a log directory", rng)
    db.stop()
    for name, _ in wal_files(db):
        os.unlink(os.path.join(db.data_dir, "wal", name))
    db.start(flags)
    t.check(db, "with an empty wal/ directory", rng)
    db.stop()
