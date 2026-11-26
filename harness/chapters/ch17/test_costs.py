"""Chapter 17, Performance and Project P.6 to P.7: the page cost of each join algorithm, measured with `.stats` after
`.pool clear` and `.stats reset`, against the formulas of the chapter (all in pages):
  M, N   pages of the outer and the inner table (measured here by a cold scan of each, as the harness never looks inside a table);
  m      rows of the outer table;
  nested   M + m * N                               (at least m * (N - pool size): each scan finds at most `pool` pages cached)
  block    M + b * N, with b = ceil(2 P / ((B - 2) * page size)) + 1 blocks, P the payload of the outer rows
  index    M + m * (h + 1) + k                     (h = height of the index, k = matching pairs)
  hash     M + N, and no temp page when the build side is at most half the budget
  spilled hash  still M + N reads; temp pages between (build pages - 2B) and 2 (Nb + No) L + 4 p L + 4
The tables use INTEGERs of at least 2^50, which any encoding (even a varint) stores in 8 bytes, so the lower bounds that
assume an encoding at least as large as the payload hold."""
import math
import os

from dbtest.heapmodel import expect

PAGE = 4096
BASE = 1 << 50
PAD = 32
ROW = 8 + 8 + PAD                     # payload of one row of o or i: id, k, pad


def pad(i):
    return "%032d" % i


def load(db, name, rows, key_of, batch=500):
    expect(db.send("CREATE TABLE %s (id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)" % name).ok, "create " + name)
    for lo in range(0, rows, batch):
        hi = min(rows, lo + batch)
        sql = "INSERT INTO %s VALUES %s" % (name, ", ".join("(%d, %d, '%s')" % (BASE + i, BASE + key_of(i), pad(i)) for i in range(lo, hi)))
        r = db.send(sql, timeout=60)
        expect(r.status == "OK %d" % (hi - lo), "bulk insert into " + name, "OK %d" % (hi - lo), r.status)


def cold(db, sql, timeout=120):
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    r = db.send(sql, timeout=timeout)
    return r, db.stats()


def warm(db):
    expect(db.send("SELECT o.id FROM o JOIN i ON o.k = i.k LIMIT 0").ok, "warm the catalog")


def pages(db, table):
    r, st = cold(db, "SELECT id FROM %s WHERE id + 0 < 0" % table)      # not a search condition: a full scan, whatever the indexes
    expect(r.status == "OK 0 rows", "baseline scan of " + table, "OK 0 rows", r.status)
    return st["disk_reads"]


def tmp_files(db):
    d = os.path.join(db.data_dir, "tmp")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


JOIN = "SELECT o.id, i.id FROM o JOIN i ON o.k = i.k"


def setup(ctx, flags, n_o=120, n_i=1600, keys_i=800, mod_o=800):
    """o: n_o rows with key (j * 7) mod mod_o; i: n_i rows with key i mod keys_i. Every key of o matches n_i / keys_i rows of i."""
    db = ctx.new_db(flags)
    load(db, "o", n_o, lambda j: j * 7 % mod_o)
    load(db, "i", n_i, lambda j: j % keys_i)
    expect(db.send(".pool flush").ok, "flush")
    db.restart(flags)
    warm(db)
    M, N = pages(db, "o"), pages(db, "i")
    return db, M, N


def block_count(payload, work_mem):
    cap = (max(3, work_mem) - 2) * PAGE
    return math.ceil(2 * payload / cap) + 1


def test_nested_loop_costs_m_times_n(ctx):
    """P.7: with `.set join nested` the inner table is scanned once per outer row: reads <= M + m N, and since the pool holds
    only 8 pages, every scan of the 25-page inner table reads at least N - 8 of them."""
    db, M, N = setup(ctx, ["--pool-size", "8"])
    m = 120
    expect(N >= 20, "the inner table must be much larger than the pool", ">= 20", N)
    expect(db.send(".set join nested").ok, "set")
    r, st = cold(db, JOIN)
    expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
    hi, lo = M + m * N, m * (N - 8)
    expect(lo <= st["disk_reads"] <= hi, "nested loop: m = %d outer rows, M = %d, N = %d" % (m, M, N), "%d..%d" % (lo, hi), st["disk_reads"])
    expect(st["disk_writes"] == 0 and st["temp_pages_written"] == 0, "a nested loop writes nothing", 0, st)


