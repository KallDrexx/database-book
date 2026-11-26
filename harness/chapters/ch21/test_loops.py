"""Chapter 21: seeded crash loops. A randomized workload runs against a database armed with one fault flag; when the fault fires (or
the workload ends), the process is killed, restarted without the flag, and the table is compared with the model of what was
acknowledged: the acknowledged statements, plus the interrupted one entirely or not at all. The same data directory goes through many
crashes in a row, checkpoints included (Validation; Project P.5 to P.8)."""
from dbtest.driver import DBExited
from dbtest.heapmodel import expect
from dbtest.recmodel import bad_pages, outcome, run_until_death, send_until_death
from dbtest.walmodel import Table

CONFIGS = [
    ["--page-size", "1024", "--pool-size", "3"],
    ["--page-size", "1024", "--pool-size", "6", "--eviction", "lru"],
    ["--page-size", "2048", "--pool-size", "4"],
    ["--page-size", "4096", "--pool-size", "5", "--group-commit-us", "1500"],
    ["--page-size", "4096", "--pool-size", "64", "--checkpoint-bytes", "60000"],
    ["--page-size", "16384", "--pool-size", "3"],
]
FAULTS = ["--crash-after-wal-flushes", "--crash-after-page-writes", "--torn-write-at"]
LOOPS_PER_CONFIG = 45


def test_hundreds_of_crash_loops(ctx):
    rng = ctx.rng
    loops = deaths = stmt_deaths = torn = undone = 0
    for ci, cfg in enumerate(CONFIGS):
        db = ctx.new_db(cfg, data_dir=ctx.tmpdir())
        t = Table()
        t.create(db)
        for loop in range(LOOPS_PER_CONFIG):
            loops += 1
            fault = rng.choice(FAULTS + [None])
            n = rng.choice([1, 2, 3, 5, 8, 13, 21, 34, 55])
            what = "config %d, loop %d (%s %s)" % (ci, loop, fault, n)
            db.kill()
            before_all = dict(t.rows)
            flags = cfg + ([fault, str(n)] if fault else [])
            try:
                db.start(flags)
            except DBExited:                       # the fault fired inside recovery itself
                deaths += 1
                db.kill()
                db.start(cfg)
                outcome(db, t, before_all, before_all, what + ": died in recovery", rng, allow=("before",))
                continue
            if rng.random() < 0.15:
                if send_until_death(db, ".checkpoint"):
                    deaths += 1
                    db.kill()
                    db.start(cfg)
                    outcome(db, t, before_all, before_all, what + ": died in a checkpoint", rng, allow=("before",))
                    continue
            d = run_until_death(db, t, rng, rng.randint(2, 18))
            if not d.died:
                continue
            deaths += 1
            stmt_deaths += 1
            db.kill()
            bad = bad_pages(db)
            torn += bool(bad)
            db.start(cfg)
            outcome(db, t, d.before, d.after, what, rng)
        db.kill()                       # the last process may still have a fault armed: crash it, recover, then shut down cleanly
        db.start(cfg)
        db.restart(cfg)
        t.check(db, "config %d after the last loop and a clean restart" % ci, rng)
        db.stop()
        expect(not bad_pages(db), "config %d: every page intact after the final clean shutdown" % ci, "none", bad_pages(db))
    expect(loops >= 250, "at least 250 loops", ">= 250", loops)
    expect(stmt_deaths >= 80, "the faults fired in the middle of statements in at least 80 loops", ">= 80", stmt_deaths)
    expect(torn >= 3, "some crashes left a page that fails its checksum", ">= 3", torn)
