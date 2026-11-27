"""Chapter 24: rollbacks of transactions bigger than the buffer pool, with allocation, freeing, DDL and raw page commands, and the correctness
of the database that goes on afterwards (Project P.5; Concepts 5 and 6). Rounds of random transactions that commit or roll back, checked
against a model."""
import os

from dbtest import gen
from dbtest.heapmodel import expect, trunc
from dbtest.txnmodel import PAGE_TYPES, TxTable, log_after, ok, txn_status, types_of, wal_lsn
from dbtest.walmodel import Log

CONFIGS = [["--page-size", "1024", "--pool-size", "4"], ["--page-size", "2048", "--pool-size", "5", "--eviction", "lru"],
           ["--page-size", "4096", "--pool-size", "256"]]


def test_a_transaction_bigger_than_the_pool_rolls_back(ctx):
    """P.5.4, P.5.1: a transaction that overflows a 4-frame pool (so most of its dirty pages are stolen) rolls back to exactly the earlier state:
    rows, indexes, page count, file length; `undo_records` is the number of page-changing records it logged."""
    rng = ctx.rng
    for cfg in CONFIGS:
        db = ctx.new_db(cfg)
        t = TxTable()
        t.create(db)
        ps = int(cfg[1])
        for i in range(60):
            sql, want = t.op(rng)
            ok(db, sql, want)
        t.committed = dict(t.rows)
        ok(db, ".pool flush", "OK*")
        pages0 = int(ok(db, ".page count", "OK*").detail)
        lsn0 = wal_lsn(db)
        st0 = txn_status(db)
        t.begin(db)
        for i in range(80):
            sql, want = t.op(rng, text_max=300)
            ok(db, sql, want)
        ok(db, ".page alloc", "OK*")
        ok(db, ".page alloc", "OK*")
        t.rollback(db)
        recs = log_after(db, lsn0)
        kinds = types_of(recs)
        first_clr = kinds.index("CLR")
        fwd = [r for r in recs[:first_clr] if r[1] in PAGE_TYPES]
        st = txn_status(db)
        expect(kinds.count("CLR") == len(fwd) and st["undo_records"] - st0["undo_records"] == len(fwd) and kinds[-1] == "ABORT",
               "%s: %d records, %d CLRs, undo_records %d, ABORT last" % (cfg, len(fwd), kinds.count("CLR"), st["undo_records"] - st0["undo_records"]),
               len(fwd), (kinds.count("CLR"), st["undo_records"] - st0["undo_records"]))
        expect(len(fwd) > 100, "the transaction was big (%d page records)" % len(fwd), "> 100", len(fwd))
        t.check(db, "%s after the rollback" % cfg, rng)
        expect(int(ok(db, ".page count", "OK*").detail) == pages0, "%s: the page count is back to %d" % (cfg, pages0), pages0, ok(db, ".page count", "OK*").status)
        ok(db, ".pool flush", "OK*")
        expect(os.path.getsize(os.path.join(db.data_dir, "db.byo")) == pages0 * ps, "%s: the file is page_count x page_size long" % cfg, pages0 * ps,
               os.path.getsize(os.path.join(db.data_dir, "db.byo")))
        # the log is a history: a recovery after the rollback has nothing left to undo
        db.kill()
        db.start(cfg)
        rs = ok(db, ".recovery stats")
        got = {r[2:].split("=")[0]: int(r.split("=")[1]) for r in rs.rows}
        expect(got["undo_records"] == 0, "%s: a crash after a finished rollback has nothing to undo" % cfg, 0, got)
        t.check(db, "%s after the crash" % cfg, rng)


def test_rounds_of_transactions_against_a_model(ctx):
    """P.4, P.5, Concepts 6: seeded rounds of random transactions, each committed or rolled back, with the table and its index checked after every
    round: derived state (the catalog, free-space maps, index roots) is rebuilt correctly after every undo."""
    rng = ctx.rng
    for cfg in CONFIGS[:2] + CONFIGS[2:]:
        db = ctx.new_db(cfg)
        t = TxTable()
        t.create(db)
        rolled = 0
        for rnd in range(14):
            t.begin(db)
            for _ in range(rng.randint(1, 25)):
                sql, want = t.op(rng, text_max=120)
                ok(db, sql, want)
            if rng.random() < 0.15:
                ok(db, "CREATE TABLE tmp%d (a INTEGER PRIMARY KEY, b TEXT)" % rnd)
                ok(db, "INSERT INTO tmp%d VALUES (1, 'x')" % rnd, "OK 1")
            # random choice, but force a rollback when too few rounds are left to reach three
            if rng.random() < 0.5 or rolled + (14 - rnd) <= 3:
                t.rollback(db)
                rolled += 1
                names = [r[2:] for r in ok(db, ".table list", "OK*").rows]
                expect(names == ["t"], "round %d: the tables created in the rolled-back transaction are gone" % rnd, ["t"], names)
            else:
                t.commit(db)
                for r in ok(db, ".table list", "OK*").rows:
                    if r[2:] != "t":
                        ok(db, "DROP TABLE " + r[2:])
            t.check(db, "%s round %d" % (cfg, rnd), rng)
            # work right after the end of a transaction: autocommit statements (they use the free space the rollback restored)
            for _ in range(rng.randint(0, 4)):
                sql, want = t.op(rng, text_max=120)
                ok(db, sql, want)
                t.autocommit_done()
            t.check(db, "%s round %d, autocommit statements after it" % (cfg, rnd), rng)
        expect(rolled >= 3, "at least three rounds rolled back", ">= 3", rolled)
        db.restart(cfg)
        t.check(db, "%s after a restart" % cfg, rng)
