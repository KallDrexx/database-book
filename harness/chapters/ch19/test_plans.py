"""Chapter 19, P.4 to P.6: plans chosen by cost, read through EXPLAIN. With statistics for every table of a statement the planner
  - reads a table through an index only when that is estimated cheaper than scanning it (a heavy value or an unselective range scans);
  - orders a join by cost: no step brings in a table that no condition links to the tables before it (unless the join graph is not
    connected), a very selective table comes first, and the smaller input of a hash join is its build (second) input;
  - picks each step's algorithm by cost (one outer row and an index: an index join; two big inputs: a hash join; no equality: a block
    nested loop), unless `.set join` forces one;
  - uses a greedy order above 8 tables.
Without statistics the plans are chapter 18's (these tests check that too). The data is built so that the right plan is better than the
wrong one by a wide margin: a reasonable cost model cannot choose differently."""
from dbtest import planmodel as PM
from dbtest import statsmodel as S
from dbtest.btreemodel import leaf_capacity
from dbtest.heapmodel import expect
from dbtest.indexmodel import RID_BUDGET

PAGE = 4096
INT_KEY = 9 + RID_BUDGET


def height(db, index):
    r = db.send(".index stats " + index)
    expect(r.ok, ".index stats " + index, "OK", r.text())
    return int(dict(c[0].split("=") for c in r.cells())["height"])


