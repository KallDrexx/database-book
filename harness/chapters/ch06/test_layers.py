"""Chapter 6: the heap and slot layers run through the pool (Project P.2, P.6, P.7)."""
from dbtest.assertions import TestFailure
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes, trunc
from dbtest.poolmodel import Pool


def _size(rng):
    roll = rng.random()
    if roll < 0.85:
        return rng.choice([1, 5, 20, 60, 150, 300])
    if roll < 0.97:
        return rng.randint(300, 1000)
    return rng.randint(1100, 9000)


def _workload(ctx, flags, ops):
    rng = ctx.rng
    db = ctx.new_db(flags)
    h, m = Heap(db), HeapModel()
    for step in range(1, ops + 1):
        roll = rng.random()
        where = "step %d" % step
        if roll < 0.40 or not m.recs:
            data = rand_bytes(rng, _size(rng))
            rid = h.insert(data)
            expect(rid not in m.recs, where + ": insert returned the live RID " + rid, "a fresh RID", rid)
            m.recs[rid] = data
        elif roll < 0.60:
            rid = m.pick(rng)
            data = rand_bytes(rng, _size(rng))
            expect(h.update(rid, data).status == "OK", where + ": update " + rid)
            m.recs[rid] = data
        elif roll < 0.75:
            rid = m.pick(rng)
            expect(h.delete(rid).status == "OK", where + ": delete " + rid)
            del m.recs[rid]
        else:
            rid = m.pick(rng)
            got = h.read(rid)
            expect(got == m.recs[rid], where + ": get " + rid, trunc(m.recs[rid].hex()), trunc(got.hex()))
        if step % 600 == 0:
            m.check_scan(h, where)
        if step % 1200 == 0:
            expect(db.send(".pool clear").ok, "clear")      # a cold cache in the middle of the workload
        if step % 1500 == 0:
            db.restart(flags)
    m.check_all(h, "end of workload")
    db.restart(flags)
    m.check_all(h, "after the final restart")


def test_heap_workload_with_a_small_pool_lru(ctx):
    _workload(ctx, ["--pool-size", "8", "--eviction", "lru"], 4000)


def test_heap_workload_with_a_small_pool_clock(ctx):
    _workload(ctx, ["--pool-size", "8", "--eviction", "clock"], 4000)


def _fill(h, m, rng, n, size=100):
    for _ in range(n):
        data = rand_bytes(rng, size)
        m.recs[h.insert(data)] = data


def test_reads_drop_when_the_pool_covers_the_working_set(ctx):
    """2000 random gets over ~30 pages: with a pool that holds them all, reads <= pages; with 8 frames, far more."""
    reads = {}
    for size in (256, 8):
        flags = ["--pool-size", str(size), "--eviction", "lru"]
        db = ctx.new_db(flags, data_dir=ctx.tmpdir())
        h, m = Heap(db), HeapModel()
        rng = ctx.rng
        _fill(h, m, rng, 1000)
        pages = h.page_count()
        db.restart(flags)
        h.warm(sorted(m.recs)[0])
        pool = Pool(db)
        pool.reset()
        for rid in [rng.choice(sorted(m.recs)) for _ in range(2000)]:
            expect(h.read(rid) == m.recs[rid], "get " + rid)
        s = pool.stats()
        reads[size] = s["disk_reads"]
        if size == 256:
            expect(s["disk_reads"] <= pages, "a pool that holds the whole heap reads each page at most once",
                   "disk_reads <= %d" % pages, s["disk_reads"])
            expect(s["pool_hits"] >= 1900, "almost every access is a hit", ">= 1900 hits", s["pool_hits"])
    expect(reads[8] >= 4 * reads[256], "with a pool a quarter of the heap, random gets read several times more pages",
           "disk_reads(8 frames) >= 4 x disk_reads(256 frames)", "%d versus %d" % (reads[8], reads[256]))


