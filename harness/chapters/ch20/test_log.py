"""Chapter 20: what the log looks like from outside. `.wal stats`, `.wal dump`, `.page lsn`, the commit rule, the WAL rule,
log volume and flushes per statement (Project P.3 to P.6; Performance 1, 2 and 4)."""
import os

from dbtest.heapmodel import expect, trunc
from dbtest.walmodel import Log, Table, run_batch, wal_files


def _new(ctx, flags=()):
    db = ctx.new_db(list(flags), data_dir=ctx.tmpdir())
    return db, Log(db)


def test_fresh_database_has_an_empty_log(ctx):
    db, log = _new(ctx)
    st = log.stats()
    expect(st == {"lsn": 0, "flushed_lsn": 0, "records": 0, "bytes": 0, "flushes": 0},
           "a new database has written no record and flushed nothing", "all zero", st)
    r = db.send(".wal dump")
    expect(r.status == "OK 0 rows" and not r.rows, ".wal dump of an empty log", "OK 0 rows", trunc(r.text()))
    s = db.stats()
    expect(s.get("flushes") == 0, ".stats has the key flushes (chapter 20), 0 here", 0, s.get("flushes"))
    expect(sum(n for _, n in wal_files(db)) == 0, "the wal/ directory holds no record yet", 0, wal_files(db))


def test_arguments_and_errors(ctx):
    db, log = _new(ctx)
    for bad in (".wal", ".wal nope", ".wal stats now", ".wal dump x", ".wal dump -1", ".wal dump 1 2", ".wal dump 1.5",
                ".page lsn", ".page lsn x", ".page lsn 1 2", ".page lsn -1"):
        r = db.send(bad)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "%s is a syntax error" % bad,
               "ERR syntax", trunc(r.text()))
    r = db.send(".page lsn 99999")
    expect(r.kind == "ERR" and r.category == "io", "a page past the end has no LSN", "ERR io", trunc(r.text()))
    expect(log.stats()["lsn"] == 0, "refused commands write nothing", 0, log.stats())


def test_every_changing_statement_commits_once(ctx):
    """P.3: a statement that changes data logs its changes, then one COMMIT, flushed before the OK. A statement that changes
    nothing logs nothing."""
    db, log = _new(ctx, ["--pool-size", "64"])
    changing = ["CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)", "CREATE INDEX iv ON t (v)",
                "INSERT INTO t VALUES (1, 10, 'a'), (2, 20, 'b'), (3, 30, 'c')", "UPDATE t SET v = v + 1 WHERE id >= 2",
                "DELETE FROM t WHERE id = 1", "ANALYZE t", ".insert t 9 90 'meta'", ".table create u a:INTEGER b:TEXT",
                ".heap insert 00ff", ".btree create bt INTEGER", ".btree insert bt 5 6", ".hash create hs INTEGER",
                ".hash insert hs 5 6"]
    closing = ["DROP INDEX iv", "DROP TABLE t"]
    unchanging = ["SELECT * FROM t", "EXPLAIN SELECT * FROM t WHERE id = 1", ".scan u", ".table list", ".heap scan",
                  ".btree get bt 5", ".hash get hs 5", ".stats", ".wal stats", ".wal dump", ".set join hash", ".ping"]
    prev = log.stats()
    for sql in changing + unchanging + closing:
        r = db.send(sql)
        now = log.stats()
        recs = log.dump()
        new = [x for x in recs if x[0] > prev["lsn"]]
        if sql in changing + closing:
            expect(r.kind == "OK", "setup statement %s" % sql, "OK", trunc(r.text()))
            expect(len(new) >= 2, "%s should log at least one change and a COMMIT" % sql, ">= 2 records", len(new))
            expect(new[-1][1] == "COMMIT" and [x[1] for x in new].count("COMMIT") == 1,
                   "%s: exactly one COMMIT, as its last record" % sql, "..., COMMIT", [x[1] for x in new])
            expect(now["flushed_lsn"] == now["lsn"] == new[-1][0],
                   "%s: the COMMIT is on disk (flushed_lsn >= its LSN) when OK is printed" % sql,
                   "flushed_lsn = lsn = %d" % new[-1][0], now)
            expect(now["flushes"] > prev["flushes"], "%s: the commit flushed the log" % sql, "flushes grows", now)
        else:
            expect(not new and now["lsn"] == prev["lsn"] and now["flushes"] == prev["flushes"],
                   "%s changes nothing, so it logs nothing and flushes nothing" % sql, prev, now)
        prev = now


def test_failed_statements_log_nothing(ctx):
    db, log = _new(ctx)
    db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    db.send("INSERT INTO t VALUES (1, 1)")
    before = log.stats()
    for sql, cat in (("INSERT INTO t VALUES (1, 2)", "constraint"), ("INSERT INTO t VALUES (2, 'x')", "type"),
                     ("INSERT INTO nope VALUES (1)", "name"), ("INSERT INTO t VALUES (", "syntax"),
                     ("UPDATE t SET v = 1 / 0", "type")):
        r = db.send(sql)
        expect(r.kind == "ERR" and r.category == cat, "%s -> ERR %s" % (sql, cat), "ERR " + cat, trunc(r.text()))
    now = log.stats()
    expect(now["lsn"] == before["lsn"] and now["flushes"] == before["flushes"],
           "statements refused before they change a page log nothing and flush nothing", before, now)


