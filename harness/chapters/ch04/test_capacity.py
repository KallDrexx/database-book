"""Chapter 4: how much a page holds, what happens when it is full, and fragmentation."""
from dbtest.slotpage import HEADER_BUDGET, ENTRY_BUDGET, PageModel, Slots, expect


def _fresh(ctx, ps):
    old = getattr(ctx, "_slot_db", None)
    if old is not None:
        old.close()          # one database at a time: each call starts a new, empty one
    db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
    ctx._slot_db = db
    pid = int(db.send(".page alloc").detail)
    sl = Slots(db, pid)
    sl.init()
    return db, sl


def _fill(ctx, sl, n):
    """Insert n-byte records until ERR capacity; return the list of (slot, bytes)."""
    rng = ctx.rng
    out = []
    while True:
        data = bytes(rng.randrange(256) for _ in range(n))
        r = sl.insert(data)
        if r.kind == "ERR":
            expect(r.category == "capacity", "a full page answers ERR capacity", "ERR capacity", r.status)
            return out
        out.append((sl.slot_of(r, "insert"), data))
        expect(len(out) < 20000, "the page never reported ERR capacity")


def test_empty_page_free_space(ctx):
    """An empty page spends at most 64 bytes on its header (P.4)."""
    for ps in (1024, 4096, 16384):
        db, sl = _fresh(ctx, ps)
        f = sl.free()
        expect(ps - HEADER_BUDGET <= f <= ps, "page size %d: free bytes of an empty page" % ps,
               "%d..%d" % (ps - HEADER_BUDGET, ps), f)


