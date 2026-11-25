"""Chapter 5: page I/O of heap commands (Performance 1, Project P.6)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes


def _build(ctx, n, size=60, ps=4096, restart=True):
    db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
    h, m = Heap(db), HeapModel()
    for _ in range(n):
        data = rand_bytes(ctx.rng, size)
        m.recs[h.insert(data)] = data
    if restart:                    # a cold start: nothing about the heap is in memory
        db.restart(["--page-size", str(ps)])
        h.warm(sorted(m.recs)[0])
    return db, h, m


def test_get_reads_one_page_and_writes_nothing(ctx):
    for n in (50, 2000):
        db, h, m = _build(ctx, n)
        for rid in ctx.rng.sample(sorted(m.recs), 20):
            r, rd, wr = h.cost(".heap get " + rid)
            expect(r.ok and rd <= 1 and wr == 0, ".heap get with %d records" % n, "reads <= 1, writes 0", (rd, wr))


def test_update_and_delete_in_place_cost_one_page(ctx):
    db, h, m = _build(ctx, 1500)
    rng = ctx.rng
    for rid in rng.sample(sorted(m.recs), 15):
        r, rd, wr = h.cost(".heap update %s %s" % (rid, rand_bytes(rng, 30).hex()))     # shorter: stays in place
        expect(r.ok and rd <= 1 and wr <= 2, ".heap update to a shorter record", "reads <= 1, writes <= 2", (rd, wr))
        del m.recs[rid]
        r, rd, wr = h.cost(".heap delete " + rid)
        expect(r.ok and rd <= 1 and wr <= 2, ".heap delete", "reads <= 1, writes <= 2", (rd, wr))


def test_insert_cost_is_constant(ctx):
    """Average I/O per insert is small and does not grow with the size of the table (free-space map)."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    h = Heap(db)
    count, avgs = 0, []
    for target in (0, 3000, 12000):             # measure 1000 inserts at three table sizes
        while count < target:
            h.insert(rand_bytes(rng, 60))
            count += 1
        expect(db.send(".stats reset").status == "OK", ".stats reset")
        for _ in range(1000):
            h.insert(rand_bytes(rng, 60))
        s = db.stats()
        avgs.append((count, s["disk_reads"] / 1000.0, s["disk_writes"] / 1000.0))
        count += 1000
    for rows, rd, wr in avgs:
        expect(rd <= 2.0 and wr <= 4.0, "average I/O per insert with %d records in the table" % rows,
               "reads <= 2, writes <= 4 per insert", "reads %.2f, writes %.2f" % (rd, wr))
    base_rd, base_wr = avgs[0][1], avgs[0][2]
    for rows, rd, wr in avgs[1:]:
        expect(rd <= base_rd * 1.3 + 0.2 and wr <= base_wr * 1.3 + 0.2,
               "insert cost must not grow with table size (%d records versus %d)" % (rows, avgs[0][0]),
               "reads <= %.2f, writes <= %.2f" % (base_rd * 1.3 + 0.2, base_wr * 1.3 + 0.2),
               "reads %.2f, writes %.2f" % (rd, wr))


def test_scan_reads_each_page_about_once(ctx):
    db, h, m = _build(ctx, 3000)
    pages = h.page_count()
    r, rd, wr = h.cost(".heap scan")
    expect(r.ok and r.status == "OK 3000 rows", ".heap scan", "OK 3000 rows", r.status)
    expect(rd <= pages - 1 and wr == 0, "a scan reads every page of the file at most once and writes nothing",
           "reads <= %d, writes 0" % (pages - 1), (rd, wr))
    # with moved records the bound doubles (a scan that follows stubs reads a page per stub, at worst)
    rng = ctx.rng
    for rid in rng.sample(sorted(m.recs), 500):
        data = rand_bytes(rng, 800)
        expect(h.update(rid, data).ok, "grow %s" % rid)
        m.recs[rid] = data
    db.restart(["--page-size", "4096"])
    h.warm(sorted(m.recs)[0])
    pages = h.page_count()
    r, rd, wr = h.cost(".heap scan")
    expect(r.ok and r.status == "OK 3000 rows" and wr == 0, ".heap scan with moved records", "OK 3000 rows", r.status)
    expect(rd <= 2 * (pages - 1), "a scan with moved records reads at most twice the pages",
           "reads <= %d" % (2 * (pages - 1)), rd)


def test_failed_commands_write_nothing(ctx):
    db, h, m = _build(ctx, 200)
    cases = [(".heap get 99999:0", "name"), (".heap get %s:9999" % sorted(m.recs)[0].split(":")[0], "name"),
             (".heap delete 99999:0", "name"), (".heap update 99999:0 aa", "name"), (".heap get 1", "syntax"),
             (".heap insert zz", "syntax"), (".heap update 1:0", "syntax")]
    victim = sorted(m.recs)[0]
    h.delete(victim)
    cases += [(".heap get " + victim, "name"), (".heap delete " + victim, "name"),
              (".heap update %s ab" % victim, "name")]
    for cmd, cat in cases:
        r, rd, wr = h.cost(cmd)
        expect(r.kind == "ERR" and r.category == cat, "%s: category" % cmd, "ERR " + cat, r.status)
        expect(wr == 0 and rd <= 1, "%s: a failed command writes nothing and reads at most one page" % cmd,
               "reads <= 1, writes 0", (rd, wr))
