"""Chapter 14: cost of binding (Performance, Project P.9): catalog only, no table pages, limits, linear time."""
import time

from dbtest import protocol
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

SLOW = 60.0          # generous per-command timeout for the big requests (seconds)
WARM = [".table list", ".bind create index warm_up_ix on t (id)", ".bind drop index warm_up_ix"]


def _bind(db, src, timeout=SLOW):
    t0 = time.monotonic()
    r = db.send(".bind " + T.encode_arg(src), timeout=timeout)
    return r, time.monotonic() - t0


def _make(db, rows=0):
    expect(db.send(".table create t id:INTEGER:pk a:INTEGER b:REAL s:TEXT f:BOOLEAN").ok, "create t")
    expect(db.send(".table create u id:INTEGER x:INTEGER y:TEXT").ok, "create u")
    for i in range(rows):
        expect(db.send(".insert t %d %d %d.5 'row %d' true" % (i, i % 7, i, i)).ok, "insert")


def test_binding_reads_and_writes_no_pages_with_a_warm_catalog(ctx):
    """P.9: after the catalog is loaded, every .bind (accepted or refused) leaves every .stats counter at 0."""
    db = ctx.new_db(["--pool-size", "8"])
    _make(db, 600)
    for w in WARM:
        db.send(w)
    expect(db.send(".pool clear").ok, ".pool clear")
    expect(db.send(".stats reset").ok, ".stats reset")
    pages = db.send(".page count").status
    stmts = ["select * from t", "select a, count(*), sum(b) from t group by a having count(*) > 1 order by a",
             "select t.s, u.y from t join u on t.a = u.x where t.f", "insert into t values (1, 2, 3.5, 'x', true)",
             "update t set a = a + 1 where b > 2", "delete from t where s like 'r%'", "create table n (a integer)", "create index i2 on t (a, b)",
             "drop table u", "drop index t_pk", "analyze t", "explain select 1 from t", "declare c cursor for select id from t",
             "select nosuch from t", "select * from nope", "select 'a' + 1 from t", "select a, count(*) from t", "select id from t where id",
             "select", "select 1 from t where"]
    for _ in range(25):
        for src in stmts:
            db.send(".bind " + src)
    st = db.stats()
    expect(all(v == 0 for v in st.values()), "500 binds touched the disk manager or the pool", "every counter 0", st)
    expect(db.send(".page count").status == pages, "page count unchanged", pages, db.send(".page count").status)


def test_the_first_bind_after_a_restart_reads_the_catalog_not_the_tables(ctx):
    """P.9: a cold first .bind costs a handful of reads, whatever the size of the tables."""
    db = ctx.new_db()
    _make(db, 3000)
    expect(db.send(".pool flush").ok, "flush")
    pages = int(db.send(".page count").detail)
    db.restart()
    expect(db.send(".stats reset").ok, "reset")
    r = db.send(".bind select t.s, u.y from t join u on t.a = u.x group by t.s, u.y")
    expect(r.ok, "bind", "OK", r.text())
    reads = db.stats()["disk_reads"]
    expect(reads <= 12, "the catalog of two tables is a handful of pages", "<= 12 reads (file has %d pages)" % pages, reads)
    expect(pages > 40, "the table is much larger than what was read", "> 40 pages", pages)
    r = db.send(".bind create index i3 on t (a)")
    expect(r.ok, "bind create index")
    again = db.stats()["disk_reads"]
    expect(again <= 12, "the whole catalog, indexes included, is at most 12 pages here", "<= 12 reads in total", again)


def test_the_catalog_cache_follows_every_change(ctx):
    """A cached catalog must not go stale: create, drop and index changes are seen by the very next bind."""
    db = ctx.new_db()
    _make(db)
    for w in WARM:
        db.send(w)
    r = db.send(".bind select * from w")
    expect(r.kind == "ERR" and r.category == "name", "w does not exist yet", "ERR name", r.text())
    expect(db.send(".table create w a:TEXT").ok, "create w")
    r = db.send(".bind select a from w")
    expect(r.rows == ["| a:TEXT"], "w is visible at once", "| a:TEXT", r.text())
    expect(db.send(".table drop w").ok, "drop w")
    expect(db.send(".bind select a from w").category == "name", "w is gone at once", "ERR name")
    expect(db.send(".bind create index qq on t (a)").ok, "qq is free")
    expect(db.send(".index create qq t a").ok, "create the index")
    r = db.send(".bind create index qq on u (x)")
    expect(r.kind == "ERR" and r.category == "name", "the name qq is taken at once", "ERR name", r.text())
    expect(db.send(".index drop qq").ok, "drop the index")
    expect(db.send(".bind create index qq on u (x)").ok, "and free again", "OK")


