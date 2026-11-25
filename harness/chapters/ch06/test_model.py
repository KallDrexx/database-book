"""Chapter 6: seeded random pin/unpin/flush/clear sequences (Project P.4, P.5)."""
from dbtest.poolmodel import LruModel, Pool, belady_hits, expect, KEYS


def _flags(size, policy):
    return ["--pool-size", str(size), "--eviction", policy]


def _check_counters(pool, model, where):
    got, want = pool.stats(), model.counters()
    for k in KEYS:
        expect(got[k] == want[k], "%s: %s" % (where, k), "%s=%d" % (k, want[k]), "%s=%d" % (k, got[k]))


def test_lru_matches_the_model_exactly(ctx):
    """Random scripts of pin, unpin, flush and clear: every reply and every counter equals the LRU model."""
    rng = ctx.rng
    for size, npages, ops in ((3, 8, 500), (4, 12, 600), (8, 30, 700)):
        db = ctx.new_db(_flags(size, "lru"), data_dir=ctx.tmpdir())
        pool = Pool(db)
        pool.alloc(npages)
        pool.reset()
        m = LruModel(size, npages)
        held = []                                    # one entry per outstanding pin
        for step in range(1, ops + 1):
            roll = rng.random()
            where = "pool %d, step %d" % (size, step)
            if roll < 0.50 or not held:
                pid = rng.choice([1, 2, 3, rng.randint(1, npages), rng.randint(1, npages), rng.randint(1, npages)])
                if rng.random() < 0.01:
                    pid = npages + rng.randint(1, 3)            # past the end: ERR io
                want = m.pin(pid)
                r = pool.pin(pid)
                cmd = ".pool pin %d" % pid
                if want == "OK":
                    expect(r.ok and not r.rows, where + ": " + cmd, "OK", r.status)
                    held.append(pid)
                else:
                    expect(r.kind == "ERR" and r.category == want, where + ": " + cmd, "ERR " + want, r.status)
            elif roll < 0.88:
                pid = held.pop(rng.randrange(len(held)))
                dirty = rng.random() < 0.4
                expect(m.unpin(pid, dirty) == "OK", "model: unpin of a held page")
                r = pool.unpin(pid, dirty)
                expect(r.ok, where + ": .pool unpin %d%s" % (pid, " dirty" if dirty else ""), "OK", r.status)
            elif roll < 0.92:
                pid = rng.randint(1, npages)
                want = m.unpin(pid, False) if pid not in held else None
                if want is None:                            # it is pinned: skip, not an error case
                    continue
                r = pool.unpin(pid)
                expect(r.kind == "ERR" and r.category == "name", where + ": unpin of an unpinned page",
                       "ERR name", r.status)
            elif roll < 0.96:
                n = m.flush()
                r = pool.flush()
                expect(r.status == "OK %d" % n, where + ": .pool flush", "OK %d" % n, r.status)
            else:
                n = m.clear()
                r = pool.clear()
                expect(r.status == "OK %d" % n, where + ": .pool clear", "OK %d" % n, r.status)
            if step % 25 == 0:
                _check_counters(pool, m, where)
        for pid in held:
            expect(pool.unpin(pid).ok, "release")
        _check_counters(pool, m, "pool %d, end" % size)


