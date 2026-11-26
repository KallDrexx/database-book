"""Chapter 16 semantics that scripts cannot express: stable ties, answers that do not depend on the budget, rows larger than the
whole budget, many keys and aggregates, tiny pools, and the new `.stats` key."""
from dbtest import aggmodel as A
from dbtest.heapmodel import expect

TIE_ROWS = 600


def _ties_db(ctx, flags):
    db = ctx.new_db(flags)
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, h INTEGER, s TEXT)").ok, "create")
    ids = list(range(TIE_ROWS))
    ctx.rng.shuffle(ids)                               # insert in a random order, so scan order is not the order of id
    rows = [(i, i % 5 if i % 7 else None, i % 3, "t%02d" % (i % 4)) for i in ids]
    for lo in range(0, len(rows), 100):
        sql = "INSERT INTO t VALUES " + ", ".join("(%d, %s, %d, '%s')" % (i, "NULL" if g is None else g, h, s) for i, g, h, s in rows[lo:lo + 100])
        expect(db.send(sql).ok, "insert")
    return db, {i: (g, h, s) for i, g, h, s in rows}


def _stable(ctx, flags):
    db, data = _ties_db(ctx, flags)
    r = db.send("SELECT id FROM t")
    scan = [int(c[0]) for c in r.cells()]
    r2 = db.send("SELECT id FROM t")
    expect(r2.rows == r.rows, "the scan order is the same for every SELECT (chapter 15)", r.rows[:3], r2.rows[:3])
    cases = [("g", [(0, False)]), ("g DESC", [(0, True)]), ("s DESC, h", [(2, True), (1, False)]), ("h, g DESC", [(1, False), (0, True)])]
    for text, specs in cases:
        table = [(data[i][0], data[i][1], data[i][2], i) for i in scan]       # (g, h, s, id) in scan order
        want = [row[3] for row in A.stable_sort(table, specs)]
        for tail in ["", " LIMIT 50", " LIMIT 20 OFFSET 100", " LIMIT 700"]:
            r = db.send("SELECT id FROM t ORDER BY %s%s" % (text, tail))
            got = [int(c[0]) for c in r.cells()]
            lo, n = 0, len(want)
            if "OFFSET" in tail:
                lo, n = 100, 20
            elif "LIMIT 50" in tail:
                n = 50
            expect(got == want[lo:lo + n], "ties must keep scan order: ORDER BY %s%s" % (text, tail), want[lo:lo + 8], got[:8])
    return db


def test_ties_keep_scan_order(ctx):
    """P.3.4: the sort is stable (ties in scan order), so ORDER BY ... LIMIT is fully determined; in memory and via TopN."""
    _stable(ctx, [])


def test_ties_keep_scan_order_when_spilling(ctx):
    """The same with --work-mem 3 --page-size 1024: ties stay in scan order across runs and merge passes, and in the
    external-sort fallback of a LIMIT that does not fit the heap."""
    db = _stable(ctx, ["--work-mem", "3", "--page-size", "1024"])
    expect(db.stats()["temp_pages_written"] > 0, "this budget spills", "> 0", db.stats())


def test_the_answer_does_not_depend_on_the_budget(ctx):
    """P.7: ORDER BY, DISTINCT and GROUP BY give identical answers with work-mem 64, 8 and 3, and with a 4-frame buffer pool."""
    rng = ctx.rng
    rows = A.make_rows(rng, 500)
    queries = ["SELECT id, s, r FROM t ORDER BY s DESC, r, id", "SELECT DISTINCT a, s FROM t ORDER BY a DESC, s",
               "SELECT a, f, count(*), sum(b), min(s), avg(r) FROM t GROUP BY a, f ORDER BY a, f",
               "SELECT s, count(*) FROM t GROUP BY s HAVING count(*) > 5 ORDER BY count(*) DESC, s",
               "SELECT id FROM t ORDER BY b DESC, id LIMIT 40 OFFSET 7", "SELECT b % 11, count(*), max(r) FROM t WHERE a > -2 GROUP BY b % 11 ORDER BY b % 11"]
    answers = {}
    for flags in (["--work-mem", "64"], ["--work-mem", "8", "--page-size", "1024"], ["--work-mem", "3", "--page-size", "1024", "--pool-size", "4"]):
        db = ctx.new_db(flags, data_dir=ctx.tmpdir())
        expect(db.send(A.CREATE).ok, "create")
        A.load(db, rows)
        for q in queries:
            for mode in ("hash", "sort"):
                expect(db.send(".set agg " + mode).ok, "set")
                r = db.send(q, timeout=60)
                expect(r.ok, "%s with %s" % (q, flags), "OK", r.text())
                answers.setdefault(q, []).append((mode, tuple(flags), r.text()))
    for q, outs in answers.items():
        first = outs[0][2]
        for mode, flags, text in outs[1:]:
            expect(text == first or _same_reals(first, text), "%s differs under %s (%s)" % (q, flags, mode), first[:300], text[:300])


def _same_reals(a, b):
    from dbtest import assertions as S
    ra, rb = [l for l in a.split("\n")], [l for l in b.split("\n")]
    if len(ra) != len(rb):
        return False
    from dbtest import protocol
    for x, y in zip(ra[:-1], rb[:-1]):
        if not S.rows_equal([protocol.parse_row(x)], [protocol.parse_row(y)]):
            return False
    return ra[-1] == rb[-1]


