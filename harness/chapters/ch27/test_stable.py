"""Chapter 27 (Project P.6.2; Validation): cursors under change. With --concurrency mvcc another session updates, deletes, inserts,
rolls back and runs VACUUM between the FETCHes of a cursor, with small pages and a small pool so that the index trees split and
merge underneath it. The cursor must still return exactly the rows its SELECT returned when it was declared, by whatever access
path (sequential scan, ordered index scan, index range, join)."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok

from dbtest.cursormodel import FLAGS, QUERIES, load, run_cursors


def make_disturbance(db, rng):
    """A callable that runs one random batch of changes in session 2 and returns to session 1."""
    state = {"next_id": 1000}

    def disturb():
        ok(db, ".session 2")
        for _ in range(rng.randrange(1, 5)):
            kind = rng.choice(["update", "update", "delete", "insert", "insert", "rollback", "vacuum", "range"])
            if kind == "update":
                ok(db, "UPDATE t SET a = %d, c = c + 1 WHERE id = %d" % (rng.randrange(20), rng.randrange(1, 400)), "OK*")
            elif kind == "range":
                lo = rng.randrange(1, 380)
                ok(db, "UPDATE t SET a = a + 1 WHERE id BETWEEN %d AND %d" % (lo, lo + rng.randrange(1, 20)), "OK*")
            elif kind == "delete":
                ok(db, "DELETE FROM t WHERE id BETWEEN %d AND %d" % (lo := rng.randrange(1, 395), lo + rng.randrange(0, 5)), "OK*")
            elif kind == "insert":
                vals = []
                for _i in range(rng.randrange(1, 12)):
                    state["next_id"] += 1
                    vals.append("(%d, %d, 'x', %d)" % (state["next_id"], rng.randrange(20), rng.randrange(50)))
                ok(db, "INSERT INTO t VALUES " + ", ".join(vals), "OK*")
            elif kind == "rollback":
                ok(db, "BEGIN")
                ok(db, "UPDATE t SET a = 0 WHERE id < 100", "OK*")
                ok(db, "DELETE FROM t WHERE id > 300", "OK*")
                ok(db, "ROLLBACK")
            else:
                ok(db, "VACUUM", "OK*")
        ok(db, ".session 1")
    return disturb


def test_cursors_read_their_snapshot_while_others_change_the_table(ctx):
    """P.6.2: with mvcc, three rounds of eight cursors, a batch of changes by another session after every FETCH."""
    flags = FLAGS + ["--concurrency", "mvcc"]
    db = ctx.new_db(flags)
    rng = ctx.rng
    load(db, rng)
    disturb = make_disturbance(db, rng)
    for round_ in range(3):
        ok(db, "BEGIN")
        queries = rng.sample(QUERIES, 8)
        run_cursors(db, rng, queries, concurrent=disturb)
        ok(db, "COMMIT")
        # the next transaction sees what the other session did; VACUUM now has the old versions to remove
        ok(db, "VACUUM", "OK*")


def test_a_cursor_stopped_in_the_middle_of_an_index_survives_vacuum(ctx):
    """P.6.2: stop an ordered index scan after the first rows, delete and vacuum everything the scan has not reached yet and
    everything it has, insert new keys on both sides of its position, then go on: the cursor returns the rest of its snapshot."""
    db = ctx.new_db(FLAGS + ["--concurrency", "mvcc"])
    load(db, ctx.rng)
    ok(db, "BEGIN")
    r = ok(db, "SELECT id FROM t ORDER BY id", "OK*")
    want = r.rows
    ok(db, "DECLARE c CURSOR FOR SELECT id FROM t ORDER BY id")
    got = ok(db, "FETCH 150 FROM c", "OK 150 rows").rows
    ok(db, ".session 2")
    ok(db, "DELETE FROM t WHERE id > 100", "OK*")
    ok(db, "INSERT INTO t VALUES " + ", ".join("(%d, 1, 'q', 1)" % i for i in range(2000, 2060)), "OK 60")
    ok(db, "DELETE FROM t WHERE id <= 100", "OK*")
    ok(db, "VACUUM", "OK 0")                     # session 1's snapshot still sees every row: nothing may be removed
    ok(db, ".session 1")
    while True:
        r = ok(db, "FETCH 90 FROM c", "OK*")
        got += r.rows
        if len(r.rows) < 90:
            break
    expect(got == want, "the cursor returned its snapshot, whatever happened to the tree", len(want), len(got))
    ok(db, "COMMIT")
    ok(db, ".session 2")
    r = ok(db, "VACUUM", "OK*")
    expect(int(r.status.split()[1]) >= 300, "after the cursor's transaction ended the dead versions go", ">= 300", r.status)
