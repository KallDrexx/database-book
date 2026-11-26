"""Chapter 24: what a transaction writes to the log and what it costs (Project P.5, P.6, P.8; Performance 1 and 2): a lazy BEGIN, one
COMMIT, one CLR per page-changing record and an ABORT; read-only transactions that cost nothing; the page count after a rollback; the
flush bound of P.6.4; `.txn status`."""
import os

from dbtest import gen
from dbtest.heapmodel import expect, trunc
from dbtest.txnmodel import PAGE_TYPES, log_after, ok, page_records, txn_status, types_of, wal_lsn
from dbtest.walmodel import Log, Table

SMALL = ["--page-size", "1024", "--pool-size", "16"]


def _table(db):
    t = Table()
    t.create(db)
    return t


def _stats(db):
    r = db.send(".stats")
    return {row[2:].split("=")[0]: int(row.split("=")[1]) for row in r.rows}


def test_read_only_transactions_cost_nothing(ctx):
    """P.6.1, P.6.2: a transaction that logs nothing appends no BEGIN and no COMMIT and flushes nothing; `lsn` and `flushes` stand still."""
    db = ctx.new_db(SMALL)
    _table(db)
    ok(db, "INSERT INTO t VALUES (1, 1, 'a'), (2, 2, 'b')", "OK 2")
    log = Log(db)
    before = log.stats()
    st0 = txn_status(db)
    for i in range(30):
        ok(db, "BEGIN")
        if i % 2:
            r = ok(db, "SELECT id FROM t WHERE id = 2", "OK 1 rows")
        ok(db, "COMMIT" if i % 3 else "ROLLBACK")
    after = log.stats()
    expect(after["lsn"] == before["lsn"] and after["flushes"] == before["flushes"] and after["records"] == before["records"],
           "30 transactions that wrote nothing left the log alone (lsn, records, flushes)", before, after)
    st = txn_status(db)
    expect(st["commits"] - st0["commits"] == 20 and st["rollbacks"] - st0["rollbacks"] == 10,
           ".txn status counts the COMMITs and ROLLBACKs", "20 commits, 10 rollbacks", st)
    expect(st["undo_records"] == st0["undo_records"], "nothing was reverted", st0["undo_records"], st["undo_records"])


def test_the_log_of_a_commit(ctx):
    """P.6.2, P.6.3, P.6.1: BEGIN, the records, COMMIT. BEGIN is written once and just before the first other record, none in autocommit; COMMIT is on
    disk when OK arrives."""
    db = ctx.new_db(SMALL)
    t = _table(db)
    log = Log(db)
    lsn0 = wal_lsn(db)
    ok(db, "INSERT INTO t VALUES (1, 1, 'auto')", "OK 1")
    auto = log_after(db, lsn0)
    expect("BEGIN" not in types_of(auto) and types_of(auto)[-1] == "COMMIT", "an autocommit statement logs no BEGIN and ends with COMMIT",
           "no BEGIN ... COMMIT", types_of(auto))
    lsn1 = wal_lsn(db)
    ok(db, "BEGIN")
    expect(wal_lsn(db) == lsn1, "BEGIN itself writes nothing", lsn1, wal_lsn(db))
    ok(db, "INSERT INTO t VALUES (2, 2, 'x'), (3, 3, 'y')", "OK 2")
    ok(db, "UPDATE t SET v = v + 1 WHERE id = 2", "OK 1")
    ok(db, "DELETE FROM t WHERE id = 1", "OK 1")
    st = txn_status(db)
    mid = log_after(db, lsn1)
    expect(types_of(mid)[0] == "BEGIN" and types_of(mid).count("BEGIN") == 1, "the first record of the transaction is its BEGIN, and there is one",
           "BEGIN, ...", types_of(mid)[:4])
    expect(all(x in ("BEGIN",) + PAGE_TYPES + ("FPI",) for x in types_of(mid)), "no COMMIT or ABORT while the transaction is open", "BEGIN/FPI/PAGE/ALLOC/FREE", sorted(set(types_of(mid))))
    expect(mid[0][2] is None, "BEGIN names no page", "-", mid[0])
    expect(st["active"] and st["txid"] > 0 and st["first_lsn"] == mid[0][0] and st["records"] == len(mid),
           ".txn status shows the open transaction: its BEGIN's LSN and its record count", (mid[0][0], len(mid)), st)
    expect(log.stats()["flushed_lsn"] < log.stats()["lsn"] or all(x[1] in ("ALLOC", "FREE") for x in mid[-1:]),
           "the statements were answered without flushing their records (flushed_lsn behind lsn)", "flushed < lsn", log.stats())
    ok(db, "COMMIT")
    stats = log.stats()
    full = log_after(db, lsn1)
    expect(types_of(full)[-1] == "COMMIT" and types_of(full).count("COMMIT") == 1, "COMMIT ends the transaction, once", "..., COMMIT", types_of(full)[-3:])
    expect(stats["flushed_lsn"] >= full[-1][0], "the commit rule: COMMIT's LSN is on disk when OK arrives", ">= %d" % full[-1][0], stats)
    expect(txn_status(db)["active"] is False and txn_status(db)["txid"] == 0, "after COMMIT nothing is open", "active=false, txid=0", txn_status(db))
    # the next transaction has a new BEGIN and a larger id
    id1 = st["txid"]
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (9, 9, 'z')", "OK 1")
    st2 = txn_status(db)
    ok(db, "COMMIT")
    expect(st2["txid"] > id1, "transaction ids grow", "> %d" % id1, st2)
    db.restart(SMALL)
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (10, 9, 'z')", "OK 1")
    st3 = txn_status(db)
    ok(db, "COMMIT")
    expect(st3["txid"] > st2["txid"], "transaction ids keep growing across a restart", "> %d" % st2["txid"], st3)


