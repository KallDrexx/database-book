"""Chapter 11: I/O and space costs of hash tables and hash indexes (Performance, Project P.5)."""
from dbtest import hashmodel as H
from dbtest.btreemodel import Tree
from dbtest.heapmodel import expect
from dbtest.indexmodel import Ix, RID


def _cold(db, cmd):
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").status == "OK", ".stats reset")
    r = db.send(cmd)
    s = db.stats()
    return r, s["disk_reads"], s["disk_writes"], s.get("heap_reads")


def test_a_cold_get_reads_two_pages_where_a_btree_reads_its_height(ctx):
    """100,000 keys at page size 4096: .hash get <= 2 reads (directory page + bucket), absent keys too; a B+tree needs >= 3."""
    ps, n = 4096, 100_000
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    keys = list(range(n))
    ctx.rng.shuffle(keys)
    h.bulk_insert(m, [(k, k + 1) for k in keys])
    t = Tree(db, "b", "INTEGER").create()
    t.bulkload(0, n)
    db.restart(flags)
    h.warm()
    t.warm()
    st = h.check_stats(m, ps, "100,000 keys", expect_overflow_free=True)
    height = t.stats()["height"]
    expect(height >= 3, "100,000 keys need a B+tree of at least three levels at this page size", ">= 3", height)
    worst = tot = 0
    probes = ctx.rng.sample(range(n), 150) + [n, n + 7, -1, 10**12, -10**12] * 4
    for k in probes:
        r, reads, writes, _hr = _cold(db, h.cmd_get(k))
        expect(r.ok and writes == 0, ".hash get must succeed and write nothing", "OK, 0 writes", "%s, %d writes" % (r.status, writes))
        expect((k in m.d) == (r.status == "OK 1 rows"), ".hash get %d" % k, "present" if k in m.d else "absent", r.status)
        worst, tot = max(worst, reads), tot + reads
    expect(worst <= 2, "a cold hash lookup reads at most the directory page and one bucket", "<= 2 reads", worst)
    expect(tot / len(probes) >= 1, "a cold lookup must go through the buffer pool and read pages", ">= 1 read on average", tot / len(probes))
    for k in ctx.rng.sample(range(n), 30):
        r, reads, _w, _hr = _cold(db, t.cmd_get(k))
        expect(r.ok and reads >= height - 1, ".btree get on the same keys reads about `height` pages (%d)" % height,
               ">= %d" % (height - 1), reads)
        expect(reads > worst, "the hash index beats the B+tree on point lookups",
               "btree reads > hash reads", "%d vs %d" % (reads, worst))
    expect(st["global_depth"] <= H.MAX_DEPTH, "global depth", "<= %d" % H.MAX_DEPTH, st["global_depth"])


def test_buckets_and_depth_follow_the_formulas_as_the_table_grows(ctx):
    """Page size 1024, 500 to 16,000 keys in doubling steps: buckets within [N (k + 8) / P, 2N/c + 1], depth grows about one per doubling."""
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    keys = list(range(100_000, 100_000 + 16_000))
    ctx.rng.shuffle(keys)
    done, depths, buckets = 0, [], []
    for n in (500, 1000, 2000, 4000, 8000, 16000):
        h.bulk_insert(m, [(k, k) for k in keys[done:n]])
        done = n
        st = h.check_stats(m, ps, "%d keys" % n, expect_overflow_free=(n <= 8000))
        depths.append(st["global_depth"])
        buckets.append(st["buckets"])
        h.verify_gets(m, ctx.rng.sample(keys[:n], 100), "%d keys" % n)
    expect(all(0 <= b - a <= 2 for a, b in zip(depths, depths[1:])), "doubling the entries adds at most two to the global depth",
           "steps of 0..2", depths)
    expect(3 <= depths[-1] - depths[0] <= 6, "32 times the entries: the depth grows by about log2(32) = 5", "3 .. 6", depths)
    expect(all(b2 >= b1 for b1, b2 in zip(buckets, buckets[1:])), "the bucket count never shrinks as keys are added", "non-decreasing", buckets)
    # deleting does not merge buckets or shrink the directory (Project P.3.5)
    before = h.stats()
    h.bulk_delete(m, keys[:15_000])
    after = h.stats()
    expect(after["entries"] == 1000 and after["buckets"] == before["buckets"] and after["global_depth"] == before["global_depth"]
           and after["splits"] == before["splits"], "deleting keys leaves buckets, splits and depth unchanged",
           "entries=1000, same buckets/splits/depth", "%s -> %s" % (before, after))


