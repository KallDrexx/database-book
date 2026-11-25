"""Chapter 10: I/O and space costs of indexes (Performance, Project P.5)."""
import math

from dbtest.btreemodel import height_bound, leaf_capacity
from dbtest.heapmodel import expect
from dbtest.indexmodel import Ix, RID, RID_BUDGET

INT_KEY = 9 + RID_BUDGET          # `k` of an index on one INTEGER column: 9 key bytes plus the RID budget


def _load(db, name, rows, batch=500):
    """Insert rows with pipelined `.insert` commands; return the RIDs in order."""
    rids = []
    for i in range(0, len(rows), batch):
        lines = [".insert %s %s" % (name, " ".join(r)) for r in rows[i:i + batch]]
        for r in db.send_pipelined(lines):
            expect(r.kind == "OK" and RID.match(r.detail), ".insert should answer OK <page>:<slot>", "OK <rid>", r.text())
            rids.append(r.detail)
    return rids


def _cold(ix, cmd):
    expect(ix.db.send(".pool clear").ok, ".pool clear")
    return ix.cost(cmd)


def lookup_bound(height, m, page_size, k):
    """P.5: height + 1 + ceil(m / floor(c/2)) + m, with c = floor((P - 32) / (k + 16))."""
    half = max(1, leaf_capacity(page_size, k) // 2)
    return height + 1 + -(-m // half) + m


def _big_table(ctx, page_size, n, groups, indexes_first=True):
    """big(id pk, grp, pad): grp = id % groups, so a lookup of one grp matches n/groups rows."""
    db = ctx.new_db(["--page-size", str(page_size)])
    ix = Ix(db)
    expect(db.send(".table create big id:INTEGER:pk grp:INTEGER pad:INTEGER").ok, ".table create")
    rows = [(str(i), str(i % groups), str(i * 7)) for i in range(n)]
    if indexes_first:
        ix.create("by_grp", "big", ["grp"])
    _load(db, "big", ctx.rng.sample(rows, len(rows)))
    if not indexes_first:
        ix.create("by_grp", "big", ["grp"])
    ix.create("cover", "big", ["pad", "grp", "id"])
    return db, ix


def test_a_cold_lookup_costs_height_plus_matches(ctx):
    """P.5 rows 1, 2 and 4: reads <= height + 1 + ceil(m / floor(c/2)) + m, and the primary-key lookup averages about height + 1."""
    ps, n, groups = 1024, 30_000, 300
    db, ix = _big_table(ctx, ps, n, groups)
    db.restart(["--page-size", str(ps)])
    ix.warm("big", "big_pk")
    ix.warm("big", "by_grp")
    for index, k in (("big_pk", INT_KEY), ("by_grp", INT_KEY)):
        h = ix.stats(index)["height"]
        expect(h >= 3, "the %s index should be at least three levels deep at this size (height %d)" % (index, h),
               ">= 3", h)
    h_pk, h_grp = ix.stats("big_pk")["height"], ix.stats("by_grp")["height"]
    total = 0
    for _ in range(300):
        i = ctx.rng.randrange(n)
        r, reads, writes, heap_reads = _cold(ix, ".lookup big big_pk %d" % i)
        rows = ix.parse_lookup(r)
        expect(len(rows) == 1 and rows[0][1] == [str(i), str(i % groups), str(i * 7)], "primary key lookup of %d" % i,
               "one row", rows)
        bound = lookup_bound(h_pk, 1, ps, INT_KEY)
        expect(reads <= bound, "cold primary-key lookup, height %d" % h_pk, "<= %d reads" % bound, reads)
        expect(writes == 0, "a lookup writes nothing", 0, writes)
        expect(heap_reads == 1, "one heap fetch for one matching row", 1, heap_reads)
        total += reads
    expect(total / 300 <= h_pk + 2, "average cold primary-key lookup: about height + 1 (the heap fetch)",
           "<= %d" % (h_pk + 2), total / 300)
    m = n // groups
    for _ in range(40):
        g = ctx.rng.randrange(groups)
        r, reads, writes, heap_reads = _cold(ix, ".lookup big by_grp %d" % g)
        rows = ix.parse_lookup(r)
        expect(len(rows) == m, "by_grp lookup returns every match", m, len(rows))
        bound = lookup_bound(h_grp, m, ps, INT_KEY)
        expect(reads <= bound, "cold lookup of %d matches, height %d" % (m, h_grp), "<= %d reads" % bound, reads)
        expect(heap_reads == m, "one heap fetch per match", m, heap_reads)
    for _ in range(20):
        r, reads, _w, heap_reads = _cold(ix, ".lookup big by_grp %d" % (groups + ctx.rng.randrange(1000)))
        expect(r.status == "OK 0 rows" and heap_reads == 0 and reads <= h_grp + 1,
               "an absent key costs at most a descent plus one leaf and no heap fetch",
               "OK 0 rows, <= %d reads, 0 heap_reads" % (h_grp + 1), "%s, %d reads, %d heap_reads" % (r.status, reads, heap_reads))


def test_covering_lookups_do_not_touch_the_heap(ctx):
    """P.5 row 3: an index that holds every column answers alone (heap_reads=0); another index on the same table fetches."""
    ps, n, groups = 1024, 12_000, 120
    db, ix = _big_table(ctx, ps, n, groups, indexes_first=False)
    h = ix.stats("cover")["height"]
    ix.warm("big", "cover")
    for _ in range(30):
        i = ctx.rng.randrange(n)
        r, reads, _w, heap_reads = _cold(ix, ".lookup big cover %d" % (i * 7))
        rows = ix.parse_lookup(r)
        expect(rows and rows[0][1] == [str(i), str(i % groups), str(i * 7)],
               "a covering lookup prints the whole row in table column order", [str(i), str(i % groups), str(i * 7)], rows)
        expect(heap_reads == 0, "covering lookup: heap_reads must stay 0", 0, heap_reads)
        bound = lookup_bound(h, 1, ps, 3 * 9 + RID_BUDGET) - 1
        expect(reads <= bound, "a covering lookup reads index pages only, height %d" % h, "<= %d" % bound, reads)
    r, reads, _w, heap_reads = _cold(ix, ".lookup big cover %d %d" % (7 * 5, 5 % groups))
    expect(len(ix.parse_lookup(r)) == 1 and heap_reads == 0, "a two-column prefix of the covering index", "1 row, 0 heap_reads",
           "%s, %d heap_reads" % (r.status, heap_reads))
    r, _rd, _w, heap_reads = _cold(ix, ".lookup big by_grp 7")
    m = len(ix.parse_lookup(r))
    expect(m == n // groups and heap_reads == m, "a non-covering lookup counts one heap fetch per match", m, heap_reads)
    expect(db.send(".stats reset").ok and db.stats()["heap_reads"] == 0, ".stats reset zeroes heap_reads")


def test_a_hundred_thousand_rows_and_the_height_bound(ctx):
    """AGENTS ch 10: a lookup on a 100k-row table costs at most height + matches (+ the slack of P.5 row 5); heights obey the bound."""
    ps, n = 4096, 100_000
    db = ctx.new_db(["--page-size", str(ps)])
    ix = Ix(db)
    expect(db.send(".table create big id:INTEGER:pk grp:INTEGER").ok, ".table create")
    _load(db, "big", [(str(i), str(i % 1000)) for i in ctx.rng.sample(range(n), n)], batch=1000)
    ix.create("by_grp", "big", ["grp"], timeout=120)     # a build over 100k rows takes a while
    for index in ("big_pk", "by_grp"):
        st = ix.stats(index)
        bound = height_bound(ps, INT_KEY, n)
        expect(st["entries"] == n, "%s holds one entry per row" % index, n, st["entries"])
        expect(st["height"] <= bound, "height of %s at %d entries" % (index, n), "<= %d" % bound, st["height"])
        leaves_max = -(-n // (leaf_capacity(ps, INT_KEY) // 2))
        expect(st["leaves"] <= leaves_max, "leaves of %s: every non-root leaf at least half full" % index,
               "<= %d" % leaves_max, st["leaves"])
    db.restart(["--page-size", str(ps)])
    ix.warm("big", "big_pk")
    h = ix.stats("big_pk")["height"]
    table_pages = int(db.send(".page count").detail)
    for _ in range(100):
        i = ctx.rng.randrange(n)
        r, reads, _w, _h = _cold(ix, ".lookup big big_pk %d" % i)
        expect(len(ix.parse_lookup(r)) == 1, "lookup of %d" % i)
        expect(reads <= h + 3, "a unique lookup in a 100k-row table", "<= height + 3 = %d" % (h + 3), reads)
        expect(reads * 100 < table_pages, "a lookup reads under 1%% of the file's pages (%d)" % table_pages, "< %d" % (table_pages // 100), reads)


def test_inserts_pay_for_each_index(ctx):
    """P.5 rows 6 and 7: a cold insert reads <= 2 + sum(height_i + 1); each index adds about one leaf write per insert."""
    ps = 1024
    per_writes = {}
    for count in (0, 1, 3):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        ix = Ix(db)
        expect(db.send(".table create w a:INTEGER b:INTEGER c:INTEGER").ok, ".table create")
        names = ["i1", "i2", "i3"][:count]
        for nm, col in zip(names, "abc"):
            ix.create(nm, "w", [col])
        _load(db, "w", [(str(ctx.rng.randrange(10**6)), str(ctx.rng.randrange(10**6)), str(ctx.rng.randrange(10**6)))
                        for _ in range(4000)])
        db.restart(["--page-size", str(ps)])
        for nm in names:
            ix.warm("w", nm)
        db.send(".scan w")
        heights = [ix.stats(nm)["height"] for nm in names]
        reads_total = writes_total = 0
        trials = 200
        for _ in range(trials):
            expect(db.send(".pool clear").ok and db.send(".stats reset").ok, "reset")
            r = db.send(".insert w %d %d %d" % tuple(ctx.rng.randrange(10**6) for _ in range(3)))
            expect(r.kind == "OK", ".insert", "OK", r.text())
            s = db.stats()
            reads_total += s["disk_reads"]
            expect(db.send(".pool flush").ok, ".pool flush")
            writes_total += db.stats()["disk_writes"]
        bound = 2 + sum(h + 1 for h in heights)
        expect(reads_total / trials <= bound, "average cold insert reads with %d indexes (heights %s)" % (count, heights),
               "<= %d" % bound, reads_total / trials)
        per_writes[count] = writes_total / trials
        wbound = 2 + 1.5 * count
        expect(per_writes[count] <= wbound, "average pages written per insert + flush with %d indexes" % count,
               "<= %.2f" % wbound, per_writes[count])
    expect(per_writes[3] > per_writes[1] > per_writes[0], "every index adds writes per insert (write amplification)",
           "writes(0) < writes(1) < writes(3)", per_writes)


def test_refused_and_failing_commands_write_nothing(ctx):
    """P.5 rows 8 and 9: errors cost no writes; lookup errors cost no reads either."""
    ps = 1024
    db, ix = _big_table(ctx, ps, 2000, 20)
    db.restart(["--page-size", str(ps)])
    ix.warm("big", "big_pk")
    for cmd in (".lookup nosuch by_grp 1", ".lookup big nosuch 1", ".lookup big by_grp 'x'", ".lookup big by_grp 1 2",
                ".lookup big by_grp", ".index create i2 nosuch a", ".index create i2 big nosuch", ".index drop nosuch",
                ".delete big 99999:0", ".update big 99999:0 1 1 1"):
        r, reads, writes, _h = _cold(ix, cmd)
        expect(r.kind == "ERR" and reads == 0 and writes == 0, "%s must be refused for free" % cmd,
               "ERR, 0 reads, 0 writes", "%s, %d reads, %d writes" % (r.status, reads, writes))
    h = ix.stats("big_pk")["height"]
    h2 = ix.stats("by_grp")["height"]
    r, reads, writes, _h = _cold(ix, ".insert big 5 5 5")        # primary key 5 exists
    expect(r.kind == "ERR" and r.category == "constraint", "duplicate key", "ERR constraint", r.status)
    expect(reads <= 2 + (h + 1) + (h2 + 1) + 4 and writes == 0, "a refused insert costs only the checks and writes nothing",
           "reads <= %d, 0 writes" % (2 + h + 1 + h2 + 1 + 4), "%d reads, %d writes" % (reads, writes))


def test_dropping_indexes_and_tables_returns_their_pages(ctx):
    """Create/fill/drop cycles: the file stops growing; a failed unique build leaves nothing behind."""
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    ix = Ix(db)
    counts = []
    for rnd in range(8):
        expect(db.send(".table create c%d a:INTEGER:pk b:INTEGER s:TEXT" % (rnd % 2)).ok, ".table create")
        name = "c%d" % (rnd % 2)
        _load(db, name, [(str(i), str(i % 50), "'%s'" % ("z" * (i % 40))) for i in range(600)])
        ix.create("ib%d" % (rnd % 2), name, ["b"])
        ix.create("is%d" % (rnd % 2), name, ["s", "b"])
        if rnd % 2:
            ix.drop("ib%d" % (rnd % 2))
        expect(db.send(".table drop " + name).ok, ".table drop")
        counts.append(int(db.send(".page count").detail))
    expect(max(counts[2:]) <= counts[1] + 4, "the page count must stop growing across table cycles",
           "<= %d" % (counts[1] + 4), counts)
    # index cycles on one table
    expect(db.send(".table create t a:INTEGER b:INTEGER").ok, ".table create")
    _load(db, "t", [(str(i), str(i % 7)) for i in range(2000)])
    sizes = []
    for _ in range(8):
        ix.create("x", "t", ["a", "b"])
        ix.create("y", "t", ["b"])
        ix.drop("x")
        ix.drop("y")
        sizes.append(int(db.send(".page count").detail))
    expect(max(sizes[2:]) <= sizes[1] + 2, "create/drop of indexes: the page count must stop growing",
           "<= %d" % (sizes[1] + 2), sizes)
    # a failed unique build repeated: no pages are lost
    for _ in range(10):
        r = db.send(".index create bad t b unique")
        expect(r.kind == "ERR" and r.category == "constraint", "unique build over duplicates", "ERR constraint", r.status)
    expect(int(db.send(".page count").detail) <= sizes[-1] + 4, "failed builds must not leak pages",
           "<= %d" % (sizes[-1] + 4), db.send(".page count").detail)
