"""Chapter 7: randomized workloads over several tables, checked against a model (Project P.3, P.4)."""
from dbtest.heapmodel import expect
from dbtest.tablemodel import Tables, TableModel, rand_schema, rand_value, lit

TYPES = ["INTEGER", "REAL", "TEXT", "BOOLEAN"]


def _row(rng, schema, big=0.0):
    out = []
    for _n, t in schema:
        if t == "TEXT" and rng.random() < big:
            out.append("".join(rng.choice("abcdefgh é日") for _ in range(rng.randint(2000, 9000))))
        else:
            out.append(rand_value(rng, t))
    return out


def _workload(ctx, flags, steps, restart_every):
    rng = ctx.rng
    db = ctx.new_db(flags)
    tb, m = Tables(db), TableModel()
    n_created = 0
    for step in range(1, steps + 1):
        where = "step %d" % step
        roll = rng.random()
        if roll < 0.06 or not m.schema:
            name = "t%d" % n_created
            n_created += 1
            cols = rand_schema(rng)
            tb.create(name, cols)
            m.create(name, cols)
        elif roll < 0.10 and len(m.schema) > 1:
            name = rng.choice(sorted(m.schema))
            tb.drop(name)
            m.drop(name)
        else:
            name = rng.choice(sorted(m.schema))
            schema = m.schema[name]
            vals = _row(rng, schema, big=0.02)
            m.add(name, tb.insert(name, vals), vals)
        if step % 150 == 0:
            m.check_all(tb, where)
        if step % 400 == 0:
            expect(db.send(".pool clear").ok, "pool clear")
        if step % restart_every == 0:
            db.restart(flags)
    m.check_all(tb, "end of workload")
    db.restart(flags)
    m.check_all(tb, "after the final restart")


def test_random_tables_default(ctx):
    """1,200 random creates, inserts and drops over mixed types, NULLs and big rows; restarts in between."""
    _workload(ctx, [], 1200, 500)


def test_random_tables_small_pages_small_pool(ctx):
    """The same at page size 1024 with an 8-frame pool, so rows overflow and the pool evicts all the time."""
    _workload(ctx, ["--page-size", "1024", "--pool-size", "8", "--eviction", "lru"], 700, 350)


def test_every_type_round_trips(ctx):
    """Edge values of each type survive insert and scan (the literals of chapter 2)."""
    db = ctx.new_db()
    tb, m = Tables(db), TableModel()
    cols = [("i", "INTEGER"), ("r", "REAL"), ("t", "TEXT"), ("b", "BOOLEAN")]
    tb.create("edge", cols)
    m.create("edge", cols)
    rows = [
        [-2**63, 0.0, "", False], [2**63 - 1, -0.0, "a'b", True], [0, 1e300, "x|y\\z", None],
        [None, 5e-324, "line1\nline2", True], [1, -1.5, "é日本\U0001f642", False],
        [None, None, None, None], [-1, 123456.789, " leading and trailing ", True],
    ]
    for r in rows:
        m.add("edge", tb.insert("edge", r), r)
    m.check_table(tb, "edge", "edge values")
    # An INTEGER literal is accepted in a REAL column and reads back as a REAL.
    r = db.send(".insert edge 1 7 'int into real' true")
    expect(r.ok, "an INTEGER literal must be accepted for a REAL column", "OK <rid>", r.text())
    m.add("edge", r.detail, [1, 7.0, "int into real", True])
    m.check_table(tb, "edge", "after the coerced insert")
    db.restart()
    m.check_table(tb, "edge", "after restart")


def test_large_rows_use_overflow_and_round_trip(ctx):
    """A 300 KB TEXT value and many medium ones come back byte for byte, and survive restart."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "4096"])
    tb, m = Tables(db), TableModel()
    cols = [("id", "INTEGER"), ("body", "TEXT")]
    tb.create("docs", cols)
    m.create("docs", cols)
    for i, size in enumerate([300_000, 5000, 100, 70_000, 2000, 9000]):
        body = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz é") for _ in range(size))
        m.add("docs", tb.insert("docs", [i, body]), [i, body])
    m.check_table(tb, "docs", "large rows")
    db.restart()
    m.check_table(tb, "docs", "large rows after restart")