def test_statements_in_a_transaction_do_not_flush(ctx):
    """P.3.3: the replies of the statements carry no durability promise, so no flush is made for them; COMMIT flushes."""
    db = ctx.new_db(["--page-size", "4096", "--pool-size", "64"])
    t = _table(db)
    ok(db, "INSERT INTO t VALUES (0, 0, 'warm')", "OK 1")
    log = Log(db)
    ok(db, "BEGIN")
    f0 = log.stats()["flushes"]
    for i in range(1, 9):
        ok(db, "INSERT INTO t VALUES (%d, %d, 'row')" % (i, i), "OK 1")
    f1 = log.stats()["flushes"]
    expect(f1 == f0, "eight small inserts into a warm table flushed the log no time", f0, f1)
    ok(db, "COMMIT")
    f2 = log.stats()["flushes"]
    expect(f2 - f1 == 1, "COMMIT flushed once", 1, f2 - f1)


def test_the_log_of_a_rollback(ctx):
    """P.5.2: one CLR per page-changing record, newest first, then ABORT, on disk at OK; `.txn status` counts them; the transaction has no COMMIT."""
    db = ctx.new_db(SMALL)
    t = _table(db)
    rng = ctx.rng
    for i in range(1, 25):
        ok(db, "INSERT INTO t VALUES (%d, %d, %s)" % (i, i % 5, gen.sql_quote("seed %d" % i)), "OK 1")
    log = Log(db)
    lsn0 = wal_lsn(db)
    st0 = txn_status(db)
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (100, 3, 'new'), (101, 3, 'new'), (102, 3, 'new')", "OK 3")
    ok(db, "UPDATE t SET v = v + 1, s = %s WHERE id <= 10" % gen.sql_quote("grown " * 30), "OK 10")
    ok(db, "DELETE FROM t WHERE v = 0", "*")
    ok(db, "ROLLBACK")
    recs = log_after(db, lsn0)
    kinds = types_of(recs)
    n_page = len(page_records(recs))
    expect(kinds[0] == "BEGIN" and kinds[-1] == "ABORT" and "COMMIT" not in kinds, "BEGIN, records, CLRs, ABORT, no COMMIT", "BEGIN ... ABORT", kinds[:3] + kinds[-3:])
    first_clr = kinds.index("CLR")
    expect(all(x == "CLR" or x == "FPI" for x in kinds[first_clr:-1]), "after the first CLR only CLRs (and images) come, then ABORT", "CLR... ABORT", kinds[first_clr:])
    forward = [r for r in recs[:first_clr] if r[1] in PAGE_TYPES]
    expect(kinds.count("CLR") == len(forward) and len(forward) == n_page - 0, "one CLR for each page-changing record of the transaction",
           len(forward), kinds.count("CLR"))
    expect(log.stats()["flushed_lsn"] >= recs[-1][0], "ABORT is on disk when OK arrives", ">= %d" % recs[-1][0], log.stats())
    st = txn_status(db)
    expect(st["rollbacks"] - st0["rollbacks"] == 1 and st["undo_records"] - st0["undo_records"] == len(forward) and not st["active"],
           ".txn status: one rollback, undo_records = the page-changing records", len(forward), st)
    r = ok(db, "SELECT id, v FROM t WHERE id <= 5 ORDER BY id", "OK 5 rows")
    expect(r.rows == ["| %d|%d" % (i, i % 5) for i in range(1, 6)], "the rows are as they were", "...", r.rows)


