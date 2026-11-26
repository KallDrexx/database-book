"""Chapter 14: generators that build a SQL expression together with the type the binder must report.

The expected answer is made by construction (the generator knows what it wrote), not by a second binder.
"""

TYPES = ["INTEGER", "REAL", "TEXT", "BOOLEAN"]
NUM = ("INTEGER", "REAL")


class Schema:
    """Random tables made with `.table create`: [(name, [(col, type)])]."""

    def __init__(self, rng, tables=3):
        self.tables = []
        for i in range(tables):
            cols = [("c%d_%d" % (i, j), rng.choice(TYPES)) for j in range(rng.randint(4, 7))]
            # every type is present in every table, so a generator never runs out of leaves
            for k, t in enumerate(TYPES):
                cols[k] = (cols[k][0], t)
            rng.shuffle(cols)
            self.tables.append(("t%d" % i, cols))

    def create_commands(self):
        return [".table create %s %s" % (n, " ".join("%s:%s" % c for c in cols)) for n, cols in self.tables]

    def cols_of(self, table, typ):
        return [c for c, t in dict(self.tables)[table] if t == typ]


class ExprGen:
    """Writes expressions of a requested type over one or more range variables.

    scope: [(range name, table name)]. `poison` (None, 'name', 'type') plants exactly one error in the
    first expression written, at a random leaf (name) or node (type)."""

    def __init__(self, rng, schema, scope):
        self.rng, self.schema, self.scope = rng, schema, scope
        self.leaves = 0

    def col(self, typ):
        rv, table = self.rng.choice(self.scope)
        names = self.schema.cols_of(table, typ)
        if not names:
            return None
        c = self.rng.choice(names)
        r = self.rng.random()
        if r < 0.4:
            return "%s.%s" % (rv, c)
        if len([1 for s in self.scope if c in [x for x, _ in dict(self.schema.tables)[s[1]]]]) > 1:
            return "%s.%s" % (rv, c)      # unqualified would be ambiguous
        return c if r < 0.9 else c.upper()    # keywords and names fold to lower case

    def ws(self):
        return self.rng.choice([" ", " ", "  ", " /* c */ "])

    def literal(self, typ):
        r = self.rng
        if typ == "INTEGER":
            return str(r.choice([0, 1, 7, 42, 1000, 2**31, 9223372036854775807]))
        if typ == "REAL":
            return r.choice(["1.5", "0.25", "2e3", "1.", ".5", "3.14159", "1e-3"])
        if typ == "TEXT":
            return r.choice(["'a'", "''", "'it''s'", "'x y'", "'%a_'"])
        return r.choice(["true", "false", "TRUE"])

    def leaf(self, typ):
        self.leaves += 1
        c = self.col(typ) if self.rng.random() < 0.6 else None
        return c or self.literal(typ)

    def expr(self, typ, depth):
        r = self.rng
        if depth <= 0 or r.random() < 0.25:
            return self.leaf(typ)
        w = self.ws()
        sub = lambda t: self.expr(t, depth - 1)
        if typ == "INTEGER":
            k = r.randrange(4)
            if k == 0:
                return "(%s%s%s%s%s)" % (sub("INTEGER"), w, r.choice("+-*/%"), w, sub("INTEGER"))
            if k == 1:
                return "(-%s)" % sub("INTEGER")
            if k == 2:
                return "(%s%s+%sNULL)" % (sub("INTEGER"), w, w)
            return "(%s%s%s)" % (sub("INTEGER"), w, "% 3")
        if typ == "REAL":
            a, b = r.choice([("REAL", "INTEGER"), ("INTEGER", "REAL"), ("REAL", "REAL")])
            if r.random() < 0.2:
                return "(-%s)" % sub("REAL")
            return "(%s%s%s%s%s)" % (sub(a), w, r.choice("+-*/"), w, sub(b))
        if typ == "TEXT":
            return self.leaf("TEXT")
        k = r.randrange(7)
        if k == 0:
            t = r.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN", "NUM"])
            if t == "NUM":
                a, b = r.choice([("INTEGER", "REAL"), ("REAL", "INTEGER"), ("INTEGER", "INTEGER")])
            else:
                a = b = t
            op = r.choice(["=", "<>", "!=", "<", "<=", ">", ">="])
            rhs = "NULL" if r.random() < 0.1 else sub(b)
            return "(%s%s%s%s%s)" % (sub(a), w, op, w, rhs)
        if k == 1:
            return "(%s%s%s%s%s)" % (sub("BOOLEAN"), w, r.choice(["and", "AND", "or", "OR"]), w, sub("BOOLEAN"))
        if k == 2:
            return "(not%s%s)" % (w, sub("BOOLEAN"))
        if k == 3:
            t = r.choice(TYPES)
            return "(%s is%s%snull)" % (sub(t), w, r.choice(["", "not "]))
        if k == 4:
            a, b, c = r.choice([("INTEGER", "INTEGER", "REAL"), ("TEXT", "TEXT", "TEXT"), ("REAL", "INTEGER", "INTEGER")])
            return "(%s %sbetween %s and %s)" % (sub(a), r.choice(["", "not "]), sub(b), sub(c))
        if k == 5:
            a = r.choice(["INTEGER", "TEXT", "REAL"])
            els = [sub(a if r.random() < 0.7 or a != "REAL" else "INTEGER") for _ in range(r.randint(1, 3))]
            if a == "INTEGER" and r.random() < 0.3:
                els.append(sub("REAL"))
            return "(%s %sin (%s))" % (sub(a), r.choice(["", "not "]), ", ".join(els))
        return "(%s %slike %s)" % (sub("TEXT"), r.choice(["", "not "]), sub("TEXT"))


def bad_variants(gen, typ, depth):
    """(sql, category) pairs: an expression of type `typ` made wrong in exactly one way."""
    e = gen.expr(typ, depth)
    out = []
    if typ in NUM:
        out.append(("(%s + 'x')" % e, "type"))
        out.append(("(%s and true)" % e, "type"))
        out.append(("(%s = 'x')" % e, "type"))
    elif typ == "TEXT":
        out.append(("(%s + 1)" % e, "type"))
        out.append(("(%s = 1)" % e, "type"))
        out.append(("(%s like 1)" % e, "type"))
    else:
        out.append(("(%s + 1)" % e, "type"))
        out.append(("(%s and 1)" % e, "type"))
        out.append(("(%s = 1)" % e, "type"))
    out.append(("(%s = nosuch_col)" % e, "name"))
    out.append(("(%s and nosuch_fn(1))" % e, "name"))
    return out
