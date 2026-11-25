"""Chapter 5: records larger than a quarter page live in overflow chains (Concepts 7, Project P.1, P.4 and P.6)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes, trunc


def _chunks(n, ps):
    """Overflow pages a record of n bytes may use: the book's budget is 64 bytes of overhead per page."""
    return -(-n // (ps - 64))


def test_sizes_around_the_overflow_threshold(ctx):
    rng = ctx.rng
    for ps in (1024, 4096, 16384):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        h, m = Heap(db), HeapModel()
        sizes = [1, ps // 4 - 1, ps // 4, ps // 4 + 1, ps // 2, ps - 64, ps, ps + 1, 2 * ps + 13, 9 * ps]
        for n in sizes:
            data = rand_bytes(rng, n)
            m.recs[h.insert(data)] = data
        m.check_all(h, "page size %d, inserts" % ps)
        # every transition between sizes keeps the RID and the content
        rids = sorted(m.recs)
        for i, rid in enumerate(rids):
            for n in (sizes[(i * 3 + 1) % len(sizes)], 3, ps // 4 + 1, ps // 4, 5 * ps, 40):
                data = rand_bytes(rng, n)
                r = h.update(rid, data)
                expect(r.status == "OK", "page size %d: update %s to %d bytes" % (ps, rid, n), "OK", r.text())
                m.recs[rid] = data
                expect(h.read(rid) == data, "page size %d: get %s after update to %d bytes" % (ps, rid, n),
                       trunc(data.hex()), "other")
        m.check_all(h, "page size %d, after updates" % ps)
        db.restart(["--page-size", str(ps)])
        m.check_all(h, "page size %d, after restart" % ps)
        for rid in rids[::2]:
            expect(h.delete(rid).ok, "page size %d: delete %s" % (ps, rid))
            del m.recs[rid]
        m.check_all(h, "page size %d, after deletes" % ps)
        db.stop()


def test_one_mebibyte_record(ctx):
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    h = Heap(db)
    data = rand_bytes(rng, 1 << 20)
    rid = h.insert(data)
    expect(h.read(rid) == data, "a 1 MiB record must read back exactly")
    db.restart()
    h.warm(rid)
    r, rd, wr = h.cost(".heap get " + rid)
    expect(r.ok and bytes.fromhex(r.rows[0][2:]) == data, "1 MiB record after a restart")
    bound = _chunks(len(data), 4096) + 2
    expect(rd <= bound and wr == 0, "reading a 1 MiB record costs about one read per chunk page",
           "reads <= %d, writes 0" % bound, (rd, wr))
    expect(h.scan() == {rid: data}, "scan must return the 1 MiB record exactly once")
    # a record this size is rewritten, shrunk, and freed
    new = rand_bytes(rng, (1 << 20) + 12345)
    expect(h.update(rid, new).ok, "update to a longer 1 MiB record")
    expect(h.read(rid) == new, "updated 1 MiB record")
    small = b"tiny"
    expect(h.update(rid, small).ok, "shrink a 1 MiB record to 4 bytes")
    expect(h.read(rid) == small, "shrunk record")
    expect(h.delete(rid).ok, "delete")
    expect(h.scan() == {}, "scan after deleting the only record")


def test_request_line_of_four_mebibytes(ctx):
    """P.1: request lines of at least 4 MiB are accepted. The insert line is just under 4 MiB."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    h = Heap(db)
    prefix = len(".heap insert ") + 1                 # the command word, a space, and the newline
    data = rand_bytes(rng, ((4 << 20) - prefix) // 2)
    rid = h.insert(data)
    expect(h.read(rid) == data, "a record sent in a request line of almost 4 MiB must read back exactly")
    db.restart(["--page-size", "4096"])
    expect(h.read(rid) == data, "the almost-2-MiB record after a restart")


def test_overflow_pages_are_returned_when_the_record_goes(ctx):
    """Deleting a large record frees its chain: the next large record reuses those pages."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    h = Heap(db)
    big = 300 * 1024
    a = h.insert(rand_bytes(rng, big))
    after_one = h.page_count()
    one_bound = int(1.15 * _chunks(big, 4096)) + 3             # P.4 rule 2 with K = 1
    expect(after_one <= one_bound, "a %d-byte record should need about %d pages" % (big, _chunks(big, 4096)),
           "page count <= %d" % one_bound, after_one)
    for round_ in range(5):
        expect(h.delete(a).ok, "delete the large record (round %d)" % round_)
        a = h.insert(rand_bytes(rng, big))
        now = h.page_count()
        expect(now <= after_one + 2, "round %d: deleting and re-inserting a large record must reuse its pages" % round_,
               "page count <= %d" % (after_one + 2), now)
    # An update may write the new chain before it frees the old one, so the file may grow once by
    # the size of the smaller chain; but repeated updates must not keep growing it.
    allowed = after_one + _chunks(big // 2, 4096) + 3
    for round_ in range(5):
        expect(h.update(a, rand_bytes(rng, big // 2)).ok, "shrink")
        expect(h.update(a, rand_bytes(rng, big)).ok, "grow")
        now = h.page_count()
        expect(now <= allowed, "update round %d: replaced chains must be freed and reused" % round_,
               "page count <= %d" % allowed, now)


def test_many_large_records_pack_into_pages(ctx):
    """40 records of 10 KiB occupy about 40 * ceil(10 KiB / page) pages, not much more."""
    rng = ctx.rng
    ps, n, count = 4096, 10 * 1024, 40
    db = ctx.new_db(["--page-size", str(ps)])
    h, m = Heap(db), HeapModel()
    for _ in range(count):
        data = rand_bytes(rng, n)
        m.recs[h.insert(data)] = data
    ideal = count * _chunks(n, ps)
    got = h.page_count()
    bound = int(ideal * 1.15) + 3
    expect(got <= bound, "40 records of 10 KiB: %d pages ideal (+15%% and 3 for bookkeeping)" % ideal,
           "page count <= %d" % bound, got)
    m.check_all(h, "after inserting 40 large records")