def test_rows_larger_than_the_whole_budget(ctx):
    """P.7.4: a single row (or group key) bigger than the budget is still sorted, grouped and made distinct. 150 KB values at
    --work-mem 3 --page-size 1024 (a 3 KiB budget)."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024"])
    expect(db.send("CREATE TABLE b (id INTEGER, v TEXT)").ok, "create")
    letters = "dbeacf"
    vals = [(i, letters[i % 6] * (150_000 + i)) for i in range(12)]
    expect(db.send("INSERT INTO b VALUES " + ", ".join("(%d, '%s')" % v for v in vals), timeout=60).status == "OK 12", "insert")
    r = db.send("SELECT id FROM b ORDER BY v DESC, id", timeout=60)
    want = ["| %d" % i for i, _v in sorted(vals, key=lambda p: p[1], reverse=True)]     # the 12 values are all different
    expect(r.rows == want, "sorted by 150 KB keys, descending", want, r.rows)
    r = db.send("SELECT v, count(*) FROM b GROUP BY v ORDER BY v LIMIT 3", timeout=60)
    expect(r.status == "OK 3 rows" and r.rows[0].startswith("| a" * 1), "grouped by 150 KB keys", "OK 3 rows", r.status)
    r = db.send("SELECT DISTINCT v FROM b", timeout=60)
    expect(r.status == "OK 12 rows", "12 distinct large values", "OK 12 rows", r.status)
    r = db.send("SELECT max(v), min(v) FROM b", timeout=60)
    expect(r.ok and r.rows[0].startswith("| f") , "max over large values", "| f...", r.rows[0][:6])
    expect(tmp_files_empty(db), "temp files are deleted", [], "")


def tmp_files_empty(db):
    import os
    d = os.path.join(db.data_dir, "tmp")
    return not os.path.isdir(d) or not os.listdir(d)


def test_many_keys_and_many_aggregates(ctx):
    """30 ORDER BY keys, 40 aggregates, and 25 GROUP BY keys in single statements."""
    db = ctx.new_db([])
    expect(db.send("CREATE TABLE w (a INTEGER, b INTEGER, c TEXT)").ok, "create")
    expect(db.send("INSERT INTO w VALUES " + ", ".join("(%d, %d, 'x%d')" % (i % 4, i, i % 3) for i in range(60))).ok, "insert")
    r = db.send("SELECT a FROM w ORDER BY " + ", ".join("a, b DESC" if i == 0 else "a" for i in range(30)))
    expect(r.status == "OK 60 rows", "30 keys", "OK 60 rows", r.status)
    expect([c[0] for c in r.cells()] == [str(i // 15) for i in range(60)], "ordered by a", "", r.rows[:3])
    aggs = ["count(*)", "sum(b)", "min(c)", "max(b)", "avg(b)", "count(c)", "sum(b * 2)", "max(c)"] * 5
    r = db.send("SELECT %s FROM w" % ", ".join(aggs))
    expect(r.status == "OK 1 rows", "40 aggregates", "OK 1 rows", r.status)
    cells = r.cells()[0]
    expect(cells[:8] == ["60", "1770", "x0", "59", "29.5", "60", "3540", "x2"] and cells[8:16] == cells[:8], "40 aggregate values", cells[:8], cells[:8])
    keys = ", ".join("a + %d" % i for i in range(25))
    r = db.send("SELECT %s, count(*) FROM w GROUP BY %s ORDER BY 1" % (keys, keys))
    expect(r.status == "OK 4 rows" and r.rows[0].endswith("|15"), "25 group keys", "OK 4 rows", r.status)


def test_temp_pages_written_is_a_stats_key(ctx):
    """P.9: `.stats` prints temp_pages_written (after heap_reads); `.stats reset` zeroes it; statements that do not spill and
    statements that fail before running leave it at 0."""
    db = ctx.new_db(["--work-mem", "3", "--page-size", "1024"])
    r = db.send(".stats")
    keys = [c[0].split("=")[0] for c in r.cells()]
    expect("temp_pages_written" in keys, "`.stats` lists temp_pages_written", "temp_pages_written", keys)
    expect(keys.index("temp_pages_written") > keys.index("heap_reads"), "after heap_reads", keys, keys)
    expect(db.stats()["temp_pages_written"] == 0, "starts at 0", 0, db.stats())
    expect(db.send("CREATE TABLE t (a INTEGER, s TEXT)").ok, "create")
    expect(db.send("INSERT INTO t VALUES " + ", ".join("(%d, 'padding padding %d')" % (i, i) for i in range(400))).ok, "insert")
    expect(db.stats()["temp_pages_written"] == 0, "inserting spills nothing", 0, db.stats())
    for bad in ["SELECT a FROM t ORDER BY nope", "SELECT s, count(*) FROM t", "SELECT DISTINCT a FROM t ORDER BY s"]:
        expect(db.send(bad).kind == "ERR", "refused: " + bad, "ERR")
    expect(db.stats()["temp_pages_written"] == 0, "refused statements write no temp page", 0, db.stats())
    expect(db.send("SELECT a, s FROM t ORDER BY s").status == "OK 400 rows", "spilling sort")
    t = db.stats()["temp_pages_written"]
    expect(t > 0, "a 3 KiB budget over 400 rows spills", "> 0", t)
    expect(db.send("SELECT a, s FROM t ORDER BY s").status == "OK 400 rows", "again")
    expect(db.stats()["temp_pages_written"] == 2 * t, "the counter accumulates; the same sort writes the same pages", 2 * t, db.stats()["temp_pages_written"])
    expect(db.send(".stats reset").ok, "reset")
    expect(db.stats()["temp_pages_written"] == 0, "reset zeroes it", 0, db.stats())
