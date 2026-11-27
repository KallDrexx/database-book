"""Chapter 10: indexes against a full-scan model (Project P.2 to P.4), randomized and seeded."""
from dbtest.assertions import cells_equal
from dbtest.heapmodel import expect, trunc
from dbtest.indexmodel import Ix, IndexedTable
from dbtest.tablemodel import ref_cell

COLS = [("id", "INTEGER"), ("a", "INTEGER"), ("b", "TEXT"), ("c", "REAL"), ("d", "BOOLEAN")]
TEXTS = ["", "a", "ab", "ab\x00", "abc", "b", "é", "日本", "x" * 40]
REALS = [0.0, -0.0, 1.5, -2.5, 7.0, 1e300] + [i / 4 for i in range(3, 40)]   # 0.0 and -0.0 are one key


def _row(rng, ids, null_p=0.15):
    def maybe(v):
        return None if rng.random() < null_p else v
    return (maybe(rng.choice(ids)) if rng.random() < 0.02 else rng.choice(ids),
            maybe(rng.randint(0, 120)), maybe(rng.choice(TEXTS)),
            maybe(rng.choice(REALS)), maybe(rng.random() < .5))


def _random_workload(ctx, flags, n_ops, restart_every=0):
    rng = ctx.rng
    db = ctx.new_db(flags)
    ix = Ix(db)
    t = IndexedTable(ix, "t", COLS, pk=["id"]).create()
    t.add_index("ia", ["a"])
    t.add_index("iab", ["a", "b"])
    t.add_index("ubc", ["b", "c"], unique=True)
    t.add_index("ic", ["c"])
    t.add_index("uda", ["d", "a"], unique=True)
    ids = list(range(800))          # the primary key collides more often as the table grows
    refused = 0
    for step in range(1, n_ops + 1):
        op = rng.random()
        if op < 0.5 or len(t.rows) < 5:
            if t.insert(_row(rng, ids), "step %d: " % step) is None:
                refused += 1
        elif op < 0.8:
            rid = rng.choice(sorted(t.rows))
            if not t.update(rid, _row(rng, ids), "step %d: " % step):
                refused += 1
        else:
            t.delete(rng.choice(sorted(t.rows)))
        if step % 250 == 0:
            t.check_all(rng, "after %d operations" % step)
        if restart_every and step % restart_every == 0:
            db.restart(flags)
    t.check_all(rng, "at the end", probes=40)
    expect(len(t.rows) >= 100, "the workload should grow the table past one leaf per index", ">= 100 rows", len(t.rows))
    expect(refused > 5, "the workload must exercise refusals (unique violations)", "> 5 refusals", refused)
    return db, t


def test_random_dml_matches_the_model(ctx):
    """Inserts, updates (RID-stable) and deletes over a primary key, two unique and three plain indexes."""
    _random_workload(ctx, ["--page-size", "1024"], 3000)


def test_random_dml_with_a_tiny_pool_and_restarts(ctx):
    _random_workload(ctx, ["--page-size", "1024", "--pool-size", "8"], 1200, restart_every=300)