def _zipf_sequence(rng, npages, n):
    hot = rng.randint(2, max(2, npages // 4))
    return [rng.randint(1, hot) if rng.random() < 0.6 else rng.randint(1, npages) for _ in range(n)]


def test_clock_and_lru_obey_the_policy_independent_bounds(ctx):
    """For any policy: hits + misses = pins; disk_reads = misses; evictions = misses - frames filled;
    hits <= the best any policy could do; a dirty page is written at most once per time it was dirtied."""
    rng = ctx.rng
    for policy in ("clock", "lru"):
        for size, npages in ((4, 12), (8, 40), (16, 20)):
            db = ctx.new_db(_flags(size, policy), data_dir=ctx.tmpdir())
            pool = Pool(db)
            pool.alloc(npages)
            pool.reset()
            seq = _zipf_sequence(rng, npages, 800)
            dirtied = 0
            for pid in seq:
                expect(pool.pin(pid).ok, "pin %d" % pid)
                dirty = rng.random() < 0.3
                dirtied += dirty
                expect(pool.unpin(pid, dirty).ok, "unpin %d" % pid)
            s = pool.stats()
            what = "%s, pool %d, %d pages: " % (policy, size, npages)
            expect(s["pool_hits"] + s["pool_misses"] == len(seq), what + "hits + misses = pins",
                   len(seq), s["pool_hits"] + s["pool_misses"])
            expect(s["disk_reads"] == s["pool_misses"], what + "every miss is one disk read and nothing else reads",
                   s["pool_misses"], s["disk_reads"])
            expect(s["pool_misses"] >= len(set(seq)), what + "at least one miss per distinct page",
                   ">= %d" % len(set(seq)), s["pool_misses"])
            filled = min(size, len(set(seq)))
            expect(s["evictions"] == s["pool_misses"] - filled,
                   what + "frames are evicted only when none is free: evictions = misses - frames filled",
                   s["pool_misses"] - filled, s["evictions"])
            best = belady_hits(seq, size)
            expect(s["pool_hits"] <= best, what + "hits cannot beat the optimal policy", "<= %d" % best, s["pool_hits"])
            expect(s["dirty_writes"] <= min(s["evictions"], dirtied), what + "dirty pages are written at most once "
                   "per eviction and per time dirtied", "<= %d" % min(s["evictions"], dirtied), s["dirty_writes"])
            expect(s["disk_writes"] == s["dirty_writes"], what + "only dirty write-backs write", s["dirty_writes"],
                   s["disk_writes"])
            n = int(pool.flush().detail)
            s2 = pool.stats()
            expect(s2["dirty_writes"] == s["dirty_writes"] + n and s2["disk_writes"] == s["disk_writes"] + n,
                   what + "flush adds one write per page it reports", s["dirty_writes"] + n, s2["dirty_writes"])
            expect(pool.flush().status == "OK 0", what + "a second flush has nothing to write")


def test_a_loop_that_fits_is_all_hits_after_the_first_round(ctx):
    for policy in ("clock", "lru"):
        for size in (4, 16):
            db = ctx.new_db(_flags(size, policy), data_dir=ctx.tmpdir())
            pool = Pool(db)
            ids = pool.alloc(size)
            pool.reset()
            for _ in range(5):
                for pid in ids:
                    expect(pool.pin(pid).ok and pool.unpin(pid).ok, "pin/unpin")
            s = pool.stats()
            expect(s["pool_misses"] == size and s["pool_hits"] == 4 * size and s["evictions"] == 0,
                   "%s, pool %d: a working set equal to the pool is read once" % (policy, size),
                   "misses=%d hits=%d evictions=0" % (size, 4 * size),
                   "misses=%d hits=%d evictions=%d" % (s["pool_misses"], s["pool_hits"], s["evictions"]))


def test_sequential_flooding_wipes_out_an_lru_pool(ctx):
    """Pool of 8, hot set of 4 pages. After one pass over 32 cold pages, every hot page misses under LRU."""
    db = ctx.new_db(_flags(8, "lru"), data_dir=ctx.tmpdir())
    pool = Pool(db)
    ids = pool.alloc(40)
    hot, cold = ids[:4], ids[8:]
    for _ in range(3):
        for pid in hot:
            expect(pool.pin(pid).ok and pool.unpin(pid).ok, "warm the hot set")
    pool.reset()
    for pid in hot:
        expect(pool.pin(pid).ok and pool.unpin(pid).ok, "hot")
    s = pool.stats()
    expect(s["pool_hits"] == 4 and s["pool_misses"] == 0, "before the scan the hot set is cached", "4 hits", s)
    for pid in cold:
        expect(pool.pin(pid).ok and pool.unpin(pid).ok, "scan")
    pool.reset()
    for pid in hot:
        expect(pool.pin(pid).ok and pool.unpin(pid).ok, "hot again")
    s = pool.stats()
    expect(s["pool_hits"] == 0 and s["pool_misses"] == 4, "after a scan longer than the pool, LRU has lost the hot set",
           "0 hits, 4 misses", "%d hits, %d misses" % (s["pool_hits"], s["pool_misses"]))