def test_an_insert_costs_a_directory_read_and_a_bucket_read(ctx):
    """P.5: cold inserts average <= 2.5 reads and <= 2 page writes (after .pool flush); a refused duplicate reads <= 2 and writes 0."""
    ps, n = 4096, 30_000
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    keys = list(range(n + 400))
    ctx.rng.shuffle(keys)
    h.bulk_insert(m, [(k, k) for k in keys[:n]])
    db.restart(flags)
    h.warm()
    reads_total = writes_total = worst = 0
    for k in keys[n:n + 300]:
        r, reads, _w, _h = _cold(db, h.cmd_insert(k, 5))
        expect(r.status == "OK", "insert of a new key", "OK", r.text())
        m.insert(k, 5)
        expect(db.send(".stats reset").ok, ".stats reset")
        expect(db.send(".pool flush").ok, ".pool flush")
        writes = db.stats()["disk_writes"]
        reads_total, writes_total, worst = reads_total + reads, writes_total + writes, max(worst, reads)
    expect(reads_total / 300 <= 2.5, "average cold insert reads: the directory page and the bucket, plus the rare split",
           "<= 2.5", reads_total / 300)
    expect(writes_total / 300 <= 2.0, "average pages written per insert (after a flush): the bucket, plus the rare split",
           "<= 2.0", writes_total / 300)
    for k in ctx.rng.sample(keys[:n], 30):
        r, reads, writes, _hr = _cold(db, h.cmd_insert(k, 1))
        expect(r.kind == "ERR" and r.category == "constraint" and reads <= 2 and writes == 0,
               "a refused duplicate reads at most the directory page and the bucket and writes nothing",
               "ERR constraint, <= 2 reads, 0 writes", "%s, %d reads, %d writes" % (r.status, reads, writes))
    h.check_stats(m, ps, "after the inserts", expect_overflow_free=True)


def test_refused_commands_read_and_write_nothing(ctx):
    """P.5: syntax, name, type and capacity errors cost 0 reads and 0 writes (once the registry is warm)."""
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    h, m = H.Hash(db, "h", "INTEGER").create(), H.new_model()
    h.bulk_insert(m, [(k, k) for k in range(500)])
    expect(db.send(".hash create tx TEXT").ok, ".hash create")
    h.warm()
    big = "'" + "c" * 400 + "'"
    for cmd, cat in ((".hash", "syntax"), (".hash get", "syntax"), (".hash insert h 1", "syntax"), (".hash insert h foo 1", "syntax"),
                     (".hash create 1x INTEGER", "syntax"), (".hash get nope 1", "name"), (".hash insert nope 1 1", "name"),
                     (".hash get h 'text'", "type"), (".hash insert h 1 'x'", "type"), (".hash delete h NULL", "type"),
                     (".hash create x BLOB", "type"), (".hash create h INTEGER", "name"),
                     (".hash insert tx %s 1" % big, "capacity")):
        r, reads, writes, _hr = _cold(db, cmd)
        expect(r.kind == "ERR" and r.category == cat and reads == 0 and writes == 0,
               "%s: ERR %s with no page read or written" % (cmd[:40], cat), "ERR %s, 0 reads, 0 writes" % cat,
               "%s, %d reads, %d writes" % (r.status, reads, writes))
    r, reads, writes, _hr = _cold(db, ".hash insert h 3 9")
    expect(r.category == "constraint" and reads <= 2 and writes == 0, "duplicate key: <= 2 reads, 0 writes", "<= 2, 0", "%d, %d" % (reads, writes))
    h.check_stats(m, ps, "after the refusals")


def _table(ctx, ps, n, groups, flags=()):
    db = ctx.new_db(["--page-size", str(ps)] + list(flags))
    ix = Ix(db)
    expect(db.send(".table create big id:INTEGER:pk grp:INTEGER pad:INTEGER").ok, ".table create")
    rows = [(i, i % groups, i * 7) for i in range(n)]
    ctx.rng.shuffle(rows)
    for i in range(0, n, 500):
        for r in db.send_pipelined([".insert big %d %d %d" % row for row in rows[i:i + 500]]):
            expect(r.kind == "OK" and RID.match(r.detail), ".insert should answer OK <page>:<slot>", "OK <rid>", r.text())
    return db, ix


