"""Chapter 12: cost of tokenizing (Performance, Project P.5): no pages, linear time."""
import time

from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

BIG = 1_000_000          # bytes of SQL text: the largest request any chapter asks a database to take is 4 MiB
SLOW = 60.0              # generous per-command timeout for the big requests (seconds)


def test_tokenizing_reads_and_writes_no_pages(ctx):
    """.tokens, even on large input or errors, leaves every .stats counter and the page count unchanged."""
    db = ctx.new_db(["--pool-size", "8"])
    expect(db.send(".table create t id:INTEGER v:TEXT").ok, "create")
    for i in range(50):
        expect(db.send(".insert t %d 'row %d'" % (i, i)).ok, "insert")
    expect(db.send(".pool clear").ok, ".pool clear")
    before, pages = db.stats(), db.send(".page count").status
    for src in ("select * from t", "x" * 50_000, "'" + "ab" * 30_000 + "'", "1 2 3 'x", "# bad", " ".join("a%d" % i for i in range(3000))):
        db.send(".tokens " + src, timeout=SLOW)
    after = db.stats()
    expect(after == before, "tokenizing must not touch the disk manager, the pool or the heap", before, after)
    expect(db.send(".page count").status == pages, "page count unchanged", pages, db.send(".page count").status)
    db.send(".stats reset")
    db.send(".tokens select 1")
    zero = db.stats()
    expect(all(zero.get(k, 0) == 0 for k in ("disk_reads", "disk_writes", "pool_hits", "pool_misses", "evictions", "dirty_writes")),
           "after .stats reset a tokenizing request counts nothing", "all zero", zero)


def _timed(db, src, want_rows=None, want_err_at=None):
    t0 = time.monotonic()
    r = db.send(".tokens " + T.encode_arg(src), timeout=SLOW)
    dt = time.monotonic() - t0
    if want_err_at:
        expect(r.kind == "ERR" and r.status.endswith(" at " + want_err_at), "error position", "... at " + want_err_at, r.status)
    else:
        expect(r.status == "OK", "a large valid statement is accepted", "OK", r.status)
        if want_rows is not None:
            expect(r.rows == want_rows, "rows of the large statement", want_rows[:3], r.rows[:3])
    return dt


def test_one_megabyte_statements_in_every_shape(ctx):
    """A 1 MB request of each lexical shape is answered within the timeout, with the right tokens or position."""
    db = ctx.new_db()
    n = BIG
    _timed(db, "'" + "x" * (n - 2) + "'", ["| STRING " + "x" * (n - 2), "| EOF"])                       # one huge string
    k = (n - 2) // 2
    _timed(db, "'" + "''" * k + "'", ["| STRING " + "'" * k, "| EOF"])                                   # a string that is all escapes
    _timed(db, "a" * n, ["| IDENT " + "a" * n, "| EOF"])                                                 # one huge identifier
    _timed(db, "/*" + "*" * (n - 4) + "*/ z", ["| IDENT z", "| EOF"])                                    # one huge block comment
    _timed(db, "-- " + "c" * n, ["| EOF"])                                                               # one huge line comment
    _timed(db, "1" * n, ["| INTEGER " + "1" * n, "| EOF"])                                               # one huge integer
    _timed(db, "'" + "x" * n, want_err_at="1:1")                                                         # unterminated string
    _timed(db, '"' + "x" * n, want_err_at="1:1")                                                         # unterminated identifier
    _timed(db, "/* " * (n // 3), want_err_at="1:1")                                                       # openers, never closed
    _timed(db, "\n" * (n // 2) + "#", want_err_at="%d:1" % (n // 2 + 1))                                # 500,000 lines (each is 2 bytes in the argument), then an error
    _timed(db, " " * n + "#", want_err_at="1:%d" % (n + 1))                                              # one long line, then an error
    _timed(db, "'' '" + "x" * n, want_err_at="1:4")                                                      # '' then an unterminated string


def test_a_statement_of_a_third_of_a_million_tokens(ctx):
    """SELECT 1, 1, 1, ... up to 1,000,000 bytes: about 666,000 rows come back, in order."""
    db = ctx.new_db()
    body = "1, " * ((BIG - 10) // 3) + "1"
    rows = ["| KEYWORD SELECT"] + ["| INTEGER 1", "| PUNCT ,"] * ((BIG - 10) // 3) + ["| INTEGER 1", "| EOF"]
    _timed(db, "SELECT " + body, rows)


def test_time_grows_linearly_with_the_input(ctx):
    """Eight times the input must not cost more than about 25 times the time (a quadratic lexer costs 64 times)."""
    db = ctx.new_db()

    def shapes(n):
        return [
            "'" + "''" * (n // 4) + "' x",
            "/* " * (n // 6) + "*/ x",
            "a" * n,
            "1, " * (n // 3),
            "\n".join(["x y"] * (n // 4)),
            "'" + "ab" * (n // 2),
            "/**/ " * (n // 5) + "x",
        ]
    small, large = shapes(BIG // 8), shapes(BIG)
    for s, l in zip(small, large):
        ts = max(min(_time_any(db, s) for _ in range(2)), 0.05)
        tl = _time_any(db, l)
        expect(tl <= 25 * ts, "time for 8x the input (shape %r...)" % s[:12], "<= %.2fs" % (25 * ts), "%.2fs (small: %.2fs)" % (tl, ts))


def _time_any(db, src):
    t0 = time.monotonic()
    r = db.send(".tokens " + T.encode_arg(src), timeout=SLOW)
    expect(r.kind in ("OK", "ERR"), "the database answered", "OK or ERR", r.status)
    return time.monotonic() - t0
