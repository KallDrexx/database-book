"""Chapter 4: seeded random workloads on several pages, checked against a dictionary model."""
from dbtest.slotpage import PageModel, Slots, expect

SIZES = [1024, 4096, 16384]


def _record(rng, ps):
    n = rng.choice([1, 2, 3, 8, 20, 50, 100, 250, ps // 8, ps // 3])
    n = max(1, min(n, ps // 2))
    return bytes(rng.randrange(256) for _ in range(n))


def _run(ctx, ps, steps):
    rng = ctx.rng
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    pages = []
    for _ in range(3):
        pid = int(db.send(".page alloc").detail)
        sl = Slots(db, pid)
        sl.init()
        pages.append((sl, PageModel(ps)))
    for step in range(steps):
        sl, m = rng.choice(pages)
        roll = rng.random()
        where = "step %d (page %d)" % (step, sl.pid)
        if roll < 0.40:
            data = _record(rng, ps)
            fc = sl.free_after_compact() if rng.random() < 0.5 else None
            r = sl.insert(data)
            if r.kind == "OK":
                s = sl.slot_of(r, where + " insert")
                expect(s == m.next_slot(), where + ": insert must use the lowest free slot number",
                       m.next_slot(), s)
                m.recs[s] = data
                m.top = max(m.top, s + 1)
                if fc is not None:
                    expect(len(data) <= fc, where + ": a record longer than the free bytes was accepted",
                           "length <= %d" % fc, len(data))
            else:
                expect(r.category == "capacity", where + ": insert failed with the wrong category",
                       "ERR capacity", r.status)
                if fc is not None:
                    expect(len(data) + 8 > fc, where + ": ERR capacity although the record fits (n + 8 <= free)",
                           "n + 8 > %d" % fc, "n = %d" % len(data))
        elif roll < 0.55 and m.recs:
            s = rng.choice(sorted(m.recs))
            expect(sl.delete(s).status == "OK", where + ": delete %d" % s)
            del m.recs[s]
            r = sl.get(s)
            expect(r.kind == "ERR" and r.category == "name", where + ": a deleted slot reads as ERR name", "ERR name", r.status)
            r = sl.delete(s)
            expect(r.kind == "ERR" and r.category == "name", where + ": deleting twice is ERR name", "ERR name", r.status)
        elif roll < 0.75 and m.recs:
            s = rng.choice(sorted(m.recs))
            old = m.recs[s]
            data = _record(rng, ps)
            fc = sl.free_after_compact()
            r = sl.update(s, data)
            growth = len(data) - len(old)
            if r.kind == "OK":
                m.recs[s] = data
                expect(growth <= fc, where + ": update grew a record by more than the free bytes",
                       "growth <= %d" % fc, growth)
            else:
                expect(r.category == "capacity", where + ": update failed with the wrong category",
                       "ERR capacity", r.status)
                expect(growth > fc, where + ": ERR capacity although the growth fits in the free bytes",
                       "growth > %d" % fc, growth)
                g = sl.get(s)    # a failed update leaves the old record untouched
                expect(g.ok and g.cells() == [[old.hex()]], where + ": a failed update changed the record")
        elif roll < 0.82:
            sl.compact()
        elif roll < 0.97 and m.recs:
            s = rng.choice(sorted(m.recs))
            r = sl.get(s)
            expect(r.ok and r.cells() == [[m.recs[s].hex()]], where + ": get %d" % s, m.recs[s].hex()[:60], r.text()[:80])
        elif roll < 0.985:
            db.restart(flags)
        # free-space budget invariant (Project P.4): measured after a compaction
        if step % 25 == 0:
            fc = sl.free_after_compact()
            expect(fc >= m.min_free_after_compact(), where + ": overhead above the budget (page 64 B + 8 B per slot)",
                   ">= %d" % m.min_free_after_compact(), fc)
            expect(fc <= ps - m.live_bytes(), where + ": more free bytes than the page can have",
                   "<= %d" % (ps - m.live_bytes()), fc)
    for sl, m in pages:
        sl.verify(m, "before restart")
    db.restart(flags)
    for sl, m in pages:
        sl.verify(m, "after restart")


def test_random_workload_page_1024(ctx):
    _run(ctx, 1024, 500)


def test_random_workload_page_4096(ctx):
    _run(ctx, 4096, 700)


def test_random_workload_page_16384(ctx):
    _run(ctx, 16384, 400)
