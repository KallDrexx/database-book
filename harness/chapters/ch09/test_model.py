"""Chapter 9: randomized delete, range and bulk-load workloads checked against a dictionary model
(Project P.2 and P.3.4)."""
from dbtest.btreemodel import Tree, leaves_after_deletes, new_model, rand_keys
from dbtest.heapmodel import expect

N_FLAGS = ["--page-size", "1024"]
STEP = 3     # after deletes nodes are only guaranteed a third full: height bound base f/3


def _bounds(rng, keys, n, span):
    """Random (lo, hi) pairs: keys and non-keys, open ends, empty intervals."""
    out = []
    for _ in range(n):
        a = rng.choice(keys) + rng.choice([0, 0, 1, -1]) if keys else rng.randint(-5, 5)
        b = a + rng.randint(-3, span)
        out.append((None if rng.random() < .1 else a, None if rng.random() < .1 else b))
    return out


def test_random_insert_and_delete_mix_matches_the_model(ctx):
    """60,000 seeded operations over a small key space (so inserts and deletes keep colliding), in
    phases that grow and shrink the tree; check, stats and ranges are verified after every batch."""
    rng = ctx.rng
    db = ctx.new_db(N_FLAGS)
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    space = 6000
    for batch, p_insert in enumerate([.8, .8, .5, .5, .2, .2, .2, .5, .8, .8, .5, .3]):
        for lo in range(0, 5000, 1000):
            ops = [(rng.random() < p_insert, rng.randrange(space)) for _ in range(1000)]
            for ok, k in ops:
                if ok:
                    r = t.insert(k, k * 7)
                    fresh = m.insert(k, k * 7)
                    expect(r.ok == fresh, "insert %d should %s" % (k, "succeed" if fresh else "be refused"),
                           "OK" if fresh else "ERR constraint", r.text())
                else:
                    expect(t.delete(k) == m.delete(k), "delete %d" % k)
        keys = sorted(m.d)
        t.check_all(m, 9, 1024, "batch %d" % batch, probes=rng.sample(keys, min(len(keys), 300)), div=STEP)
        t.verify_ranges(m, _bounds(rng, keys or [0], 120, 400), "batch %d" % batch)
        t.verify_ranges(m, [(None, None)], "batch %d (all)" % batch)
        st = t.stats()
        expect(st["leaves"] <= leaves_after_deletes(1024, 9, len(m)),
               "batch %d: leaves of a tree of %d keys" % (batch, len(m)),
               "<= %d" % leaves_after_deletes(1024, 9, len(m)), st["leaves"])
    db.restart(N_FLAGS)
    t.check_all(m, 9, 1024, "after restart", probes=sorted(m.d)[:2000], div=STEP)