def test_nesting_of_1000_levels_in_every_form(ctx):
    """Parentheses, NOT, unary minus and operator chains, 1,000 deep (chains 10,000 long), bind to the right type."""
    db = ctx.new_db()
    _make(db)
    n = 1000
    cases = [
        ("(" * n + "a" + ")" * n, "INTEGER"),
        ("NOT " * n + "f", "BOOLEAN"),
        ("- " * n + "a", "INTEGER"),
        ("(" * n + "a" + " + b)" * n, "REAL"),
        ("a" + " - a" * 10000, "INTEGER"),
        ("f" + " OR f" * 10000, "BOOLEAN"),
        ("f" + " AND f" * 10000, "BOOLEAN"),
        ("a" + " * 1.5" * 10000, "REAL"),
    ]
    for src, typ in cases:
        r, _ = _bind(db, "select %s as v from t" % src)
        expect(r.status == "OK" and r.rows == ["| v:" + typ], "nesting case %r..." % src[:20], "| v:" + typ, r.text()[:200])
    r, _ = _bind(db, "select 1 from t where " + "(" * n + "f" + ")" * n)
    expect(r.status == "OK", "deep WHERE", "OK", r.text()[:100])
    r, _ = _bind(db, "select 1 from t where " + "(" * n + "a" + ")" * n)
    expect(r.kind == "ERR" and r.category == "type", "a deep expression of the wrong type is still ERR type", "ERR type", r.text()[:100])
    expect(db.send(".ping").status == "OK pong", "alive")


def test_absurd_nesting_is_answered_not_fatal(ctx):
    """100,000 levels: a schema, ERR syntax or ERR capacity, but the process must answer and keep running."""
    db = ctx.new_db()
    _make(db)
    n = 100_000
    for src in ("(" * n + "a" + ")" * n, "NOT " * n + "f", "- " * n + "a", "(" * n):
        r, _ = _bind(db, "select %s from t" % src)
        expect(r.kind in ("OK", "ERR") and (r.kind == "OK" or r.category in ("syntax", "capacity")), "answer for %r..." % src[:10],
               "OK, ERR syntax or ERR capacity", r.text()[:100])
        expect(db.send(".ping").status == "OK pong", "still alive after %r..." % src[:10])


def test_wide_statements(ctx):
    """Flat lists of 50,000 items bind: select items, IN elements, VALUES rows, ORDER BY and GROUP BY keys; and 100 joined tables."""
    db = ctx.new_db()
    _make(db)
    n = 50_000
    r, _ = _bind(db, "select " + ", ".join("a + %d as c%d" % (i, i) for i in range(n)) + " from t")
    expect(r.status == "OK" and len(r.rows) == n, "50,000 select items", "OK + 50000 rows", r.text()[:100])
    r, _ = _bind(db, "select 1 from t where a in (" + ", ".join(str(i) for i in range(n)) + ")")
    expect(r.status == "OK", "50,000-element IN list", "OK", r.text()[:100])
    r, _ = _bind(db, "insert into u values " + ", ".join("(%d, %d, 'x')" % (i, i) for i in range(n)))
    expect(r.status == "OK", "50,000 VALUES rows", "OK", r.text()[:100])
    r, _ = _bind(db, "select 1 from t order by " + ", ".join("a desc, b" for _ in range(n // 2)))
    expect(r.status == "OK", "50,000 ORDER BY keys", "OK", r.text()[:100])
    r, _ = _bind(db, "select a, count(*) from t group by " + ", ".join(["a"] * n))
    expect(r.status == "OK", "50,000 GROUP BY expressions", "OK", r.text()[:100])
    r, _ = _bind(db, "select 1 from t where " + " and ".join("a = %d" % i for i in range(n)) + " and s")
    expect(r.kind == "ERR" and r.category == "type", "a type error at the end of a long conjunction", "ERR type", r.text()[:100])
    r, _ = _bind(db, "select 1 from t " + " ".join("join t t%d on t%d.a = t.a" % (i, i) for i in range(1, 101)))
    expect(r.status == "OK", "100 joined tables", "OK", r.text()[:100])
    r, _ = _bind(db, "select * from t " + " ".join("join u u%d on u%d.x = t.a" % (i, i) for i in range(1, 101)))
    expect(r.status == "OK" and len(r.rows) == 5 + 100 * 3, "star over 101 sources", "OK + 305 rows", r.text()[:100])


def test_time_grows_linearly_with_the_input(ctx):
    """Eight times the input must not cost more than about 25 times the time (a quadratic binder costs 64 times)."""
    db = ctx.new_db()
    _make(db)

    def shapes(n):
        return [
            "select " + ", ".join("a + %d" % i for i in range(n)) + " from t",
            "select " + " + ".join(["a"] * (n * 2)) + " from t",
            "select 1 from t where " + " or ".join("a = %d" % i for i in range(n)),
            "select 1 from t where a in (" + ", ".join(str(i) for i in range(n * 2)) + ")",
            "insert into u values " + ", ".join("(%d, 1, 'x')" % i for i in range(n)),
            "select 1 from t order by " + ", ".join("a desc" for _ in range(n)),
            "select a, " + ", ".join("sum(b) as s%d" % i for i in range(n)) + " from t group by a",
            "select * from t where " + " and ".join("(s like 'a%%' or f)" for _ in range(n)),
        ]
    base = 2500
    small, large = shapes(base), shapes(base * 8)
    for s, l in zip(small, large):
        ts = max(min(_bind(db, s)[1] for _ in range(2)), 0.05)
        r, tl = _bind(db, l)
        expect(r.status == "OK" or r.rows, "the large statement is accepted", "OK", r.text()[:100])
        expect(tl <= 25 * ts, "time for 8x the input (shape %r...)" % s[:24], "<= %.2fs" % (25 * ts), "%.2fs (small: %.2fs)" % (tl, ts))
