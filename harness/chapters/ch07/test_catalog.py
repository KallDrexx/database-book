"""Chapter 7: the catalog at scale, durability, and independence from the chapter 5 heap (Project P.3, P.7)."""
import re

from dbtest.heapmodel import expect, trunc
from dbtest.tablemodel import Tables, TableModel, rand_schema, rand_value


def test_a_hundred_tables_with_an_interleaved_workload(ctx):
    """100 tables; rows go to random tables; the list is sorted; every table scans right; half are dropped."""
    rng = ctx.rng
    db = ctx.new_db(["--pool-size", "32"])
    tb, m = Tables(db), TableModel()
    names = ["tab_%03d" % i for i in rng.sample(range(1000), 100)]
    for name in names:
        cols = rand_schema(rng)
        tb.create(name, cols)
        m.create(name, cols)
    m.check_catalog(tb, "after creating 100 tables")
    for _ in range(1500):
        name = rng.choice(names)
        vals = [rand_value(rng, t) for _n, t in m.schema[name]]
        m.add(name, tb.insert(name, vals), vals)
    m.check_all(tb, "after the interleaved inserts")
    db.restart(["--pool-size", "32"])
    m.check_all(tb, "after restart")
    for name in rng.sample(names, 50):
        tb.drop(name)
        m.drop(name)
    m.check_all(tb, "after dropping 50 tables")
    for i in range(20):                       # new tables next to the survivors
        name = "new_%02d" % i
        cols = rand_schema(rng)
        tb.create(name, cols)
        m.create(name, cols)
        vals = [rand_value(rng, t) for _n, t in cols]
        m.add(name, tb.insert(name, vals), vals)
    db.restart(["--pool-size", "32"])
    m.check_all(tb, "after the final restart")


def test_names_are_case_sensitive_and_listed_in_byte_order(ctx):
    db = ctx.new_db()
    tb = Tables(db)
    order = ["B", "_a", "a", "a_b", "a1", "ab", "b"]
    for n in reversed(order):
        tb.create(n, [("x", "INTEGER")])
    got = tb.names()
    exp = sorted(order, key=lambda n: n.encode())
    expect(got == exp, ".table list should be sorted by the bytes of the names", exp, got)


def test_unflushed_work_survives_graceful_exit_and_flushed_work_survives_a_crash(ctx):
    rng = ctx.rng
    db = ctx.new_db()
    tb, m = Tables(db), TableModel()
    for name in ("p", "q"):
        cols = rand_schema(rng)
        tb.create(name, cols)
        m.create(name, cols)
        for _ in range(60):
            vals = [rand_value(rng, t) for _n, t in cols]
            m.add(name, tb.insert(name, vals), vals)
    expect(db.send(".pool flush").ok, ".pool flush")
    db.crash()
    m.check_all(tb, "after kill -9 following a flush")
    cols = rand_schema(rng)
    tb.create("r", cols)
    m.create("r", cols)
    tb.drop("p")
    m.drop("p")
    vals = [rand_value(rng, t) for _n, t in cols]
    m.add("r", tb.insert("r", vals), vals)
    db.restart()
    m.check_all(tb, "after a graceful restart without a flush")


def test_an_empty_database_owns_no_pages_for_the_catalog(ctx):
    """Commands that only read the catalog allocate nothing; the first table creates it."""
    db = ctx.new_db()
    tb = Tables(db)
    for cmd in (".table list", ".scan nope", ".table describe nope", ".table drop nope", ".insert nope 1"):
        db.send(cmd)
    expect(tb.page_count() == 1, "a database that never held a table should still be one page long",
           1, tb.page_count())
    db.restart()
    db.send(".table list")
    expect(tb.page_count() == 1, "reading an empty catalog after a restart allocated pages", 1, tb.page_count())
    tb.create("t", [("a", "INTEGER")])
    expect(tb.page_count() > 1, "creating a table must allocate pages", "> 1", tb.page_count())


def test_the_chapter_5_heap_and_the_tables_do_not_disturb_each_other(ctx):
    """`.heap` keeps working on its own heap while tables exist, and a table drop leaves it alone."""
    db = ctx.new_db()
    tb = Tables(db)
    recs = {}
    for i in range(30):
        r = db.send(".heap insert %02x%02x" % (i, i))
        expect(r.ok and re.fullmatch(r"[0-9]+:[0-9]+", r.detail), ".heap insert", "OK <rid>", r.text())
        recs[r.detail] = "%02x%02x" % (i, i)
        if i == 10:
            tb.create("t", [("a", "INTEGER")])
        if i >= 10:
            tb.insert("t", [i])
    def heap_rows():
        r = db.send(".heap scan")
        expect(r.ok, ".heap scan", "OK <n> rows", r.text())
        return dict(tuple(c) for c in r.cells())
    expect(heap_rows() == recs, ".heap scan should list exactly the 30 heap records, not table rows",
           trunc(recs, 200), trunc(heap_rows(), 200))
    expect(sorted(c[0] for c in tb.scan("t")) == sorted(str(i) for i in range(10, 30)), ".scan t")
    tb.drop("t")
    db.restart()
    expect(heap_rows() == recs, ".heap scan after dropping the table and restarting", trunc(recs, 200),
           trunc(heap_rows(), 200))
    tb.create("u", [("a", "TEXT")])
    tb.insert("u", ["x"])
    expect(heap_rows() == recs, ".heap scan after creating another table")


def test_a_failed_command_changes_nothing(ctx):
    """P.5: a rejected create or insert leaves no row, no table and no page, even when a large value was valid."""
    db = ctx.new_db()
    tb = Tables(db)
    for cmd in (".table create t a:INTEGER b:BLOB", ".table create sys_t a:INTEGER", ".table create t a:INTEGER a:TEXT"):
        r = db.send(cmd)
        expect(r.kind == "ERR", cmd, "ERR", r.text())
    expect(tb.page_count() == 1, "a rejected .table create on an empty database allocated pages", 1, tb.page_count())
    tb.create("t", [("body", "TEXT"), ("n", "INTEGER")])
    tb.insert("t", ["ok", 1])
    before = tb.page_count()
    big = "'" + "b" * 20_000 + "'"
    for cmd, cat in ((".insert t %s 'x'" % big, "type"), (".insert t %s 1 2" % big, "type"),
                     (".insert t %s" % big, "type"), (".table create t c:INTEGER", "name"),
                     (".table create u c:INTEGER d:NOPE", "type")):
        r = db.send(cmd)
        expect(r.kind == "ERR" and r.category == cat, trunc(cmd, 60), "ERR %s" % cat, trunc(r.text()))
    expect(tb.page_count() == before, "a rejected command changed the page count", before, tb.page_count())
    expect(tb.names() == ["t"], ".table list after rejected commands", ["t"], tb.names())
    expect(tb.scan("t") == [["ok", "1"]], ".scan t after rejected inserts", [["ok", "1"]], tb.scan("t"))
