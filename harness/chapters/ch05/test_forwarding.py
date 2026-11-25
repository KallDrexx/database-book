"""Chapter 5: records that grow beyond their page keep their RID (Concepts 6, Project P.2 and P.4)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes, trunc

PS = 4096


def _fill_two_pages(ctx, h, m, size=100, extra=60):
    """Insert `size`-byte records until at least two pages hold records, then `extra` more.

    Returns the RIDs on the page of the first record: that page is full, so a growing record cannot
    stay on it.
    """
    rng = ctx.rng
    pages = set()
    while len(pages) < 2:
        data = rand_bytes(rng, size)
        rid = h.insert(data)
        m.recs[rid] = data
        pages.add(rid.split(":")[0])
    for _ in range(extra):
        data = rand_bytes(rng, size)
        m.recs[h.insert(data)] = data
    first = sorted(m.recs)[0].split(":")[0]
    return [r for r in sorted(m.recs) if r.split(":")[0] == first]


def test_growing_record_keeps_its_rid(ctx):
    rng = ctx.rng
    db = ctx.new_db()
    h, m = Heap(db), HeapModel()
    on_first = _fill_two_pages(ctx, h, m)
    expect(len(on_first) >= 10, "set-up: expected a full first page", ">= 10 records", len(on_first))
    growers = on_first[:12]
    for rid in growers:
        data = rand_bytes(rng, 900)           # far more than the free space of a full page
        r = h.update(rid, data)
        expect(r.status == "OK", ".heap update %s to 900 bytes (it need not fit on its page)" % rid, "OK", r.text())
        m.recs[rid] = data
    m.check_all(h, "after growing 12 records of a full page")
    # grow, shrink and grow again, in any order: still the same RIDs and contents
    for rid in growers:
        for n in (950, 10, 300, 1000, 9, 700):
            data = rand_bytes(rng, n)
            expect(h.update(rid, data).ok, ".heap update %s to %d bytes" % (rid, n))
            m.recs[rid] = data
            expect(h.read(rid) == data, "get %s after update to %d bytes" % (rid, n), trunc(data.hex()), "other")
    m.check_all(h, "after growing and shrinking")
    db.restart()
    m.check_all(h, "after a restart")
    # deleting grown records leaves no ghosts (neither the stub nor the relocated copy shows in a scan)
    for rid in growers[::2]:
        expect(h.delete(rid).ok, "delete %s" % rid)
        del m.recs[rid]
    m.check_all(h, "after deleting some grown records")
    for rid in growers[::2]:
        expect(h.get(rid).category == "name", "a deleted grown record must be gone: " + rid)


def test_following_a_forward_costs_one_extra_read(ctx):
    """A record is at most one hop away from its RID, however often it was updated (Performance 4, Project P.6)."""
    rng = ctx.rng
    db = ctx.new_db()
    h, m = Heap(db), HeapModel()
    on_first = _fill_two_pages(ctx, h, m)
    db.restart()
    h.warm(on_first[0])
    rid = on_first[0]
    for step in range(40):
        n = rng.choice([5, 60, 300, 900, 1000, 1024])
        data = rand_bytes(rng, n)
        expect(h.update(rid, data).ok, "update %d to %d bytes" % (step, n))
        m.recs[rid] = data
        r, rd, wr = h.cost(".heap get " + rid)
        expect(r.ok and r.rows == ["| " + data.hex()], "step %d: get after update" % step, trunc(data.hex()), trunc(r.text()))
        expect(rd <= 2 and wr == 0, "step %d: .heap get of a %d-byte record that was updated %d times" % (step, n, step + 1),
               "reads <= 2, writes 0", (rd, wr))
    # delete and update of a record that has moved cost a bounded amount, too
    expect(h.update(rid, rand_bytes(rng, 1000)).ok, "update")
    r, rd, wr = h.cost(".heap update %s %s" % (rid, rand_bytes(rng, 800).hex()))
    expect(r.ok and rd <= 3 and wr <= 6, "update of a forwarded record", "reads <= 3, writes <= 6", (rd, wr))
    r, rd, wr = h.cost(".heap delete " + rid)
    expect(r.ok and rd <= 2 and wr <= 4, "delete of a forwarded record", "reads <= 2, writes <= 4", (rd, wr))
    del m.recs[rid]
    m.check_all(h, "at the end")


def test_forwarding_does_not_leak_pages(ctx):
    """Deleting forwarded records frees the stub and the relocated copy: pages are reused."""
    rng = ctx.rng
    db = ctx.new_db()
    h, m = Heap(db), HeapModel()
    for _ in range(400):
        data = rand_bytes(rng, 100)
        m.recs[h.insert(data)] = data
    for rid in rng.sample(sorted(m.recs), 150):       # about 40% of the records move
        data = rand_bytes(rng, 900)
        expect(h.update(rid, data).ok, "grow %s" % rid)
        m.recs[rid] = data
    m.check_all(h, "after growing")
    full = h.page_count()
    for rid in sorted(m.recs):
        expect(h.delete(rid).ok, "delete %s" % rid)
    m.recs.clear()
    m.check_scan(h, "after deleting everything")
    for _ in range(400):
        data = rand_bytes(rng, 100)
        m.recs[h.insert(data)] = data
    for rid in rng.sample(sorted(m.recs), 150):
        data = rand_bytes(rng, 900)
        expect(h.update(rid, data).ok, "grow %s" % rid)
        m.recs[rid] = data
    again = h.page_count()
    expect(again <= full + 3, "the second round of the same workload should reuse the first round's pages",
           "page count <= %d" % (full + 3), again)
    m.check_all(h, "second round")