def test_a_hash_index_lookup_costs_two_reads_plus_the_row(ctx):
    """P.5: a unique hash index lookup averages <= 3 reads (directory, bucket, row) and 1 heap_read; absent keys <= 2; covering <= 2."""
    ps, n, groups = 4096, 30_000, 1500
    db, ix = _table(ctx, ps, n, groups)
    ix.create("h_id", "big", ["id"], unique=True, hash=True, timeout=60)
    ix.create("b_id", "big", ["pad", "grp"], unique=True)          # a B+tree index for comparison
    ix.create("h_grp", "big", ["grp"], hash=True, timeout=60)
    ix.create("h_all", "big", ["id", "grp", "pad"], hash=True, timeout=60)
    db.restart(["--page-size", str(ps)])
    for name in ("h_id", "h_grp", "h_all", "b_id"):
        ix.stats(name)
    ix.warm("big", "h_id")
    ix.warm("big", "h_grp")
    ix.warm("big", "h_all")
    total = 0
    for _ in range(300):
        i = ctx.rng.randrange(n)
        r, reads, writes, heap_reads = _cold(db, ".lookup big h_id %d" % i)
        rows = ix.parse_lookup(r)
        expect(len(rows) == 1 and rows[0][1] == [str(i), str(i % groups), str(i * 7)], "hash lookup of %d" % i, "one row", rows)
        expect(writes == 0 and heap_reads == 1, "a lookup writes nothing and fetches one row", "0 writes, 1 heap_read",
               "%d writes, %d heap_reads" % (writes, heap_reads))
        total += reads
    expect(total / 300 <= 3.0, "average cold lookup through a unique hash index: directory page, bucket, row", "<= 3", total / 300)
    btree_total = 0
    for _ in range(100):
        i = ctx.rng.randrange(n)
        _r, reads, _w, _hr = _cold(db, ".lookup big b_id %d %d" % (i * 7, i % groups))
        btree_total += reads
    expect(btree_total / 100 > total / 300, "the B+tree index costs more reads per equality lookup than the hash index",
           "> %.2f" % (total / 300), btree_total / 100)
    for _ in range(30):
        r, reads, _w, heap_reads = _cold(db, ".lookup big h_id %d" % (n + ctx.rng.randrange(10**6)))
        expect(r.status == "OK 0 rows" and reads <= 2 and heap_reads == 0, "an absent key: <= 2 reads, no heap fetch",
               "OK 0 rows, <= 2 reads, 0 heap_reads", "%s, %d reads, %d heap_reads" % (r.status, reads, heap_reads))
    for _ in range(30):
        i = ctx.rng.randrange(n)
        r, reads, _w, heap_reads = _cold(db, ".lookup big h_all %d %d %d" % (i, i % groups, i * 7))
        expect(len(ix.parse_lookup(r)) == 1 and reads <= 2 and heap_reads == 0,
               "a covering hash index answers from the index: <= 2 reads, heap_reads 0", "1 row, <= 2 reads, 0 heap_reads",
               "%s, %d reads, %d heap_reads" % (r.status, reads, heap_reads))
    st = ix.stats("h_grp")
    expect(st["overflow_pages"] == 0, "1500 groups of 20 equal keys fit in buckets without chaining", 0, st["overflow_pages"])
    m = n // groups
    for _ in range(40):
        g = ctx.rng.randrange(groups)
        r, reads, _w, heap_reads = _cold(db, ".lookup big h_grp %d" % g)
        expect(len(ix.parse_lookup(r)) == m and heap_reads == m, "a lookup of %d matches" % m, m, r.status)
        expect(reads <= 2 + m, "%d matches, no overflow chain: at most 2 + m reads" % m, "<= %d" % (2 + m), reads)


def test_dropping_hash_indexes_and_tables_returns_every_page(ctx):
    """P.3.7: repeated create/fill/drop cycles (directory, buckets and overflow pages) stop growing the file; failed builds leak nothing."""
    ps = 1024
    db = ctx.new_db(["--page-size", str(ps)])
    ix = Ix(db)

    def pages():
        r = db.send(".page count")
        expect(r.ok, ".page count")
        return int(r.rows[0][2:]) if r.rows else int(r.detail)

    expect(db.send(".table create keep id:INTEGER g:INTEGER s:TEXT").ok, ".table create keep")
    rows = [(i, i % 3, "s%d" % i) for i in range(6000)]
    for i in range(0, len(rows), 500):
        db.send_pipelined([".insert keep %d %d '%s'" % r for r in rows[i:i + 500]])
    counts = []
    for cycle in range(4):
        ix.create("hi", "keep", ["id"], hash=True, timeout=60)        # a deep directory (several directory pages)
        ix.create("hg", "keep", ["g"], hash=True, timeout=60)         # three huge overflow chains
        ix.drop("hi")
        ix.drop("hg")
        counts.append(pages())
    expect(counts[3] <= counts[1] + 2, "create/drop of hash indexes must return every page: .page count after cycles 2 and 4",
           "<= %d" % (counts[1] + 2), counts)
    counts = []
    for cycle in range(4):
        expect(db.send(".table create tmp id:INTEGER g:INTEGER").ok, ".table create tmp")
        db.send_pipelined([".insert tmp %d %d" % (i, i % 5) for i in range(1500)])
        ix.create("ht", "tmp", ["id"], hash=True, timeout=60)
        ix.create("hu", "tmp", ["g"], hash=True, timeout=60)
        expect(db.send(".table drop tmp").ok, ".table drop tmp")
        counts.append(pages())
    expect(counts[3] <= counts[1] + 4, "a table drop returns its hash indexes' pages", "<= %d" % (counts[1] + 4), counts)
    before = pages()
    for _ in range(10):
        r = db.send(".index create hbad keep g unique hash", timeout=60)
        expect(r.kind == "ERR" and r.category == "constraint", "building a unique hash index over duplicates", "ERR constraint", r.status)
    expect(pages() <= before + 4, "ten failed builds leak at most 4 pages", "<= %d" % (before + 4), pages())