def test_an_index_built_over_existing_rows_equals_an_incremental_one(ctx):
    """Same rows, indexes created before versus after the inserts: the same lookups and the same entry counts."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    first = IndexedTable(ix, "first", COLS).create()
    later = IndexedTable(ix, "later", COLS).create()
    specs = [("ia", ["a"], False), ("iab", ["a", "b"], False), ("ic", ["c", "d"], False), ("ib", ["b"], False)]
    for name, cols, uniq in specs:
        first.add_index(name, cols, uniq)
    for i in range(1200):
        row = (i,) + _row(rng, [0])[1:]
        first.insert(row)
        later.insert(row)
    for name, cols, uniq in specs:       # index names are global: the second table's get a prefix
        later.add_index("l_" + name, cols, uniq)
    rows_a = sorted(first.rows.values(), key=lambda r: r[0])
    expect(rows_a == sorted(later.rows.values(), key=lambda r: r[0]), "both tables hold the same rows")
    for name, cols, _u in specs:
        for n in (name, "l_" + name):
            expect(ix.stats(n)["entries"] == 1200, "entries of %s" % n, 1200, ix.stats(n)["entries"])
        for values in first.probes(rng, name, 40):
            ga = ix.lookup("first", name, values)
            gb = ix.lookup("later", "l_" + name, values)
            # RIDs differ between the two tables; compare the rows, in order
            ra, rb = [c for _r, c in ga], [c for _r, c in gb]
            expect(len(ra) == len(rb) and all(all(cells_equal(x, y) for x, y in zip(p, q)) for p, q in zip(ra, rb)),
                   "lookup %s %r: built and incremental indexes must agree" % (name, values),
                   trunc(str(ra[:3])), trunc(str(rb[:3])))
            first.check_lookup(name, values, "incremental")
            later.check_lookup("l_" + name, values, "built over existing rows")
    # a table keeps working with an index that was built late
    for i in range(1200, 1400):
        row = (i,) + _row(rng, [0])[1:]
        later.insert(row)
    later.check_all(rng, "after more inserts", probes=30)


def test_refused_statements_leave_no_partial_state(ctx):
    """A unique violation found by any one of several indexes leaves the heap and every index as before."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("id", "INTEGER"), ("k1", "INTEGER"), ("k2", "TEXT"), ("v", "INTEGER")],
                     pk=["id"]).create()
    # index names sort so that the violated unique index is first, middle and last in name order
    t.add_index("a_u", ["k1"], unique=True)
    t.add_index("b_plain", ["v"])
    t.add_index("c_u", ["k2"], unique=True)
    t.add_index("d_plain", ["k1", "v"])
    t.add_index("e_u", ["k1", "k2"], unique=True)
    for i in range(300):
        t.insert((i, i, "s%d" % i, i % 7))
    before = {n: ix.stats(n) for n in t.indexes}
    t.check_all(rng, "before", probes=5)
    for tries in range(60):
        victim = rng.choice(list(t.rows.values()))
        which = rng.choice(["id", "k1", "k2", "k1k2"])
        fresh = (1000 + tries, 1000 + tries, "f%d" % tries, 3)
        if which == "id":
            row = (victim[0], fresh[1], fresh[2], 3)
        elif which == "k1":
            row = (fresh[0], victim[1], fresh[2], 3)
        elif which == "k2":
            row = (fresh[0], fresh[1], victim[2], 3)
        else:
            row = (fresh[0], victim[1], victim[2], 3)
        expect(t.violation(row) is not None, "the generated row must violate an index")
        t.insert(row, "try %d: " % tries)
        # the same row as an update of another row
        other = rng.choice(sorted(r for r, v in t.rows.items() if v != victim))
        t.update(other, row, "try %d: " % tries)
    for n in t.indexes:
        expect(ix.stats(n)["entries"] == 300, "index %s must still have one entry per row" % n, 300, ix.stats(n)["entries"])
    t.check_all(rng, "after the refusals", probes=30)
    # a refused insert must not even leave a row behind in the heap, whatever its RID
    got = ix.tables.scan("t")
    expect(len(got) == 300, "the scan still returns the 300 rows", 300, len(got))
    # type errors and a missing primary key also change nothing
    some = sorted(t.rows)[0]
    for bad, cat in ((".insert t 1 2 3 4", "type"), (".insert t 1 2", "type"), (".insert t NULL 5 'zz' 5", "constraint"),
                     (".update t %s 1 2" % some, "type"), (".update t %s 1 'x' 'y' 4" % some, "type"),
                     (".update t %s NULL 5 'zz' 5" % some, "constraint")):
        r = db.send(bad)
        expect(r.kind == "ERR" and r.category == cat, "%s must be refused" % bad, "ERR " + cat, r.status)
    t.check_all(rng, "after type errors", probes=10)