def test_a_second_scan_is_free_when_it_fits_and_not_when_it_does_not(ctx):
    rng = ctx.rng
    for size, fits in ((256, True), (8, False)):
        flags = ["--pool-size", str(size), "--eviction", "lru"]
        db = ctx.new_db(flags, data_dir=ctx.tmpdir())
        h, m = Heap(db), HeapModel()
        _fill(h, m, rng, 3000)
        pages = h.page_count()
        expect(pages > 60, "set-up: the heap should span many pages", "> 60 pages", pages)
        db.restart(flags)
        h.warm(sorted(m.recs)[0])
        expect(db.send(".pool clear").ok, "clear")
        r, rd1, _ = h.cost(".heap scan")
        expect(r.ok, ".heap scan")
        r, rd2, wr2 = h.cost(".heap scan")
        expect(r.ok and wr2 == 0, "second .heap scan", "OK, no writes", (r.status, wr2))
        if fits:
            expect(rd1 <= pages - 1, "a cold scan reads each page at most once", "<= %d" % (pages - 1), rd1)
            expect(rd2 == 0, "a second scan is served entirely from the pool", "disk_reads 0", rd2)
        else:
            expect(rd2 >= 0.8 * (pages - 1), "sequential flooding: a scan longer than an LRU pool finds nothing "
                   "left from the previous scan", ">= %d reads" % int(0.8 * (pages - 1)), rd2)


def test_heap_writes_are_deferred_until_flush(ctx):
    """Inserting 300 small records into a heap of a few pages writes (almost) nothing until the flush."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "256"])
    h, m = Heap(db), HeapModel()
    h.insert(b"warm")
    Pool(db).reset()
    for _ in range(300):
        data = rand_bytes(rng, 40)
        m.recs[h.insert(data)] = data
    s = db.stats()
    expect(s["disk_writes"] <= 30, "write-back: 300 inserts must not cost 300 page writes",
           "disk_writes <= 30 (allocation and header writes only)", s["disk_writes"])
    expect(s["dirty_writes"] == 0, "no dirty page was written back before flush or eviction", 0, s["dirty_writes"])
    r = db.send(".pool flush")
    expect(r.kind == "OK" and int(r.detail) >= 1, ".pool flush after inserts must write the dirty pages",
           "OK <n >= 1>", r.status)
    expect(db.stats()["dirty_writes"] == int(r.detail), "dirty_writes counts exactly the pages flush wrote",
           r.detail, db.stats()["dirty_writes"])


def test_data_survives_a_crash_after_flush(ctx):
    rng = ctx.rng
    flags = ["--pool-size", "16"]
    db = ctx.new_db(flags)
    h, m = Heap(db), HeapModel()
    _fill(h, m, rng, 600, 150)
    for rid in rng.sample(sorted(m.recs), 100):
        expect(h.delete(rid).ok, "delete")
        del m.recs[rid]
    big = rand_bytes(rng, 20000)                   # an overflow chain written through the pool
    m.recs[h.insert(big)] = big
    expect(db.send(".pool flush").ok, "flush")
    db.crash(flags)
    m.check_all(h, "after kill -9 following .pool flush")


def test_pool_flags(ctx):
    """Defaults work; --pool-size 1 starts; bad values refuse to start (non-zero exit, no protocol output)."""
    db = ctx.new_db([], data_dir=ctx.tmpdir())
    expect(db.send(".pool pin 1").kind == "ERR", "empty database: page 1 does not exist")
    one = ctx.new_db(["--pool-size", "1"], data_dir=ctx.tmpdir())
    p = Pool(one)
    ids = p.alloc(3)
    expect(p.pin(ids[0]).ok and p.pin(ids[0]).ok, "a pool of one frame pins a page twice")
    r = p.pin(ids[1])
    expect(r.kind == "ERR" and r.category == "capacity", "a pool of one frame cannot pin a second page",
           "ERR capacity", r.status)
    expect(p.unpin(ids[0]).ok and p.unpin(ids[0]).ok and p.pin(ids[1]).ok and p.unpin(ids[1]).ok, "release and reuse")
    for flags in (["--pool-size", "0"], ["--pool-size", "-4"], ["--pool-size", "many"],
                  ["--eviction", "fifo"], ["--eviction", "LRU"]):
        bad = ctx.new_db([], data_dir=ctx.tmpdir(), start=False)
        bad.start(flags, ping=False)
        code = bad.wait_exit(timeout=10)
        expect(code is not None and code != 0, "%s must be refused" % " ".join(flags), "non-zero exit", code)
        expect(bad._q.empty() or bad._q.get_nowait() is None,
               "%s: the process wrote protocol output instead of refusing" % " ".join(flags))
