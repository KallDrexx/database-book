"""Chapter 17 helpers: a brute-force model of inner joins and generators of random join queries.

The model implements exactly the semantics of chapter 17 (Project P.2 to P.3) and nothing the book leaves open: the answer of
`SELECT ... FROM r0 [JOIN r1 ON c1 | , r1] ... [WHERE w]` is the set of combinations of one row of each range variable, taken
in FROM order, for which every ON condition and the WHERE condition is true (three-valued logic: false and unknown reject),
as a multiset of rows with no promised order. It is a nested loop over the whole cross product, so it shares no algorithm
with the database.

A query is built from `Table` objects (name, columns, rows) and conditions that know both their SQL text and their value for
an environment `{range variable: row dict}`.
"""
from . import gen
from . import sqlmodel as M


class TooBig(Exception):
    """Query.result(cap) found more than `cap` rows."""


class Table:
    def __init__(self, name, cols, rows):
        self.name, self.cols, self.rows = name, list(cols), rows       # cols: [(name, TYPE)]; rows: list of dicts

    def create_sql(self):
        return "CREATE TABLE %s (%s)" % (self.name, ", ".join(
            "%s %s%s" % (c, t, " PRIMARY KEY" if c == "id" else "") for c, t in self.cols))

    def insert_sql(self, lo, hi):
        return "INSERT INTO %s VALUES %s" % (self.name, ", ".join(
            "(" + ", ".join(gen.literal(r[c]) for c, _t in self.cols) + ")" for r in self.rows[lo:hi]))

    def load(self, db, batch=200):
        r = db.send(self.create_sql())
        if not r.ok:
            raise AssertionError("create failed: " + r.text())
        for lo in range(0, len(self.rows), batch):
            r = db.send(self.insert_sql(lo, lo + batch), timeout=60)
            if not r.ok:
                raise AssertionError("load failed: " + r.text())

    def type_of(self, col):
        return dict(self.cols)[col]


# ------------------------------------------------------------------------------------------------ conditions

class Ref:
    """column `col` of range variable `rv`"""

    def __init__(self, rv, col):
        self.rv, self.col = rv, col

    def sql(self):
        return "%s.%s" % (self.rv, self.col)

    def ev(self, env):
        return env[self.rv][self.col]

    def rvs(self):
        return {self.rv}


class Const:
    def __init__(self, v):
        self.v = v

    def sql(self):
        return gen.literal(self.v)

    def ev(self, env):
        return self.v

    def rvs(self):
        return set()


class Cmp:
    def __init__(self, op, l, r):
        self.op, self.l, self.r = op, l, r

    def sql(self):
        return "%s %s %s" % (self.l.sql(), self.op, self.r.sql())

    def ev(self, env):
        return M.cmp(self.op, self.l.ev(env), self.r.ev(env))

    def rvs(self):
        return self.l.rvs() | self.r.rvs()


class IsNull:
    def __init__(self, x, negated=False):
        self.x, self.neg = x, negated

    def sql(self):
        return "%s IS %sNULL" % (self.x.sql(), "NOT " if self.neg else "")

    def ev(self, env):
        return (self.x.ev(env) is None) != self.neg

    def rvs(self):
        return self.x.rvs()


class And:
    def __init__(self, l, r):
        self.l, self.r = l, r

    def sql(self):
        return "(%s AND %s)" % (self.l.sql(), self.r.sql())

    def ev(self, env):
        return M.and3(self.l.ev(env), self.r.ev(env))

    def rvs(self):
        return self.l.rvs() | self.r.rvs()


class Or:
    def __init__(self, l, r):
        self.l, self.r = l, r

    def sql(self):
        return "(%s OR %s)" % (self.l.sql(), self.r.sql())

    def ev(self, env):
        return M.or3(self.l.ev(env), self.r.ev(env))

    def rvs(self):
        return self.l.rvs() | self.r.rvs()


# ------------------------------------------------------------------------------------------------ queries

class Query:
    """FROM items, in order: (table, range variable, ON condition or None, how) with how 'join' or 'comma'."""

    def __init__(self, items, where=None, select=None):
        self.items, self.where, self.select = items, where, select      # select: [Ref] or None for *

    def from_sql(self):
        out = []
        for k, (t, rv, on, how) in enumerate(self.items):
            name = t.name if rv == t.name else "%s %s" % (t.name, rv)
            if k == 0:
                out.append(name)
            elif how == "comma":
                out.append(", " + name)
            else:
                out.append(" JOIN %s ON %s" % (name, " AND ".join(c.sql() for c in on)))
        return "".join(out)

    def columns(self):
        if self.select is not None:
            return self.select
        return [Ref(rv, c) for t, rv, _on, _how in self.items for c, _ty in t.cols]

    def sql(self):
        cols = ", ".join(r.sql() for r in self.select) if self.select is not None else "*"
        s = "SELECT %s FROM %s" % (cols, self.from_sql())
        if self.where:
            s += " WHERE " + " AND ".join(c.sql() for c in self.where)
        return s

    def types(self):
        tys = {rv: t for t, rv, _o, _h in self.items}
        return [tys[r.rv].type_of(r.col) for r in self.columns()]

    def result(self, cap=None):
        """The rows as cell lists (None for NULL), in the order of a nested loop over the FROM list. With `cap`, raise TooBig as
        soon as the answer has more rows than that (a generator uses it to discard queries with enormous answers)."""
        conds = [c for _t, _rv, on, _h in self.items if on for c in on] + list(self.where or [])
        cols = self.columns()
        types = self.types()
        out = []
        # A nested loop over the whole cross product. A condition is tested as soon as every range variable it names has a
        # row (a conjunct that is not true rejects the combination whatever the later rows are), which prunes without
        # changing the answer.
        order = [rv for _t, rv, _o, _h in self.items]
        at = [[c for c in conds if c.rvs() and max(order.index(x) for x in c.rvs()) == k] for k in range(len(order))]
        at[0] += [c for c in conds if not c.rvs()]

        def walk(k, env):
            if k == len(self.items):
                out.append([M.cell(ty, r.ev(env)) for r, ty in zip(cols, types)])
                if cap is not None and len(out) > cap:
                    raise TooBig()
                return
            t, rv, _on, _h = self.items[k]
            for row in t.rows:
                env[rv] = row
                if all(c.ev(env) is True for c in at[k]):
                    walk(k + 1, env)
            env.pop(rv, None)
        walk(0, {})
        return out


