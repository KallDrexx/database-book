"""Chapter 24: a command that fails in the middle of its page changes is reverted, alone (Project P.4, P.9). `.fail after n` makes the n-th
page-changing record fail with ERR io; the tests sweep n over every position of random statements, inside a transaction and in autocommit,
with a roomy pool and a pool of four frames, for DML and for DDL, and check the table, its secondary index, the log and `.txn status`."""
from dbtest import gen
from dbtest.heapmodel import expect, trunc
from dbtest.txnmodel import PAGE_TYPES, TxTable, fail_after, fail_off, log_after, ok, page_records, txn_status, types_of, wal_lsn
from dbtest.walmodel import Log

CONFIGS = [["--page-size", "4096", "--pool-size", "64"], ["--page-size", "1024", "--pool-size", "4"],
           ["--page-size", "2048", "--pool-size", "6", "--eviction", "lru"]]
MAX_K = 80


def _sweep(db, t, rng, sql, want, in_txn, what):
    """Run `sql` once with each failure position k = 1, 2, ... until it succeeds. Every failure must leave exactly the rows `t` had."""
    before = dict(t.rows)
    pos = 0
    for k in range(1, MAX_K):
        t.rows = dict(before)
        base_lsn = wal_lsn(db)
        st0 = txn_status(db)
        fail_after(db, k)
        r = db.send(sql, timeout=max(db.timeout, 30.0))
        fail_off(db)
        if r.kind == "ERR" and r.category == "io":
            pos += 1
            st = txn_status(db)
            expect(st["active"] == in_txn, "%s, k=%d: the transaction state is unchanged by the failure" % (what, k), in_txn, st)
            expect(st["undo_records"] - st0["undo_records"] == k - 1,
                   "%s, k=%d: the n-th record failed, so the n-1 records before it were reverted" % (what, k), k - 1, st["undo_records"] - st0["undo_records"])
            if k > 1:
                expect(st["statement_undos"] - st0["statement_undos"] == 1, "%s, k=%d: one command was undone" % (what, k), 1, st)
            recs = log_after(db, base_lsn)
            kinds = types_of(recs)
            clrs = kinds.count("CLR")
            expect(clrs == k - 1 and len(page_records(recs)) == k - 1, "%s, k=%d: %d page records and as many CLRs" % (what, k, k - 1), k - 1, (len(page_records(recs)), clrs))
            if not in_txn and recs:
                expect(kinds[-1] == "ABORT" and "COMMIT" not in kinds, "%s, k=%d: an autocommit command that failed ends with ABORT, not COMMIT" % (what, k),
                       "... ABORT", kinds[-4:])
            else:
                expect("COMMIT" not in kinds and "ABORT" not in kinds, "%s, k=%d: no end record inside a transaction" % (what, k), "none", kinds[-4:])
            t.check(db, "%s, k=%d, after the failure" % (what, k), rng)
            continue
        expect(r.status.startswith(want), "%s: reply to %s without a failure armed in reach" % (what, trunc(sql, 80)), want, trunc(r.text()))
        break
    else:
        raise AssertionError("the statement never succeeded within %d positions" % MAX_K)
    return pos


def _run(ctx, cfg, in_txn_mode, n_statements):
    rng = ctx.rng
    db = ctx.new_db(cfg)
    t = TxTable()
    t.create(db)
    positions = 0
    # a first batch of rows, committed
    ok(db, "INSERT INTO t VALUES " + ", ".join("(%d, %d, %s)" % (i, i % 9, gen.sql_quote(gen.rand_text(rng, 40))) for i in range(1, 31)), "OK 30")
    r = ok(db, "SELECT id, v, s FROM t ORDER BY id", "OK 30 rows")
    t.rows = {int(c[0]): (int(c[1]), c[2]) for c in r.cells()}
    t.next_id = 31
    t.committed = dict(t.rows)
    in_txn = False
    for i in range(n_statements):
        if in_txn_mode == "txn" and not in_txn:
            t.begin(db)
            in_txn = True
        elif in_txn_mode == "txn" and in_txn and rng.random() < 0.15:
            if rng.random() < 0.5:
                t.commit(db)
            else:
                t.rollback(db)
            in_txn = False
            t.check(db, "after the end of a transaction", rng)
            continue
        before = dict(t.rows)
        sql, want = t.op(rng)
        after = dict(t.rows)
        t.rows = before
        positions += _sweep_op(db, t, rng, sql, want, in_txn, "%s statement %d" % (in_txn_mode, i), after)
        if not in_txn:
            t.autocommit_done()
    if in_txn:
        t.commit(db)
    t.check(db, "at the end", rng)
    db.restart(cfg)
    t.check(db, "after a restart", rng)
    return positions


