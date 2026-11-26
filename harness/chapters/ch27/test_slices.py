"""Chapter 27 (Project P.3, P.4; Validation): randomized cursors. Whatever the query, the slices a cursor delivers are the rows of the
same SELECT run in the same transaction: the same rows, in the same order when the SELECT has a total order, otherwise the same
multiset, and a slice is as long as asked for until the cursor runs out. Several cursors are open at once and fetched in random
order, in the default mode and with --concurrency mvcc, with small pages and a small pool so that trees have several levels."""
from dbtest.cursormodel import FLAGS, N, QUERIES, load, run_cursors
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok


def test_slices_equal_the_select(ctx):
    """P.3: for sixteen kinds of query, in both modes, the concatenated slices equal the SELECT; a short slice only at the end."""
    for flags in ([], ["--concurrency", "mvcc"]):
        db = ctx.new_db(FLAGS + flags)
        rng = ctx.rng
        load(db, rng)
        ok(db, "BEGIN")
        fetches, counts = run_cursors(db, rng, QUERIES)
        expect(fetches >= len(QUERIES), "every cursor was fetched from", ">= %d" % len(QUERIES), fetches)
        r = ok(db, ".cursors", "OK*")
        expect(len(r.rows) == len(QUERIES), ".cursors lists every open cursor", len(QUERIES), r.rows)
        for row in r.rows:
            name, fetched, done = row[2:].split("|")
            expect(done == "true", "%s ran out" % name, "true", done)
            expect(int(fetched) == counts[int(name[1:])], ".cursors counts the rows %s returned" % name, counts[int(name[1:])], fetched)
        ok(db, "COMMIT")
        r = ok(db, ".cursors", "OK*")
        expect(r.rows == [], "COMMIT closed them all", [], r.rows)


def test_a_restart_or_crash_leaves_no_cursor(ctx):
    """P.5: nothing of a cursor is stored: after a graceful restart or a crash it is gone, and the table is as it was."""
    for crash in (False, True):
        db = ctx.new_db(FLAGS)
        load(db, ctx.rng)
        ok(db, "BEGIN")
        ok(db, "DECLARE c CURSOR FOR SELECT id FROM t ORDER BY id")
        ok(db, "FETCH 3 FROM c", "OK 3 rows")
        (db.crash if crash else db.restart)(FLAGS)
        r = ok(db, "FETCH 1 FROM c", "ERR name")
        ok(db, ".cursors")
        r = ok(db, "SELECT COUNT(*) FROM t", "OK 1 rows")
        expect(r.rows == ["| %d" % N], "the table is intact", N, r.rows)
