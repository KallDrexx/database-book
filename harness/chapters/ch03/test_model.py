"""Chapter 3: seeded random workload checked against a dictionary model."""
from dbtest import files
from dbtest.assertions import TestFailure


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


class Model:
    def __init__(self, page_size):
        self.ps = page_size
        self.pages = {}          # live page id -> bytearray
        self.free = set()
        self.count = 1

    def check_alloc(self, pid):
        if self.free:
            _expect(pid in self.free, "alloc must reuse a free page before growing the file",
                    "one of %s" % sorted(self.free)[:10], pid)
            self.free.discard(pid)
        else:
            _expect(pid == self.count, "with no free pages, alloc extends the file",
                    self.count, pid)
            self.count += 1
        self.pages[pid] = bytearray(self.ps)


def _verify_all(db, m, what):
    for pid, content in sorted(m.pages.items()):
        r = db.send(".page read %d 12 %d" % (pid, m.ps - 12))    # bytes 0..11 are the page prefix (chapter 21)
        _expect(r.ok and r.cells() == [[bytes(content[12:]).hex()]], "%s: page %d content" % (what, pid),
                "page %d = model" % pid, r.status)


def test_random_workload_matches_model(ctx):
    """1500 random alloc/free/write/read commands, graceful restarts, out-of-range requests."""
    rng = ctx.rng
    ps = rng.choice([1024, 4096])
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    m = Model(ps)
    for step in range(1500):
        roll = rng.random()
        live = sorted(m.pages)
        if roll < 0.28 or not live:
            r = db.send(".page alloc")
            _expect(r.kind == "OK" and not r.rows, "step %d: .page alloc" % step, "OK <id>", r.status)
            m.check_alloc(int(r.detail))
        elif roll < 0.42:
            pid = rng.choice(live)
            _expect(db.send(".page free %d" % pid).status == "OK", "step %d: free %d" % (step, pid))
            del m.pages[pid]
            m.free.add(pid)
        elif roll < 0.70:
            pid = rng.choice(live)
            n = rng.choice([1, 2, 7, 64, 300, ps])
            n = min(n, ps - 12)
            off = rng.randint(12, ps - n)
            data = bytes(rng.randrange(256) for _ in range(n))
            r = db.send(".page write %d %d %s" % (pid, off, data.hex()))
            _expect(r.status == "OK", "step %d: write" % step, "OK", r.status)
            m.pages[pid][off:off + n] = data
        elif roll < 0.90:
            pid = rng.choice(live)
            n = rng.choice([1, 4, 16, 200, ps - 12])
            off = rng.randint(12, ps - n)
            r = db.send(".page read %d %d %d" % (pid, off, n))
            want = bytes(m.pages[pid][off:off + n]).hex()
            _expect(r.ok and r.cells() == [[want]], "step %d: read page %d [%d:%d]" % (step, pid, off, off + n),
                    "| " + want[:60], r.text()[:80])
        elif roll < 0.95:
            bad = rng.choice(["read %d %d 4" % (m.count + rng.randint(0, 5), 0),
                              "read %d %d 8" % (rng.choice(live), ps - rng.randint(0, 7) + 1),
                              "write %d %d aabbccdd" % (rng.choice(live), ps - rng.randint(0, 3)),
                              "write %d 0 aa" % (m.count + rng.randint(0, 5)),
                              "read 0 %d 1" % ps])
            r = db.send(".page " + bad)
            _expect(r.kind == "ERR" and r.category == "io", "step %d: .page %s" % (step, bad),
                    "ERR io", r.status)
        elif roll < 0.97:
            r = db.send(".page count")
            _expect(r.status == "OK %d" % m.count, "step %d: page count" % step,
                    "OK %d" % m.count, r.status)
        else:
            db.restart(flags)
    _verify_all(db, m, "before final restart")
    db.stop()
    h = files.read_header(db)
    _expect(h[2] == m.count and h[4] == m.count * ps, "final header and file size",
            "count %d size %d" % (m.count, m.count * ps), "count %d size %d" % (h[2], h[4]))
    db.start(flags)
    _verify_all(db, m, "after final restart")
    # Free pages are still free: allocating them all hands back exactly the free set.
    got = set()
    for _ in range(len(m.free)):
        r = db.send(".page alloc")
        got.add(int(r.detail))
    _expect(got == m.free, "the free list survived the restart", sorted(m.free)[:10], sorted(got)[:10])
    _expect(int(db.send(".page alloc").detail) == m.count, "then the file grows")


def test_free_pages_are_reused_before_growth(ctx):
    """Freed pages come back (zeroed) before the file grows; live pages are never disturbed."""
    rng = ctx.rng
    db = ctx.new_db()
    ids = [int(db.send(".page alloc").detail) for _ in range(60)]
    for pid in ids:
        db.send(".page write %d 16 %s" % (pid, ("%02x" % pid) * 40))
        db.send(".page write %d 4056 %s" % (pid, ("%02x" % pid) * 40))
    freed = rng.sample(ids, 25)
    for pid in freed:
        _expect(db.send(".page free %d" % pid).ok, "free %d" % pid)
    _expect(db.send(".page count").status == "OK 61", "freeing keeps the page count")
    got = [int(db.send(".page alloc").detail) for _ in range(25)]
    _expect(sorted(got) == sorted(freed), "25 allocations reuse exactly the 25 freed pages",
            sorted(freed), sorted(got))
    _expect(db.send(".page count").status == "OK 61", "page count unchanged by reuse")
    for pid in got:
        r = db.send(".page read %d 12 4084" % pid)
        _expect(r.cells() == [["00" * 4084]], "reused page %d is all zeros" % pid)
    for pid in set(ids) - set(freed):
        r = db.send(".page read %d 16 40" % pid)
        _expect(r.cells() == [[("%02x" % pid) * 40]], "live page %d disturbed" % pid)
        r = db.send(".page read %d 4056 40" % pid)
        _expect(r.cells() == [[("%02x" % pid) * 40]], "live page %d tail disturbed" % pid)
    _expect(db.send(".page alloc").status == "OK 61", "no free page left: the file grows")


def test_create_drop_cycles_do_not_grow_the_file(ctx):
    """Allocating and freeing the same number of pages over and over keeps the page count flat."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    held = [int(db.send(".page alloc").detail) for _ in range(100)]
    _expect(db.send(".page count").status == "OK 101", "initial growth")
    for cycle in range(6):
        rng.shuffle(held)
        for pid in held:
            _expect(db.send(".page free %d" % pid).ok, "cycle %d free" % cycle)
        held = [int(db.send(".page alloc").detail) for _ in range(100)]
        _expect(sorted(held) == list(range(1, 101)), "cycle %d reuses the same 100 pages" % cycle,
                "ids 1..100", sorted(held)[:5])
        _expect(db.send(".page count").status == "OK 101", "cycle %d page count" % cycle)
    db.stop()
    h = files.read_header(db)
    _expect(h[4] == 101 * 1024, "file size after the cycles", 101 * 1024, h[4])