def test_dump_arguments_and_totals(ctx):
    db, log = _new(ctx, ["--pool-size", "32"])
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 60)
    st = log.stats()
    allrecs = log.dump()
    expect(len(allrecs) == st["records"] == st["lsn"],
           "records counts the retained log; with no restart the LSN of the last record is that count",
           "records = lsn = %d" % len(allrecs), st)
    expect([r[0] for r in allrecs] == list(range(1, len(allrecs) + 1)),
           "LSNs are 1, 2, 3, ... with no gap, oldest first", "1..%d" % len(allrecs), [r[0] for r in allrecs[:8]])
    expect(sum(r[3] for r in allrecs) == st["bytes"], "bytes is the sum of the record sizes that .wal dump prints",
           st["bytes"], sum(r[3] for r in allrecs))
    expect(sum(n for _, n in wal_files(db)) == st["bytes"],
           "the files in wal/ hold nothing but the records: their sizes add up to bytes", st["bytes"], wal_files(db))
    for n in (0, 1, 5, len(allrecs), len(allrecs) + 50):
        got = log.dump(n)
        want = allrecs[max(0, len(allrecs) - n):] if n else []
        expect(got == want, ".wal dump %d is the last %d records, oldest first" % (n, n), want[:3], got[:3])
    for typ, page in ((r[1], r[2]) for r in allrecs):
        expect(typ == "COMMIT" or page is not None, "a change record names a page", "page id", (typ, page))
    cm = [r for r in allrecs if r[1] == "COMMIT"]
    expect(allrecs[-1][1] == "COMMIT" and len(cm) >= 40, "the statements that changed something each ended in a COMMIT", ">= 40 COMMIT", len(cm))
    expect(any(r[1] == "ALLOC" for r in allrecs), "creating a table and growing it allocates pages (ALLOC records)",
           "ALLOC", sorted({r[1] for r in allrecs}))
    expect(db.stats()["flushes"] == st["flushes"] >= len(cm),
           ".stats flushes and .wal stats flushes are the same counter, at least one per commit", st["flushes"], db.stats())


def test_page_lsn_is_the_last_record_that_touched_the_page(ctx):
    """P.4: `.page lsn <id>` is the LSN of the newest PAGE, ALLOC or FREE record that changed the page (0 if none; chapter 21: a full-page image changes nothing)."""
    db, log = _new(ctx, ["--pool-size", "8", "--page-size", "1024"])
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 80)
    db.send(".page alloc")
    r = db.send(".page alloc")
    db.send(".page free %s" % r.detail)
    recs = log.dump()
    newest = {}
    for lsn, typ, page, _ in recs:
        if page is not None and typ != "FPI":
            newest[page] = lsn
    count = log.page_count()
    for pid in range(count):
        got = log.page_lsn(pid)
        expect(got == newest.get(pid, 0), "page %d: page-LSN is the newest record that names it" % pid,
               newest.get(pid, 0), got)
    st = log.stats()
    expect(all(lsn <= st["flushed_lsn"] for lsn in (log.page_lsn(p) for p in range(count))),
           "no page-LSN is above flushed_lsn once the statements have committed", "<= %d" % st["flushed_lsn"], st)
    expect(db.send(".page lsn %d" % count).category == "io", "the first page past the end has no LSN", "ERR io", count)


def test_the_wal_rule_forces_flushes_before_page_writes(ctx):
    """P.5: with a tiny pool, one big statement evicts dirty pages before it commits; each such write-back first flushes the log, so
    the statement costs more than one flush even when it allocates nothing. A write-back after the commit costs none."""
    db, log = _new(ctx, ["--pool-size", "4", "--page-size", "1024"])
    db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, s TEXT)")
    rows = ", ".join("(%d, %d, '%s')" % (i, i % 7, "x" * 40) for i in range(1, 801))
    r = db.send("INSERT INTO t VALUES " + rows, timeout=max(db.timeout, 30.0))
    expect(r.status == "OK 800", "the big insert", "OK 800", trunc(r.text()))
    db.send(".pool flush")
    # an UPDATE changes every row in place: no page is allocated, so only the WAL rule can add flushes
    db.send(".stats reset")
    before = log.stats()
    r = db.send("UPDATE t SET v = v + 1", timeout=max(db.timeout, 30.0))
    expect(r.status == "OK 800", "the big update", "OK 800", trunc(r.text()))
    st, ws = db.stats(), log.stats()
    new = [x for x in log.dump() if x[0] > before["lsn"]]
    expect(not any(x[1] in ("ALLOC", "FREE") for x in new), "the update allocates and frees nothing", "PAGE and COMMIT only",
           sorted({x[1] for x in new}))
    expect(st["dirty_writes"] >= 3, "a 4-frame pool must write dirty pages while the statement runs", ">= 3", st)
    expect(ws["flushes"] >= 2, "a dirty page written before the COMMIT forces a log flush first (the WAL rule): the statement flushed "
           "more than once", ">= 2 flushes", ws)
    expect(ws["flushed_lsn"] == ws["lsn"], "everything is flushed when the statement is acknowledged", "flushed_lsn = lsn", ws)
    db.send(".pool flush")
    after = log.stats()
    expect(after["flushes"] == ws["flushes"], ".pool flush writes pages whose records are already flushed: no log flush",
           ws["flushes"], after["flushes"])
    for p in range(1, log.page_count()):
        expect(log.page_lsn(p) <= after["flushed_lsn"], "page %d: page-LSN <= flushed_lsn" % p, after["flushed_lsn"], log.page_lsn(p))
    db.send(".stats reset")
    r = db.send("SELECT COUNT(*), SUM(v) FROM t")
    expect(r.cells() == [["800", str(sum(i % 7 + 1 for i in range(1, 801)))]], "all rows are there, updated", "800 rows", r.cells())
    expect(db.stats()["flushes"] == 0, "reading (and evicting clean pages) never flushes the log", 0, db.stats())