# ------------------------------------------------------------------------------------------------ generators

WORDS = ["a", "b", "c", "ab", "x y", "é", "", "q'r"]


def make_table(rng, name, n, null_p=0.12, dom=8):
    """id, a (INTEGER, small domain), b (INTEGER), r (REAL that equals a as a number half of the time), s (TEXT), f BOOLEAN."""
    rows = []
    for i in range(n):
        def maybe(v):
            return None if rng.random() < null_p else v
        a = rng.randint(0, dom - 1)
        rows.append({"id": i, "a": maybe(a), "b": maybe(rng.randint(0, 3)),
                     "r": maybe(float(rng.randint(0, dom - 1)) if rng.random() < .6 else rng.randint(0, 2 * dom) / 2.0),
                     "s": maybe(rng.choice(WORDS)), "f": maybe(rng.random() < .5)})
    cols = [("id", "INTEGER"), ("a", "INTEGER"), ("b", "INTEGER"), ("r", "REAL"), ("s", "TEXT"), ("f", "BOOLEAN")]
    return Table(name, cols, rows)


COMPARABLE = [("a", "b", "r", "id"), ("s",), ("f",)]      # columns that may be compared with each other


def _kind(col):
    return 0 if col in COMPARABLE[0] else 1 if col == "s" else 2


def key_cond(rng, outer_rvs, new_rv):
    """`outer.x = new.y` over comparable columns (INTEGER with REAL allowed)."""
    group = rng.choice([0, 0, 0, 1, 2])
    cols = COMPARABLE[group]
    o = rng.choice(outer_rvs)
    a, b = rng.choice(cols), rng.choice(cols)
    if rng.random() < .5:
        return Cmp("=", Ref(o, a), Ref(new_rv, b))
    return Cmp("=", Ref(new_rv, b), Ref(o, a))


def extra_cond(rng, rvs):
    """A residual or filter condition over the range variables in `rvs`."""
    k = rng.random()
    x = rng.choice(rvs)
    if k < .3:
        y = rng.choice(rvs)
        return Cmp(rng.choice(["<", "<=", ">", "<>"]), Ref(x, "a"), Ref(y, rng.choice(["a", "b", "r"])))
    if k < .5:
        return Cmp(rng.choice(["<", ">=", "="]), Ref(x, "b"), Const(rng.randint(0, 3)))
    if k < .65:
        return IsNull(Ref(x, rng.choice(["a", "s", "r"])), rng.random() < .5)
    if k < .8:
        return Cmp("<>", Ref(x, "s"), Const(rng.choice(WORDS)))
    if k < .9:
        y = rng.choice(rvs)
        return Or(Cmp("=", Ref(x, "a"), Ref(y, "b")), Cmp(">", Ref(x, "r"), Const(3.5)))
    return Ref(x, "f")


def random_query(rng, tables):
    """2 to 4 range variables (tables may repeat under different aliases), JOIN chains, comma items, ON conditions with
    zero to two key conjuncts and residuals, and a WHERE that sometimes carries the link between comma items."""
    n = rng.choice([2, 2, 3, 3, 3, 4])
    items, rvs, chain = [], [], []         # chain: the range variables of the current JOIN chain (what an ON may name)
    for k in range(n):
        t = rng.choice(tables)
        rv = t.name if t.name not in rvs and rng.random() < .6 else "r%d" % k
        how = "comma" if k and rng.random() < .35 else "join"
        on = None
        if k and how == "join":
            on = []
            for _ in range(rng.choice([0, 1, 1, 1, 2] if k == 1 else [1, 1, 2])):     # later steps are always linked by a key
                on.append(key_cond(rng, chain, rv))
            if rng.random() < .4:
                on.append(extra_cond(rng, chain + [rv]))
            if not on:
                on.append(Cmp("<", Ref(rng.choice(chain), "a"), Ref(rv, "a")) if rng.random() < .7 else Const(True))
        chain = chain + [rv] if (k and how == "join") else [rv]
        items.append((t, rv, on, how))
        rvs.append(rv)
    where = []
    for k, (t, rv, on, how) in enumerate(items):
        if k and how == "comma" and (k > 1 or rng.random() < .85):
            where.append(key_cond(rng, rvs[:k], rv))
    for _ in range(rng.choice([0, 0, 1, 2])):
        where.append(extra_cond(rng, rvs))
    q = Query(items, where)
    if rng.random() < .5:
        cols = [Ref(rng.choice(rvs), rng.choice(["id", "a", "b", "r", "s", "f"])) for _ in range(rng.randint(1, 4))]
        q.select = cols
    return q
