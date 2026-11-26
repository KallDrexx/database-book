"""Chapter 24: seeded crash loops over multi-statement transactions (Project P.7). A random workload of transactions (statements, COMMIT,
ROLLBACK, `.pool flush` to force stolen pages into the data file) runs against a database armed with one fault flag; when the fault fires, the
process is killed and restarted, and the table is compared with the model: every acknowledged COMMIT and autocommit statement is present, the
open transaction is absent entirely, and a transaction that was inside its COMMIT is entirely present or entirely absent."""
from dbtest.driver import DBExited
from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import bad_pages, outcome, recovery_stats
from dbtest.txnmodel import TxTable, ok, txn_status

CONFIGS = [
    ["--page-size", "1024", "--pool-size", "3"],
    ["--page-size", "1024", "--pool-size", "6", "--eviction", "lru"],
    ["--page-size", "2048", "--pool-size", "4"],
    ["--page-size", "4096", "--pool-size", "5", "--group-commit-us", "1500"],
    ["--page-size", "4096", "--pool-size", "64", "--checkpoint-bytes", "60000"],
    ["--page-size", "16384", "--pool-size", "3"],
]
FAULTS = ["--crash-after-wal-flushes", "--crash-after-page-writes", "--torn-write-at"]
LOOPS_PER_CONFIG = 26


class Run:
    """One database process's workload: sends statements, tracks what the model would hold if the process died now."""

    def __init__(self, db, t, rng):
        self.db, self.t, self.rng = db, t, rng
        self.died = False
        self.before = self.after = None
        self.acked = 0

    def send(self, sql, want, before, after):
        """Send; on death record the states a recovery may legally show: `before` or `after`."""
        try:
            r = self.db.send(sql, timeout=max(self.db.timeout, 30.0))
        except DBExited:
            self.died, self.before, self.after = True, before, after
            return None
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 90), want, trunc(r.text()))
        self.acked += 1
        return r

    def step(self):
        t, rng = self.t, self.rng
        committed = dict(t.committed)
        if not t.open:
            if rng.random() < 0.45:
                if self.send("BEGIN", "OK", t.rows, t.rows) is not None:
                    t.open = True
                    t.committed = dict(t.rows)
                return
            before = dict(t.rows)
            sql, want = t.op(rng)
            after = dict(t.rows)
            t.rows = before
            if self.send(sql, want, before, after) is not None:
                t.rows = after
                t.committed = dict(after)
            return
        roll = rng.random()
        if roll < 0.12:
            if self.send("COMMIT", "OK", t.committed, t.rows) is not None:
                t.open, t.committed = False, dict(t.rows)
        elif roll < 0.20:
            if self.send("ROLLBACK", "OK", t.committed, t.committed) is not None:
                t.open, t.rows = False, dict(t.committed)
        elif roll < 0.30:
            self.send(".pool flush", "OK", t.committed, t.committed)      # stolen pages of the open transaction reach the file
        else:
            before = dict(t.rows)
            sql, want = t.op(rng, text_max=200 if rng.random() < 0.3 else 60)
            after = dict(t.rows)
            t.rows = before
            if self.send(sql, want, t.committed, t.committed) is not None:
                t.rows = after


def test_hundreds_of_crash_loops_with_transactions(ctx):
    rng = ctx.rng
    loops = deaths = tx_deaths = in_commit = undone = torn = 0
    for ci, cfg in enumerate(CONFIGS):
        db = ctx.new_db(cfg, data_dir=ctx.tmpdir())
        t = TxTable()
        t.create(db)
        for loop in range(LOOPS_PER_CONFIG):
            loops += 1
            fault = rng.choice(FAULTS + [None])
            n = rng.choice([1, 2, 3, 5, 8, 13, 21, 34, 55, 89])
            what = "config %d, loop %d (%s %s)" % (ci, loop, fault, n)
            was_open = t.open
            db.kill()
            t.lose_open_transaction()
            before_all = dict(t.committed)
            flags = cfg + ([fault, str(n)] if fault else [])
            try:
                db.start(flags)
            except DBExited:                       # the fault fired inside recovery itself (the dead process may have left a transaction to undo)
                deaths += 1
                db.kill()
                db.start(cfg)
                outcome(db, t, before_all, before_all, what + ": died in recovery", rng, allow=("before",))
                t.committed = dict(t.rows)
                continue
            if was_open:
                undone += recovery_stats(db)["undo_records"] > 0
            run = Run(db, t, rng)
            for _ in range(rng.randint(4, 40)):
                run.step()
                if run.died:
                    break
            if not run.died:
                continue
            deaths += 1
            tx_deaths += t.open or run.before is not run.after
            db.kill()
            bad = bad_pages(db)
            torn += bool(bad)
            db.start(cfg)
            which = outcome(db, t, run.before, run.after, what, rng)
            in_commit += run.after is not run.before and run.after == t.rows and which == "after" and t.open
            t.open = False
            t.committed = dict(t.rows)
            st = txn_status(db)
            expect(not st["active"], "%s: no transaction is open after a restart" % what, "active=false", st)
        db.kill()
        db.start(cfg)
        db.restart(cfg)
        t.lose_open_transaction()
        t.check(db, "config %d after the last loop and a clean restart" % ci, rng)
        db.stop()
        expect(not bad_pages(db), "config %d: every page intact after the final clean shutdown" % ci, "none", bad_pages(db))
    expect(loops >= 150, "at least 150 loops", ">= 150", loops)
    expect(tx_deaths >= 40, "the faults fired in the middle of transactions in at least 40 loops", ">= 40", tx_deaths)
    expect(undone >= 10, "recovery undid an unfinished transaction in at least 10 loops", ">= 10", undone)


