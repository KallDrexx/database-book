"""Chapter 8: randomized insert workloads checked against a dictionary model (Project P.4, P.7)."""
from dbtest.btreemodel import Tree, leaf_bound, new_model, rand_keys
from dbtest.heapmodel import expect

PAGE = 4096


def test_a_hundred_thousand_random_inserts(ctx):
    """100,000 seeded random INTEGER inserts (with some repeats), checked every 20,000 and at the end."""
    rng = ctx.rng
    db = ctx.new_db()
    t, m = Tree(db, "big", "INTEGER").create(), new_model()
    done = 0
    while done < 100_000:
        batch = rand_keys(rng, "INTEGER", 20_000, space=10 ** 7)
        t.bulk_insert(m, [(k, rng.randint(-2 ** 63, 2 ** 63 - 1)) for k in batch])
        done += len(batch)
        t.check_all(m, 9, PAGE, "after %d inserts" % done)
    keys = sorted(m.d)
    probes = rng.sample(keys, min(len(keys), 20_000)) + [rng.randrange(-10 ** 7, 10 ** 7) for _ in range(3000)]
    t.verify_gets(m, probes, "100k tree")
    expect(len(m) > 80_000, "the generator should produce mostly distinct keys", "> 80000 keys", len(m))


def test_sequential_and_reverse_sequential_orders(ctx):
    """Ascending and descending key order, the worst cases for naive splits, at page size 1024."""
    flags = ["--page-size", "1024"]
    db = ctx.new_db(flags)
    n = 20_000
    for name, keys in (("up", list(range(n))), ("down", list(range(n, 0, -1)))):
        t, m = Tree(db, name, "INTEGER").create(), new_model()
        t.bulk_insert(m, [(k, k * 3 - 7) for k in keys])
        st = t.check_all(m, 9, 1024, name, probes=list(range(-5, n + 5, 7)))
        expect(st["leaves"] <= leaf_bound(1024, 9, n), "%s: no more leaves than the half-full bound" % name,
               "<= %d" % leaf_bound(1024, 9, n), st["leaves"])
    db.restart(flags)
    for name in ("up", "down"):
        expect(db.send(".btree get %s 777" % name).rows == ["| %d" % (777 * 3 - 7)],
               "a key found after a restart (%s)" % name)


def test_every_key_type_against_the_model(ctx):
    """INTEGER, REAL, TEXT and BOOLEAN keys: random inserts, repeats refused, every key found, small pages."""
    rng = ctx.rng
    flags = ["--page-size", "1024"]
    db = ctx.new_db(flags)
    plans = {"INTEGER": 6000, "REAL": 6000, "TEXT": 4000, "BOOLEAN": 6}
    for typ, n in plans.items():
        t, m = Tree(db, "k_" + typ.lower(), typ).create(), new_model()
        keys = rand_keys(rng, typ, n)
        if typ == "INTEGER":
            keys += [-2 ** 63, 2 ** 63 - 1, 0, -1, 1]
        if typ == "REAL":
            keys += [0.0, -0.0, 5e-324, -5e-324, 1e300, -1e300]
        if typ == "TEXT":
            keys += ["", "ab", "ab\x00", "abc", "é", "日本", "🙂", "a'b", "a|b", "a\\b", "line\nbreak"]
        rng.shuffle(keys)
        t.bulk_insert(m, [(k, i) for i, k in enumerate(keys)])
        kb = {"INTEGER": 9, "REAL": 9, "BOOLEAN": 2}.get(typ, 3 + 112)   # worst case of the generator
        t.check_all(m, kb, 1024, typ, probes=list(m.d) + rand_keys(rng, typ, 300))
    db.restart(flags)
    for typ in plans:
        t = Tree(db, "k_" + typ.lower(), typ)
        t.check("after restart")


def test_variable_length_text_keys_with_a_tiny_pool(ctx):
    """TEXT keys of 0 to 120 bytes at page size 1024 with an 8-frame pool: splits by bytes, not by count."""
    rng = ctx.rng
    flags = ["--page-size", "1024", "--pool-size", "8", "--eviction", "lru"]
    db = ctx.new_db(flags)
    t, m = Tree(db, "words", "TEXT").create(), new_model()
    items = []
    for i in range(3000):
        n = rng.choice([0, 1, 5, 20, 60, 100, 120])
        items.append(("".join(rng.choice("abcdefgh") for _ in range(n)), i))
    t.bulk_insert(m, items)
    t.check_all(m, 3 + 120, 1024, "tiny pool", probes=list(m.d))
    st = t.stats()
    expect(st["height"] >= 2, "3,000 keys of this size cannot fit one node", ">= 2", st["height"])
    # P.3.6: no .btree command leaves a frame pinned, so all 8 frames can still be pinned.
    for pid in range(1, 9):
        r = db.send(".pool pin %d" % pid)
        expect(r.status == "OK", "after the .btree commands every frame is free to pin (page %d)" % pid, "OK", r.text())
    for pid in range(1, 9):
        expect(db.send(".pool unpin %d" % pid).status == "OK", ".pool unpin %d" % pid)
    t.check("after pinning and unpinning")


def test_trees_are_independent(ctx):
    """Several trees in one database: the same keys, different values; names are case sensitive."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    trees = {n: (Tree(db, n, "INTEGER").create(), new_model()) for n in ("a", "A", "a_1", "idx")}
    for step in range(4000):
        n = rng.choice(sorted(trees))
        t, m = trees[n]
        k = rng.randrange(1500)
        t.bulk_insert(m, [(k, step)], batch=1)
    for n, (t, m) in trees.items():
        t.check_all(m, 9, 1024, "tree " + n, probes=list(range(0, 1500, 3)))