def test_delete_in_every_order_until_the_tree_is_empty(ctx):
    """Bulk-loaded and random trees emptied from the left, from the right, from the middle and at random:
    every delete answers like the model, check passes along the way, and the root collapses to one leaf."""
    rng = ctx.rng
    db = ctx.new_db(N_FLAGS)
    n = 9000
    orders = {
        "left": list(range(n)),
        "right": list(range(n - 1, -1, -1)),
        "middle": sorted(range(n), key=lambda k: (abs(k - n // 2), k)),
        "random": rng.sample(range(n), n),
        "stride": [k for s in range(7) for k in range(s, n, 7)],
    }
    for name, order in orders.items():
        t, m = Tree(db, name, "INTEGER").create(), new_model()
        if name == "random":
            t.bulk_insert(m, [(k, k) for k in rng.sample(range(n), n)])
        else:
            t.bulkload(0, n)
            for k in range(n):
                m.insert(k, k)
        t.check_all(m, 9, 1024, name + " before", div=STEP)
        h0 = t.stats()["height"]
        for i in range(0, n, 1500):
            t.bulk_delete(m, order[i:i + 1500])
            left = len(m)
            t.check_all(m, 9, 1024, "%s after %d deletes" % (name, i + 1500), div=STEP,
                        probes=rng.sample(range(n), 200))
            if left:
                t.verify_ranges(m, [(None, None), (n // 3, n // 3 + 500)], name)
            st = t.stats()
            expect(st["height"] <= h0, "%s: deleting never makes the tree taller" % name, "<= %d" % h0, st["height"])
        expect(len(m) == 0, "the model is empty")
        st = t.stats()
        expect(st == {"height": 1, "nodes": 1, "leaves": 1, "keys": 0},
               "%s: an emptied tree is a single empty leaf" % name, "height=1 nodes=1 leaves=1 keys=0", st)
        expect(t.range() == [], "%s: range of an emptied tree" % name)
        t.insert(5, 50)      # and it keeps working
        expect(t.get(5) == 50, "%s: insert after emptying" % name)
        t.check("after reuse")
        t.delete(5)


def test_every_key_type_with_deletes_and_ranges(ctx):
    """INTEGER, REAL, TEXT and BOOLEAN trees at page size 1024: insert, delete a random half, range at random."""
    rng = ctx.rng
    db = ctx.new_db(N_FLAGS)
    plans = {"INTEGER": 5000, "REAL": 5000, "TEXT": 3000, "BOOLEAN": 2}
    for typ, n in plans.items():
        t, m = Tree(db, "k_" + typ.lower(), typ).create(), new_model()
        keys = rand_keys(rng, typ, n)
        if typ == "INTEGER":
            keys += [-2 ** 63, 2 ** 63 - 1, 0, -1, 1]
        if typ == "REAL":
            keys += [0.0, -0.0, 5e-324, -5e-324, 1e300, -1e300, 1.0, -1.0]
        if typ == "TEXT":
            keys += ["", "ab", "ab\x00", "abc", "é", "日本", "🙂", "a'b", "a|b", "a\\b", "line\nbreak", "*"]
        t.bulk_insert(m, [(k, i) for i, k in enumerate(keys)])
        present = sorted(m.d)
        victims = rng.sample(present, len(present) // 2) + rand_keys(rng, typ, 50)
        t.bulk_delete(m, victims)
        t.check_all(m, {"INTEGER": 9, "REAL": 9, "BOOLEAN": 2}.get(typ, 3 + 112), 1024, typ, div=STEP,
                    probes=present)
        everything = sorted(m.d)
        bounds = [(None, None)]
        pool = everything + rand_keys(rng, typ, 20)
        for _ in range(150 if typ != "BOOLEAN" else 6):
            a, b = rng.choice(pool), rng.choice(pool)
            if typ == "INTEGER" and rng.random() < .5:
                b = min(a + rng.randint(0, 3000), 2 ** 63 - 1)
            bounds.append((None if rng.random() < .1 else min(a, b), None if rng.random() < .1 else max(a, b)))
            bounds.append((max(a, b), min(a, b)))        # frequently an empty interval
        if typ == "BOOLEAN":
            bounds += [(False, False), (True, True), (False, True), (None, False), (True, None)]
        t.verify_ranges(m, bounds, typ)
    db.restart(N_FLAGS)
    for typ in plans:
        Tree(db, "k_" + typ.lower(), typ).check("after restart")


def test_text_keys_of_every_length_with_a_tiny_pool(ctx):
    """TEXT keys of 0 to 120 bytes, page size 1024, an 8-frame pool: deletes rebalance by bytes, longer
    separators cannot break a parent, and no frame stays pinned afterwards."""
    rng = ctx.rng
    flags = N_FLAGS + ["--pool-size", "8", "--eviction", "lru"]
    db = ctx.new_db(flags)
    t, m = Tree(db, "w", "TEXT").create(), new_model()
    pool = list({"".join(rng.choice("abcdefgh") * rng.randint(1, 3) for _ in range(rng.randint(0, 40)))[:120]
                 for _ in range(6000)})
    t.bulk_insert(m, [(k, i) for i, k in enumerate(pool)])
    for rnd in range(4):
        victims = rng.sample(sorted(m.d), len(m) * 2 // 3)
        t.bulk_delete(m, victims)
        t.check_all(m, 3 + 120, 1024, "round %d after deletes" % rnd, div=STEP, probes=sorted(m.d)[::5])
        t.verify_ranges(m, [(None, None)] + [tuple(sorted(rng.sample(pool, 2))) for _ in range(40)], "round %d" % rnd)
        t.bulk_insert(m, [(k, rnd) for k in rng.sample(pool, 3000)])
        t.check_all(m, 3 + 120, 1024, "round %d after inserts" % rnd, div=STEP)
    for pid in range(1, 9):
        expect(db.send(".pool pin %d" % pid).ok, "all 8 frames can be pinned: no tree command leaked a pin")
    for pid in range(1, 9):
        db.send(".pool unpin %d" % pid)


def test_range_bounds_on_leaf_boundaries(ctx):
    """Bounds that equal, or sit one off from, every key of a bulk-loaded tree at page size 1024 (including
    the first and last key of every leaf): single keys, pairs, and runs that cross one or two leaves."""
    db = ctx.new_db(N_FLAGS)
    n = 1500
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    t.bulkload(1, n)
    for k in range(1, n + 1):
        m.insert(k, k)
    bounds = []
    for k in range(-1, n + 3):
        bounds += [(k, k), (k, k + 1), (k - 1, k)]
        if k % 9 == 0:
            bounds += [(k, None), (None, k)]
    for k in range(0, n, 17):
        bounds += [(k, k + 40), (k, k + 100), (k + 40, k)]
    t.verify_ranges(m, bounds, "leaf boundaries")


def test_bulk_loaded_trees_take_inserts_and_deletes(ctx):
    """A bulk-loaded tree is an ordinary tree: random inserts on both sides of the loaded run and deletes
    inside it match the model, with check after every batch."""
    rng = ctx.rng
    db = ctx.new_db(N_FLAGS)
    t, m = Tree(db, "t", "INTEGER").create(), new_model()
    t.bulkload(10_000, 20_000)
    for k in range(10_000, 30_000):
        m.insert(k, k)
    t.check_all(m, 9, 1024, "after bulkload", probes=rng.sample(range(10_000, 30_000), 500), div=STEP)
    for rnd in range(4):
        t.bulk_insert(m, [(rng.randrange(0, 40_000), rng.randint(0, 99)) for _ in range(3000)])
        t.bulk_delete(m, [rng.randrange(0, 40_000) for _ in range(3000)])
        t.check_all(m, 9, 1024, "round %d" % rnd, probes=rng.sample(range(0, 40_000), 300), div=STEP)
        t.verify_ranges(m, [(None, None), (9_990, 10_040), (29_950, 30_100)] + _bounds(rng, sorted(m.d), 30, 800), "round %d" % rnd)
    db.restart(N_FLAGS)
    t.check_all(m, 9, 1024, "after restart", probes=sorted(m.d)[::9], div=STEP)
