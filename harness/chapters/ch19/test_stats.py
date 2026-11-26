"""Chapter 19, P.2: what ANALYZE stores and what it costs. A seeded random table with every type and NULLs is analyzed; `.stats table`
must match a model that counts rows, distinct values, NULLs, minimum and maximum exactly. Statistics persist across a restart, go stale
when the data changes (nothing but ANALYZE refreshes them), are removed with their table, and cost about one scan of the table to take.
Formulas used: ANALYZE reads each page of the table about once, so `disk_reads <= pages + SLACK` with SLACK = 8 (catalog and index
registry pages); `pages` is the number of pages a cold sequential scan reads (the P of chapters 15 to 18)."""
from dbtest import statsmodel as S
from dbtest.gen import literal
from dbtest.heapmodel import expect

SLACK = 8
WORDS = ["", "a", "ab", "b", "bob", "cy", "q'r", "é", "x y", "zz", "a|b"]


def make_rows(rng, n):
    rows = []
    for i in range(n):
        rows.append([i,
                     None if rng.random() < .2 else rng.randint(-50, 50),
                     None if rng.random() < .1 else rng.choice([0.5, -1.25, 3.0, 7.75, 1e10, -0.0 + 2.5]),
                     None if rng.random() < .3 else rng.choice(WORDS),
                     None if rng.random() < .25 else rng.random() < .3])
    return rows


def sql_rows(rows):
    return ["(" + ", ".join(literal(v) if not isinstance(v, bool) else ("true" if v else "false") for v in r) + ")" for r in rows]


def cell(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return v          # the harness reads the row's cells already unescaped
    return None


def test_analyze_stores_exact_counts(ctx):
    """P.2.2: rows, distinct, nulls, min and max, for INTEGER, REAL, TEXT and BOOLEAN columns, on 1,200 random rows and on an empty table.
    Before ANALYZE `.stats table` says analyzed=false and nothing else."""
    rng = ctx.rng
    db = ctx.new_db()
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, i INTEGER, r REAL, s TEXT, f BOOLEAN)").ok, "create")
    expect(db.send("CREATE TABLE e (a INTEGER, b TEXT)").ok, "create e")
    st = S.table_stats(db, "t")
    expect(st == {"analyzed": False}, "a table never analyzed", {"analyzed": False}, st)
    rows = make_rows(rng, 1200)
    S.load(db, "t", sql_rows(rows))
    expect(db.send("ANALYZE t").ok, "ANALYZE t")
    st = S.table_stats(db, "t")
    expect(st["rows"] == 1200, "[seed %d] rows" % ctx.seed, 1200, st["rows"])
    names = ["id", "i", "r", "s", "f"]
    for k, name in enumerate(names):
        vals = [r[k] for r in rows if r[k] is not None]
        c = st["cols"][name]
        expect(set(st["cols"]) == set(names), "one entry per column", names, list(st["cols"]))
        expect(c["distinct"] == len(set(vals)), "[seed %d] %s.distinct" % (ctx.seed, name), len(set(vals)), c["distinct"])
        expect(c["nulls"] == len(rows) - len(vals), "[seed %d] %s.nulls" % (ctx.seed, name), len(rows) - len(vals), c["nulls"])
        if name == "id" or name == "i":
            lo, hi = str(min(vals)), str(max(vals))
            expect((c["min"], c["max"]) == (lo, hi), "%s min and max" % name, (lo, hi), (c["min"], c["max"]))
        elif name == "s":
            lo, hi = cell(min(vals, key=lambda s: s.encode())), cell(max(vals, key=lambda s: s.encode()))
            expect((c["min"], c["max"]) == (lo, hi), "s min and max (text order is bytewise)", (lo, hi), (c["min"], c["max"]))
        elif name == "f":
            expect((c["min"], c["max"]) == ("false", "true"), "boolean min and max (false < true)", ("false", "true"), (c["min"], c["max"]))
        else:
            expect(abs(float(c["min"]) - min(vals)) < 1e-9 and abs(float(c["max"]) - max(vals)) < 1e-6, "r min and max",
                   (min(vals), max(vals)), (c["min"], c["max"]))
    expect(db.send("ANALYZE e").ok, "ANALYZE e")
    e = S.table_stats(db, "e")
    expect(e["rows"] == 0 and e["cols"]["a"] == {"distinct": 0, "nulls": 0, "min": None, "max": None}
           and e["cols"]["b"] == {"distinct": 0, "nulls": 0, "min": None, "max": None},
           "an empty table: rows 0, distinct 0, nulls 0, min and max \\N", "all zero", e)