def test_the_page_count_and_the_indexes_after_a_rollback(ctx):
    """P.5.1: a rollback gives back every page the transaction allocated, takes back every page it freed, and leaves tables, indexes and
    `.lookup` as they were; the file is as long as its page count says."""
    db = ctx.new_db(SMALL)
    t = _table(db)
    for i in range(1, 60):
        ok(db, "INSERT INTO t VALUES (%d, %d, %s)" % (i, i % 7, gen.sql_quote("s%d" % i * 5)), "OK 1")
    ok(db, "CREATE TABLE other (a INTEGER PRIMARY KEY, b TEXT)")
    for i in range(1, 30):
        ok(db, "INSERT INTO other VALUES (%d, %s)" % (i, gen.sql_quote("o%d" % i * 8)), "OK 1")
    ok(db, ".pool flush", "OK*")

    def snapshot():
        pages = int(ok(db, ".page count", "OK*").detail)
        rows = ok(db, "SELECT id, v, s FROM t ORDER BY id", "OK*").rows
        orows = ok(db, "SELECT a, b FROM other ORDER BY a", "OK*").rows
        look = [ok(db, ".lookup t iv %d" % v, "OK*").rows for v in range(7)]
        names = ok(db, ".table list", "OK*").rows
        return pages, rows, orows, look, names

    before = snapshot()
    ok(db, "BEGIN")
    for i in range(100, 400):
        ok(db, "INSERT INTO t VALUES (%d, %d, %s)" % (i, i % 7, gen.sql_quote("big%d" % i * 6)), "OK 1")
    ok(db, "DELETE FROM other WHERE a > 3", "OK*")
    ok(db, "DROP TABLE other")
    ok(db, "CREATE TABLE brand_new (z INTEGER, y TEXT)")
    for i in range(50):
        ok(db, "INSERT INTO brand_new VALUES (%d, %s)" % (i, gen.sql_quote("n%d" % i * 20)), "OK 1")
    ok(db, "UPDATE t SET s = %s WHERE id < 30" % gen.sql_quote("y" * 300), "OK*")
    mid_pages = int(ok(db, ".page count", "OK*").detail)
    expect(mid_pages > before[0], "the transaction grew the file", "> %d" % before[0], mid_pages)
    ok(db, "ROLLBACK")
    after = snapshot()
    for name, b, a in zip(("page count", "table t", "table other", ".lookup of every v", ".table list"), before, after):
        expect(a == b, "after ROLLBACK: %s is as it was" % name, trunc(b), trunc(a))
    ok(db, ".pool flush", "OK*")
    size = os.path.getsize(os.path.join(db.data_dir, "db.byo"))
    expect(size == after[0] * 1024, "the file is page_count x page_size long", after[0] * 1024, size)
    # the rolled-back database works: new rows use the restored free space, and a restart keeps it
    for i in range(200, 230):
        ok(db, "INSERT INTO t VALUES (%d, %d, 'after')" % (i, i % 7), "OK 1")
    ok(db, "INSERT INTO other VALUES (1, 'dup')", "ERR constraint*")
    ok(db, "SELECT id FROM t WHERE v = 3", "OK*")
    db.restart(SMALL)
    r = ok(db, "SELECT id FROM t ORDER BY id", "OK*")
    expect(len(r.rows) == 59 + 30, "after a restart the table has the 59 rows and the 30 that followed", 89, len(r.rows))