def _sweep_op(db, t, rng, sql, want, in_txn, what, after):
    pos = _sweep(db, t, rng, sql, want, in_txn, what)
    t.rows = after
    return pos


def test_failed_statements_in_a_transaction(ctx):
    """P.4.1, P.4.2: with the failure armed at every position of every statement of a transaction, the failed statement leaves no trace, the
    earlier statements stay, the transaction is still open, and it commits the statements that did not fail."""
    total = 0
    for cfg in CONFIGS:
        total += _run(ctx, cfg, "txn", 22)
    expect(total >= 60, "the sweeps made at least 60 statements fail in the middle", ">= 60", total)


def test_failed_statements_in_autocommit(ctx):
    """P.4.3: without a transaction a command that fails after logging is reverted and its records end with ABORT."""
    total = 0
    for cfg in CONFIGS:
        total += _run(ctx, cfg, "auto", 18)
    expect(total >= 40, "the sweeps made at least 40 statements fail in the middle", ">= 40", total)


def test_a_failed_statement_then_a_rollback_reverts_nothing_twice(ctx):
    """P.4, P.5.2: after a partial rollback, ROLLBACK skips what is already reverted: the CLRs of the whole run are one per page-changing record
    that the transaction ever logged and that was not reverted before, and `undo_records` adds up."""
    db = ctx.new_db(["--page-size", "1024", "--pool-size", "8"])
    t = TxTable()
    t.create(db)
    rng = ctx.rng
    ok(db, "INSERT INTO t VALUES (1, 1, 'base'), (2, 2, 'base')", "OK 2")
    t.rows = {1: (1, "base"), 2: (2, "base")}
    t.committed = dict(t.rows)
    lsn0 = wal_lsn(db)
    st0 = txn_status(db)
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (3, 3, %s), (4, 4, %s)" % (gen.sql_quote("a" * 300), gen.sql_quote("b" * 300)), "OK 2")
    ok(db, "UPDATE t SET s = %s WHERE id <= 2" % gen.sql_quote("c" * 400), "OK 2")
    mid = wal_lsn(db)
    k = 4
    fail_after(db, k)
    r = db.send("INSERT INTO t VALUES (5, 5, %s), (6, 6, %s), (7, 7, %s), (8, 8, %s)" % tuple(gen.sql_quote("d" * 350) for _ in range(4)))
    fail_off(db)
    expect(r.kind == "ERR" and r.category == "io", "the third statement failed at its record %d" % k, "ERR io", trunc(r.text()))
    ok(db, "INSERT INTO t VALUES (9, 9, 'tail')", "OK 1")
    ok(db, "ROLLBACK")
    recs = log_after(db, lsn0)
    forward = [r for r in recs if r[1] in PAGE_TYPES]
    first_clr = types_of(recs).index("CLR")
    kinds = types_of(recs)
    n_fwd = len([x for x in recs[:first_clr] if x[1] in PAGE_TYPES])
    n_clr = kinds.count("CLR")
    # every forward record is reverted exactly once: by the statement undo (k-1 of them) or by ROLLBACK (all the others)
    expect(n_clr == len(forward), "one CLR per page-changing record, %d in all, and none for a CLR" % len(forward), len(forward), n_clr)
    st = txn_status(db)
    expect(st["undo_records"] - st0["undo_records"] == len(forward) and st["statement_undos"] - st0["statement_undos"] == 1,
           "undo_records counts each reverted record once", len(forward), st)
    r = ok(db, "SELECT id, v, s FROM t ORDER BY id", "OK 2 rows")
    expect(r.rows == ["| 1|1|base", "| 2|2|base"], "the rows are those of the start", "2 rows", r.rows)