def test_pages_cost_and_isolation(ctx):
    """P.2.2 and P.2.3: `pages` is what a cold scan reads (within 4: directory pages), and ANALYZE of one table costs at most
    pages + SLACK reads, leaves every row and every other table's statistics alone, and writes only catalog pages."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "16"])
    for t in ("t", "u"):
        expect(db.send("CREATE TABLE %s (id INTEGER PRIMARY KEY, i INTEGER, pad TEXT)" % t).ok, "create " + t)
    S.load(db, "t", ["(%d, %d, '%s')" % (i, rng.randint(0, 99), "p" * 40) for i in range(4000)])
    S.load(db, "u", ["(%d, %d, 'u')" % (i, i % 7) for i in range(50)])
    expect(db.send("SELECT count(*) FROM t").ok and db.send("SELECT count(*) FROM u").ok, "warm the catalog")
    p = S.scan_pages(db, "t", "id")
    expect(p > 30, "the table should span many pages", "> 30", p)
    r, st = S.cold(db, "ANALYZE t")
    expect(r.status == "OK", "ANALYZE answers a bare OK", "OK", r.status)
    expect(st["disk_reads"] <= p + SLACK,
           "[seed %d] ANALYZE reads each page about once: at most %d + %d" % (ctx.seed, p, SLACK), "<= %d" % (p + SLACK), st["disk_reads"])
    expect(st["disk_reads"] >= p - 1, "ANALYZE must read the whole table (no sampling is allowed to skip pages)", ">= %d" % (p - 1), st["disk_reads"])
    expect(st["temp_pages_written"] == 0, "ANALYZE does not spill", 0, st["temp_pages_written"])
    s_t = S.table_stats(db, "t")
    expect(s_t["rows"] == 4000 and abs(s_t["pages"] - p) <= 4, "pages= is the cold scan's reads (within 4)", p, s_t["pages"])
    expect(S.table_stats(db, "u") == {"analyzed": False}, "ANALYZE t leaves u without statistics", {"analyzed": False}, S.table_stats(db, "u"))
    expect(S.count(db, "t") == 4000, "ANALYZE changes no row", 4000, S.count(db, "t"))
    r, st = S.cold(db, ".stats table t")
    expect(st["disk_reads"] == 0 and st["disk_writes"] == 0, "`.stats table` reads and writes no page (statistics are cached)", (0, 0),
           (st["disk_reads"], st["disk_writes"]))
    expect(db.send("ANALYZE").ok, "ANALYZE of everything")
    expect(S.table_stats(db, "u")["rows"] == 50, "ANALYZE with no table analyzes every table", 50, S.table_stats(db, "u").get("rows"))


def test_statistics_persist_and_go_stale(ctx):
    """P.2.4: statistics survive a restart; INSERT, UPDATE and DELETE do not change them (they describe the table as it was when
    ANALYZE ran); a second ANALYZE replaces them; DROP TABLE removes them and a new table of the same name has none."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER)").ok, "create")
    S.load(db, "t", ["(%d, %d)" % (i, i % 10) for i in range(300)])
    expect(db.send("ANALYZE t").ok, "analyze")
    first = S.table_stats(db, "t")
    expect(first["rows"] == 300 and first["cols"]["g"]["distinct"] == 10, "analyzed", 300, first["rows"])
    db.restart()
    expect(S.table_stats(db, "t") == first, "statistics persist across a restart", first, S.table_stats(db, "t"))
    expect(db.send("INSERT INTO t VALUES (1000, 77), (1001, 78)").ok, "insert")
    expect(db.send("UPDATE t SET g = 5 WHERE id < 100").ok, "update")
    expect(db.send("DELETE FROM t WHERE id >= 200 AND id < 300").ok, "delete")
    expect(S.table_stats(db, "t") == first, "DML leaves statistics alone (stale until the next ANALYZE)", first, S.table_stats(db, "t"))
    expect(db.send("ANALYZE t").ok, "analyze again")
    second = S.table_stats(db, "t")
    expect(second["rows"] == 202 and second["cols"]["g"]["max"] == "78", "a second ANALYZE replaces the statistics", 202, second["rows"])
    db.restart()
    expect(S.table_stats(db, "t") == second, "the new statistics persist", second, S.table_stats(db, "t"))
    expect(db.send("DROP TABLE t").ok, "drop")
    expect(db.send("CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER)").ok, "re-create")
    expect(S.table_stats(db, "t") == {"analyzed": False}, "a re-created table has no statistics", {"analyzed": False}, S.table_stats(db, "t"))
    db.restart()
    expect(S.table_stats(db, "t") == {"analyzed": False}, "and still none after a restart", {"analyzed": False}, S.table_stats(db, "t"))
