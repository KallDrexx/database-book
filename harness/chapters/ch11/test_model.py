"""Chapter 11: hash tables and hash indexes against models (Project P.2 to P.5), randomized and seeded."""
from dbtest import hashmodel as H
from dbtest.btreemodel import rand_keys
from dbtest.heapmodel import expect
from dbtest.indexmodel import Ix, IndexedTable, parse_rid

COLS = [("id", "INTEGER"), ("a", "INTEGER"), ("b", "TEXT"), ("c", "REAL"), ("d", "BOOLEAN")]
TEXTS = ["", "a", "ab", "ab\x00", "abc", "b", "é", "日本", "x" * 40]
REALS = [0.0, -0.0, 1.5, -2.5, 7.0, 1e300] + [i / 4 for i in range(3, 40)]   # 0.0 and -0.0 are one key


def test_random_inserts_deletes_and_gets_match_the_model(ctx):
    """12,000 seeded operations over 5,000 INTEGER keys at page size 1024 (many splits), pool of 16 frames."""
    rng = ctx.rng
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps), "--pool-size", "16"])
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    space = 5000
    step = 0
    while step < 12_000:
        chunk = []
        for _ in range(400):
            k = rng.randrange(space) if rng.random() < .9 else rng.choice([-2**63, 2**63 - 1, 0, -1])
            chunk.append(("ins" if rng.random() < .65 else "del" if rng.random() < .6 else "get", k))
        for kind, k in chunk:
            if kind == "ins":
                h.bulk_insert(m, [(k, rng.randrange(-10**9, 10**9))], batch=1)
            elif kind == "del":
                h.bulk_delete(m, [k], batch=1)
            else:
                h.verify_gets(m, [k], "step %d" % step, batch=1)
        step += len(chunk)
        h.check_stats(m, ps, "after %d operations" % step)
        h.verify_gets(m, rng.sample(range(space), 150) + [k for k in m.keys[:20]], "after %d operations" % step)
    expect(len(m) > 500, "the workload should leave a few hundred keys", "> 500", len(m))
    st = h.stats()
    expect(st["splits"] >= 20, "the workload must make the table split many times", ">= 20 splits", st["splits"])
    db.restart(["--page-size", str(ps), "--pool-size", "16"])
    h.verify_gets(m, list(m.keys) + [space + 5], "after a restart")


def test_every_key_type(ctx):
    """INTEGER, REAL (-0.0 = 0.0), TEXT (NUL, quotes, UTF-8) and BOOLEAN keys: inserts, gets, deletes, duplicates."""
    rng = ctx.rng
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    for typ, n in (("INTEGER", 1500), ("REAL", 1500), ("TEXT", 1500), ("BOOLEAN", 2)):
        h, m = H.Hash(db, "h_" + typ.lower(), typ).create(), H.new_model()
        keys = rand_keys(rng, typ, n) + ([0.0, -0.0, 0.0] if typ == "REAL" else [])
        h.bulk_insert(m, [(k, i) for i, k in enumerate(keys)])
        h.check_stats(m, ps, typ, k=H.key_bytes(typ) if typ != "TEXT" else 40)
        h.verify_gets(m, keys + rand_keys(rng, typ, 50), typ)
        victims = rng.sample(sorted(set(keys), key=repr), min(len(m), 400) if typ != "BOOLEAN" else 1)
        h.bulk_delete(m, victims + victims[:5])
        h.verify_gets(m, keys, typ + " after deletes")
        h.check_stats(m, ps, typ + " after deletes", k=H.key_bytes(typ) if typ != "TEXT" else 40)
    # an INTEGER literal is a valid REAL key, and names the same key as the REAL literal
    expect(db.send(".hash create h_real2 REAL").ok, ".hash create h_real2 REAL")
    expect(db.send(".hash insert h_real2 3 33").ok, "INTEGER literal as a REAL key")
    r = db.send(".hash get h_real2 3.0")
    expect(r.status == "OK 1 rows" and r.rows == ["| 33"], "3 and 3.0 are the same REAL key", "| 33", r.text())


def test_sequential_and_clustered_keys_spread_over_the_buckets(ctx):
    """Consecutive integers and 'user000123'-style text must not pile into a few buckets (the hash function mixes)."""
    ps = 4096
    db = ctx.new_db(["--page-size", str(ps)])
    for typ, keys in (("INTEGER", list(range(20_000))), ("TEXT", ["user%08d" % i for i in range(20_000)])):
        h, m = H.Hash(db, "s_" + typ.lower(), typ).create(), H.new_model()
        h.bulk_insert(m, [(k, i) for i, k in enumerate(keys)])
        k = 9 if typ == "INTEGER" else 3 + 12
        st = h.check_stats(m, ps, "sequential " + typ, k=k, expect_overflow_free=True)
        h.verify_gets(m, ctx.rng.sample(keys, 200), typ)
    expect(st["splits"] >= 10, "20,000 text keys should split many times", ">= 10", st["splits"])


