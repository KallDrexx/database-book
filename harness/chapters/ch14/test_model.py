"""Chapter 14: seeded random statements whose answer is known by construction (expected schema or error category)."""
from dbtest import bindmodel as M
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

FUNCS_NUM = ("sum", "avg")


def _setup(ctx, tables=3):
    db = ctx.new_db()
    schema = M.Schema(ctx.rng, tables)
    for c in schema.create_commands():
        expect(db.send(c).ok, "setup %s" % c)
    return db, schema


def _scope(rng, schema):
    """1 to 3 range variables over random tables, some aliased, some not (a table at most once unless aliased)."""
    n = rng.randint(1, 3)
    scope, used = [], set()
    for i in range(n):
        t = rng.choice(schema.tables)[0]
        if t in used or rng.random() < 0.5:
            rv = "r%d" % i
        else:
            rv = t
        used.add(t)
        scope.append((rv, t))
    return scope


def _from(scope, rng):
    parts = []
    for i, (rv, t) in enumerate(scope):
        ref = t if rv == t else "%s %s%s" % (t, rng.choice(["", "as "]), rv)
        parts.append(ref)
    return parts


def _from_clause(scope, rng, gen):
    """Mix of commas and JOIN ... ON, the ON condition bound to the tables so far."""
    refs = _from(scope, rng)
    out = refs[0]
    visible = [scope[0]]
    for i in range(1, len(refs)):
        if rng.random() < 0.5:
            visible = [scope[i]]
            out += ", " + refs[i]
        else:
            visible.append(scope[i])
            sub = M.ExprGen(rng, gen.schema, visible)
            out += " %sjoin %s on %s" % (rng.choice(["", "inner "]), refs[i], sub.expr("BOOLEAN", 2))
    return out


def test_random_queries_have_the_schema_they_were_built_with(ctx):
    """Expressions of a known type in a random FROM: the answer is `k<i>:<TYPE>` per item, in order."""
    db, schema = _setup(ctx)
    rng = ctx.rng
    for _ in range(250):
        scope = _scope(rng, schema)
        gen = M.ExprGen(rng, schema, scope)
        items, want = [], []
        for i in range(rng.randint(1, 5)):
            typ = rng.choice(M.TYPES)
            items.append("%s as k%d" % (gen.expr(typ, rng.randint(0, 4)), i))
            want.append("| k%d:%s" % (i, typ))
        sql = "select %s from %s" % (", ".join(items), _from_clause(scope, rng, gen))
        if rng.random() < 0.5:
            sql += " where " + gen.expr("BOOLEAN", 3)
        if rng.random() < 0.3:
            sql += " order by k0, %s desc" % gen.expr("INTEGER", 1)
        if rng.random() < 0.3:
            sql += " limit %d offset %d" % (rng.randint(0, 99), rng.randint(0, 99))
        r = db.send(".bind " + T.encode_arg(sql))
        expect(r.status == "OK" and r.rows == want, "bind of %s" % sql, "\n".join(want + ["OK"]), r.text())


def test_one_planted_error_is_reported_in_its_category(ctx):
    """A valid query with exactly one error planted in an item or in WHERE: ERR <that category>, no rows."""
    db, schema = _setup(ctx)
    rng = ctx.rng
    for _ in range(300):
        scope = _scope(rng, schema)
        gen = M.ExprGen(rng, schema, scope)
        typ = rng.choice(M.TYPES)
        sql_bad, cat = rng.choice(M.bad_variants(gen, typ, rng.randint(0, 3)))
        items = [gen.expr(rng.choice(M.TYPES), 2) + " as g%d" % i for i in range(rng.randint(0, 2))]
        where = ""
        if rng.random() < 0.4:
            where = " where " + sql_bad
            sql_bad = "1"
        pos = rng.randint(0, len(items))
        items.insert(pos, sql_bad + " as bad")
        sql = "select %s from %s%s" % (", ".join(items), ", ".join(_from(scope, rng)), where)
        r = db.send(".bind " + T.encode_arg(sql))
        expect(r.kind == "ERR" and r.category == cat and not r.rows, "bind of %s" % sql, "ERR " + cat, r.text())
    # a WHERE that is well typed but not BOOLEAN
    for _ in range(60):
        scope = _scope(rng, schema)
        gen = M.ExprGen(rng, schema, scope)
        typ = rng.choice(["INTEGER", "REAL", "TEXT"])
        sql = "select 1 from %s where %s" % (", ".join(_from(scope, rng)), gen.expr(typ, rng.randint(0, 3)))
        r = db.send(".bind " + T.encode_arg(sql))
        expect(r.kind == "ERR" and r.category == "type", "non-BOOLEAN WHERE: %s" % sql, "ERR type", r.text())


