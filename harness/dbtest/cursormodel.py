"""Chapter 27 helpers: the tables and queries of the randomized cursor tests, and a driver that fetches from several cursors in a
random order and compares what they delivered with the SELECT's own rows (run in the same transaction, before anything else
happens)."""
from .heapmodel import expect, trunc
from .lockmodel import ok

N = 400
WORDS = ["x", "y", "zed", "w", "kappa", "o'brien", "pipe|d"]
FLAGS = ["--page-size", "1024", "--pool-size", "8"]

# (sql, exact): exact is True when the SELECT has a total order, so the cursor must give the same sequence
QUERIES = [
    ("SELECT id, a FROM t ORDER BY id", True),
    ("SELECT id FROM t WHERE a > 5 ORDER BY id", True),
    ("SELECT id, b FROM t WHERE c < 30 AND b <> 'x' ORDER BY id", True),
    ("SELECT a, id FROM t ORDER BY a, id", True),
    ("SELECT id FROM t ORDER BY c DESC, id", True),
    ("SELECT id, a FROM t WHERE a = 3 ORDER BY id", True),
    ("SELECT id FROM t ORDER BY id LIMIT 37 OFFSET 11", True),
    ("SELECT id FROM t ORDER BY b, id LIMIT 25", True),
    ("SELECT a, COUNT(*), SUM(c) FROM t GROUP BY a ORDER BY a", True),
    ("SELECT DISTINCT b FROM t ORDER BY b", True),
    ("SELECT t.id, u.w FROM t JOIN u ON t.c = u.id ORDER BY t.id", True),
    ("SELECT SUM(c), MAX(a), COUNT(a) FROM t", True),
    ("SELECT * FROM t", False),
    ("SELECT id, c FROM t WHERE b = 'x' AND a IS NULL", False),
    ("SELECT t.id, u.w FROM t, u WHERE t.a = u.id", False),
    ("SELECT id FROM t ORDER BY a", False),            # ties: the order among equal a is free
]


def load(db, rng):
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b TEXT, c INTEGER)")
    ok(db, "CREATE TABLE u (id INTEGER PRIMARY KEY, w TEXT)")
    ok(db, "CREATE INDEX t_a ON t (a)")
    ok(db, "INSERT INTO u VALUES " + ", ".join("(%d, '%s')" % (i, WORDS[i % len(WORDS)].replace("'", "''")) for i in range(50)), "OK 50")
    ids = list(range(1, N + 1))
    rng.shuffle(ids)
    for lo in range(0, N, 100):
        vals = []
        for i in ids[lo:lo + 100]:
            a = "NULL" if rng.random() < 0.1 else str(rng.randrange(0, 20))
            vals.append("(%d, %s, '%s', %d)" % (i, a, rng.choice(WORDS).replace("'", "''"), rng.randrange(0, 50)))
        ok(db, "INSERT INTO t VALUES " + ", ".join(vals), "OK %d" % len(vals))


def run_cursors(db, rng, queries, concurrent=None):
    """Declare a cursor for each query (after reading the SELECT's rows), then fetch from them in random order, calling
    concurrent() between fetches. Returns the number of FETCH commands issued and the rows each cursor returned."""
    want = {}
    cur = {}
    for k, (sql, exact) in enumerate(queries):
        r = ok(db, sql, "OK*")
        want[k] = r.rows
        ok(db, "DECLARE c%d CURSOR FOR %s" % (k, sql))
        cur[k] = []
    left = set(cur)
    fetches = 0
    while left:
        k = rng.choice(sorted(left))
        n = rng.choice([1, 1, 2, 3, 7, 10, 25, 64, 500])
        before = len(cur[k])
        r = db.send("FETCH %d FROM c%d" % (n, k))
        fetches += 1
        expect(r.kind == "OK" and r.status.startswith("OK ") and r.status.endswith(" rows"), "FETCH answers OK <k> rows", "OK <k> rows", trunc(r.text()))
        got = len(r.rows)
        expect(r.status == "OK %d rows" % got, "the count matches the rows", "OK %d rows" % got, r.status)
        expect(got <= n, "a FETCH %d returns at most %d rows" % (n, n), "<= %d" % n, got)
        cur[k] += r.rows
        total = len(want[k])
        if got < n:
            left.discard(k)
            expect(len(cur[k]) == total, "a short slice means the cursor ran out: %s" % trunc(queries[k][0], 60),
                   total, len(cur[k]))
        else:
            expect(len(cur[k]) <= total, "a cursor never returns more rows than its SELECT", "<= %d" % total, len(cur[k]))
            if len(cur[k]) == total:
                r = ok(db, "FETCH 1 FROM c%d" % k, "OK 0 rows")
                left.discard(k)
        if concurrent is not None:
            concurrent()
    for k, (sql, exact) in enumerate(queries):
        got, exp = cur[k], want[k]
        if exact:
            if got != exp:
                i = next((j for j, (a, b) in enumerate(zip(got, exp)) if a != b), min(len(got), len(exp)))
                expect(False, "the slices of %r equal the SELECT, row %d" % (trunc(sql, 70), i),
                       exp[i:i + 2], got[i:i + 2])
        else:
            expect(sorted(got) == sorted(exp), "the slices of %r are the rows of the SELECT" % trunc(sql, 70),
                   len(exp), len(got))
    return fetches, {k: len(v) for k, v in cur.items()}