def test_failures_in_ddl(ctx):
    """P.4.1, P.5.1: CREATE INDEX, DROP INDEX, DROP TABLE and CREATE TABLE that fail at any position leave the catalog, the rows and the indexes
    as they were, and succeed afterwards."""
    for cfg in CONFIGS[:2]:
        rng = ctx.rng
        db = ctx.new_db(cfg)
        ok(db, "CREATE TABLE u (id INTEGER PRIMARY KEY, a INTEGER, s TEXT)")
        ok(db, "INSERT INTO u VALUES " + ", ".join("(%d, %d, %s)" % (i, i % 11, gen.sql_quote("row%d" % i * 6)) for i in range(1, 61)), "OK 60")
        ok(db, "BEGIN")

        def state():
            rows = ok(db, "SELECT id, a, s FROM u ORDER BY id", "OK*").rows if "u" in [x[2:] for x in ok(db, ".table list", "OK*").rows] else None
            return ok(db, ".table list", "OK*").rows, rows

        def sweep(sql, want="OK", what=""):
            before = state()
            n = 0
            for k in range(1, MAX_K):
                fail_after(db, k)
                r = db.send(sql, timeout=max(db.timeout, 30.0))
                fail_off(db)
                if r.kind == "ERR" and r.category == "io":
                    n += 1
                    expect(state() == before, "%s, k=%d: the catalog and the rows are as before the failed command" % (what, k), trunc(before), trunc(state()))
                    continue
                expect(r.status == want, "%s: reply when it finally succeeds" % what, want, trunc(r.text()))
                return n
            raise AssertionError("never succeeded")

        n1 = sweep("CREATE INDEX u_a ON u (a)", what="CREATE INDEX")
        r = ok(db, "SELECT id FROM u WHERE a = 3 ORDER BY id", "OK*")
        expect(r.rows == ["| %d" % i for i in range(1, 61) if i % 11 == 3], "the index that was finally built finds the right rows", "ids", r.rows)
        n2 = sweep("DROP INDEX u_a", what="DROP INDEX")
        n3 = sweep("CREATE INDEX u_a ON u (a)", what="CREATE INDEX (again)")
        n4 = sweep("CREATE TABLE w (k INTEGER PRIMARY KEY, z TEXT)", what="CREATE TABLE")
        sweep("INSERT INTO w VALUES (1, 'x'), (2, 'y')", "OK 2", what="INSERT into the new table")
        n5 = sweep("DROP TABLE u", what="DROP TABLE")
        ok(db, "CREATE TABLE u (id INTEGER PRIMARY KEY, a INTEGER, s TEXT)")
        ok(db, "ROLLBACK")
        # the whole transaction is gone: u is as at BEGIN, with its index undone and w never created
        names = [x[2:] for x in ok(db, ".table list", "OK*").rows]
        expect(names == ["u"], "after ROLLBACK only the table that existed at BEGIN is left", ["u"], names)
        r = ok(db, "SELECT id, a FROM u WHERE a = 3 ORDER BY id", "OK*")
        expect(r.rows == ["| %d|3" % i for i in range(1, 61) if i % 11 == 3], "its rows are intact", "ids", r.rows)
        ok(db, "CREATE INDEX u_a ON u (a)")
        ok(db, "DROP INDEX u_a")
        expect(n1 >= 1 and n2 >= 1 and n3 >= 1 and n4 >= 1 and n5 >= 1, "each DDL statement had at least one position at which it failed", ">= 1 each",
               (n1, n2, n3, n4, n5))
        db.restart(cfg)
        names = [x[2:] for x in ok(db, ".table list", "OK*").rows]
        expect(names == ["u"], "after a restart too", ["u"], names)
