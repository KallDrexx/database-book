"""Chapter 17 semantics that scripts cannot express: joins larger than the budget (many to many, one key for every row, rows
bigger than the whole budget), temp files that must not outlive a statement, errors after a spill, a three-way join that
spills at both steps, a tiny pool, and joins that follow DML on the same tables (indexes kept in sync)."""
import os

from dbtest.assertions import rows_equal
from dbtest.heapmodel import expect

MODES = ("nested", "block", "index", "hash", "auto")


def tmp_files(db):
    d = os.path.join(db.data_dir, "tmp")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def make(db, name, rows, extra=""):
    expect(db.send("CREATE TABLE %s (id INTEGER PRIMARY KEY, k INTEGER, v TEXT)" % name).ok, "create " + name)
    for lo in range(0, len(rows), 100):
        sql = "INSERT INTO %s VALUES %s" % (name, ", ".join("(%d, %s, '%s')" % (i, "NULL" if k is None else k, v) for i, k, v in rows[lo:lo + 100]))
        r = db.send(sql, timeout=60)
        expect(r.status == "OK %d" % len(rows[lo:lo + 100]), "load " + name, "OK", r.status)


def count(db, sql):
    r = db.send(sql, timeout=120)
    expect(r.ok and len(r.rows) == 1, "answer of %r" % sql, "one row", r.text()[:200])
    return int(r.cells()[0][0])


def test_many_to_many_and_one_key_with_tiny_budget(ctx):
    """With --work-mem 3 on 1 KiB pages the hash budget is 3 KiB. 300 x 300 rows with 10 distinct keys give 9,000 pairs; 400 x 400
    rows that all share one key give 160,000 pairs from a build side no partitioning can split (the join must still terminate
    and be right); NULL keys match nothing. Every mode agrees, counted with count(*)."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024", "--pool-size", "8"])
    make(db, "a", [(i, None if i % 10 == 9 else i % 10, "a%d" % i) for i in range(300)])
    make(db, "b", [(i, None if i % 7 == 6 else i % 10, "b%d" % i) for i in range(300)])
    na = [i % 10 for i in range(300) if i % 10 != 9]
    nb = [i % 10 for i in range(300) if i % 7 != 6]
    want = sum(na.count(k) * nb.count(k) for k in range(10))
    for mode in MODES:
        expect(db.send(".set join " + mode).ok, "set")
        got = count(db, "SELECT count(*) FROM a JOIN b ON a.k = b.k")
        expect(got == want, "many to many under %s" % mode, want, got)
    make(db, "c", [(i, 5, "c%d" % i) for i in range(400)])
    make(db, "d", [(i, 5, "d%d" % i) for i in range(400)])
    for mode in ("block", "hash", "auto"):
        expect(db.send(".set join " + mode).ok, "set")
        got = count(db, "SELECT count(*) FROM c JOIN d ON c.k = d.k")
        expect(got == 160000, "every row has the same key, under %s" % mode, 160000, got)
    expect(tmp_files(db) == [], "temp files are removed", [], tmp_files(db))


def test_rows_larger_than_the_budget(ctx):
    """P.6: a row (or a build side) larger than the whole budget is not an error. Rows with 3,000-byte TEXT values on 1 KiB pages
    with --work-mem 3: a block holds one row, a build partition holds one row, and the answer is still exact."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024", "--pool-size", "8"])
    big = "x" * 3000
    make(db, "a", [(i, i % 5, big + str(i)) for i in range(20)])
    make(db, "b", [(i, i % 4, big + str(i)) for i in range(16)])
    want = sum(1 for i in range(20) for j in range(16) if i % 5 == j % 4)
    for mode in MODES:
        expect(db.send(".set join " + mode).ok, "set")
        r = db.send("SELECT a.id, b.id, a.v, b.v FROM a JOIN b ON a.k = b.k", timeout=60)
        expect(r.status == "OK %d rows" % want, "pairs under %s" % mode, "OK %d rows" % want, r.status)
        got = sorted((int(c[0]), int(c[1])) for c in r.cells())
        expect(got == sorted((i, j) for i in range(20) for j in range(16) if i % 5 == j % 4), "the pairs", "", got[:4])
        expect(all(c[2] == big + c[0] and c[3] == big + c[1] for c in r.cells()), "the values travel with their rows", "", r.rows[:1])
    expect(tmp_files(db) == [], "temp files are removed", [], tmp_files(db))


