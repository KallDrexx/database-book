"""Chapter 18 against a model: the optimizer changes how rows are found and never which rows. Random conditions over an indexed table,
random UPDATE and DELETE statements, and random join queries are run with the optimizer on and off (and under every `.set join`
setting) and compared with brute-force models that know nothing about indexes or plans:
  - dbtest/joinmodel.py (chapter 17): a nested loop over the whole cross product;
  - the single-table conditions here use the same model on one range variable.
No expression in these tests can fail at run time (no division, no overflow), so every statement must succeed whatever the plan (P.3.4)."""
from dbtest import joinmodel as J
from dbtest import planmodel as PM
from dbtest import sqlmodel as M
from dbtest.assertions import rows_equal
from dbtest.gen import literal
from dbtest.heapmodel import expect

MODES = ("nested", "block", "index", "hash", "auto")
COLS = [("id", "INTEGER"), ("a", "INTEGER"), ("b", "INTEGER"), ("c", "INTEGER"), ("r", "REAL"), ("s", "TEXT"), ("f", "BOOLEAN"), ("k", "INTEGER")]
WORDS = ["", "a", "ab", "b", "bob", "cy", "q'r", "é", "x y"]
INDEXES = [("t_a", "a", ""), ("t_ab", "a, b", ""), ("t_bh", "b", " USING HASH"), ("t_r", "r", ""), ("t_s", "s", ""), ("t_f", "f", ""),
           ("t_cb", "c, b", ""), ("t_k", "k", ""), ("t_kh", "k", " USING HASH"), ("t_abh", "a, b", " USING HASH")]


class Between:
    def __init__(self, x, lo, hi):
        self.x, self.lo, self.hi = x, lo, hi

    def sql(self):
        return "%s BETWEEN %s AND %s" % (self.x.sql(), self.lo.sql(), self.hi.sql())

    def ev(self, env):
        x = self.x.ev(env)
        return M.and3(M.cmp(">=", x, self.lo.ev(env)), M.cmp("<=", x, self.hi.ev(env)))

    def rvs(self):
        return self.x.rvs()


class Not:
    def __init__(self, x):
        self.x = x

    def sql(self):
        return "NOT (%s)" % self.x.sql()

    def ev(self, env):
        return M.not3(self.x.ev(env))

    def rvs(self):
        return self.x.rvs()


class Plus:
    def __init__(self, l, r):
        self.l, self.r = l, r

    def sql(self):
        return "(%s + %s)" % (self.l.sql(), self.r.sql())

    def ev(self, env):
        return M.arith("+", self.l.ev(env), self.r.ev(env))

    def rvs(self):
        return self.l.rvs() | self.r.rvs()


def make_rows(rng, n):
    rows = []
    for i in range(n):
        def maybe(v, p=0.12):
            return None if rng.random() < p else v
        rows.append({"id": i, "a": maybe(rng.randint(-3, 10)), "b": maybe(rng.randint(0, 4)), "c": maybe(rng.randint(0, 3)),
                     "r": maybe(rng.choice([float(rng.randint(-3, 10)), rng.randint(-6, 20) / 2.0])), "s": maybe(rng.choice(WORDS)),
                     "f": maybe(rng.random() < .5), "k": maybe(rng.randint(0, 12))})
    return rows


def literal_for(rng, col, typ):
    """A literal for a comparison with `col`: usually of the column's type, sometimes of another one, sometimes NULL or an expression."""
    roll = rng.random()
    if roll < .05:
        return J.Const(None)
    if typ == "INTEGER":
        v = rng.randint(-4, 11)
        if roll < .17:
            return J.Const(v + rng.choice([0.0, .5]))            # a REAL literal against an INTEGER column: not a search condition
        if roll < .30:
            return Plus(J.Const(v - 1), J.Const(1))               # folds to a literal
        return J.Const(v)
    if typ == "REAL":
        v = rng.randint(-6, 20) / 2.0
        return J.Const(int(v)) if roll < .25 and v == int(v) else J.Const(v)
    if typ == "TEXT":
        return J.Const(rng.choice(WORDS))
    return J.Const(rng.random() < .5)


