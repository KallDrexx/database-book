"""Chapter 22: streaming (Project P.3, P.4): what a secondary holds once it has applied the primary's log, and when it shows a statement."""
from dbtest.driver import DBTimeout
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import (repl_stats, same_log, same_pages, same_rows, status, sync, table_rows, check_invariants)
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]


def _cluster(ctx, flags=FLAGS, secondaries=2, preload=0):
    cl = ctx.cluster(flags)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    if preload:
        run_batch(p.db, t, ctx.rng, preload)
    for i in range(secondaries):
        cl.start_secondary("s%d" % (i + 1))
    return cl, p, t


def test_secondaries_converge_with_the_primary(ctx):
    """P.3, P.4.3, P.6: writes on the primary (inserts, updates, deletes, constraint errors, over several batches) appear on two secondaries, which
    answer reads (the table, and the secondary index through SQL) exactly as the primary does. The invariants applied <= received <= primary hold."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, preload=30)           # the first batch is on the primary before the secondaries connect
    sync(cl)
    for rnd in range(4):
        run_batch(p.db, t, rng, 25)
        sync(cl)
        for n in ("s1", "s2"):
            t.check(cl.db(n), "round %d, %s" % (rnd, n), rng)
            same_rows(p.db, cl.db(n), "round %d, %s" % (rnd, n))
    st = status(p.db)
    expect(st["role"] == "primary" and st["connected"], "the primary reports a connected secondary", "primary, true", st)
    expect(st["applied_lsn"] == st["primary_lsn"] and st["received_lsn"] == st["primary_lsn"],
           "once both secondaries applied everything, the primary's own applied_lsn is its LSN", st["primary_lsn"], st)
    for n in ("s1", "s2"):
        s = status(cl.db(n))
        expect(s["role"] == "secondary" and s["connected"], "%s: role=secondary, connected=true" % n, "secondary, true", s)
        expect(s["applied_lsn"] == s["received_lsn"] == s["primary_lsn"] == st["primary_lsn"],
               "%s has applied everything the primary has" % n, st["primary_lsn"], s)


def test_the_log_and_the_pages_are_the_primarys(ctx):
    """P.3: a secondary's log holds the primary's records under the primary's LSNs, and a physical replica has the same page count and the
    same page-LSN in every page. Index lookups by meta-command return the same RIDs."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, preload=40)
    run_batch(p.db, t, rng, 40)
    sync(cl)
    for n in ("s1", "s2"):
        db = cl.db(n)
        same_log(p.db, db, n)
        same_pages(p.db, db, n)
        for v in rng.sample(range(0, 46), 5):
            a = p.db.send(".lookup t iv %d" % v)
            b = db.send(".lookup t iv %d" % v)
            expect(a.kind == "OK" and a.rows == b.rows and a.status == b.status,
                   "%s: `.lookup t iv %d` returns the same rows with the same RIDs" % (n, v), trunc(a.rows), trunc(b.rows))
        a, b = p.db.send(".table describe t"), db.send(".table describe t")
        expect(a.rows == b.rows, "%s: the same table description" % n, a.rows, b.rows)