def test_records_per_page_meet_the_overhead_budget(ctx):
    """At least floor((P - 64) / (n + 8)) records of n bytes fit; no more than floor(P / n)."""
    for ps, sizes in ((4096, [1, 2, 8, 17, 32, 100, 255, 512, 1000, 2000]), (1024, [1, 10, 64, 300]),
                      (16384, [4, 50, 700, 4000])):
        for n in sizes:
            db, sl = _fresh(ctx, ps)
            got = _fill(ctx, sl, n)
            lo = (ps - HEADER_BUDGET) // (n + ENTRY_BUDGET)
            expect(len(got) >= lo, "P=%d, n=%d: records that fit" % (ps, n), ">= %d" % lo, len(got))
            expect(len(got) <= ps // n, "P=%d, n=%d: records that fit (sanity ceiling)" % (ps, n),
                   "<= %d" % (ps // n), len(got))
            expect([s for s, _ in got] == list(range(len(got))), "P=%d, n=%d: slots are numbered 0, 1, 2, ..." % (ps, n))


def test_full_page_is_not_corrupted(ctx):
    """After ERR capacity every record reads back and `.slot free` is unchanged (nothing was written)."""
    for ps in (1024, 4096):
        db, sl = _fresh(ctx, ps)
        got = _fill(ctx, sl, 37)
        before = sl.free()
        for big in (ps, ps - 10, 400):
            r = sl.insert(b"\xee" * big)
            expect(r.kind == "ERR" and r.category == "capacity", "a %d-byte record does not fit a full page" % big,
                   "ERR capacity", r.status)
        expect(sl.free() == before, "a failed insert leaves `.slot free` unchanged", before, "changed")
        m = PageModel(ps)
        m.recs = dict(got)
        m.top = len(got)
        sl.verify(m, "after failed inserts")
        # a record of the maximum size on an empty page: it fits, and one byte more does not
        db2, sl2 = _fresh(ctx, ps)
        f = sl2.free_after_compact()
        r = sl2.insert(b"\x11" * (f - ENTRY_BUDGET))
        expect(r.ok, "a record of free - 8 bytes fits an empty page", "OK 0", r.text())
        db3, sl3 = _fresh(ctx, ps)
        f = sl3.free_after_compact()
        r = sl3.insert(b"\x11" * (f + 1))
        expect(r.kind == "ERR" and r.category == "capacity", "a record longer than the free bytes never fits",
               "ERR capacity", r.status)
        expect(sl3.free() == f, "free bytes after a refused insert")


def test_insert_fits_exactly_when_the_free_bytes_say_so(ctx):
    """After a compaction, n + 8 <= free means insert succeeds; n > free means ERR capacity (P.4)."""
    rng = ctx.rng
    db, sl = _fresh(ctx, 1024)
    m = PageModel(1024)
    for step in range(300):
        fc = sl.free_after_compact()
        n = rng.choice([1, 3, 9, 20, 60, 120, 300])
        data = bytes(rng.randrange(256) for _ in range(n))
        r = sl.insert(data)
        if n + ENTRY_BUDGET <= fc:
            expect(r.ok, "step %d: %d bytes plus 8 fit in %d free bytes" % (step, n, fc), "OK", r.status)
        elif n > fc:
            expect(r.kind == "ERR" and r.category == "capacity", "step %d: %d bytes do not fit in %d free" % (step, n, fc),
                   "ERR capacity", r.status)
        if r.ok:
            m.recs[sl.slot_of(r, "insert")] = data
            m.top = max(m.top, max(m.recs) + 1)
        if rng.random() < 0.4 and m.recs:
            s = rng.choice(sorted(m.recs))
            expect(sl.delete(s).ok, "delete")
            del m.recs[s]
    sl.verify(m, "end")


def test_delete_and_compact_reclaim_space(ctx):
    """free after (delete + compact) >= free before + deleted bytes; slot numbers and contents unchanged."""
    rng = ctx.rng
    for ps in (1024, 4096):
        db, sl = _fresh(ctx, ps)
        got = dict(_fill(ctx, sl, 21))
        m = PageModel(ps)
        m.recs, m.top = dict(got), len(got)
        base = sl.free_after_compact()
        victims = rng.sample(sorted(got), len(got) // 2)
        freed = 0
        for s in victims:
            freed += len(got[s])
            expect(sl.delete(s).ok, "delete %d" % s)
            del m.recs[s]
        sl.compact()
        after = sl.free()
        expect(after >= base + freed, "P=%d: free space after deleting %d bytes and compacting" % (ps, freed),
               ">= %d" % (base + freed), after)
        sl.verify(m, "after delete + compact")
        again = sl.free_after_compact()
        expect(again == after, "compacting twice changes nothing", after, again)


def test_insert_compacts_when_it_has_to(ctx):
    """Fragmented free space is still usable: a record as large as the reclaimable total fits."""
    for ps in (1024, 4096):
        db, sl = _fresh(ctx, ps)
        got = _fill(ctx, sl, 30)
        before = sl.free()
        # delete every other record: the freed bytes are scattered holes, no run is longer than 30 bytes
        m = PageModel(ps)
        m.recs, m.top = dict(got), len(got)
        freed = 0
        for s, data in got:
            if s % 2 == 0:
                sl.delete(s)
                freed += len(data)
                del m.recs[s]
        want = before + freed - ENTRY_BUDGET
        expect(want > 30, "test set-up: more than one hole's worth of space")
        data = bytes(range(256)) * (want // 256 + 1)
        data = data[:want]
        r = sl.insert(data)
        expect(r.ok, "P=%d: a %d-byte record fits once holes are merged" % (ps, want), "OK <slot>", r.text())
        s = sl.slot_of(r, "insert")
        expect(s == 0, "the new record takes the lowest free slot (0)", 0, s)
        m.recs[s] = data
        sl.verify(m, "after the compacting insert")


def test_update_growth_bounds(ctx):
    """An update succeeds iff new length - old length <= free bytes after compaction (P.4)."""
    ps = 1024
    db, sl = _fresh(ctx, ps)
    a = sl.slot_of(sl.insert(b"\x01" * 100), "insert")
    b = sl.slot_of(sl.insert(b"\x02" * 200), "insert")
    c = sl.slot_of(sl.insert(b"\x03" * 50), "insert")
    fc = sl.free_after_compact()
    # grow B (in the middle) by exactly the free bytes: fits, whatever order the bytes lie in
    r = sl.update(b, b"\x22" * (200 + fc))
    expect(r.status == "OK", "growth by exactly the free bytes fits", "OK", r.text())
    expect(sl.get(b).cells() == [[("22" * (200 + fc))]], "grown record reads back")
    expect(sl.get(a).cells() == [["01" * 100]] and sl.get(c).cells() == [["03" * 50]], "neighbours intact")
    fc2 = sl.free_after_compact()
    r = sl.update(a, b"\x11" * (100 + fc2 + 1))
    expect(r.kind == "ERR" and r.category == "capacity", "growth by free + 1 does not fit", "ERR capacity", r.status)
    expect(sl.get(a).cells() == [["01" * 100]], "a refused update leaves the record unchanged")
    # shrinking always works and returns the bytes
    expect(sl.update(b, b"\x33").ok, "shrink to one byte")
    expect(sl.free_after_compact() >= fc2 + 199, "shrinking frees the bytes after compaction")
    expect(sl.get(b).cells() == [["33"]], "shrunk record reads back")


def test_churn_does_not_leak_space(ctx):
    """Fill, delete everything, fill again: the page holds at least as many records every round (P.4 rule 4)."""
    db, sl = _fresh(ctx, 1024)
    first = None
    for rnd in range(5):
        got = _fill(ctx, sl, 13)
        if first is None:
            first = len(got)
        expect(len(got) >= first, "round %d: records that fit after a full delete" % rnd, ">= %d" % first, len(got))
        expect([s for s, _ in got] == list(range(len(got))), "round %d: freed slot numbers are reused, lowest first" % rnd)
        for s, _ in got:
            expect(sl.delete(s).ok, "delete")