def _agg_item(rng, schema, table, cols):
    """(sql, name, type) of one aggregate over a random column."""
    c, t = rng.choice(cols)
    fn = rng.choice(["count", "sum", "avg", "min", "max"])
    if fn in FUNCS_NUM and t not in M.NUM:
        fn = rng.choice(["count", "min", "max"])
    typ = {"count": "INTEGER", "avg": "REAL"}.get(fn, t)
    return "%s(%s)" % (fn, c), fn, typ


def test_grouped_queries(ctx):
    """GROUP BY over a random column subset: grouped columns and aggregates pass, any other column is ERR type."""
    db, schema = _setup(ctx)
    rng = ctx.rng
    for _ in range(250):
        table, cols = rng.choice(schema.tables)
        group = rng.sample(cols, rng.randint(1, len(cols) - 1))
        rest = [c for c in cols if c not in group]
        items, want = [], []
        for _ in range(rng.randint(1, 4)):
            k = rng.randrange(4)
            if k == 0:
                c, t = rng.choice(group)
                items.append(c)
                want.append("| %s:%s" % (c, t))
            elif k == 1:
                sql, name, typ = _agg_item(rng, schema, table, cols)
                items.append(sql)
                want.append("| %s:%s" % (name, typ))
            elif k == 2:
                sql, name, typ = _agg_item(rng, schema, table, cols)
                items.append("%s as a%d" % (sql, len(items)))
                want.append("| a%d:%s" % (len(items) - 1, typ))
            else:
                nums = [c for c in group if c[1] in M.NUM]
                if not nums:
                    continue
                c, t = rng.choice(nums)
                items.append("%s * 2 + 1 as e%d" % (c, len(items)))
                want.append("| e%d:%s" % (len(items) - 1, t))
        if not items:
            continue
        tail = " group by " + ", ".join(c for c, _ in group)
        if rng.random() < 0.3:
            tail += " having count(*) > 1"
        if rng.random() < 0.3:
            tail += " order by %s, count(*) desc" % group[0][0]
        sql = "select %s from %s%s" % (", ".join(items), table, tail)
        r = db.send(".bind " + sql)
        expect(r.status == "OK" and r.rows == want, "bind of %s" % sql, "\n".join(want + ["OK"]), r.text())
        # now an ungrouped column, bare, in an expression, in HAVING or in ORDER BY
        c, _t = rng.choice(rest)
        where = rng.choice(["item", "expr", "having", "order"])
        bad = {"item": "select %s, %s from %s%s" % (", ".join(items), c, table, tail),
               "expr": "select %s, %s + 1 from %s%s" % (", ".join(items), c, table, tail),
               "having": "select %s from %s group by %s having %s is null" % (", ".join(items), table, ", ".join(x for x, _ in group), c),
               "order": "select %s from %s group by %s order by %s" % (", ".join(items), table, ", ".join(x for x, _ in group), c)}[where]
        if where in ("expr",) and dict(cols)[c] not in M.NUM:
            bad = bad.replace("%s + 1" % c, "%s is null" % c)
        r = db.send(".bind " + bad)
        expect(r.kind == "ERR" and r.category == "type" and not r.rows, "ungrouped column: %s" % bad, "ERR type", r.text())
        # the same column inside an aggregate is fine
        ok = "select %s, count(%s) from %s group by %s" % (group[0][0], c, table, ", ".join(x for x, _ in group))
        r = db.send(".bind " + ok)
        expect(r.status == "OK" and r.rows[-1] == "| count:INTEGER", "inside an aggregate: %s" % ok, "OK", r.text())


def _lit(rng, typ, null_ok=True):
    if null_ok and rng.random() < 0.1:
        return "NULL"
    return {"INTEGER": lambda: str(rng.randint(-1000, 1000)),
            "REAL": lambda: rng.choice(["1.5", "-2.25", "0.0", "3e2"]),
            "TEXT": lambda: rng.choice(["'a'", "'b c'", "''"]),
            "BOOLEAN": lambda: rng.choice(["true", "false"])}[typ]()


def _wrong(rng, typ):
    """A literal that may not be stored in a column of type `typ` (INTEGER is accepted for REAL)."""
    if typ == "REAL":
        return rng.choice(["'x'", "true"])
    if typ == "INTEGER":
        return rng.choice(["1.5", "'x'", "false", "2e3"])
    if typ == "TEXT":
        return rng.choice(["1", "1.5", "true"])
    return rng.choice(["1", "0", "'true'", "1.5"])