def test_errors_after_a_spill_leave_no_file_and_no_rows(ctx):
    """An error in the select list of a joined row that comes after the hash join has written partitions is the whole answer
    (ERR type, no row lines) and the statement leaves nothing in DATA_DIR/tmp; so does a statement stopped early by LIMIT."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024", "--pool-size", "8"])
    # 300 rows of at least 40 bytes of payload: the build side is over twice the 3 KiB budget, so it must spill (P.6.2)
    make(db, "a", [(i, i % 50, "a%03d" % i + "-" * 20) for i in range(300)])
    make(db, "b", [(i, i % 50, "b%03d" % i + "-" * 20) for i in range(300)])
    expect(db.send(".set join hash").ok, "set")
    expect(db.send(".stats reset").ok, "reset")
    r = db.send("SELECT a.id, 10 / (a.id - 299) FROM a JOIN b ON a.k = b.k", timeout=60)
    expect(r.kind == "ERR" and r.category == "type" and not r.rows, "division by zero in the last row of a", "ERR type, no rows", r.text()[:100])
    expect(db.stats()["temp_pages_written"] > 0, "the hash join must have spilled before the error", "> 0", db.stats())
    expect(tmp_files(db) == [], "no temp file after an error", [], tmp_files(db))
    r = db.send("SELECT a.id, b.id FROM a JOIN b ON a.k = b.k LIMIT 5", timeout=60)
    expect(r.status == "OK 5 rows" and tmp_files(db) == [], "LIMIT stops a spilled join and cleans up", [], tmp_files(db))
    r = db.send("SELECT a.id FROM a JOIN b ON a.k = b.k ORDER BY b.v DESC LIMIT 3", timeout=60)
    expect(r.status == "OK 3 rows" and tmp_files(db) == [], "TopN above a spilled join", [], tmp_files(db))
    db.restart(["--work-mem", "3", "--page-size", "1024"])
    expect(tmp_files(db) == [], "and nothing remains after a restart", [], tmp_files(db))


def test_three_way_join_spilling_at_both_steps(ctx):
    """Both steps of a left-deep three-way join exceed a 3 KiB budget (the second step's outer rows are the concatenated
    rows of the first two tables). Every mode returns the same multiset as a Python join of the three lists."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024", "--pool-size", "8"])
    A = [(i, i % 30, "a%03d" % i + "-" * 12) for i in range(220)]
    B = [(i, (i * 7) % 30, "b%03d" % i + "-" * 12) for i in range(220)]
    C = [(i, i % 30, "c%03d" % i + "-" * 12) for i in range(220)]
    for name, rows in (("a", A), ("b", B), ("c", C)):
        make(db, name, rows)
    expect(db.send("CREATE INDEX b_k ON b (k)").ok, "index")
    expect(db.send("CREATE INDEX c_k ON c (k)").ok, "index")
    want = [[str(a[0]), str(b[0]), str(c[0])] for a in A for b in B if a[1] == b[1] for c in C if b[1] == c[1] and (a[0] + c[0]) % 4 == 0]
    sql = "SELECT a.id, b.id, c.id FROM a JOIN b ON a.k = b.k JOIN c ON c.k = b.k AND (a.id + c.id) % 4 = 0"
    for mode in MODES:
        expect(db.send(".set join " + mode).ok, "set")
        r = db.send(sql, timeout=120)
        expect(r.status == "OK %d rows" % len(want), "three-way under %s" % mode, "OK %d rows" % len(want), r.status)
        expect(rows_equal(want, r.cells(), rowsort=True), "rows under %s" % mode, want[:3], r.cells()[:3])
    expect(db.send(".set join hash").ok, "set")
    expect(db.send(".stats reset").ok, "reset")
    expect(db.send(sql, timeout=120).ok, "run")
    expect(db.stats()["temp_pages_written"] > 0, "two hash steps over 220 rows of 32 bytes (7 KiB) with a 3 KiB budget spill", "> 0", db.stats())
    expect(tmp_files(db) == [], "temp files are removed", [], tmp_files(db))


def test_indexes_follow_dml(ctx):
    """An index join reads the index, so it sees what UPDATE, DELETE and INSERT did to the table and its indexes: after each
    change the answer is the same under every mode (and the same as a count done by scanning)."""
    db = ctx.new_db(["--pool-size", "8"])
    make(db, "a", [(i, i % 20, "a") for i in range(100)])
    make(db, "b", [(i, i % 25, "b") for i in range(100)])
    expect(db.send("CREATE INDEX b_k ON b (k)").ok, "index")
    expect(db.send("CREATE INDEX b_kh ON b (k) USING HASH").ok, "hash index")
    sql = "SELECT count(*) FROM a JOIN b ON a.k = b.k"
    ka = [i % 20 for i in range(100)]
    kb = [i % 25 for i in range(100)]

    def check(tag):
        want = sum(1 for x in ka if x is not None for y in kb if y is not None and x == y)
        for mode in MODES:
            expect(db.send(".set join " + mode).ok, "set")
            got = count(db, sql)
            expect(got == want, "%s, under %s" % (tag, mode), want, got)
    check("initially")
    expect(db.send("UPDATE b SET k = k + 3 WHERE id < 50").status == "OK 50", "update")
    kb = [(i % 25) + 3 if i < 50 else i % 25 for i in range(100)]
    check("after UPDATE of the indexed column")
    expect(db.send("DELETE FROM a WHERE id >= 60").status == "OK 40", "delete")
    ka = ka[:60]
    check("after DELETE")
    expect(db.send("INSERT INTO b VALUES (500, 4, 'n'), (501, NULL, 'n'), (502, 4, 'n')").status == "OK 3", "insert")
    kb += [4, None, 4]
    check("after INSERT, with a NULL key")
    expect(db.send("DROP INDEX b_k").ok, "drop one of the indexes")
    check("after DROP INDEX")
    expect(db.send("DROP INDEX b_kh").ok, "drop the other")
    check("with no index at all (index falls back)")


def test_a_pool_of_eight_frames_is_enough(ctx):
    """P.6: a join holds at most one data page per input and the pages of one index descent at a time, so every algorithm runs
    with --pool-size 8, including a three-way join over tables larger than the pool."""
    db = ctx.new_db(["--pool-size", "8", "--page-size", "1024"])
    for name in ("a", "b", "c"):
        make(db, name, [(i, i % 40, "p" * 30) for i in range(200)])
        expect(db.send("CREATE INDEX %s_k ON %s (k)" % (name, name)).ok, "index")
    want = sum(1 for i in range(200) for j in range(200) if i % 40 == j % 40 for k in range(200) if k % 40 == j % 40 and k < 40)
    sql = "SELECT count(*) FROM a JOIN b ON a.k = b.k JOIN c ON c.k = b.k AND c.id < 40"
    for mode in MODES:
        expect(db.send(".set join " + mode).ok, "set")
        got = count(db, sql)
        expect(got == want, "three tables, 8 frames, %s" % mode, want, got)
