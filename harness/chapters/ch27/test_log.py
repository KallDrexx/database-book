"""Chapter 27 (Project P.5, P.6.3, P.8, P.9.4): a cursor changes nothing. DECLARE, FETCH and CLOSE write no log record and no page, a transaction
that only reads through cursors commits without a log flush, in mvcc it takes no transaction id, and the three counters of `.stats`
behave as P.8 says (`cursors_open` and `pinned_frames` are gauges, `cursor_rows` is a counter that `.stats reset` zeroes)."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok


def wal(db):
    r = ok(db, ".wal stats")
    return {c[0].partition("=")[0]: int(c[0].partition("=")[2]) for c in r.cells()}


def load(db):
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES " + ", ".join("(%d, %d)" % (i, i * 3) for i in range(300)), "OK 300")


def test_cursors_write_no_log_and_no_pages(ctx):
    """P.9.4, P.6.3: the log and the data file are untouched by cursor commands and by refused own writes, in both modes; a read-only transaction has no id in mvcc."""
    for flags in ([], ["--concurrency", "mvcc"]):
        db = ctx.new_db(flags)
        load(db)
        ok(db, "BEGIN")
        ok(db, "SELECT COUNT(*) FROM t", "OK*")
        ok(db, ".stats reset")
        w0 = wal(db)
        ok(db, "DECLARE c CURSOR FOR SELECT id, v FROM t ORDER BY id")
        ok(db, "DECLARE d CURSOR FOR SELECT v FROM t WHERE id < 5")
        ok(db, "FETCH 50 FROM c", "OK 50 rows")
        ok(db, "FETCH 9 FROM d", "OK 5 rows")
        ok(db, "CLOSE d")
        ok(db, "UPDATE t SET v = 0", "ERR txn")          # P.6.3: refused while c reads t, and logs nothing
        ok(db, "DELETE FROM t WHERE id = 1", "ERR txn")
        w1 = wal(db)
        st = db.stats()
        expect(w1["records"] == w0["records"] and w1["lsn"] == w0["lsn"], "no log record for DECLARE, FETCH or CLOSE %s" % flags, w0, w1)
        expect(st["disk_writes"] == 0 and st["dirty_writes"] == 0 and st["flushes"] == 0, "no page written, no flush", 0, st)
        if flags:
            r = ok(db, ".txn status")
            row = dict(c[0].partition("=")[::2] for c in r.cells())
            expect(row["txid"] == "0" and row["records"] == "0", "a transaction that only reads through cursors has no id and no changes", "txid=0 records=0", row)
        ok(db, "COMMIT")
        w2 = wal(db)
        expect(w2["records"] == w0["records"], "COMMIT of a read-only transaction logs nothing", w0["records"], w2["records"])


def test_the_counters(ctx):
    """P.8.2: cursors_open counts the open cursors of every session; cursor_rows the rows FETCH returned since the last reset;
    pinned_frames is 0 between commands; the keys come after `deadlocks`, in this order."""
    db = ctx.new_db()
    load(db)
    r = ok(db, ".stats")
    keys = [c[0].partition("=")[0] for c in r.cells()]
    expect(keys[-4:] == ["deadlocks", "cursors_open", "cursor_rows", "pinned_frames"], "keys, in order, at the end of .stats",
           ["deadlocks", "cursors_open", "cursor_rows", "pinned_frames"], keys[-4:])
    st = db.stats()
    expect((st["cursors_open"], st["cursor_rows"], st["pinned_frames"]) == (0, 0, 0), "all zero at the start", (0, 0, 0), st)
    ok(db, "BEGIN")
    ok(db, "DECLARE a CURSOR FOR SELECT id FROM t")
    ok(db, "DECLARE b CURSOR FOR SELECT id FROM t WHERE id > 290")
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "DECLARE a CURSOR FOR SELECT id FROM t")
    ok(db, "FETCH 7 FROM a", "OK 7 rows")
    ok(db, ".session 1")
    ok(db, "FETCH 4 FROM a", "OK 4 rows")
    ok(db, "FETCH 20 FROM b", "OK 9 rows")
    st = db.stats()
    expect(st["cursors_open"] == 3, "three open cursors in two sessions", 3, st["cursors_open"])
    expect(st["cursor_rows"] == 20, "7 + 4 + 9 rows fetched", 20, st["cursor_rows"])
    ok(db, "FETCH 0 FROM a", "OK 0 rows")
    ok(db, "FETCH 5 FROM nosuch", "ERR name")
    expect(db.stats()["cursor_rows"] == 20, "FETCH 0 and a failed FETCH count no rows", 20, db.stats()["cursor_rows"])
    ok(db, ".stats reset")
    st = db.stats()
    expect(st["cursor_rows"] == 0 and st["cursors_open"] == 3, ".stats reset zeroes the counter but not the gauge", (0, 3), (st["cursor_rows"], st["cursors_open"]))
    ok(db, "CLOSE b")
    expect(db.stats()["cursors_open"] == 2, "CLOSE", 2, db.stats()["cursors_open"])
    ok(db, "ROLLBACK")
    expect(db.stats()["cursors_open"] == 1, "ROLLBACK closes the session's cursors only", 1, db.stats()["cursors_open"])
    ok(db, ".session 2")
    ok(db, "COMMIT")
    expect(db.stats()["cursors_open"] == 0, "and COMMIT of the other", 0, db.stats()["cursors_open"])


def test_a_cursor_does_not_see_the_end_of_the_process(ctx):
    """P.5: a graceful exit with a transaction and cursors open is a rollback; the data directory holds no trace (no temp file)."""
    import os
    db = ctx.new_db(["--work-mem", "3"])
    load(db)
    ok(db, "BEGIN")
    ok(db, "DECLARE c CURSOR FOR SELECT id, v FROM t ORDER BY v DESC")
    ok(db, "FETCH 2 FROM c", "OK 2 rows")
    db.restart(["--work-mem", "3"])
    tmp = os.path.join(db.data_dir, "tmp")
    expect(not os.path.isdir(tmp) or os.listdir(tmp) == [], "no temp file is left", [], os.listdir(tmp) if os.path.isdir(tmp) else [])
    r = ok(db, "SELECT COUNT(*) FROM t", "OK*")
    expect(r.rows == ["| 300"], "the table", 300, r.rows)