def test_ddl_statistics_and_plans_are_replicated(ctx):
    """P.3: everything that changes pages replicates: tables and indexes created and dropped, ANALYZE statistics, and so the plans that
    use them. A secondary's EXPLAIN uses the index of a table the primary created after the secondary connected."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, secondaries=1, preload=10)
    s = cl.db("s1")
    sync(cl)
    for sql, want in (("CREATE TABLE u (a INTEGER PRIMARY KEY, b TEXT NOT NULL)", "OK"),
                      ("INSERT INTO u VALUES (1, 'x'), (2, 'y'), (3, 'z')", "OK 3"),
                      ("CREATE INDEX ub ON u (b)", "OK"),
                      ("CREATE TABLE gone (a INTEGER)", "OK"),
                      ("INSERT INTO gone VALUES (1)", "OK 1"),
                      ("DROP TABLE gone", "OK")):
        r = p.db.send(sql)
        expect(r.status == want, "on the primary: %s" % sql, want, trunc(r.text()))
    run_batch(p.db, t, rng, 20)
    sync(cl)
    expect(s.send("SELECT a, b FROM u ORDER BY a").rows == ["| 1|x", "| 2|y", "| 3|z"], "the new table and its rows are on the secondary", "3 rows", "?")
    expect(s.send(".table list").rows == p.db.send(".table list").rows, "the same tables (the dropped one is gone)", "same", "?")
    expect(s.send("SELECT * FROM gone").category == "name", "a dropped table is unknown on the secondary", "ERR name", "?")
    expect(any("IndexScan(u.ub)" in r for r in s.send("EXPLAIN SELECT a FROM u WHERE b = 'y'").rows),
           "the secondary plans an index scan on the index created after it connected", "IndexScan(u.ub)", "?")
    expect(p.db.send("ANALYZE").status == "OK", "ANALYZE on the primary", "OK", "?")
    sync(cl)
    for sql in ("EXPLAIN SELECT a FROM u WHERE b = 'y'", "EXPLAIN SELECT id FROM t WHERE v = 3"):
        a, b = p.db.send(sql), s.send(sql)
        expect(a.kind == "OK" and a.rows == b.rows, "after ANALYZE the secondary plans like the primary: %s" % sql, trunc(a.rows), trunc(b.rows))
    a, b = p.db.send(".stats table t"), s.send(".stats table t")
    expect(a.rows == b.rows and a.rows[0] == "| analyzed=true", "ANALYZE statistics are on the secondary too", trunc(a.rows), trunc(b.rows))
    p.db.send("DROP INDEX ub")
    sync(cl)
    expect(not any("IndexScan" in r for r in s.send("EXPLAIN SELECT a FROM u WHERE b = 'y'").rows), "a dropped index is gone from the plan", "SeqScan", "?")
    t.check(s, "after DDL", rng)


def test_accounting_of_records_and_bytes(ctx):
    """P.7, Performance 1: with one secondary that connects once and never falls out, each record is sent once and applied once, and the
    bytes sent are the sizes `.wal dump` shows. A secondary that connects to a long log is sent the whole log: LSN 1 on."""
    rng = ctx.rng
    cl, p, t = _cluster(ctx, secondaries=0, preload=60)      # 60 statements are in the log before the secondary exists
    cl.start_secondary("s1")
    sync(cl)
    run_batch(p.db, t, rng, 30)
    sync(cl)
    s = cl.db("s1")
    lsn = status(p.db)["primary_lsn"]
    dump = Log(p.db).dump()
    ps, ss = repl_stats(p.db), repl_stats(s)
    expect(dump[0][0] == 1, "no checkpoint or restart: the primary still holds its log from LSN 1", 1, dump[0])
    expect(ps["records_sent"] == lsn, "each record is sent once", lsn, ps)
    expect(ps["bytes_sent"] == sum(r[3] for r in dump), "bytes_sent is the sum of the record sizes of `.wal dump`", sum(r[3] for r in dump), ps)
    expect(ps["snapshots_sent"] == 0 and ps["snapshot_pages_sent"] == 0, "no snapshot was needed", 0, ps)
    expect(ss["records_applied"] == lsn == status(s)["applied_lsn"], "the secondary applied every record once", lsn, ss)
    expect(ss["snapshots_installed"] == 0 and ss["records_sent"] == 0, "and installed no snapshot", 0, ss)


def test_a_statement_appears_whole_or_not_at_all(ctx):
    """P.3.2: a secondary shows the changes of a statement all at once. A big INSERT, run with a pool of 4 frames so that the log is flushed
    many times before the statement ends, is polled on the secondary the whole time: the row count is only ever the old one or the new one."""
    flags = ["--page-size", "1024", "--pool-size", "4"]
    cl, p, t = _cluster(ctx, flags, secondaries=1, preload=10)
    s = cl.db("s1")
    sync(cl)
    base = int(s.send("SELECT COUNT(*) FROM t").cells()[0][0])
    n = 1500
    start = 10000
    sql = "INSERT INTO t VALUES " + ", ".join("(%d, 1, '%s')" % (start + i, "x" * 100) for i in range(n))
    p.db.send_raw(sql)
    seen = []
    while True:
        try:
            r = p.db.read_response(timeout=0.02)
            break
        except DBTimeout:
            pass
        seen.append(int(s.send("SELECT COUNT(*) FROM t", timeout=30).cells()[0][0]))
        st = status(s)
        check_invariants(st, "s1")
    expect(r.status == "OK %d" % n, "the primary ran the statement", "OK %d" % n, r.status)
    bad = sorted(set(seen) - {base, base + n})
    expect(not bad, "while the statement ran, the secondary held only whole states (%d polls)" % len(seen), "only %d or %d" % (base, base + n), bad[:5])
    sync(cl, timeout=60)
    expect(int(s.send("SELECT COUNT(*) FROM t").cells()[0][0]) == base + n, "afterwards the secondary holds all of it", base + n, "?")
    same_rows(p.db, s, "after the big statement")