def test_raw_page_write_is_logged_before_it_is_written(ctx):
    db, log = _new(ctx)
    r = db.send(".page alloc")
    pid = int(r.detail)
    db.send(".stats reset")
    r = db.send(".page write %d 100 cafebabe" % pid)
    expect(r.status == "OK", ".page write", "OK", trunc(r.text()))
    st = db.stats()
    expect(st["disk_writes"] == 1 and st["disk_reads"] == 0,
           "the log does not change chapter 3's counts: one disk write for one .page write, no read", "w=1 r=0", st)
    recs = log.dump(2)
    expect([x[1] for x in recs] == ["PAGE", "COMMIT"] and recs[0][2] == pid,
           ".page write logs a PAGE record for the page, then a COMMIT", "PAGE %d, COMMIT" % pid, recs)
    expect(log.page_lsn(pid) == recs[0][0], ".page lsn is the PAGE record's LSN", recs[0][0], log.page_lsn(pid))
    expect(log.stats()["flushed_lsn"] >= recs[1][0], "the COMMIT is flushed", recs[1][0], log.stats())
    r = db.send(".page read %d 100 4" % pid)
    expect(r.rows == ["| cafebabe"], "the bytes are in the page", "| cafebabe", r.rows)


def test_log_volume_is_a_delta_not_a_page(ctx):
    """P.6 and Performance 2: one single-row insert logs at most 1 KiB (the changed bytes, not the pages)."""
    for ps in (4096, 16384):
        db, log = _new(ctx, ["--page-size", str(ps)])
        db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, s TEXT)")
        db.send("INSERT INTO t VALUES (0, 'warm')")
        before = log.stats()
        n = 300
        for i in range(1, n + 1):
            r = db.send("INSERT INTO t VALUES (%d, '%s')" % (i, "r" * 40))
            expect(r.status == "OK 1", "insert", "OK 1", trunc(r.text()))
        after = log.stats()
        per = (after["bytes"] - before["bytes"]) / n
        expect(per <= 1024, "page size %d: a single-row insert should log at most 1024 bytes, the changed bytes and not whole pages "
               "(a page image alone would be %d)" % (ps, ps), "<= 1024", "%.0f bytes per insert" % per)
        expect(per >= 40, "the inserted 40 bytes of text are in the log", ">= 40", "%.0f" % per)
        flushes = (after["flushes"] - before["flushes"]) / n
        expect(1.0 <= flushes <= 1.25, "one flush per commit, plus an occasional one when a statement allocates a page",
               "between 1 and 1.25 per insert", "%.2f" % flushes)
        db.stop()


def test_stats_reset_zeroes_flushes_only(ctx):
    db, log = _new(ctx)
    db.send("CREATE TABLE t (a INTEGER)")
    db.send("INSERT INTO t VALUES (1)")
    before = log.stats()
    expect(before["flushes"] >= 2, "two commits flushed", ">= 2", before)
    expect(db.send(".stats reset").status == "OK", ".stats reset")
    after = log.stats()
    expect(after["flushes"] == 0 and db.stats()["flushes"] == 0, ".stats reset zeroes flushes", 0, after)
    expect({k: after[k] for k in ("lsn", "flushed_lsn", "records", "bytes")} == {k: before[k] for k in ("lsn", "flushed_lsn", "records", "bytes")},
           ".stats reset does not touch the log", before, after)
    keys = [row.split("=")[0][2:] for row in db.send(".stats").rows]
    later = ("lock_grants", "lock_waits", "deadlocks", "cursors_open", "cursor_rows", "pinned_frames")     # chapters 25 and 27 add their keys after flushes
    base = [k for k in keys if k not in later]
    expect(keys[:2] == ["disk_reads", "disk_writes"] and base[-1] == "flushes",
           ".stats lists flushes after the keys of earlier chapters", "... flushes", keys)