def bound(h, m, page_size=PAGE, k=INT_KEY):
    """chapter 10 / chapter 18: h + 1 + ceil(m / floor(c/2)) + m"""
    half = max(1, leaf_capacity(page_size, k) // 2)
    return h + 1 + -(-m // half) + m


def scan_name(db, sql, table):
    n = PM.scan_of(PM.explain(db, sql), table)
    expect(n is not None, "the plan of %r has one scan of %s" % (sql, table), "one scan", PM.explain(db, sql).text())
    return n.name


# ------------------------------------------------------------------------------------------------ access paths

def test_access_path_follows_cost(ctx):
    """P.4.2 and P.8: 20,000 rows, indexes on a unique key, a non-unique key `grp` (1,000 values), a skewed key `sk` (six heavy values
    holding 45% of the rows, a uniform tail) and a spread key `v`. Before ANALYZE every condition that is a search condition uses its
    index (chapter 18), including the ones that read the whole table through it. After ANALYZE the planner scans when the index is
    dearer: a range over 3% of the rows, a heavy value, `v >= 0`; it still uses the index for a key lookup, a tail value, a narrow
    range. The unselective statements then read at most pages + 10, and at most half what they read through the index."""
    rng = ctx.rng
    n = 20000
    heavy = [7, 13, 21, 55, 89, 144]
    db = ctx.new_db(["--pool-size", "16"])
    for s in ("CREATE TABLE big (id INTEGER PRIMARY KEY, grp INTEGER, sk INTEGER, v INTEGER, pad TEXT)", "CREATE INDEX big_grp ON big (grp)",
              "CREATE INDEX big_sk ON big (sk)", "CREATE INDEX big_v ON big (v)"):
        expect(db.send(s).ok, s)
    S.load(db, "big", ["(%d, %d, %d, %d, '%s')" % (i, rng.randrange(1000), S.skewed_value(rng, heavy, 1000, 500), rng.randrange(10000), "p" * 24)
                       for i in range(n)], batch=1000)
    expect(db.send(".pool flush").ok, "flush")
    db.restart(["--pool-size", "16"])
    for sql in ("SELECT id FROM big WHERE id = 1", "SELECT id FROM big WHERE grp = 1", "SELECT id FROM big WHERE sk = 1", "SELECT id FROM big WHERE v = 1"):
        expect(db.send(sql).ok, "warm " + sql)
    p = S.scan_pages(db, "big", "id")
    expect(p > 150, "[test data] the table spans many pages", "> 150", p)

    unselective = ["grp >= 0 AND grp < 30", "sk = 7", "v >= 0", "id >= 100", "sk BETWEEN 1000 AND 1400", "grp < 600"]
    selective = [("id = 12345", "big_pk"), ("id BETWEEN 100 AND 130", "big_pk"), ("grp = 5", "big_grp"), ("sk = 1200", "big_sk"),
                 ("v BETWEEN 100 AND 110", "big_v"), ("sk = 144 AND id < 5", "big_pk")]
    before = {}
    for cond in unselective:
        tree = PM.explain(db, "SELECT id FROM big WHERE " + cond)
        expect(PM.scan_of(tree, "big").name == "IndexScan", "[seed %d] without statistics WHERE %s uses an index (chapter 18)" % (ctx.seed, cond),
               "IndexScan", tree.text())
        expect(all(S.est(x) is None for x in tree.walk()), "without statistics there is no rows= annotation", "None", tree.text())
    r, st = S.cold(db, "SELECT id FROM big WHERE grp >= 0 AND grp < 30")
    before["grp"] = st["disk_reads"]
    expect(before["grp"] > p * 1.5, "[test data] through the index the 3%% range reads much more than the table (%d pages)" % p, "> %d" % (p * 1.5),
           before["grp"])

    expect(db.send("ANALYZE big").ok, "analyze")
    for cond in unselective:
        tree = PM.explain(db, "SELECT id FROM big WHERE " + cond)
        expect(PM.scan_of(tree, "big").name == "SeqScan", "[seed %d] with statistics WHERE %s is cheaper as a scan" % (ctx.seed, cond), "SeqScan", tree.text())
    for cond, ix in selective:
        tree = PM.explain(db, "SELECT id FROM big WHERE " + cond)
        node = PM.scan_of(tree, "big")
        expect(node.name == "IndexScan" and node.detail == "big." + ix, "[seed %d] WHERE %s is still cheaper through an index" % (ctx.seed, cond),
               "IndexScan(big.%s)" % ix, tree.text())
    r, st = S.cold(db, "SELECT id FROM big WHERE grp >= 0 AND grp < 30")
    expect(st["disk_reads"] <= p + 10, "[seed %d] the scan reads the table once: pages %d + 10" % (ctx.seed, p), "<= %d" % (p + 10), st["disk_reads"])
    expect(st["disk_reads"] * 2 <= before["grp"], "and at most half of what the index plan read (%d)" % before["grp"], "<= %d" % (before["grp"] // 2),
           st["disk_reads"])
    h_grp = height(db, "big_grp")
    m = S.count(db, "big WHERE grp = 5")
    r, st = S.cold(db, "SELECT id FROM big WHERE grp = 5")
    expect(st["disk_reads"] <= bound(h_grp, m), "an index scan still obeys chapter 18's bound", "<= %d" % bound(h_grp, m), st["disk_reads"])
    # the decision is the same for the WHERE of a DELETE or an UPDATE, which never reads more than the answer-first rule says: here only
    # that the statement is correct, with a plan the harness cannot see
    before_rows = S.count(db, "big WHERE grp >= 0 AND grp < 30")
    r = db.send("DELETE FROM big WHERE grp >= 0 AND grp < 30")
    expect(r.status == "OK %d" % before_rows, "DELETE through the cost-based plan removes the same rows", "OK %d" % before_rows, r.status)
    expect(S.count(db, "big WHERE grp < 30") == 0, "and no other", 0, S.count(db, "big WHERE grp < 30"))
    expect(S.count(db, "big") == n - before_rows, "table size after the delete", n - before_rows, S.count(db, "big"))


def test_a_one_page_table_is_scanned(ctx):
    """P.4.2: an index lookup costs at least two page reads (a leaf and a row), so a table of one page is always scanned once its
    statistics say so, while chapter 18's rule would have used the primary key."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE small (id INTEGER PRIMARY KEY, x INTEGER)").ok, "create")
    S.load(db, "small", ["(%d, %d)" % (i, i % 3) for i in range(20)])
    expect(scan_name(db, "SELECT x FROM small WHERE id = 3", "small") == "IndexScan", "before ANALYZE: chapter 18's rule", "IndexScan", "?")
    expect(db.send("ANALYZE small").ok, "analyze")
    expect(S.table_stats(db, "small")["pages"] <= 2, "[test data] the table is tiny", "<= 2", S.table_stats(db, "small")["pages"])
    expect(scan_name(db, "SELECT x FROM small WHERE id = 3", "small") == "SeqScan", "after ANALYZE the one page is scanned", "SeqScan", "?")
    r = db.send("SELECT x FROM small WHERE id = 3")
    expect(r.cells() == [["0"]], "same answer", [["0"]], r.cells())


# ------------------------------------------------------------------------------------------------ join order

PAD = "x" * 880


def make_chain(db, rng):
    """cust(300) <- orders(3000) <- items(6000), 4 rows to a page: 75, 750 and 1,500 pages."""
    for s in ["CREATE TABLE cust (id INTEGER PRIMARY KEY, name TEXT, pad TEXT)", "CREATE INDEX cust_name ON cust (name)",
              "CREATE TABLE orders (id INTEGER PRIMARY KEY, cid INTEGER, pad TEXT)", "CREATE INDEX orders_cid ON orders (cid)",
              "CREATE TABLE items (id INTEGER PRIMARY KEY, oid INTEGER, qty INTEGER, pad TEXT)", "CREATE INDEX items_oid ON items (oid)"]:
        expect(db.send(s).ok, s)
    S.load(db, "cust", ["(%d, 'cust%04d', '%s')" % (i, i, PAD) for i in range(300)], batch=100)
    S.load(db, "orders", ["(%d, %d, '%s')" % (i, rng.randrange(300), PAD) for i in range(3000)], batch=100)
    S.load(db, "items", ["(%d, %d, %d, '%s')" % (i, rng.randrange(3000), rng.randrange(1, 10), PAD) for i in range(6000)], batch=100)


def test_selective_table_first_and_index_joins(ctx):
    """P.5 and P.8: a chain `items JOIN orders JOIN cust` written with the big table first and a condition that picks one customer.
    Chapter 18 joins in FROM order: two hash joins that read and spill 2,250 pages. By cost the order is cust, orders, items, each
    step an index nested loop probe: the answer costs a few dozen reads. The harness requires the order, no step that is not linked
    to the tables before it, `disk_reads` within the sum of the probe bounds, and at least 10x fewer reads than the naive plan."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "16"])
    make_chain(db, rng)
    for sql in ("SELECT id FROM cust WHERE name = 'cust0001'", "SELECT id FROM orders WHERE cid = 1", "SELECT id FROM items WHERE oid = 1"):
        expect(db.send(sql).ok, "warm")
    q = "SELECT c.name, o.id, i.qty FROM items i JOIN orders o ON i.oid = o.id JOIN cust c ON o.cid = c.id WHERE c.name = 'cust0042'"
    want = db.send(q)
    expect(want.ok, "the query", "OK", want.text())
    r0, naive = S.cold(db, q)
    expect(S.est(PM.explain(db, q)) is None, "before ANALYZE there are no estimates", None, "?")
    expect(PM.explain(db, q).text().count("IndexNestedLoopJoin") == 0 and naive["disk_reads"] > 1500,
           "[test data] chapter 18's plan scans the big tables (%d reads)" % naive["disk_reads"], "> 1500", naive["disk_reads"])
    expect(db.send("ANALYZE").ok, "analyze")
    tree = PM.explain(db, q)
    src = S.below_project(tree)
    order = S.join_order(src)
    expect(order == ["cust", "orders", "items"], "[seed %d] the selective customer comes first, then what hangs off it" % ctx.seed,
           ["cust", "orders", "items"], order)
    expect(S.connected_order(order, {("items", "orders"), ("orders", "cust")}), "no cross product", "linked", order)
    expect([s.name for s in S.join_steps(src)] == ["IndexNestedLoopJoin"] * 2, "both steps probe an index (one outer row, then ten)",
           ["IndexNestedLoopJoin"] * 2, [s.name for s in S.join_steps(src)])
    r, st = S.cold(db, q)
    expect(sorted(r.rows) == sorted(want.rows), "the answer is the same", want.rows, r.rows)
    m_o = S.count(db, "orders WHERE cid = 42")
    m_i = S.count(db, "orders o JOIN items i ON i.oid = o.id WHERE o.cid = 42")
    h_c, h_o, h_i = height(db, "cust_name"), height(db, "orders_cid"), height(db, "items_oid")
    limit = (h_c + 2) + (h_o + 2) + m_o + m_o * (h_i + 2) + m_i
    expect(st["disk_reads"] <= limit, "[seed %d] reads within the probe bounds (%d customers' orders, %d items)" % (ctx.seed, m_o, m_i),
           "<= %d" % limit, st["disk_reads"])
    expect(st["disk_reads"] * 10 <= naive["disk_reads"], "at least 10x fewer reads than the naive plan's %d" % naive["disk_reads"],
           "<= %d" % (naive["disk_reads"] // 10), st["disk_reads"])
    expect(st["temp_pages_written"] == 0, "nothing spills", 0, st["temp_pages_written"])


def test_star_join(ctx):
    """P.5.1, P.5.2 and P.5.4: a fact table (3,000 wide rows, 750 pages) with an index on each of its three foreign keys and three dimension
    tables, joined as a star, written in the worst order for chapter 18: fact first, so the plan scans it. The condition on the
    first dimension picks one row. By cost that dimension comes first, the plan never joins two tables that nothing links (the
    dimensions are linked only through the fact table), and the answer costs at least 10x fewer reads."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "16"])
    for s in ["CREATE TABLE fact (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, c INTEGER, pad TEXT)", "CREATE INDEX fact_a ON fact (a)",
              "CREATE INDEX fact_b ON fact (b)", "CREATE INDEX fact_c ON fact (c)",
              "CREATE TABLE da (id INTEGER PRIMARY KEY, tag TEXT)", "CREATE TABLE db (id INTEGER PRIMARY KEY, cls INTEGER)",
              "CREATE TABLE dc (id INTEGER PRIMARY KEY, cls INTEGER)"]:
        expect(db.send(s).ok, s)
    S.load(db, "da", ["(%d, 'a%04d')" % (i, i) for i in range(200)])
    S.load(db, "db", ["(%d, %d)" % (i, i % 10) for i in range(100)])
    S.load(db, "dc", ["(%d, %d)" % (i, i % 10) for i in range(50)])
    S.load(db, "fact", ["(%d, %d, %d, %d, '%s')" % (i, rng.randrange(200), rng.randrange(100), rng.randrange(50), PAD) for i in range(3000)], batch=100)
    q = ("SELECT f.id, da.tag, db.cls, dc.cls FROM fact f, dc, db, da "
         "WHERE f.c = dc.id AND f.b = db.id AND f.a = da.id AND da.tag = 'a0007' AND db.cls < 5 AND dc.cls < 5")
    for sql in ("SELECT id FROM fact WHERE a = 1", "SELECT id FROM fact WHERE b = 1", "SELECT id FROM fact WHERE c = 1"):
        expect(db.send(sql).ok, "warm")
    want = db.send(q)
    expect(want.ok, "the query", "OK", want.text())
    r0, naive = S.cold(db, q)
    expect(naive["disk_reads"] > 700, "[test data] the FROM-order plan scans the fact table (%d reads)" % naive["disk_reads"], "> 700", naive["disk_reads"])
    expect(db.send("ANALYZE").ok, "analyze")
    edges = {("fact", "dc"), ("fact", "db"), ("fact", "da")}
    src = S.below_project(PM.explain(db, q))
    order = S.join_order(src)
    expect(sorted(order) == ["da", "db", "dc", "fact"], "every table once", "4 tables", order)
    expect(S.connected_order(order, edges), "[seed %d] no cross product in %s" % (ctx.seed, order), "each table linked to an earlier one", order)
    expect(order[0] == "da", "[seed %d] the table with the one-row condition comes first" % ctx.seed, "da first", order)
    steps = S.join_steps(src)
    expect(len(steps) == 3 and not any(s.name in ("NestedLoopJoin", "BlockNestedLoopJoin") for s in steps),
           "every step has an equality: no nested loops", "hash or index joins", [s.name for s in steps])
    r, st = S.cold(db, q)
    expect(sorted(r.rows) == sorted(want.rows), "the answer is the same", want.rows, r.rows)
    expect(st["disk_reads"] * 10 <= naive["disk_reads"], "at least 10x fewer reads than the %d of the FROM-order plan" % naive["disk_reads"],
           "<= %d" % (naive["disk_reads"] // 10), st["disk_reads"])
    # the choice of the first two tables does not depend on how the FROM list is written
    q2 = ("SELECT f.id, da.tag, db.cls, dc.cls FROM da, db, dc, fact f "
          "WHERE f.c = dc.id AND f.b = db.id AND f.a = da.id AND da.tag = 'a0007' AND db.cls < 5 AND dc.cls < 5")
    order2 = S.join_order(S.below_project(PM.explain(db, q2)))
    expect(order2[:2] == ["da", "fact"], "the same query written in another FROM order starts the same way", ["da", "fact"], order2)
    r2 = db.send(q2)
    expect(sorted(r2.rows) == sorted(want.rows), "and the same rows", want.rows, r2.rows)


def make_pair(db, rng, n_small=200, n_big=3000):
    for s in ("CREATE TABLE small (id INTEGER PRIMARY KEY, k INTEGER, tag TEXT)", "CREATE TABLE big (id INTEGER PRIMARY KEY, k INTEGER, tag TEXT)"):
        expect(db.send(s).ok, s)
    S.load(db, "small", ["(%d, %d, 's%d')" % (i, i, i) for i in range(n_small)])
    S.load(db, "big", ["(%d, %d, '%s')" % (i, rng.randrange(n_small), "t" * 100) for i in range(n_big)], batch=250)


def test_build_side_is_the_smaller_input(ctx):
    """P.5.4: in a hash join the second input is the build side, which has to fit in memory. Joining a 200-row table and a 3,000-row
    table on a column no index covers, the planner puts the small table second whichever way the query is written: the estimated rows
    of the second input are at most those of the first. Chapter 17's work-mem is the default 64 pages: the big table is over 90 pages,
    the small one 2, so the other order would spill."""
    rng = ctx.rng
    db = ctx.new_db()
    make_pair(db, rng)
    expect(db.send("ANALYZE").ok, "analyze")
    expect(S.table_stats(db, "big")["pages"] > 80, "[test data] big does not fit in work-mem / 2", "> 80", S.table_stats(db, "big")["pages"])
    for q in ("SELECT s.id, b.id FROM small s JOIN big b ON s.k = b.k", "SELECT s.id, b.id FROM big b JOIN small s ON s.k = b.k",
              "SELECT s.id, b.id FROM big b, small s WHERE s.k = b.k AND b.id < 2000"):
        src = S.below_project(PM.explain(db, q))
        expect(src.name == "HashJoin", "[seed %d] an equality join of two scans is a hash join" % ctx.seed, "HashJoin", src.text())
        build, probe = S.est(src.kids[1]), S.est(src.kids[0])
        expect(build <= probe, "the build (second) input has fewer estimated rows than the probe (first) input: %r" % q, "build <= probe", (build, probe))
        expect(PM.scan_of(PM.explain(db, q), "small") is not None and S.join_order(src) == ["big", "small"],
               "small is second in %r" % q, ["big", "small"], S.join_order(src))
    # reads: the order costs nothing extra and nothing spills
    q = "SELECT s.id, b.id FROM big b JOIN small s ON s.k = b.k"
    r, st = S.cold(db, q)
    expect(r.ok and st["temp_pages_written"] == 0, "the small build side fits: nothing spills", 0, st["temp_pages_written"])
    pages = S.table_stats(db, "big")["pages"] + S.table_stats(db, "small")["pages"]
    expect(st["disk_reads"] <= pages + 8, "each table is read once", "<= %d" % (pages + 8), st["disk_reads"])


def test_algorithm_by_cost(ctx):
    """P.6.2: with statistics `.set join auto` chooses each step's algorithm by cost: a probe of a unique key for one outer row is an
    index nested loop; two whole tables joined on an equality are a hash join; a join with no equality is a block nested loop.
    `.set join nested|block|hash|index` force the algorithm (with chapter 17's fallbacks), and `.set join auto` returns to the choice.
    The join order is still chosen by cost under a forced algorithm (the harness does not look at it there)."""
    rng = ctx.rng
    db = ctx.new_db()
    for s in ("CREATE TABLE a (id INTEGER PRIMARY KEY, v INTEGER)", "CREATE TABLE b (id INTEGER PRIMARY KEY, aid INTEGER, pad TEXT)",
              "CREATE INDEX b_aid ON b (aid)"):
        expect(db.send(s).ok, s)
    S.load(db, "a", ["(%d, %d)" % (i, rng.randrange(50)) for i in range(2000)])
    S.load(db, "b", ["(%d, %d, '%s')" % (i, rng.randrange(2000), "p" * 100) for i in range(3000)], batch=250)
    expect(db.send("ANALYZE").ok, "analyze")

    def steps(q):
        return [s.name for s in S.join_steps(S.below_project(PM.explain(db, q)))]

    one = "SELECT * FROM a JOIN b ON b.aid = a.id WHERE a.id = 7"
    expect(steps(one) == ["IndexNestedLoopJoin"], "[seed %d] one outer row found by key, an index on the inner join column" % ctx.seed,
           ["IndexNestedLoopJoin"], steps(one))
    big = "SELECT * FROM a JOIN b ON b.aid = a.id"
    expect(steps(big) == ["HashJoin"], "two whole tables on an equality", ["HashJoin"], steps(big))
    theta = "SELECT * FROM a JOIN b ON a.v < b.aid WHERE a.id < 20 AND b.id < 20"
    expect(steps(theta) == ["BlockNestedLoopJoin"], "no equality: a block nested loop", ["BlockNestedLoopJoin"], steps(theta))
    for mode, want in (("nested", "NestedLoopJoin"), ("block", "BlockNestedLoopJoin"), ("hash", "HashJoin"), ("index", "IndexNestedLoopJoin")):
        expect(db.send(".set join " + mode).ok, "set join")
        got = steps(one)
        expect(got == [want], ".set join %s forces %s" % (mode, want), [want], got)
        expect(sorted(S.join_order(S.below_project(PM.explain(db, one)))) == ["a", "b"], "both tables are joined", ["a", "b"], "?")
    expect(db.send(".set join hash").ok, "hash")
    expect(steps(theta) == ["BlockNestedLoopJoin"], "hash without an equality falls back to a block nested loop", ["BlockNestedLoopJoin"], steps(theta))
    expect(db.send(".set join index").ok, "index")
    expect(steps("SELECT * FROM a JOIN b ON a.v = b.id WHERE a.id < 5") == ["IndexNestedLoopJoin"], "index join on b's primary key", "?", "?")
    expect(steps("SELECT * FROM b JOIN a ON a.v = b.aid WHERE b.id < 5") == ["BlockNestedLoopJoin"],
           "index forced but a.v has no index: block nested loop", ["BlockNestedLoopJoin"], steps("SELECT * FROM b JOIN a ON a.v = b.aid WHERE b.id < 5"))
    expect(db.send(".set join auto").ok, "auto")
    expect(steps(one) == ["IndexNestedLoopJoin"], ".set join auto restores the choice by cost", ["IndexNestedLoopJoin"], steps(one))


def test_many_tables_use_a_greedy_order(ctx):
    """P.5.3: ten tables in a chain t1.nxt = t2.id, ..., t9.nxt = t10.id, written in a scrambled FROM order with one very selective
    condition. Above 8 tables the planner may not search every order, but it must still never join an unlinked table (here the chain
    links each table to a neighbor), and the answer must be right. The same chain of five tables (a full search) is checked too."""
    rng = ctx.rng
    n = 24
    db = ctx.new_db()
    nxt = {}
    for i in range(1, 11):
        expect(db.send("CREATE TABLE t%d (id INTEGER PRIMARY KEY, nxt INTEGER, w INTEGER)" % i).ok, "create")
        nxt[i] = [rng.randrange(n) for _ in range(n)]
        S.load(db, "t%d" % i, ["(%d, %d, %d)" % (k, nxt[i][k], k % 8) for k in range(n)])
    expect(db.send("ANALYZE").ok, "analyze")

    def check(tabs, w_value, label):
        names = ["t%d" % i for i in tabs]
        edges = {("t%d" % i, "t%d" % (i + 1)) for i in tabs if i + 1 in tabs}
        conds = ["t%d.nxt = t%d.id" % (i, i + 1) for i in tabs if i + 1 in tabs] + ["t%d.w = %d" % (tabs[-1] if tabs[-1] > tabs[0] else tabs[0], w_value)]
        shuffled = names[:]
        rng.shuffle(shuffled)
        q = "SELECT t%d.id, t%d.id FROM %s WHERE %s" % (tabs[0], tabs[-1], ", ".join(shuffled), " AND ".join(conds))
        order = S.join_order(S.below_project(PM.explain(db, q)))
        expect(sorted(order) == sorted(names), "[%s, seed %d] every table once" % (label, ctx.seed), sorted(names), order)
        expect(S.connected_order(order, edges), "[%s, seed %d] no cross product: %s" % (label, ctx.seed, order), "each table linked to an earlier one", order)
        # the model: follow the chain from every row of the first table
        want = []
        for k in range(n):
            x = k
            for i in tabs[:-1]:
                x = nxt[i][x]
            if x % 8 == w_value:
                want.append([str(k), str(x)])
        got = db.send(q, timeout=30)
        expect(got.ok and sorted(got.cells()) == sorted(want), "[%s, seed %d] the answer is the chain's" % (label, ctx.seed), sorted(want)[:5], sorted(got.cells())[:5])

    check(list(range(1, 11)), 3, "10 tables")
    check(list(range(3, 8)), 5, "5 tables")
