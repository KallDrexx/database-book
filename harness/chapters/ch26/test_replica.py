"""Chapter 26 (Project P.12): versions and replicas. A secondary applies the primary's log and decides what a reader sees by the same rules,
so it never shows a transaction that has not committed on the primary, a read-only transaction on it is repeatable, and promoting it
rolls back the transactions of the primary that never finished."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok
from dbtest.replmodel import sync, wait_for

FLAGS = ["--concurrency", "mvcc", "--page-size", "1024", "--pool-size", "32"]


def _cluster(ctx, secondaries=1):
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    ok(p.db, "CREATE TABLE acct (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(p.db, "INSERT INTO acct VALUES (1, 10), (2, 20), (3, 30)", "OK 3")
    for i in range(secondaries):
        cl.start_secondary("s%d" % (i + 1))
    sync(cl)
    return cl, p


def _rows(db, sql="SELECT id, v FROM acct ORDER BY id"):
    r = ok(db, sql, "OK*")
    return [tuple(c) for c in r.cells()]


def test_a_secondary_shows_only_committed_transactions(ctx):
    """P.12.1: the records of a transaction that is still open reach the secondary (a commit of another session flushes them), and are
    invisible there until its COMMIT arrives."""
    cl, p = _cluster(ctx)
    s = cl.db("s1")
    db = p.db
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET v = 11 WHERE id = 1", "OK 1")
    ok(db, "DELETE FROM acct WHERE id = 2", "OK 1")
    ok(db, "INSERT INTO acct VALUES (4, 40)", "OK 1")
    ok(db, ".session 1")
    ok(db, "UPDATE acct SET v = 33 WHERE id = 3", "OK 1")      # autocommit: the log up to here is flushed and shipped
    sync(cl)
    want = [("1", "10"), ("2", "20"), ("3", "33")]
    expect(_rows(s) == want, "the secondary shows the committed rows only", want, _rows(s))
    ok(db, ".session 2")
    ok(db, "COMMIT")
    sync(cl)
    want = [("1", "11"), ("3", "33"), ("4", "40")]
    expect(_rows(s) == want, "after the COMMIT arrived", want, _rows(s))
    ok(db, ".session 3")
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET v = 0", "OK 3")
    ok(db, "ROLLBACK")
    sync(cl)
    expect(_rows(s) == want, "a rolled back transaction is never visible", want, _rows(s))
    r2 = s.send("UPDATE acct SET v = 1 WHERE id = 1")
    expect(r2.kind == "ERR" and r2.category == "readonly", "a secondary refuses writes", "ERR readonly", r2.text())


def test_a_read_only_transaction_on_a_secondary_is_repeatable(ctx):
    """P.12.2: BEGIN on a secondary takes a snapshot of what it has applied; commits that arrive later are not seen by the transaction, but
    are seen by the next statement of a session with no transaction."""
    cl, p = _cluster(ctx)
    s = cl.db("s1")
    ok(s, "BEGIN")
    first = _rows(s)
    ok(p.db, "UPDATE acct SET v = v + 100", "OK 3")
    ok(p.db, "INSERT INTO acct VALUES (9, 90)", "OK 1")
    ok(p.db, "DELETE FROM acct WHERE id = 1", "OK 1")
    sync(cl)
    expect(_rows(s) == first, "the open transaction on the secondary still reads its snapshot", first, _rows(s))
    r = ok(s, "SELECT v FROM acct WHERE id = 1", "OK*")
    expect(r.rows == ["| 10"], "also by a point read", "| 10", r.rows)
    ok(s, ".session 2")
    now = [("2", "120"), ("3", "130"), ("9", "90")]
    expect(_rows(s) == now, "a session with no transaction sees what was applied", now, _rows(s))
    ok(s, ".session 1")
    ok(s, "COMMIT")
    expect(_rows(s) == now, "and so does the first one after its COMMIT", now, _rows(s))


def test_promotion_rolls_back_the_primarys_open_transactions(ctx):
    """P.12.3: a transaction of the old primary that had begun and not ended is not committed by a failover: after `.promote` its rows are
    gone, its deleter marks are cleared, and the new primary takes writes (also to the keys the lost transaction held)."""
    cl, p = _cluster(ctx)
    s = cl.db("s1")
    db = p.db
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET v = 99 WHERE id = 1", "OK 1")
    ok(db, "INSERT INTO acct VALUES (7, 70)", "OK 1")
    ok(db, "DELETE FROM acct WHERE id = 3", "OK 1")
    ok(db, ".session 1")
    ok(db, "UPDATE acct SET v = 21 WHERE id = 2", "OK 1")
    sync(cl)
    cl.kill("primary")
    r = s.send(".promote", timeout=30)
    expect(r.status == "OK", ".promote", "OK", r.text())
    want = [("1", "10"), ("2", "21"), ("3", "30")]
    expect(_rows(s) == want, "the new primary holds the committed rows only", want, _rows(s))
    ok(s, "UPDATE acct SET v = v + 1", "OK 3")
    ok(s, "INSERT INTO acct VALUES (7, 71)", "OK 1")
    ok(s, "DELETE FROM acct WHERE id = 3", "OK 1")
    want = [("1", "11"), ("2", "22"), ("7", "71")]
    expect(_rows(s) == want, "and takes writes to the rows the lost transaction had touched", want, _rows(s))
    st = {c[0].partition("=")[0]: c[0].partition("=")[2] for c in ok(s, ".stats table acct").cells()}
    expect(st["live_versions"] == "3", "three live versions", 3, st)


def test_a_restarted_secondary_keeps_the_same_view(ctx):
    """P.12.4: a secondary that is killed and restarted while a transaction of the primary is open still hides that transaction's rows,
    and shows them once the COMMIT arrives."""
    cl, p = _cluster(ctx)
    db = p.db
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET v = 50 WHERE id = 2", "OK 1")
    ok(db, "INSERT INTO acct VALUES (5, 55)", "OK 1")
    ok(db, ".session 1")
    ok(db, "UPDATE acct SET v = 11 WHERE id = 1", "OK 1")
    sync(cl)
    cl.kill("s1")
    cl.start("s1")
    s = cl.db("s1")
    want = [("1", "11"), ("2", "20"), ("3", "30")]
    expect(_rows(s) == want, "after a restart the open transaction is still hidden (the secondary reconnects when it has ended)", want, _rows(s))
    ok(db, ".session 2")
    ok(db, "COMMIT")
    wait_for(lambda: cl.replication_status("s1")["connected"] == "true", "s1 to reconnect")
    sync(cl)
    want = [("1", "11"), ("2", "50"), ("3", "30"), ("5", "55")]
    expect(_rows(s) == want, "and shown by its COMMIT", want, _rows(s))
