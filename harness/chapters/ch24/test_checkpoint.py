"""Chapter 24: checkpoints and a transaction that stays open (Project P.3.5; Performance 3). No checkpoint while a transaction that has logged
something is open, so the retained log grows with it; a checkpoint soon after it ends."""
from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import wal_dir_bytes
from dbtest.txnmodel import ok, txn_status
from dbtest.walmodel import Log, Table

N = 30000


def _rows(start, n, width=100):
    return ", ".join("(%d, %d, '%s')" % (start + i, i % 50, "x" * width) for i in range(n))


def test_no_automatic_checkpoint_while_a_transaction_is_open(ctx):
    """P.3.5: with --checkpoint-bytes N, a transaction that writes several times N bytes of log sees no checkpoint until it ends; the log grows
    with it; after COMMIT (or ROLLBACK) a checkpoint is taken, and the log shrinks."""
    for ending in ("COMMIT", "ROLLBACK"):
        db = ctx.new_db(["--page-size", "4096", "--pool-size", "64", "--checkpoint-bytes", str(N)])
        t = Table()
        t.create(db)
        log = Log(db)
        # warm: the automatic checkpoint works without a transaction
        for k in range(10):
            ok(db, "INSERT INTO t VALUES " + _rows(1 + k * 20, 20), "OK 20")
        ok(db, ".ping", "OK pong")
        expect(any(r[1] == "CKPT_BEGIN" for r in log.dump()), "outside a transaction the automatic checkpoint runs", "a CKPT_BEGIN", "none")
        ok(db, "BEGIN")
        sizes = []
        nid = 1000
        for k in range(14):
            ok(db, "INSERT INTO t VALUES " + _rows(nid, 20), "OK 20")
            nid += 20
            sizes.append(log.stats()["bytes"])
        recs = log.dump()
        begin = max(i for i, r in enumerate(recs) if r[1] == "BEGIN")
        inside = [r[1] for r in recs[begin:]]
        used = log.stats()["bytes"] - sum(r[3] for r in recs[:begin])
        expect("CKPT_BEGIN" not in inside, "no checkpoint began inside the transaction", "none", inside.count("CKPT_BEGIN"))
        expect(used > 3 * N, "the transaction wrote more than 3 x --checkpoint-bytes (%d bytes)" % used, "> %d" % (3 * N), used)
        expect(all(b >= a for a, b in zip(sizes, sizes[1:])) and sizes[-1] > sizes[0], "the retained log only grew while the transaction was open",
               "non-decreasing", sizes)
        r = db.send(".checkpoint")
        expect(r.kind == "ERR" and r.category == "txn", ".checkpoint inside it is ERR txn", "ERR txn", trunc(r.text()))
        peak = wal_dir_bytes(db)
        ok(db, ending)
        ok(db, ".ping", "OK pong")
        recs = log.dump()
        expect(any(r[1] == "CKPT_BEGIN" for r in recs[begin:]) or any(r[1] == "CKPT_BEGIN" for r in recs[-6:]),
               "after %s the checkpoint was taken" % ending, "a CKPT_BEGIN", [r[1] for r in recs[-6:]])
        after = wal_dir_bytes(db)
        expect(after < peak, "and the log shrank (%d -> %d bytes)" % (peak, after), "< %d" % peak, after)
        st = txn_status(db)
        expect(not st["active"], "nothing is open", "active=false", st)


def test_a_transaction_that_has_logged_nothing_does_not_block_a_checkpoint(ctx):
    """P.3.5: `.checkpoint` is `ERR txn` only if the open transaction has logged records."""
    db = ctx.new_db(["--page-size", "1024", "--pool-size", "8"])
    t = Table()
    t.create(db)
    ok(db, "INSERT INTO t VALUES (1, 1, 'a')", "OK 1")
    ok(db, "BEGIN")
    ok(db, "SELECT id FROM t", "OK 1 rows")
    ok(db, ".checkpoint")
    ok(db, "INSERT INTO t VALUES (2, 2, 'b')", "OK 1")
    r = db.send(".checkpoint")
    expect(r.kind == "ERR" and r.category == "txn", "once the transaction has changed something it is refused", "ERR txn", trunc(r.text()))
    ok(db, "ROLLBACK")
    ok(db, ".checkpoint")
    r = ok(db, "SELECT id FROM t", "OK 1 rows")
