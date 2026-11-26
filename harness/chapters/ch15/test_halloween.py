"""Chapter 15: the Halloween problem (Concepts 5, Project P.7.3): an UPDATE visits every row exactly once, even when the
update moves the row (it grows and no longer fits its page) or changes the very column the WHERE clause tests."""
from dbtest.heapmodel import expect

N = 3000


def _setup(ctx, indexed):
    db = ctx.new_db(data_dir=ctx.tmpdir())
    expect(db.send("CREATE TABLE h (id INTEGER PRIMARY KEY, x INTEGER, pad TEXT)").ok, "create")
    if indexed:
        expect(db.send("CREATE INDEX h_x ON h (x)").ok, "index on x")
    rows = ", ".join("(%d, %d, '%s')" % (i, i + 1, "p" * 40) for i in range(N))
    r = db.send("INSERT INTO h VALUES " + rows, timeout=30)
    expect(r.status == "OK %d" % N, "load", "OK %d" % N, r.status)
    return db


def _xs(db):
    r = db.send("SELECT id, x FROM h")
    expect(r.ok and len(r.rows) == N, "all rows are there", N, r.status)
    return {int(a): int(b) for a, b in r.cells()}


def test_rows_that_grow_are_updated_once(ctx):
    """Every row of a full table grows by two bytes (a one-byte varint becomes a three-byte one): many no longer fit their
    page and move. Each is still updated exactly once: x ends at old + 1,000,000, not + 2,000,000."""
    db = _setup(ctx, indexed=False)
    r = db.send("UPDATE h SET x = x + 1000000", timeout=30)
    expect(r.status == "OK %d" % N, "UPDATE must count each row once", "OK %d" % N, r.status)
    xs = _xs(db)
    bad = [(i, v) for i, v in xs.items() if v != i + 1 + 1000000]
    expect(not bad, "each row is updated exactly once", "x = id + 1000001 for every row", bad[:5])
    r = db.send("UPDATE h SET x = x + 1000000 WHERE x > 0", timeout=30)
    expect(r.status == "OK %d" % N, "a second pass touches each row once more", "OK %d" % N, r.status)
    expect(all(v == i + 1 + 2000000 for i, v in _xs(db).items()), "and the values advance by exactly one step")


def test_a_row_that_still_satisfies_where_after_the_update_is_not_visited_again(ctx):
    """The classic form: the WHERE clause tests the column the statement changes, and an index on that column exists.
    `SET x = x * 2 WHERE x < 100000` doubles each row once, with or without the index."""
    for indexed in (False, True):
        db = _setup(ctx, indexed)
        r = db.send("UPDATE h SET x = x * 2 WHERE x < 100000", timeout=30)
        expect(r.status == "OK %d" % N, "indexed=%s: rows affected" % indexed, "OK %d" % N, r.status)
        expect(all(v == 2 * (i + 1) for i, v in _xs(db).items()), "indexed=%s: each row doubled once" % indexed)
        r = db.send("UPDATE h SET x = x * 2 WHERE x < 100000", timeout=30)
        expect(r.status == "OK %d" % N, "indexed=%s: the second statement" % indexed, "OK %d" % N, r.status)
        expect(all(v == 4 * (i + 1) for i, v in _xs(db).items()), "indexed=%s: doubled again, once" % indexed)
        if indexed:
            for i in (0, 1, 1500, N - 1):
                r = db.send(".lookup h h_x %d" % (4 * (i + 1)))
                expect(r.status == "OK 1 rows" and r.cells()[0][1] == str(i), ".lookup through h_x finds the row", i, r.text())
            r = db.send(".lookup h h_x 2")
            expect(r.status == "OK 0 rows", "the old key is gone from the index", "OK 0 rows", r.text())
            r = db.send(".index stats h_x")
            expect("| entries=%d" % N in r.rows, "one entry per row", N, r.rows)
        ctx.dbs[-1].close()


def test_an_update_that_moves_every_key_keeps_every_row_reachable(ctx):
    """P.7.5: UPDATE of the primary key and of an indexed column: `.lookup` finds each row under its new key only, and the
    row keeps its RID."""
    db = _setup(ctx, indexed=True)
    before = {}
    for i in range(0, N, 97):
        r = db.send(".lookup h h_pk %d" % i)
        before[i] = r.cells()[0][0]
    r = db.send("UPDATE h SET id = id + 100000, x = -x", timeout=30)
    expect(r.status == "OK %d" % N, "UPDATE of the key", "OK %d" % N, r.status)
    for i, rid in before.items():
        r = db.send(".lookup h h_pk %d" % (i + 100000))
        expect(r.status == "OK 1 rows" and r.cells()[0][0] == rid, "row %d under its new key, same RID" % i, rid, r.text())
        r = db.send(".lookup h h_x %d" % -(i + 1))
        expect(r.status == "OK 1 rows", "and under its new x", "OK 1 rows", r.text())
        expect(db.send(".lookup h h_pk %d" % i).status == "OK 0 rows", "the old key is gone")