def test_keys_with_one_hash_prefix_chain_in_overflow_pages(ctx):
    """150 INTEGER keys that agree in the top 12 hash bits (the directory's limit): they chain, everything still works."""
    rng = ctx.rng
    ps = 1024
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    target = rng.randrange(4096)
    bad = H.same_bucket_ints(150, target=target)
    # the other keys avoid the chained bucket, so deleting the chained keys empties its overflow pages (P.5)
    others = [k for k in rng.sample(range(1 << 24, 1 << 25), 400)
              if H.top_bits(H.enc_key("INTEGER", k), H.MAX_DEPTH) != target][:300]
    items = [(k, k + 1) for k in others[:150] + bad + others[150:]]
    h.bulk_insert(m, items)
    st = h.stats()
    c = H.bucket_capacity(ps, 9)
    expect(st["global_depth"] == H.MAX_DEPTH, "keys with equal 12-bit prefixes force the directory to its limit",
           "global_depth=%d" % H.MAX_DEPTH, st["global_depth"])
    expect(1 <= st["overflow_pages"] <= -(-150 // c), "150 same-prefix keys need overflow pages (at most ceil(150 / c) = %d)" % -(-150 // c),
           "1 .. %d" % -(-150 // c), st["overflow_pages"])
    expect(st["entries"] == 450 and st["buckets"] == st["splits"] + 1, ".hash stats after the chain", "entries=450", st)
    h.verify_gets(m, bad + others + [1, 2, 3], "same-prefix keys")
    # a cold get of a chained key costs the directory page plus the chain
    h.warm()
    worst = 0
    for k in rng.sample(bad, 20):
        expect(db.send(".pool clear").ok, ".pool clear")
        r, reads, writes = h.cost(h.cmd_get(k))
        expect(r.status == "OK 1 rows" and writes == 0, "get of a chained key", "OK 1 rows", r.text())
        worst = max(worst, reads)
    bound = 1 + -(-152 // c) + 1
    expect(worst <= bound, "a chained get reads the directory page and the chain (at most %d pages)" % bound, "<= %d" % bound, worst)
    db.restart(flags)
    h.verify_gets(m, bad + others[:50], "after a restart")
    h.bulk_delete(m, bad[:100] + [7, 8])
    h.verify_gets(m, bad + others[:50], "after deleting 100 chained keys")
    h.bulk_delete(m, bad[100:])
    st = h.stats()
    expect(st["overflow_pages"] == 0, "an overflow page that empties is released: deleting every chained key leaves none",
           "overflow_pages=0", st["overflow_pages"])
    expect(st["entries"] == 300, "entries after deleting the chained keys", 300, st["entries"])
    h.verify_gets(m, bad + others, "after deleting every chained key")
    h.bulk_insert(m, [(k, 5) for k in bad[:60]])      # the chain can grow again
    h.verify_gets(m, bad, "after refilling the chain")


def _row(rng, ids, null_p=0.15):
    def maybe(v):
        return None if rng.random() < null_p else v
    return (maybe(rng.choice(ids)) if rng.random() < 0.02 else rng.choice(ids),
            maybe(rng.randint(0, 120)), maybe(rng.choice(TEXTS)),
            maybe(rng.choice(REALS)), maybe(rng.random() < .5))


def _workload(ctx, flags, n_ops, restart_every=0):
    rng = ctx.rng
    db = ctx.new_db(flags)
    ix = Ix(db)
    t = IndexedTable(ix, "t", COLS, pk=["id"]).create()
    t.add_index("ha", ["a"], hash=True)
    t.add_index("hab", ["a", "b"], hash=True)
    t.add_index("ubc", ["b", "c"], unique=True, hash=True)
    t.add_index("bc", ["c"])                     # a B+tree index in the mix
    t.add_index("uda", ["d", "a"], unique=True, hash=True)
    ids = list(range(800))
    refused = 0
    for step in range(1, n_ops + 1):
        op = rng.random()
        if op < 0.5 or len(t.rows) < 5:
            if t.insert(_row(rng, ids), "step %d: " % step) is None:
                refused += 1
        elif op < 0.8:
            if not t.update(rng.choice(sorted(t.rows)), _row(rng, ids), "step %d: " % step):
                refused += 1
        else:
            t.delete(rng.choice(sorted(t.rows)))
        if step % 250 == 0:
            t.check_all(rng, "after %d operations" % step)
        if restart_every and step % restart_every == 0:
            db.restart(flags)
    t.check_all(rng, "at the end", probes=40)
    expect(len(t.rows) >= 100, "the workload should grow the table", ">= 100 rows", len(t.rows))
    expect(refused > 5, "the workload must exercise refusals (unique violations)", "> 5 refusals", refused)
    return db, t


def test_random_dml_with_hash_indexes_matches_the_model(ctx):
    """Inserts, updates and deletes over a primary key, three hash indexes (two unique) and a B+tree index."""
    _workload(ctx, ["--page-size", "1024"], 3000)


def test_random_dml_with_a_tiny_pool_and_restarts(ctx):
    _workload(ctx, ["--page-size", "1024", "--pool-size", "8"], 900, restart_every=300)


def test_an_index_built_over_existing_rows_equals_an_incremental_one(ctx):
    """Hash indexes created before versus after the inserts, and a B+tree on the same column: the same lookups."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    first = IndexedTable(ix, "first", COLS).create()
    later = IndexedTable(ix, "later", COLS).create()
    specs = [("ha", ["a"]), ("hab", ["a", "b"]), ("hcd", ["c", "d"]), ("hb", ["b"])]
    for name, cols in specs:
        first.add_index(name, cols, hash=True)
    for i in range(1200):
        row = (i,) + _row(rng, [0])[1:]
        first.insert(row)
        later.insert(row)
    for name, cols in specs:
        later.add_index("l_" + name, cols, hash=True)
        later.add_index("t_" + name, cols)           # the same columns through a B+tree
    for name, cols in specs:
        for n in (name, "l_" + name):
            st = ix.stats(n)
            expect(st["entries"] == 1200, "entries of %s" % n, 1200, st["entries"])
        for values in first.probes(rng, name, 40):
            first.check_lookup(name, values, "incremental hash index")
            later.check_lookup("l_" + name, values, "hash index built over existing rows")
            hash_rows = [c for _r, c in ix.lookup("later", "l_" + name, values)]
            tree_rows = [c for _r, c in ix.lookup("later", "t_" + name, values)]
            expect(hash_rows == tree_rows, "lookup %s %r: the hash index and the B+tree on the same columns agree" % (name, values),
                   tree_rows[:2], hash_rows[:2])
    for i in range(1200, 1400):
        later.insert((i,) + _row(rng, [0])[1:])
    later.check_all(rng, "after more inserts", probes=30)


def test_refused_statements_leave_no_partial_state(ctx):
    """A unique violation found by any of several hash indexes leaves the heap and every index as before."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("id", "INTEGER"), ("k1", "INTEGER"), ("k2", "TEXT"), ("v", "INTEGER")],
                     pk=["id"]).create()
    t.add_index("a_u", ["k1"], unique=True, hash=True)
    t.add_index("b_plain", ["v"], hash=True)
    t.add_index("c_u", ["k2"], unique=True, hash=True)
    t.add_index("d_tree", ["v"])
    for i in range(300):
        t.insert((i, i * 3, "s%d" % i, i % 7))
    before = len(t.rows)
    for n in range(120):
        which = n % 4
        base = rng.choice(sorted(t.rows.values()))
        row = [1000 + n, 5000 + n, "new%d" % n, n % 7]
        if which == 0:
            row[1] = base[1]
        elif which == 1:
            row[2] = base[2]
        elif which == 2:
            row[0] = base[0]
        else:
            row[1], row[2] = base[1], base[2]
        if n % 2:
            rid = rng.choice(sorted(t.rows))
            t.update(rid, tuple(row))
        else:
            t.insert(tuple(row))
    t.check_all(rng, "after the refusals", probes=40)
    expect(len(t.rows) >= before, "refusals must not delete rows", ">= %d" % before, len(t.rows))


def test_equal_keys_share_one_bucket_chain_and_never_split_it(ctx):
    """500 rows with one value in a non-unique hash index: no split can separate them, so they chain (Project P.3.4)."""
    rng = ctx.rng
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    ix = Ix(db)
    t = IndexedTable(ix, "t", [("id", "INTEGER"), ("g", "TEXT")], pk=["id"]).create()
    t.add_index("hg", ["g"], hash=True)
    for i in range(500):
        t.insert((i, "same"))
    st = ix.stats("hg")
    expect(st["splits"] == 0 and st["global_depth"] == 0 and st["buckets"] == 1,
           "entries with identical hashes cannot be separated, so the bucket must not split",
           "splits=0 global_depth=0 buckets=1", st)
    expect(st["overflow_pages"] >= 1 and st["entries"] == 500, "the entries chain in overflow pages", ">= 1 overflow page", st)
    t.check_lookup("hg", ["same"], "500 equal keys")
    got = [r for r, _c in ix.lookup("t", "hg", ["same"])]
    expect(got == sorted(got, key=parse_rid) and len(got) == 500, "equal keys come back in RID order, all 500", 500, len(got))
    # other keys still spread normally next to the long chain
    for i in range(500, 1500):
        t.insert((i, "k%d" % rng.randrange(400)))
    t.check_all(rng, "equal and distinct keys together", probes=30)
    st = ix.stats("hg")
    expect(st["splits"] >= 3, "the distinct keys split their buckets", ">= 3 splits", st["splits"])
    for rid in rng.sample([r for r, row in t.rows.items() if row[1] == "same"], 450):
        t.delete(rid)
    t.check_all(rng, "after deleting 450 of the equal keys", probes=30)