def test_composite_prefix_lookups_and_ordering(ctx):
    """Leftmost-prefix lookups on a 3-column index return exactly the model's rows, in index order."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("x", "INTEGER"), ("s", "TEXT"), ("r", "REAL"), ("pad", "INTEGER")]).create()
    t.add_index("xsr", ["x", "s", "r"])
    t.add_index("sx", ["s", "x"])
    pool = ["", "a", "ab", "ab\x00", "ab\x00c", "abc", "b", "é"]
    for i in range(1500):
        row = (rng.choice([None, -1, 0, 1, 2, 2**62, -2**63]), rng.choice(pool + [None]),
               rng.choice([None, -0.0, 0.0, 1.5, -1.5, 1e300]), i)
        t.insert(row)
    for _ in range(150):
        row = rng.choice(list(t.rows.values()))
        j = rng.randint(1, 3)
        t.check_lookup("xsr", t.colvals(row, ["x", "s", "r"][:j]), "prefix of %d columns" % j)
        t.check_lookup("sx", t.colvals(row, ["s", "x"][:rng.randint(1, 2)]), "sx")
    # the leftmost-prefix rule: strings that are prefixes of one another stay distinct
    for s in pool:
        t.check_lookup("sx", [s], "text %r" % s)
    # too many values, or NULL as a value
    r = db.send(".lookup t xsr 1 'a' 1.5 4")
    expect(r.kind == "ERR" and r.category == "type", "more values than index columns -> ERR type", "ERR type", r.status)
    r = db.send(".lookup t xsr 1 NULL")
    expect(r.status == "OK 0 rows", "a NULL among the values matches nothing", "OK 0 rows", r.status)
    # an INTEGER literal for a REAL column is accepted (the only implicit coercion); TEXT for INTEGER is not
    t.check_lookup("xsr", [1, "a", 1], "integer literal for a REAL column")
    r = db.send(".lookup t xsr 'a'")
    expect(r.kind == "ERR" and r.category == "type", "TEXT for an INTEGER column -> ERR type", "ERR type", r.status)


def test_delete_and_update_by_rid(ctx):
    """`.update` keeps the RID and moves index entries; `.delete` removes them; other tables' RIDs are refused."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("id", "INTEGER"), ("g", "INTEGER"), ("s", "TEXT")], pk=["id"]).create()
    t.add_index("ig", ["g"])
    t.add_index("igs", ["g", "s"])
    other = IndexedTable(ix, "other", [("id", "INTEGER"), ("g", "INTEGER"), ("s", "TEXT")], pk=["id"]).create()
    rids = [t.insert((i, i % 5, "s%d" % i)) for i in range(100)]
    other_rid = other.insert((1, 1, "o"))
    t.check_all(rng, "start", probes=10)
    # update that grows the row beyond its page (forwarding) keeps the RID and the entries
    for rid in rids[:20]:
        row = t.rows[rid]
        t.update(rid, (row[0], (row[1] + 1) % 5, "g" * 200), "growing ")
    t.check_all(rng, "after growing updates", probes=20)
    for rid in rids[:20]:
        row = t.rows[rid]
        t.update(rid, (row[0], row[1], "short"), "shrinking ")
    t.check_all(rng, "after shrinking updates", probes=20)
    for rid in rids[::2]:
        t.delete(rid)
    t.check_all(rng, "after deleting half", probes=20)
    # a RID that is not a live row of the table: already deleted, another table's row, or nowhere
    for cmd in (".delete t %s" % rids[0], ".update t %s 1000 1 'x'" % rids[0], ".delete t %s" % other_rid,
                ".update t %s 1000 1 'x'" % other_rid, ".delete t 99999:0", ".update t 99999:0 1000 1 'x'"):
        r = db.send(cmd)
        expect(r.kind == "ERR" and r.category == "name", "%s must answer ERR name" % cmd, "ERR name", r.status)
    expect(ix.tables.scan("other") == [["1", "1", "o"]], "the other table's row is untouched")
    t.check_all(rng, "after refused RIDs", probes=10)
    # a deleted RID may be handed out again, and the new row is found through the indexes
    for i in range(200, 260):
        t.insert((i, i % 5, "n%d" % i))
    t.check_all(rng, "after reuse", probes=30)
    # update to the same values is a no-op that must not trip a unique index against itself
    for rid in list(t.rows)[:10]:
        t.update(rid, t.rows[rid], "same-values ")
    t.check_all(rng, "after same-value updates", probes=10)


def test_keys_larger_than_a_quarter_page_are_refused(ctx):
    """`ERR capacity` for an index key over P/4 bytes, with no partial state; the unindexed table accepts the row."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("id", "INTEGER"), ("s", "TEXT"), ("u", "TEXT")], pk=["id"]).create()
    t.add_index("is_", ["s"])
    t.add_index("iu", ["u"])
    for i in range(20):
        t.insert((i, "s%d" % i, "u%d" % i))
    big = "x" * 400
    for cmd in (".insert t 100 %s 'u'" % ("'" + big + "'"), ".insert t 101 's' '%s'" % big):
        r = db.send(cmd)
        expect(r.kind == "ERR" and r.category == "capacity", "%s... -> ERR capacity" % cmd[:20], "ERR capacity", r.status)
    rid = next(iter(t.rows))
    r = db.send(".update t %s 0 '%s' 'u'" % (rid, big))
    expect(r.kind == "ERR" and r.category == "capacity", "an update to an oversize key -> ERR capacity", "ERR capacity", r.status)
    t.check_all(rng, "after capacity errors", probes=10)
    # a table without an index on that column takes the row (it is only the index that cannot)
    ix.tables.create("plain", [("s", "TEXT")])
    ix.tables.insert("plain", [big])
    r = db.send(".index create ip plain s")
    expect(r.kind == "ERR" and r.category == "capacity", "building an index over a too-large key -> ERR capacity",
           "ERR capacity", r.status)
    r = db.send(".index drop ip")
    expect(r.kind == "ERR" and r.category == "name", "the failed build left no index", "ERR name", r.status)
