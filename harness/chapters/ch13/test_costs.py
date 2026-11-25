"""Chapter 13: cost of parsing (Performance, Project P.6): no pages, nesting limits, linear time."""
import time

from dbtest import astmodel as A
from dbtest import protocol
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

SLOW = 60.0          # generous per-command timeout for the big requests (seconds)


def _ast(db, src, timeout=SLOW):
    t0 = time.monotonic()
    r = db.send(".ast " + T.encode_arg(src), timeout=timeout)
    return r, time.monotonic() - t0


def _cell(r):
    return protocol.parse_row(r.rows[0])[0]


def test_parsing_reads_and_writes_no_pages(ctx):
    """.ast, even on large input or errors, leaves every .stats counter and the page count unchanged."""
    db = ctx.new_db(["--pool-size", "8"])
    expect(db.send(".table create t id:INTEGER v:TEXT").ok, "create")
    for i in range(50):
        expect(db.send(".insert t %d 'row %d'" % (i, i)).ok, "insert")
    expect(db.send(".pool clear").ok, ".pool clear")
    before, pages = db.stats(), db.send(".page count").status
    for src in ("select * from t", "select " + ", ".join("a%d" % i for i in range(3000)) + " from t",
                "select 1 from t where a in (" + ", ".join(["1"] * 5000) + ")", "select from", "select 1 # x",
                "insert into t values " + ", ".join(["(1, 'a')"] * 2000)):
        _ast(db, src)
    expect(db.stats() == before, "parsing must not touch the disk manager, the pool or the heap", before, db.stats())
    expect(db.send(".page count").status == pages, "page count unchanged", pages, db.send(".page count").status)


def test_nesting_of_1000_levels_in_every_form(ctx):
    """Parentheses, NOT, unary minus, function calls and operator chains, each 1,000 deep, parse correctly."""
    db = ctx.new_db()
    n = 1000
    cases = [
        ("(" * n + "1" + ")" * n, "(int 1)"),
        ("NOT " * n + "a", "(not " * n + "(col a)" + ")" * n),
        ("- " * n + "1", "(neg " * n + "(int 1)" + ")" * n),
        ("f(" * n + "1" + ")" * n, "(call f " * n + "(int 1)" + ")" * n),
        ("(" * n + "a" + " + b)" * n, None),
        ("a" + " - b" * 10000, None),
        ("a" + " OR b" * 10000, None),
        ("a" + " AND b" * 10000, None),
    ]
    for src, want in cases:
        r, _ = _ast(db, "select " + src + " from t")
        expect(r.status == "OK" and len(r.rows) == 1, "nesting case %r..." % src[:20], "OK", r.text()[:200])
        if want is not None:
            expect(A.norm(_cell(r)) == A.norm("(select (items %s) (from (table t)))" % want), "tree of %r..." % src[:20], want[:80], _cell(r)[:80])
    r, _ = _ast(db, "select " + "a" + " - b" * 10000 + " from t")
    expect(_cell(r).count("(-") == 10000, "10,000 left-associated subtractions", "10000 nodes", _cell(r).count("(-"))
    expect(db.send(".ping").status == "OK pong", "alive")


def test_absurd_nesting_is_answered_not_fatal(ctx):
    """100,000 parentheses: a database may parse it or answer ERR syntax, but it must answer and keep running."""
    db = ctx.new_db()
    n = 100_000
    for src in ("(" * n + "1" + ")" * n, "NOT " * n + "a", "- " * n + "1", "f(" * n + "1" + ")" * n, "(" * n):
        r, _ = _ast(db, "select " + src + " from t")
        expect(r.kind in ("OK", "ERR") and (r.kind == "OK" or r.category == "syntax"), "answer for %r..." % src[:10], "OK or ERR syntax", r.text()[:100])
        expect(db.send(".ping").status == "OK pong", "still alive after %r..." % src[:10])


def test_wide_statements(ctx):
    """Long flat lists (select items, IN elements, VALUES rows, ORDER BY keys) of 50,000 and 10,000 joins."""
    db = ctx.new_db()
    n = 50_000
    r, _ = _ast(db, "select " + ", ".join("c%d" % i for i in range(n)) + " from t")
    expect(r.status == "OK" and _cell(r).count("(col") == n, "50,000 select items", "OK", r.text()[:100])
    r, _ = _ast(db, "select 1 from t where a in (" + ", ".join(str(i) for i in range(n)) + ")")
    expect(r.status == "OK" and _cell(r).count("(int") == n + 1, "50,000-element IN list", "OK", r.text()[:100])
    r, _ = _ast(db, "insert into t values " + ", ".join("(%d, 'x')" % i for i in range(n)))
    expect(r.status == "OK" and _cell(r).count("(row") == n, "50,000 VALUES rows", "OK", r.text()[:100])
    r, _ = _ast(db, "select 1 from t order by " + ", ".join("c%d desc" % i for i in range(n)))
    expect(r.status == "OK" and _cell(r).count("(desc") == n, "50,000 ORDER BY keys", "OK", r.text()[:100])
    r, _ = _ast(db, "select 1 from t0 " + " ".join("join t%d on a = b" % i for i in range(1, 10001)))
    expect(r.status == "OK" and _cell(r).count("(join") == 10000, "a chain of 10,000 joins", "OK", r.text()[:100])
    r, _ = _ast(db, "select 1 from t where " + " and ".join("a%d = %d" % (i, i) for i in range(n // 2)) + " $")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:%d" % (len("select 1 from t where " + " and ".join("a%d = %d" % (i, i) for i in range(n // 2))) + 2)),
           "an error at the end of a long statement", "ERR at the $", r.status[-30:])


def test_time_grows_linearly_with_the_input(ctx):
    """Eight times the input must not cost more than about 25 times the time (a quadratic parser costs 64 times)."""
    db = ctx.new_db()

    def shapes(n):
        return [
            "select " + ", ".join("a + %d" % i for i in range(n)) + " from t",
            "select " + " + ".join(["a"] * (n * 2)) + " from t",
            "select 1 from t where " + " or ".join("a = %d" % i for i in range(n)),
            "select 1 from t where a in (" + ", ".join(str(i) for i in range(n * 2)) + ")",
            "insert into t values " + ", ".join("(%d, 'x', null)" % i for i in range(n)),
            "select 1 from t order by " + ", ".join("a%d desc" % i for i in range(n)),
            "select 1 from t0 " + " ".join("join t%d on a = b" % i for i in range(1, n)),
            "select " + ", ".join("sum(a%d) as s%d" % (i, i) for i in range(n)) + " from t",
        ]
    base = 2500
    small, large = shapes(base), shapes(base * 8)
    for s, l in zip(small, large):
        ts = max(min(_ast(db, s)[1] for _ in range(2)), 0.05)
        r, tl = _ast(db, l)
        expect(r.status == "OK", "the large statement is accepted", "OK", r.text()[:100])
        expect(tl <= 25 * ts, "time for 8x the input (shape %r...)" % s[:24], "<= %.2fs" % (25 * ts), "%.2fs (small: %.2fs)" % (tl, ts))
