"""Chapter 19, Performance: what stale statistics cost, and what re-analyzing buys back. Statistics describe the table as it was when
ANALYZE ran. A plan chosen from them is only as good as they are: after the data changes under them the planner can still choose the
index it chose for a rare value, now a common one, and read a heap page per row. The reads are measured with `.stats` after
`.pool clear` and `.stats reset` (chapter 6), with a small pool so that nothing is cached by accident."""
from dbtest import planmodel as PM
from dbtest import statsmodel as S
from dbtest.heapmodel import expect


def test_stale_statistics_choose_a_bad_plan_and_analyze_fixes_it(ctx):
    """6,000 rows with a nearly unique `grp`, analyzed; then half of the rows are updated into the 40 values 100 to 139. The range
    `grp BETWEEN 100 AND 139` was a 40-row lookup and is now a 3,000-row one. The stale estimate still says about 40 rows and the plan is
    an IndexScan that makes a pass over the heap for every key: at least 15x the pages of the table; after ANALYZE the estimate follows
    and the plan is a SeqScan that reads the table once (at most pages + 10)."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "16"])
    for s in ("CREATE TABLE g (id INTEGER PRIMARY KEY, grp INTEGER, v INTEGER, pad TEXT)", "CREATE INDEX g_grp ON g (grp)"):
        expect(db.send(s).ok, s)
    values = list(range(6000))
    rng.shuffle(values)
    S.load(db, "g", ["(%d, %d, %d, '%s')" % (i, values[i], rng.randrange(6000), "p" * 24) for i in range(6000)], batch=1000)
    expect(db.send("ANALYZE g").ok, "analyze")
    q = "SELECT id FROM g WHERE grp BETWEEN 100 AND 139"
    tree = PM.explain(db, q)
    expect(PM.scan_of(tree, "g").name == "IndexScan", "[seed %d] a narrow range: through the index" % ctx.seed, "IndexScan", tree.text())
    r = db.send("UPDATE g SET grp = 100 + id % 40 WHERE v < 3000", timeout=60)
    expect(r.ok, "update", "OK", r.text())
    db.restart(["--pool-size", "16"])
    expect(db.send("SELECT id FROM g WHERE id = 1").ok and db.send(q).ok, "warm")
    tree = PM.explain(db, q)
    expect(PM.scan_of(tree, "g").name == "IndexScan", "stale statistics: still the index", "IndexScan", tree.text())
    expect(S.est(S.below_project(tree)) < 200, "and still a small estimate", "< 200", S.est(S.below_project(tree)))
    m = S.count(db, "g WHERE grp BETWEEN 100 AND 139")
    expect(m > 2500, "[test data] the range is now common", "> 2500", m)
    p = S.scan_pages(db, "g", "id")
    r, stale = S.cold(db, q)
    expect(stale["disk_reads"] >= 15 * p, "[seed %d] the stale plan sweeps the heap once per key: %d reads, table %d pages" % (ctx.seed, stale["disk_reads"], p),
           ">= %d" % (15 * p), stale["disk_reads"])
    expect(db.send("ANALYZE g").ok, "analyze again")
    tree = PM.explain(db, q)
    expect(PM.scan_of(tree, "g").name == "SeqScan", "fresh statistics: a scan", "SeqScan", tree.text())
    expect(abs(S.est(S.below_project(tree)) - m) <= m * 0.5, "and an estimate near the truth (%d)" % m, m, S.est(S.below_project(tree)))
    r, fresh = S.cold(db, q)
    expect(r.status == "OK %d rows" % m, "same answer", "OK %d rows" % m, r.status)
    expect(fresh["disk_reads"] <= p + 10, "one pass over the table: %d + 10" % p, "<= %d" % (p + 10), fresh["disk_reads"])
    expect(fresh["disk_reads"] * 15 <= stale["disk_reads"], "re-analyzing saved at least 15x", "<= %d" % (stale["disk_reads"] // 15), fresh["disk_reads"])


def test_an_unselective_join_is_not_made_worse_by_statistics(ctx):
    """Chapter 17's promise for `auto`: it never costs more than a block nested loop (P.7). Two 12-page tables joined on an equality
    with every row matching; with statistics the planner picks whichever order and algorithm it likes, and the reads stay within
    `M + ceil(M / (work-mem - 2)) * N` plus a few pages, both for the default work-mem and for `--work-mem 3` (one-page blocks)."""
    rng = ctx.rng
    for flags in ([], ["--work-mem", "3"]):
        db = ctx.new_db(["--pool-size", "8"] + flags, data_dir=ctx.tmpdir())
        for t in ("p", "q"):
            expect(db.send("CREATE TABLE %s (id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)" % t).ok, "create")
            S.load(db, t, ["(%d, %d, '%s')" % (i, rng.randrange(40), "p" * 60) for i in range(500)])
        expect(db.send("ANALYZE").ok, "analyze")
        m_pages = S.scan_pages(db, "p", "id")
        n_pages = S.scan_pages(db, "q", "id")
        w = 3 if flags else 64
        q = "SELECT p.id, q.id FROM p JOIN q ON p.k = q.k WHERE p.id < 200 AND q.id < 200"
        r, st = S.cold(db, q)
        expect(r.ok, "join", "OK", r.text())
        top = max(m_pages + -(-m_pages // max(1, w - 2)) * n_pages, n_pages + -(-n_pages // max(1, w - 2)) * m_pages) + 8
        expect(st["disk_reads"] <= top, "[seed %d, work-mem %d] reads %d stay within the block nested loop's %d" % (ctx.seed, w, st["disk_reads"], top),
               "<= %d" % top, st["disk_reads"])