def test_the_flush_bound_of_a_big_transaction(ctx):
    """P.6.4, Performance 1: a transaction of 10,000 rows flushes at most 1 + (allocations and frees) + (dirty write-backs) times, plus the
    harness's margin of 2, however many statements it holds; the same work in autocommit flushes at least once per statement."""
    flags = ["--page-size", "4096", "--pool-size", "256"]
    db = ctx.new_db(flags)
    t = _table(db)
    log = Log(db)
    stmts = 100
    per = 100
    lsn0 = wal_lsn(db)
    s0 = _stats(db)
    ok(db, "BEGIN")
    nid = 1
    for _ in range(stmts):
        vals = ", ".join("(%d, %d, 'row %d')" % (nid + k, (nid + k) % 40, nid + k) for k in range(per))
        nid += per
        ok(db, "INSERT INTO t VALUES " + vals, "OK %d" % per)
    ok(db, "COMMIT")
    s1 = _stats(db)
    recs = log_after(db, lsn0)
    a = sum(1 for r in recs if r[1] in ("ALLOC", "FREE"))
    w = s1["dirty_writes"] - s0["dirty_writes"]
    flushes = s1["flushes"] - s0["flushes"]
    expect(flushes <= 1 + a + w + 2, "flushes of a 10,000-row transaction: at most 1 + %d allocations + %d write-backs + 2" % (a, w),
           "<= %d" % (1 + a + w + 2), flushes)
    # the same statements, one transaction each
    db2 = ctx.new_db(flags)
    _table(db2)
    g0 = _stats(db2)["flushes"]
    nid = 1
    for _ in range(stmts):
        vals = ", ".join("(%d, %d, 'row %d')" % (nid + k, (nid + k) % 40, nid + k) for k in range(per))
        nid += per
        ok(db2, "INSERT INTO t VALUES " + vals, "OK %d" % per)
    auto = _stats(db2)["flushes"] - g0
    expect(auto - flushes >= stmts - 10, "the same %d statements in autocommit flush about once more per statement (%d against %d)" % (stmts, auto, flushes),
           ">= %d more" % (stmts - 10), auto - flushes)
    n = 400
    f0 = _stats(db)["flushes"]
    for i in range(n):
        ok(db, "INSERT INTO t VALUES (%d, 1, 'auto')" % (100000 + i), "OK 1")
    f1 = _stats(db)["flushes"]
    expect(f1 - f0 >= n, "%d autocommit statements flush at least %d times" % (n, n), ">= %d" % n, f1 - f0)
    ok(db, "BEGIN")
    f2 = _stats(db)["flushes"]
    s2 = _stats(db)
    l2 = wal_lsn(db)
    for i in range(n):
        ok(db, "INSERT INTO t VALUES (%d, 1, 'tx')" % (200000 + i), "OK 1")
    ok(db, "COMMIT")
    s3 = _stats(db)
    a2 = sum(1 for r in log_after(db, l2) if r[1] in ("ALLOC", "FREE"))
    fl = s3["flushes"] - s2["flushes"]
    expect(fl <= 1 + a2 + (s3["dirty_writes"] - s2["dirty_writes"]) + 2, "400 single-row statements in a transaction flush within the same bound",
           "<= %d" % (3 + a2 + s3["dirty_writes"] - s2["dirty_writes"]), fl)
    expect(fl < n // 4, "... and far less than once per statement", "< %d" % (n // 4), fl)
    r = ok(db, "SELECT COUNT(*) FROM t", "OK 1 rows")
    expect(r.rows == ["| %d" % (stmts * per + 2 * n)], "all the rows are there", stmts * per + 2 * n, r.rows)


def test_status_counters(ctx):
    """P.8: commits, rollbacks, statement_undos and undo_records count what happened since the process started; a restart zeroes them."""
    db = ctx.new_db(SMALL)
    t = _table(db)
    st = txn_status(db)
    expect(st == dict(active=False, txid=0, first_lsn=0, records=0, commits=0, rollbacks=0, statement_undos=0, undo_records=0),
           "a fresh process: nothing open, all counters 0", "zeros", st)
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (1, 1, 'a')", "OK 1")
    ok(db, "COMMIT")
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (2, 1, 'a')", "OK 1")
    ok(db, "ROLLBACK")
    st = txn_status(db)
    expect(st["commits"] == 1 and st["rollbacks"] == 1 and st["statement_undos"] == 0 and st["undo_records"] > 0,
           "one commit, one rollback, no statement undo, some records reverted", "1,1,0,>0", st)
    ok(db, ".stats reset")
    expect(txn_status(db)["commits"] == 1, ".stats reset does not touch the transaction counters", 1, txn_status(db))
    db.restart(SMALL)
    st = txn_status(db)
    expect(st["commits"] == 0 and st["rollbacks"] == 0 and st["undo_records"] == 0, "a restart zeroes the counters", "zeros", st)