def test_insert_update_delete(ctx):
    """DML: every storable value binds; one value of the wrong type, or a wrong arity, is ERR type; unknown names ERR name."""
    db, schema = _setup(ctx)
    rng = ctx.rng
    for _ in range(300):
        table, cols = rng.choice(schema.tables)
        kind = rng.choice(["insert", "insert-list", "update", "delete"])
        if kind == "insert":
            vals = [_lit(rng, t) for _, t in cols]
            if rng.random() < 0.5:
                sql, cat = "insert into %s values (%s)" % (table, ", ".join(vals)), None
            else:
                k = rng.randrange(len(cols))
                bad = vals[:]
                bad[k] = _wrong(rng, cols[k][1])
                sql, cat = "insert into %s values (%s)" % (table, ", ".join(bad)), "type"
        elif kind == "insert-list":
            pick = rng.sample(cols, rng.randint(1, len(cols)))
            rows = [", ".join(_lit(rng, t) for _, t in pick) for _ in range(rng.randint(1, 3))]
            head = "insert into %s (%s) values " % (table, ", ".join(c for c, _ in pick))
            r = rng.random()
            if r < 0.4:
                sql, cat = head + ", ".join("(%s)" % x for x in rows), None
            elif r < 0.6:
                sql, cat = head + ", ".join("(%s)" % x for x in rows) + ", (%s, 1)" % rows[0], "type"
            elif r < 0.8:
                sql = head[:-len("values ")].replace("(", "(nosuch, ", 1) + "values " + ", ".join("(%s, 1)" % x for x in rows)
                cat = "name"
            else:
                c, t = pick[0]
                bad_rows = rows[:]
                bad_rows[-1] = ", ".join([_wrong(rng, t)] + bad_rows[-1].split(", ")[1:]) if len(pick) > 1 else _wrong(rng, t)
                sql, cat = head + ", ".join("(%s)" % x for x in bad_rows), "type"
        elif kind == "update":
            sets = rng.sample(cols, rng.randint(1, 2))
            good = ", ".join("%s = %s" % (c, _lit(rng, t)) for c, t in sets)
            c, t = sets[0]
            r = rng.random()
            if r < 0.5:
                sql, cat = "update %s set %s" % (table, good), None
            elif r < 0.7:
                sql, cat = "update %s set %s = %s" % (table, c, _wrong(rng, t)), "type"
            elif r < 0.85:
                sql, cat = "update %s set nosuch = 1" % table, "name"
            else:
                sql, cat = "update %s set %s where %s" % (table, good, _lit(rng, "INTEGER", False)), "type"
        else:
            gen = M.ExprGen(rng, schema, [(table, table)])
            r = rng.random()
            if r < 0.5:
                sql, cat = "delete from %s where %s" % (table, gen.expr("BOOLEAN", 3)), None
            elif r < 0.75:
                sql, cat = "delete from %s where %s" % (table, gen.expr(rng.choice(["INTEGER", "TEXT"]), 2)), "type"
            else:
                sql, cat = "delete from %s where %s = nosuch" % (table, gen.expr("INTEGER", 1)), "name"
        r = db.send(".bind " + T.encode_arg(sql))
        if cat is None:
            expect(r.status == "OK" and not r.rows, "bind of %s" % sql, "OK", r.text())
        else:
            expect(r.kind == "ERR" and r.category == cat and not r.rows, "bind of %s" % sql, "ERR " + cat, r.text())


def test_the_binder_sees_every_catalog_change_at_once(ctx):
    """Tables created, dropped and re-created with other types between binds, with restarts: no stale answers."""
    db = ctx.new_db()
    rng = ctx.rng
    model = {}                                   # name -> [(col, type)]
    for step in range(120):
        r = rng.random()
        name = "t%d" % rng.randrange(6)
        if r < 0.3 and name not in model:
            cols = [("a", rng.choice(M.TYPES)), ("b", rng.choice(M.TYPES))]
            expect(db.send(".table create %s a:%s b:%s" % (name, cols[0][1], cols[1][1])).ok, "create")
            model[name] = cols
        elif r < 0.5 and name in model:
            expect(db.send(".table drop " + name).ok, "drop")
            del model[name]
        elif r < 0.55:
            db.restart()
        sql = "select * from %s" % name
        r = db.send(".bind " + sql)
        if name in model:
            want = ["| %s:%s" % c for c in model[name]]
            expect(r.status == "OK" and r.rows == want, "step %d: %s" % (step, sql), want, r.text())
        else:
            expect(r.kind == "ERR" and r.category == "name", "step %d: %s after drop" % (step, sql), "ERR name", r.text())
        c = db.send(".bind create table %s (z integer)" % name)
        expect((c.kind == "ERR") == (name in model), "create table %s while it %s" % (name, "exists" if name in model else "is free"),
               "ERR name iff it exists", c.text())