class Bool:
    """`l AND r` / `l OR r` with a constant side, to exercise the folding of booleans inside other conditions."""

    def __init__(self, op, x, const, left):
        self.op, self.x, self.const, self.left = op, x, const, left

    def sql(self):
        a, b = (J.Const(self.const).sql(), self.x.sql()) if self.left else (self.x.sql(), J.Const(self.const).sql())
        return "(%s %s %s)" % (a, self.op, b)

    def ev(self, env):
        a, b = (self.const, self.x.ev(env)) if self.left else (self.x.ev(env), self.const)
        return (M.and3 if self.op == "AND" else M.or3)(a, b)

    def rvs(self):
        return self.x.rvs()


def conjunct(rng, rv="t"):
    if rng.random() < .1:
        return Bool(rng.choice(["AND", "OR"]), conjunct(rng, rv), rng.random() < .5, rng.random() < .5)
    col, typ = rng.choice(COLS)
    ref = J.Ref(rv, col)
    k = rng.random()
    if k < .50:
        op = rng.choice(["=", "=", "<", "<=", ">", ">=", "<>"] if typ != "BOOLEAN" else ["=", "=", "<>", ">"])
        lit = literal_for(rng, col, typ)
        return J.Cmp(op, ref, lit) if rng.random() < .75 else J.Cmp(op, lit, ref)
    if k < .62 and typ != "BOOLEAN":
        return Between(ref, literal_for(rng, col, typ), literal_for(rng, col, typ))
    if k < .70:
        return J.IsNull(ref, rng.random() < .5)
    if k < .78:
        return Not(J.Cmp(rng.choice(["=", "<", ">="]), ref, literal_for(rng, col, typ)))
    if k < .85:
        c2, t2 = rng.choice([c for c in COLS if c[1] in ("INTEGER", "REAL")])
        return J.Cmp(rng.choice(["=", "<", ">="]), J.Ref(rv, rng.choice(["a", "b", "c", "k", "r"])), J.Ref(rv, c2) if t2 else J.Const(0))
    if k < .92 and typ == "INTEGER":
        return J.Cmp(rng.choice(["=", "<", ">"]), Plus(ref, J.Const(rng.randint(0, 3))), J.Const(rng.randint(-2, 12)))
    return J.Or(J.Cmp("=", ref, literal_for(rng, col, typ)), J.Cmp(">", J.Ref(rv, "b"), J.Const(rng.randint(0, 4))))


def conjuncts(rng, n=None):
    return [conjunct(rng) for _ in range(n or rng.choice([1, 1, 2, 2, 3, 4]))]


def setup(ctx, n=150):
    rng = ctx.rng
    db = ctx.new_db()
    rows = make_rows(rng, n)
    table = J.Table("t", COLS, rows)
    table.load(db)
    for name, cols, how in INDEXES:
        r = db.send("CREATE INDEX %s ON t (%s)%s" % (name, cols, how))
        expect(r.ok, "create index " + name, "OK", r.text())
    return db, table, rng


def run(db, sql, timeout=30):
    return db.send(sql, timeout=timeout)


def same_rows(db, sql, want, tag):
    r = run(db, sql)
    expect(r.status == "OK %d rows" % len(want), "%s: status of %r" % (tag, sql), "OK %d rows" % len(want), r.status)
    if not rows_equal(want, r.cells(), rowsort=True):
        expect(False, "%s: rows of %r" % (tag, sql), sorted(want, key=str)[:6], sorted(r.cells(), key=str)[:6])
    return r


