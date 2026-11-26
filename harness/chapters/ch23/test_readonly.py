"""Chapter 23: a secondary is read-only (Project P.2). Every command that would change the database is refused with ERR readonly and
changes nothing: no page, no log record. Every command that only reads keeps working, and sees what the primary committed."""
from dbtest.failover import lsn_of, status
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import same_pages, same_rows, sync
from dbtest.walmodel import Log, Table, run_batch

FLAGS = ["--page-size", "1024", "--pool-size", "32"]

# Well-formed writes of every kind P.2 lists. The operands name tables, indexes and rows that exist or do not: the refusal comes first.
WRITES = [
    "INSERT INTO t VALUES (900001, 1, 'x')",
    "INSERT INTO nosuch VALUES (1)",
    "UPDATE t SET v = v + 1 WHERE id = 1",
    "DELETE FROM t WHERE id = 1",
    "CREATE TABLE u (a INTEGER PRIMARY KEY)",
    "CREATE INDEX is_ ON t (s)",
    "CREATE UNIQUE INDEX iu ON t (s)",
    "DROP INDEX iv",
    "DROP TABLE t",
    "ANALYZE t",
    "ANALYZE",
    "VACUUM",
    "VACUUM t",
    ".table create u a:INTEGER b:TEXT",
    ".table drop t",
    ".insert t 900002 1 'x'",
    ".update t 1:0 900003 1 'x'",
    ".delete t 1:0",
    ".index create ix t s",
    ".index drop iv",
    ".btree create b INTEGER",
    ".btree insert b 1 2",
    ".btree delete b 1",
    ".btree bulkload b 1 10",
    ".hash create h INTEGER",
    ".hash insert h 1 2",
    ".hash delete h 1",
    ".heap insert 00ff",
    ".heap update 1:0 00ff",
    ".heap delete 1:0",
    ".page alloc",
    ".page free 3",
    ".page write 3 20 00ff",
    ".slot init 3",
    ".slot insert 3 00ff",
    ".slot update 3 0 00ff",
    ".slot delete 3 0",
    ".slot compact 3",
    ".checkpoint",
]

READS = [
    ("SELECT id, v, s FROM t ORDER BY id", "OK"),
    ("SELECT COUNT(*) FROM t WHERE v = 3", "OK"),
    ("EXPLAIN SELECT id FROM t WHERE v = 3", "OK"),
    (".scan t", "OK"),
    (".table list", "OK"),
    (".table describe t", "OK"),
    (".lookup t iv 3", "OK"),
    (".stats table t", "OK"),
    (".stats", "OK"),
    (".wal stats", "OK"),
    (".wal dump 3", "OK"),
    (".page count", "OK"),
    (".page lsn 1", "OK"),
    (".page read 1 0 4", "OK"),
    (".pool flush", "OK"),
    (".pool clear", "OK"),
    (".replication status", "OK"),
    (".replication stats", "OK"),
]


def test_every_write_is_refused_and_changes_nothing(ctx):
    """P.2: each write below answers ERR readonly on a secondary; afterwards its log, its page count, every page-LSN and its tables are untouched."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, rng, 40)
    s = cl.start_secondary("s1")
    sync(cl)
    before = (lsn_of(s.db), int(s.db.send(".page count").detail), Log(s.db).dump())
    pages = [Log(s.db).page_lsn(i) for i in range(1, before[1])]
    for sql in WRITES:
        r = s.db.send(sql)
        expect(r.kind == "ERR" and r.category == "readonly", "on a secondary: %s" % sql, "ERR readonly", trunc(r.text()))
        expect(not r.rows, "a refused write prints no rows", "no rows", trunc(r.text()))
    after = (lsn_of(s.db), int(s.db.send(".page count").detail), Log(s.db).dump())
    expect(after == before, "the refused writes wrote no log record and allocated no page", (before[0], before[1]), (after[0], after[1]))
    expect([Log(s.db).page_lsn(i) for i in range(1, before[1])] == pages, "no page-LSN changed", "unchanged", "changed")
    t.check(s.db, "after the refused writes", rng)
    same_rows(p.db, s.db, "after the refused writes")
    # the process is still a working secondary: the primary goes on, the secondary follows
    run_batch(p.db, t, rng, 15)
    sync(cl)
    t.check(s.db, "following after the refused writes", rng)
    same_pages(p.db, s.db, "following after the refused writes")
    # and nothing was refused on the primary
    r = p.db.send("INSERT INTO t VALUES (900100, 1, 'ok')")
    expect(r.status == "OK 1", "the same kind of write works on the primary", "OK 1", trunc(r.text()))


def test_reads_work_on_a_secondary(ctx):
    """P.2: commands that only read are not refused on a secondary."""
    rng = ctx.rng
    cl = ctx.cluster(FLAGS)
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, rng, 30)
    s = cl.start_secondary("s1")
    sync(cl)
    for sql, want in READS:
        r = s.db.send(sql, timeout=30)
        expect(r.kind == want, "on a secondary: %s" % sql, want, trunc(r.text()))
    st = status(s.db)
    expect(st["role"] == "secondary" and not st["diverged"], "still a healthy secondary", "secondary", st)


def test_a_write_is_refused_before_names_and_types_are_checked(ctx):
    """P.2: the refusal does not depend on the operands. A secondary that has no tables at all (its primary is not there) still says
    readonly, not name."""
    db = ctx.new_db(["--replicate-from", "127.0.0.1:1"] + FLAGS, data_dir=ctx.tmpdir())
    for sql in ("INSERT INTO nosuch VALUES (1)", "CREATE TABLE t (id INTEGER PRIMARY KEY)", "DROP TABLE nosuch",
                ".insert nosuch 1", ".table create t id:INTEGER"):
        r = db.send(sql)
        expect(r.kind == "ERR" and r.category == "readonly", sql, "ERR readonly", trunc(r.text()))
    r = db.send("SELECT id FROM nosuch")
    expect(r.kind == "ERR" and r.category == "name", "a read of a missing table is still a name error", "ERR name", trunc(r.text()))
