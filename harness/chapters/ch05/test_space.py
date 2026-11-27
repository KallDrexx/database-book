"""Chapter 5: space use of a heap file (Performance 3, Project P.4)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes

HEADER_BUDGET, ENTRY_BUDGET = 64, 8     # the overhead budget of chapter 4
SLACK = 3                               # page 0, a directory page, and one partly filled page


def _per_page(ps, size):
    return (ps - HEADER_BUDGET) // (size + ENTRY_BUDGET)


def _ideal_pages(ps, size, n):
    return -(-n // _per_page(ps, size))


def test_packing_stays_within_15_percent(ctx):
    """N records of s bytes need at most 1.15 x ideal pages (1.3 for large s; ideal from the chapter 4 budget) plus slack."""
    rng = ctx.rng
    cases = [(4096, 20), (4096, 100), (4096, 300), (4096, 1000), (1024, 50), (1024, 200), (16384, 100)]
    for ps, size in cases:
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        h, m = Heap(db), HeapModel()
        n = 40 * _per_page(ps, size)
        for _ in range(n):
            data = rand_bytes(rng, size)
            m.recs[h.insert(data)] = data
        ideal = _ideal_pages(ps, size, n)
        factor = 1.15 if size <= (ps - HEADER_BUDGET) // 8 - 8 else 1.3   # P.4 rule 1: looser when < 8 fit
        bound = int(ideal * factor) + SLACK
        got = h.page_count()
        expect(got <= bound, "%d records of %d bytes at page size %d (ideal %d data pages)" % (n, size, ps, ideal),
               "page count <= %d" % bound, got)
        m.check_scan(h, "packing case %d/%d" % (ps, size))
        db.stop()


def test_packing_with_mixed_sizes(ctx):
    """Records of random sizes between 10 and 400 bytes: at most 1.15 x the bytes they need, plus slack."""
    rng = ctx.rng
    ps = 4096
    db = ctx.new_db(["--page-size", str(ps)])
    h, m = Heap(db), HeapModel()
    total = 0
    for _ in range(3000):
        size = rng.randint(10, 400)
        data = rand_bytes(rng, size)
        m.recs[h.insert(data)] = data
        total += size + ENTRY_BUDGET
    ideal = -(-total // (ps - HEADER_BUDGET))
    bound = int(ideal * 1.15) + SLACK
    got = h.page_count()
    expect(got <= bound, "3000 records of 10 to 400 bytes (ideal %d data pages)" % ideal,
           "page count <= %d" % bound, got)


def test_deleted_space_is_reused(ctx):
    """Delete everything, insert the same again: the file does not grow (beyond slack)."""
    rng = ctx.rng
    ps = 4096
    db = ctx.new_db(["--page-size", str(ps)])
    h, m = Heap(db), HeapModel()

    def fill(n):
        for _ in range(n):
            data = rand_bytes(rng, 100)
            m.recs[h.insert(data)] = data

    fill(1500)
    first = h.page_count()
    for rid in sorted(m.recs):
        expect(h.delete(rid).ok, "delete %s" % rid)
    m.recs.clear()
    m.check_scan(h, "after deleting everything")
    fill(1500)
    second = h.page_count()
    expect(second <= first + 2, "reinserting after delete-all must reuse the pages",
           "page count <= %d" % (first + 2), second)
    # delete a random half, insert the same number: again no growth
    for rid in rng.sample(sorted(m.recs), 750):
        expect(h.delete(rid).ok, "delete %s" % rid)
        del m.recs[rid]
    fill(750)
    third = h.page_count()
    expect(third <= first + 5, "refilling a half-empty heap must reuse the holes",
           "page count <= %d" % (first + 5), third)
    m.check_all(h, "after reuse")
    db.restart()
    h.warm(sorted(m.recs)[0])
    for rid in rng.sample(sorted(m.recs), 300):       # the reuse must also work after a restart
        expect(h.delete(rid).ok, "delete %s" % rid)
        del m.recs[rid]
    fill(300)
    fourth = h.page_count()
    expect(fourth <= first + 8, "reuse after a restart", "page count <= %d" % (first + 8), fourth)
    m.check_all(h, "after restart and reuse")


def test_steady_churn_does_not_grow_the_file(ctx):
    """Replace a random record by a new one of the same size, 4000 times: space amplification stays bounded."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    h, m = Heap(db), HeapModel()
    for _ in range(800):
        data = rand_bytes(rng, 100)
        m.recs[h.insert(data)] = data
    start = h.page_count()
    for _ in range(4000):
        victim = m.pick(rng)
        expect(h.delete(victim).ok, "delete %s" % victim)
        del m.recs[victim]
        data = rand_bytes(rng, 100)
        m.recs[h.insert(data)] = data
    end = h.page_count()
    bound = int(start * 1.15) + 2
    expect(end <= bound, "4000 replace operations on 800 live records", "page count <= %d (start %d)" % (bound, start), end)
    m.check_scan(h, "after churn")