def test_random_conditions_on_an_indexed_table(ctx):
    """P.3, P.4 and P.7: 400 random WHERE clauses of one to four conjuncts (search conditions of every kind and shape, flipped operands,
    BETWEEN, NOT, IS NULL, OR, arithmetic, REAL literals against INTEGER columns, NULL literals, constants) return the model's rows with
    the optimizer on and off, with ORDER BY ... LIMIT ... OFFSET, and for COUNT(*)."""
    db, table, rng = setup(ctx)
    sampled = indexed = 0
    for i in range(400):
        where = conjuncts(rng)
        q = J.Query([(table, "t", None, "join")], where, [J.Ref("t", "id")])
        want = q.result()
        sql = q.sql()
        if i % 5 == 0:                      # the test is only worth something if the plans really differ: sample them
            sampled += 1
            expect(db.send(".set opt on").ok, "set opt")
            indexed += bool(PM.explain(db, sql).find("IndexScan"))
        for opt in ("on", "off"):
            expect(db.send(".set opt " + opt).ok, "set opt")
            same_rows(db, sql, want, "[query %d, seed %d, opt %s]" % (i, ctx.seed, opt))
        if i % 4 == 0:
            ids = sorted(int(w[0]) for w in want)
            lim, off = rng.randint(0, 6), rng.randint(0, 5)
            for opt in ("on", "off"):
                expect(db.send(".set opt " + opt).ok, "set opt")
                r = run(db, sql + " ORDER BY id LIMIT %d OFFSET %d" % (lim, off))
                got = [int(c[0]) for c in r.cells()]
                expect(r.ok and got == ids[off:off + lim], "[query %d, seed %d, opt %s] ORDER BY id LIMIT %d OFFSET %d of %r" % (i, ctx.seed, opt, lim, off, sql),
                       ids[off:off + lim], got)
                r = run(db, sql.replace("SELECT t.id", "SELECT count(*)", 1))
                expect(r.cells() == [[str(len(ids))]], "[query %d, seed %d, opt %s] count of %r" % (i, ctx.seed, opt, sql), [[str(len(ids))]], r.cells())
    expect(indexed * 4 >= sampled, "at least a quarter of the random conditions should be read through an index", ">= %d of %d" % (sampled // 4, sampled), indexed)


def test_random_updates_and_deletes_keep_indexes_consistent(ctx):
    """P.4.8: UPDATE and DELETE with random conditions (so often through an index, often changing an indexed column) are applied once per row and
    leave every index consistent: after each batch the table equals the model, and every indexed column answers equality and range
    queries identically through its index (optimizer on) and by scanning (optimizer off)."""
    db, table, rng = setup(ctx, 120)
    rows = table.rows
    next_id = len(rows)
    for step in range(60):
        kind = rng.choice(["update", "update", "delete", "insert"])
        if kind == "insert":
            new = make_rows(rng, 8)
            for j, row in enumerate(new):
                row["id"] = next_id + j
            next_id += 8
            t2 = J.Table("t", COLS, new)
            r = db.send(t2.insert_sql(0, 8))
            expect(r.status == "OK 8", "insert", "OK 8", r.status)
            rows.extend(new)
            continue
        where = conjuncts(rng, rng.choice([1, 1, 2]))
        q = J.Query([(table, "t", None, "join")], where, [J.Ref("t", "id")])
        hit = {int(w[0]) for w in q.result()}
        wsql = " AND ".join(c.sql() for c in where)
        if kind == "delete":
            r = db.send("DELETE FROM t WHERE " + wsql)
            expect(r.status == "OK %d" % len(hit), "[step %d, seed %d] DELETE WHERE %s" % (step, ctx.seed, wsql), "OK %d" % len(hit), r.status)
            rows[:] = [row for row in rows if row["id"] not in hit]
        else:
            col = rng.choice(["a", "b", "c", "k", "r", "s", "f"])
            typ = dict(COLS)[col]
            if typ == "INTEGER":
                d = rng.randint(-2, 3)
                sql_value, apply = "%s + %d" % (col, d), (lambda v, d=d: None if v is None else v + d)
            else:
                nv = {"REAL": lambda: float(rng.randint(-3, 10)), "TEXT": lambda: rng.choice(WORDS), "BOOLEAN": lambda: rng.random() < .5}[typ]()
                sql_value, apply = literal(nv), (lambda v, nv=nv: nv)
            r = db.send("UPDATE t SET %s = %s WHERE %s" % (col, sql_value, wsql))
            expect(r.status == "OK %d" % len(hit), "[step %d, seed %d] UPDATE SET %s = %s WHERE %s" % (step, ctx.seed, col, sql_value, wsql), "OK %d" % len(hit), r.status)
            for row in rows:
                if row["id"] in hit:
                    row[col] = apply(row[col])
        if step % 10 == 9:
            check_table(db, rows, ctx, step)
            check_indexes(db, rng, rows, ctx, step)
    check_table(db, rows, ctx, "end")
    check_indexes(db, rng, rows, ctx, "end")
    db.restart()
    check_table(db, rows, ctx, "after a restart")
    check_indexes(db, rng, rows, ctx, "after a restart")


def check_table(db, rows, ctx, when):
    q = J.Query([(J.Table("t", COLS, rows), "t", None, "join")], [], None)
    for opt in ("on", "off"):
        expect(db.send(".set opt " + opt).ok, "set opt")
        same_rows(db, "SELECT * FROM t", q.result(), "[%s, seed %d, opt %s] the table" % (when, ctx.seed, opt))
    expect(db.send(".set opt on").ok, "set opt")


def check_indexes(db, rng, rows, ctx, when):
    t = J.Table("t", COLS, rows)
    for _ in range(25):
        col, typ = rng.choice([c for c in COLS if c[0] in ("id", "a", "b", "c", "r", "s", "f", "k")])
        lit = literal_for(rng, col, typ)
        if getattr(lit, "v", 0) is None:
            present = [row[col] for row in rows if row[col] is not None]
            if not present:
                continue
            lit = J.Const(rng.choice(present))
        op = rng.choice(["=", "=", "<", ">=", "<="] if typ != "BOOLEAN" else ["="])
        q = J.Query([(t, "t", None, "join")], [J.Cmp(op, J.Ref("t", col), lit)], [J.Ref("t", "id")])
        same_rows(db, q.sql(), q.result(), "[%s, seed %d] %s through its index" % (when, ctx.seed, col))
    for name, cols, _how in INDEXES:
        r = db.send(".index stats " + name)
        stats = dict(c[0].split("=") for c in r.cells())
        expect(r.ok and int(stats.get("entries", len(rows))) == len(rows), "[%s, seed %d] index %s has one entry per row" % (when, ctx.seed, name), len(rows), stats)


def test_order_and_limit_follow_the_plan(ctx):
    """P.7: whatever order a plan produces, it is the same every time while the table does not change, `LIMIT n OFFSET m` is the slice
    [m, m + n) of the statement without them, and an ORDER BY sorts stably: rows tied on every key keep the order the statement without
    ORDER BY returned. This holds for index scans too (their order is theirs to choose)."""
    db, table, rng = setup(ctx, 200)
    checked = 0
    while checked < 40:
        where = conjuncts(rng, rng.choice([1, 2]))
        wsql = " AND ".join(c.sql() for c in where)
        base = run(db, "SELECT id, b FROM t WHERE " + wsql)
        expect(base.ok, "plain select", "OK", base.text())
        rows = [tuple(c) for c in base.cells()]
        if len(rows) < 4:
            continue
        checked += 1
        again = [tuple(c) for c in run(db, "SELECT id, b FROM t WHERE " + wsql).cells()]
        expect(again == rows, "[seed %d] the same statement returns the same order: %s" % (ctx.seed, wsql), rows[:5], again[:5])
        lim, off = rng.randint(0, 5), rng.randint(0, 4)
        got = [tuple(c) for c in run(db, "SELECT id, b FROM t WHERE %s LIMIT %d OFFSET %d" % (wsql, lim, off)).cells()]
        expect(got == rows[off:off + lim], "[seed %d] LIMIT %d OFFSET %d is a slice of the unlimited result: %s" % (ctx.seed, lim, off, wsql), rows[off:off + lim], got)
        key = lambda row: (0, 0) if row[1] is None else (1, int(row[1]))
        want = sorted(rows, key=key)
        got = [tuple(c) for c in run(db, "SELECT id, b FROM t WHERE %s ORDER BY b" % wsql).cells()]
        expect(got == want, "[seed %d] ORDER BY b is stable over the unsorted order: %s" % (ctx.seed, wsql), want[:6], got[:6])
        got = [tuple(c) for c in run(db, "SELECT id, b FROM t WHERE %s ORDER BY b LIMIT %d OFFSET %d" % (wsql, lim + 1, off)).cells()]
        expect(got == want[off:off + lim + 1], "[seed %d] a top-N is stable too: %s" % (ctx.seed, wsql), want[off:off + lim + 1], got)


# ------------------------------------------------------------------------------------------------ joins

JOIN_INDEXES = [("a", "a", ""), ("r", "r", ""), ("ab", "a, b", ""), ("s", "s", " USING HASH"), ("b", "b", " USING HASH")]


def join_setup(ctx, sizes, indexes):
    rng = ctx.rng
    db = ctx.new_db()
    tables = [J.make_table(rng, "t%d" % (i + 1), n) for i, n in enumerate(sizes)]
    for t in tables:
        t.load(db)
        if indexes:
            for name, cols, how in JOIN_INDEXES:
                if rng.random() < .6:
                    r = db.send("CREATE INDEX %s_%s ON %s (%s)%s" % (t.name, name, t.name, cols, how))
                    expect(r.ok, "create index", "OK", r.text())
    return db, tables, rng


def extra_filters(rng, q, rvs):
    """Search conditions and constants for the range variables of the query (WHERE conjuncts that the optimizer pushes down)."""
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
        rv = rng.choice(rvs)
        roll = rng.random()
        if roll < .45:
            q.where.append(J.Cmp(rng.choice(["=", "<", ">=", "<="]), J.Ref(rv, "id"), J.Const(rng.randint(0, 25))))
        elif roll < .6:
            q.where.append(Between(J.Ref(rv, "a"), J.Const(rng.randint(0, 3)), J.Const(rng.randint(3, 8))))
        elif roll < .7:
            q.where.append(J.Cmp("=", J.Const(rng.randint(0, 2)), J.Const(rng.randint(0, 2))))
        elif roll < .8:
            q.where.append(J.Cmp("=", J.Ref(rv, "a"), J.Const(rng.randint(0, 7))))
        elif roll < .9:
            q.where.append(J.Cmp("=", J.Ref(rv, "s"), J.Const(rng.choice(J.WORDS))))
        else:
            q.where.append(J.Cmp("<", J.Ref(rv, "r"), Plus(J.Const(2), J.Const(3))))


def join_battery(ctx, sizes, n, indexes):
    db, tables, rng = join_setup(ctx, sizes, indexes)
    for i in range(n):
        while True:
            q = J.random_query(rng, tables)
            extra_filters(rng, q, [rv for _t, rv, _o, _h in q.items])
            try:
                want = q.result(1200)
            except J.TooBig:
                continue
            break
        sql = q.sql()
        for opt in ("on", "off"):
            expect(db.send(".set opt " + opt).ok, "set opt")
            for mode in MODES:
                expect(db.send(".set join " + mode).ok, "set join")
                same_rows(db, sql, want, "[join %d, seed %d, opt %s, join %s]" % (i, ctx.seed, opt, mode))


def test_random_joins_with_indexes(ctx):
    """P.5 and P.6 with joins: 25 random join queries over 2 to 4 range variables (JOIN chains, commas, self-joins), with extra search
    conditions on the join's tables and indexes on the join columns, return the model's rows under every combination of optimizer on or
    off and `.set join nested|block|index|hash|auto`."""
    join_battery(ctx, [14, 18, 22], 25, True)


def test_random_joins_without_indexes(ctx):
    """The same, with no index but the primary keys: pushed-down filters under every join algorithm, folded constants, Empty sources."""
    join_battery(ctx, [12, 20, 16], 20, False)
