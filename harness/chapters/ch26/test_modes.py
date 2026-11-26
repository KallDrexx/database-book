"""Chapter 26 (Project P.2, P.11): the flag, and what stays as before in the default mode."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok


def test_bad_values_of_the_flag_are_refused(ctx):
    """P.2.1: `--concurrency` is `locking` or `mvcc`; anything else is refused at startup, as every flag is."""
    for bad in ("x", "", "MVCC", "snapshot"):
        d = ctx.new_db(["--concurrency", bad], start=False)
        try:
            d.start()
            started = True
        except Exception:
            started = False
        expect(not started, "--concurrency %r is refused at startup" % bad, "refused", "started")
    for good in ("locking", "mvcc"):
        d = ctx.new_db(["--concurrency", good])
        expect(d.send(".ping").status == "OK pong", "--concurrency %s starts" % good, "OK pong", "?")


def test_default_mode_is_locking_and_vacuum_is_a_no_op(ctx):
    """P.11: without the flag chapter 25 holds (a writer makes a reader wait), `VACUUM` is accepted and removes nothing, and `.stats table`
    has no version keys."""
    db = ctx.new_db()
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (1, 1)", "OK 1")
    ok(db, "BEGIN")
    ok(db, "UPDATE t SET v = 2 WHERE id = 1", "OK 1")
    ok(db, ".session 2")
    r = db.send("SELECT v FROM t WHERE id = 1")
    expect(r.status == "WAIT", "locking mode: the reader waits for the writer", "WAIT", r.text())
    ok(db, ".session 1")
    r = db.send("COMMIT")
    expect(r.status == "OK" and r.async_for(2) == ["| 2", "OK 1 rows"], "and is served when the writer commits", "[s2] | 2", r.async_lines)
    ok(db, "VACUUM", "OK 0")
    ok(db, "VACUUM t", "OK 0")
    r = db.send("VACUUM nosuch")
    expect(r.kind == "ERR" and r.category == "name", "VACUUM of an unknown table", "ERR name", r.text())
    r = ok(db, ".stats table t")
    expect(r.rows == ["| analyzed=false"], ".stats table has no version keys in locking mode", ["| analyzed=false"], r.rows)


def test_mvcc_mode_takes_no_locks(ctx):
    """P.2.3: nothing is locked, nothing waits, and the lock counters of `.stats` stay 0."""
    db = ctx.new_db(["--concurrency", "mvcc"])
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (1, 1), (2, 2)", "OK 2")
    ok(db, "BEGIN")
    ok(db, "UPDATE t SET v = v + 1", "OK 2")
    ok(db, "SELECT v FROM t WHERE id = 1", "OK*")
    r = ok(db, ".locks")
    expect(r.rows == [], "no lock is held", [], r.rows)
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "SELECT v FROM t WHERE id = 1", "OK*")
    ok(db, "SELECT COUNT(*) FROM t", "OK*")
    ok(db, "INSERT INTO t VALUES (3, 3)", "OK 1")
    st = db.stats()
    expect(st["lock_grants"] == 0 and st["lock_waits"] == 0 and st["deadlocks"] == 0, "lock_grants, lock_waits and deadlocks are 0",
           (0, 0, 0), (st["lock_grants"], st["lock_waits"], st["deadlocks"]))


def test_txn_status_in_mvcc_mode(ctx):
    """P.6: `.txn status`: `txid` is 0 until the transaction's first change, then the LSN of its BEGIN record (it is in `.wal dump` as a
    BEGIN); `records` counts the row changes made; rollbacks and commits count the process."""
    db = ctx.new_db(["--concurrency", "mvcc"])
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (1, 1)", "OK 1")

    def status():
        return dict(row[2:].split("=", 1) for row in ok(db, ".txn status").rows)
    ok(db, "BEGIN")
    st = status()
    expect(st["active"] == "true" and st["txid"] == "0" and st["records"] == "0", "a new transaction has no id yet", "txid=0", st)
    ok(db, "SELECT * FROM t", "OK*")
    expect(status()["txid"] == "0", "reading does not give an id", "txid=0", status())
    ok(db, "UPDATE t SET v = 2 WHERE id = 1", "OK 1")
    ok(db, "INSERT INTO t VALUES (2, 2)", "OK 1")
    st = status()
    expect(int(st["txid"]) > 0 and st["first_lsn"] == st["txid"] and st["records"] == "3", "txid = first_lsn = LSN of BEGIN; 3 row changes",
           "txid>0, records=3", st)
    dump = ok(db, ".wal dump", "OK*").rows
    expect(any(r.startswith("| %s|BEGIN|" % st["txid"]) for r in dump), "the BEGIN record has that LSN", st["txid"], dump[-6:])
    r = db.send("INSERT INTO t VALUES (1, 9)")
    expect(r.category == "constraint", "a failed statement", "ERR constraint", r.text())
    expect(status()["records"] == "3", "adds nothing to the changes of the transaction", "records=3", status())
    before = int(status()["rollbacks"])
    ok(db, "ROLLBACK")
    st = status()
    expect(st["active"] == "false" and st["txid"] == "0" and int(st["rollbacks"]) == before + 1, "after ROLLBACK", "active=false", st)