def test_block_nested_loop_divides_by_the_block(ctx):
    """P.7: reads <= M + b N with b blocks of (B - 2) pages of outer payload. With --work-mem 3 a block is one page (about 4 blocks
    for 5,760 bytes of payload); with --work-mem 10 the whole outer table is one block: the cost approaches M + N."""
    results = {}
    db, M, N = setup(ctx, ["--pool-size", "8", "--work-mem", "3"])
    for wm in (3, 10):
        db.restart(["--pool-size", "8", "--work-mem", str(wm)])
        warm(db)
        expect(db.send(".set join block").ok, "set")
        r, st = cold(db, JOIN)
        expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
        b = block_count(120 * ROW, wm)
        hi = M + b * N
        expect(M + N <= st["disk_reads"] <= hi, "block nested loop, --work-mem %d: at most %d blocks" % (wm, b), "%d..%d" % (M + N, hi), st["disk_reads"])
        expect(st["disk_writes"] == 0 and st["temp_pages_written"] == 0, "no temp page", 0, st)
        results[wm] = st["disk_reads"]
        if wm == 10:
            expect(st["disk_reads"] <= M + 2 * N, "the outer table fits one block of 8 pages", "<= %d" % (M + 2 * N), st["disk_reads"])
    expect(results[10] < results[3], "a bigger budget means fewer blocks and fewer reads", "less than %d" % results[3], results[10])
    m = 120
    expect(results[3] * 5 < m * N, "block nested loop is far below the nested loop's m N = %d" % (m * N), "< %d" % (m * N // 5), results[3])


def test_index_nested_loop_probes_per_outer_row(ctx):
    """P.7: with an index on the inner join column, reads <= M + m (h + 1) + k: one descent, at most one more leaf, and one
    heap fetch per match, for each outer row. That is far below the nested loop and independent of the size of the inner table
    (a table four times larger changes the bound only through h). LIMIT stops the outer scan: three rows cost a handful of pages."""
    db, M, N = setup(ctx, ["--pool-size", "8"])
    expect(db.send("CREATE INDEX i_k ON i (k)").ok, "create index")
    expect(db.send(".set join index").ok, "set")
    h = int(dict(c[0].split("=") for c in db.send(".index stats i_k").cells())["height"])
    m, k = 120, 240
    r, st = cold(db, JOIN)
    expect(r.status == "OK %d rows" % k, "answer", "OK %d rows" % k, r.status)
    hi = M + m * (h + 1) + k
    expect(st["disk_reads"] <= hi, "index nested loop: m = %d, h = %d, k = %d" % (m, h, k), "<= %d" % hi, st["disk_reads"])
    expect(st["disk_reads"] * 3 < m * N, "far below the nested loop (m N = %d)" % (m * N), "< %d" % (m * N // 3), st["disk_reads"])
    expect(st["temp_pages_written"] == 0 and st["disk_writes"] == 0, "nothing written", 0, st)
    r, st = cold(db, JOIN + " LIMIT 3")
    expect(r.status == "OK 3 rows", "LIMIT 3", "OK 3 rows", r.status)
    bound = 10 + 3 * (h + 2) + 3
    expect(st["disk_reads"] <= bound, "LIMIT 3 stops the outer scan and the probes after the third match", "<= %d" % bound, st["disk_reads"])
    # no index on the join columns of o: the same query with the roles swapped has nothing to probe; the answer must still be right
    r, st = cold(db, "SELECT o.id, i.id FROM i JOIN o ON o.k = i.k")
    expect(r.status == "OK %d rows" % k, "a step without a usable index falls back to another algorithm", "OK %d rows" % k, r.status)
    b = block_count(1600 * ROW, 64)
    expect(st["disk_reads"] <= N + b * M, "and costs no more than a block nested loop", "<= %d" % (N + b * M), st["disk_reads"])


def test_hash_join_reads_each_table_once(ctx):
    """P.7: when the build side fits the budget the join reads M + N pages and writes no temp page, whatever m and N are; LIMIT
    cannot save the build (the whole inner table is read) but stops the probe."""
    db, M, N = setup(ctx, [])
    expect(db.send(".set join hash").ok, "set")
    r, st = cold(db, JOIN)
    expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
    expect(0.9 * (M + N) <= st["disk_reads"] <= M + N, "hash join: M = %d, N = %d" % (M, N), "%d..%d" % (0.9 * (M + N), M + N), st["disk_reads"])
    expect(st["temp_pages_written"] == 0 and st["disk_writes"] == 0, "1600 rows of 48 bytes fit the 256 KiB budget", 0, st)
    r, st = cold(db, JOIN + " LIMIT 1")
    expect(r.status == "OK 1 rows", "LIMIT 1", "OK 1 rows", r.status)
    expect(N <= st["disk_reads"] <= N + 6, "the hash table is built from the whole inner table, then the probe stops at once", "%d..%d" % (N, N + 6), st["disk_reads"])
    # the answer to a join that matches nothing still costs the build: an empty outer table
    expect(db.send("CREATE TABLE e (id INTEGER PRIMARY KEY, k INTEGER)").ok, "create e")
    r, st = cold(db, "SELECT e.id FROM e JOIN i ON e.k = i.k")
    expect(r.status == "OK 0 rows", "empty outer", "OK 0 rows", r.status)
    expect(st["disk_reads"] <= N + 6, "an empty outer table reads at most the inner table", "<= %d" % (N + 6), st["disk_reads"])


def test_hash_join_spills_by_partitioning(ctx):
    """P.6 and P.7: --work-mem 8 against a build side of 35 pages of payload (and an outer side of 7). Each table is still read
    once (partitions go to temp files, which are not table reads); the temp pages written are at least what exceeds twice the
    budget and at most 2 (Nb + No) L + 4 p L + 4 with p = B - 2 = 6 partitions and L = 1 level. The same statement as a
    block nested loop writes no temp page, and DATA_DIR/tmp is empty afterwards."""
    flags = ["--work-mem", "8", "--pool-size", "16"]
    n_i, n_o = 3000, 600
    db, M, N = setup(ctx, flags, n_o=n_o, n_i=n_i, keys_i=1500, mod_o=1500)
    nb = math.ceil(n_i * ROW / PAGE)
    no = math.ceil(n_o * ROW / PAGE)
    p, B = 6, 8
    L = max(1, math.ceil(math.log(nb / B) / math.log(p) - 1e-9))
    expect(db.send(".set join hash").ok, "set")
    r, st = cold(db, JOIN)
    want = n_o * 2                                   # every o key in 0..1499 (7 j mod 1500) matches two rows of i
    expect(r.status == "OK %d rows" % want, "answer", "OK %d rows" % want, r.status)
    expect(st["disk_reads"] <= M + N, "each table is read once even when the join spills", "<= %d" % (M + N), st["disk_reads"])
    lo, hi = nb - 2 * B, 2 * (nb + no) * L + 4 * p * L + 4
    expect(lo <= st["temp_pages_written"] <= hi, "temp pages of a hash join with a build side of %d pages and a budget of %d" % (nb, B),
           "%d..%d" % (lo, hi), st["temp_pages_written"])
    expect(st["disk_writes"] == 0 and st["dirty_writes"] == 0, "temp pages are not data-file writes", 0, st)
    expect(tmp_files(db) == [], "temp files are deleted when the statement ends", [], tmp_files(db))
    r, st = cold(db, JOIN + " LIMIT 3")
    expect(r.status == "OK 3 rows" and tmp_files(db) == [], "a LIMIT that stops a spilled join early still removes its temp files", [], tmp_files(db))
    expect(db.send(".set join block").ok, "set")
    r, st = cold(db, JOIN)
    expect(r.status == "OK %d rows" % want and st["temp_pages_written"] == 0, "a block nested loop writes no temp page", 0, st["temp_pages_written"])


def test_auto_never_costs_more_than_the_block_join(ctx):
    """P.5.5: whatever `auto` chooses for an equality join, its reads stay within the block nested loop's bound for the same
    budget; for a join with no equality at all it must still answer correctly."""
    db, M, N = setup(ctx, ["--pool-size", "8", "--work-mem", "3"])
    expect(db.send(".set join auto").ok, "set")
    r, st = cold(db, JOIN)
    expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
    hi = M + block_count(120 * ROW, 3) * N
    expect(st["disk_reads"] <= hi, "auto on an equality join", "<= %d" % hi, st["disk_reads"])
    r, st = cold(db, "SELECT o.id, i.id FROM o JOIN i ON o.k < i.k AND i.id < %d AND o.id < %d" % (BASE + 3, BASE + 2))
    expect(r.ok, "a join with no equality conjunct", "OK", r.text())


def test_a_where_equality_between_tables_is_a_join_key(ctx):
    """P.3.2: in `FROM o, i WHERE o.k = i.k` the WHERE conjunct is the key of the step that joins i, so a hash join reads each
    table once and an index join probes; a product followed by a filter would cost a block nested loop's several scans of i
    (--work-mem 3 makes a block one page, so that would be about 4 scans)."""
    db, M, N = setup(ctx, ["--pool-size", "8", "--work-mem", "3"])
    expect(db.send(".set join hash").ok, "set")
    r, st = cold(db, "SELECT o.id, i.id FROM o, i WHERE o.k = i.k AND i.pad <> 'x'")
    expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
    expect(st["disk_reads"] <= M + N, "comma join under hash: the equality in WHERE is the key", "<= %d" % (M + N), st["disk_reads"])
    expect(db.send("CREATE INDEX i_k ON i (k)").ok, "create index")
    expect(db.send(".set join index").ok, "set")
    r, st = cold(db, "SELECT o.id, i.id FROM o, i WHERE o.k = i.k")
    expect(r.status == "OK 240 rows", "answer", "OK 240 rows", r.status)
    h = int(dict(c[0].split("=") for c in db.send(".index stats i_k").cells())["height"])
    hi = M + 120 * (h + 1) + 240
    expect(st["disk_reads"] <= hi, "comma join under index", "<= %d" % hi, st["disk_reads"])