def test_stolen_pages_of_an_open_transaction_are_undone(ctx):
    """P.7.1, P.3.4: `.pool flush` writes the dirty pages of an open transaction to the data file; a crash right after leaves them there, and the
    recovery removes every trace (`undo_records` > 0), while a COMMIT before the crash keeps them."""
    rng = ctx.rng
    cfg = ["--page-size", "1024", "--pool-size", "6"]
    db = ctx.new_db(cfg)
    t = TxTable()
    t.create(db)
    for _ in range(40):
        sql, want = t.op(rng)
        ok(db, sql, want)
    t.committed = dict(t.rows)
    for committed in (False, True):
        t.begin(db)
        for _ in range(30):
            sql, want = t.op(rng, text_max=300)
            ok(db, sql, want)
        ok(db, ".pool flush", "OK*")
        if committed:
            t.commit(db)
        db.kill()
        db.start(cfg)
        rs = recovery_stats(db)
        if committed:
            expect(rs["undo_records"] == 0, "after a COMMIT there is nothing to undo", 0, rs)
        else:
            expect(rs["undo_records"] > 0, "the unfinished transaction was undone by recovery", "> 0", rs)
            t.lose_open_transaction()
        t.check(db, "after the crash (committed=%s)" % committed, rng)
        expect(not bad_pages(db), "no damaged page", "none", bad_pages(db))
        # a second crash finds nothing left to undo, and the state is the same
        db.kill()
        db.start(cfg)
        expect(recovery_stats(db)["undo_records"] == 0, "recovery is idempotent: the second one undoes nothing", 0, recovery_stats(db))
        t.check(db, "after a second crash", rng)


def _rollback_workload(db, seed, cfg):
    """The same random transaction every time (a fixed seed): returns (flushes before ROLLBACK, the model)."""
    import random
    rng = random.Random(seed)
    t = TxTable()
    t.create(db)
    for _ in range(25):
        sql, want = t.op(rng)
        ok(db, sql, want)
    t.committed = dict(t.rows)
    t.begin(db)
    for _ in range(40):
        sql, want = t.op(rng, text_max=250)
        ok(db, sql, want)
    return t


def test_a_crash_in_the_middle_of_a_rollback(ctx):
    """P.7.2, Concepts 5: the process is killed after the j-th log flush counted from its start, for every j that falls inside the ROLLBACK of a
    transaction (the same transaction in every run). Recovery finishes the rollback: the table is the committed one, the log holds exactly one CLR
    per page-changing record of the transaction (nothing reverted twice) and ends with ABORT."""
    from dbtest.walmodel import Log
    from dbtest.txnmodel import PAGE_TYPES
    cfg = ["--page-size", "1024", "--pool-size", "4"]
    seed = ctx.seed
    cal = ctx.new_db(cfg, data_dir=ctx.tmpdir())
    _rollback_workload(cal, seed, cfg)
    f0 = Log(cal).stats()["flushes"]
    ok(cal, "ROLLBACK")
    f1 = Log(cal).stats()["flushes"]
    expect(f1 > f0, "the rollback flushed the log at least once", "> %d" % f0, f1)
    killed = 0
    total = f1 - f0
    positions = sorted(set(list(range(1, total + 1)) if total <= 12 else [1 + (total - 1) * i // 11 for i in range(12)]))
    for j in positions:
        db = ctx.new_db(cfg + ["--crash-after-wal-flushes", str(f0 + j)], data_dir=ctx.tmpdir())
        t = _rollback_workload(db, seed, cfg)
        try:
            db.send("ROLLBACK", timeout=max(db.timeout, 30.0))
        except DBExited:
            killed += 1
        db.kill()
        db.start(cfg)
        t.lose_open_transaction()
        t.check(db, "killed after flush %d+%d" % (f0, j), ctx.rng)
        recs = Log(db).dump()
        kinds = [r[1] for r in recs]
        first_begin = max(i for i, k in enumerate(kinds) if k == "BEGIN")
        mine = recs[first_begin:]
        fwd = [r for r in mine[:[r[1] for r in mine].index("CLR")] if r[1] in PAGE_TYPES]
        expect(len([r for r in mine if r[1] == "CLR"]) == len(fwd) and mine[-1][1] == "ABORT",
               "killed after flush %d+%d: one CLR per page-changing record (%d), ABORT last" % (f0, j, len(fwd)), len(fwd),
               ([r[1] for r in mine].count("CLR"), mine[-1][1]))
        expect(recovery_stats(db)["undo_records"] <= len(fwd), "recovery reverted no record twice", "<= %d" % len(fwd), recovery_stats(db))
    expect(killed >= 1, "the fault fired inside the rollback in at least one run", ">= 1", killed)
