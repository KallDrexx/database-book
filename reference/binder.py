"""Chapter 14: the binder (.bind). Parse tree + catalog -> output schema or a categorized error.

Resolves names against the catalog, infers and checks types, applies the aggregate / GROUP BY rules.
Reads only the catalog (cached in memory); touches no table page. Errors are BindError(category, message).
"""
import re

import sqlparser

INT_MAX = 2**63 - 1
NUMERIC = ("INTEGER", "REAL")
AGGS = ("count", "sum", "min", "max", "avg")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ESC = re.compile(r'\\(.)', re.S)


class BindError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def name_err(msg):
    return BindError("name", msg)


def type_err(msg):
    return BindError("type", msg)


def unname(s):
    """Undo sqlparser.name(): a double-quoted atom back to the raw name."""
    if s.startswith('"'):
        return _ESC.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), s[1:-1])
    return s


def unify(a, b):
    """Common type of two operand types, or None. INTEGER widens to REAL; NULL takes the other type."""
    if a == b:
        return a
    if a == "NULL":
        return b
    if b == "NULL":
        return a
    if a in NUMERIC and b in NUMERIC:
        return "REAL"
    return None


def assignable(target, src):
    return src == target or src == "NULL" or (target == "REAL" and src == "INTEGER")


class Binder:
    def __init__(self, catalog, indexes):
        self.catalog, self.indexes = catalog, indexes
        self.rvs = []          # (range name, table, {column: (position, type)})
        self.scope = []        # indexes into rvs visible to the expression being bound
        self.has_agg = False

    # ---- statements --------------------------------------------------------------------
    def statement(self, node):
        h = node[0]
        if h == "select":
            return self.select(node)
        fn = {"insert": self.insert, "update": self.update, "delete": self.delete,
              "create-table": self.create_table, "create-index": self.create_index,
              "create-unique-index": self.create_index, "drop-table": self.drop_table,
              "drop-index": self.drop_index, "explain": self.explain, "declare": self.declare,
              "analyze": self.maint, "vacuum": self.maint}.get(h)
        if fn:
            fn(node)
        return None   # begin, commit, rollback, fetch, close: nothing to resolve

    def table(self, raw):
        self.catalog.load()
        t = self.catalog.tables.get(unname(raw))
        if t is None:
            raise name_err("no such table: %s" % unname(raw)[:60])
        return t

    def explain(self, node):
        self.select(node[1])

    def declare(self, node):
        self.select(node[2])

    def maint(self, node):
        if len(node) > 1:
            self.table(node[1])

    def drop_table(self, node):
        self.table(node[1])

    def drop_index(self, node):
        if not self.indexes.name_taken(unname(node[1])):
            raise name_err("no such index: %s" % unname(node[1])[:60])

    @staticmethod
    def check_ident(n, what):
        if not IDENT.match(n) or len(n) > 64:
            raise name_err("%s %r is not a valid name (letters, digits, underscore; at most 64)" % (what, n[:40]))

    def create_table(self, node):
        t = unname(node[1])
        self.check_ident(t, "table name")
        if t.lower().startswith("sys_"):
            raise name_err("names starting with sys_ are reserved")
        self.catalog.load()
        if t in self.catalog.tables:
            raise name_err("table %s already exists" % t)
        seen, pk = set(), False
        for cd in node[2:]:
            c = unname(cd[1])
            self.check_ident(c, "column name")
            if c in seen:
                raise name_err("duplicate column %s" % c)
            seen.add(c)
            pk = pk or "primary-key" in cd[3:]
        if pk and self.indexes.name_taken(t + "_pk"):
            raise name_err("an index named %s_pk already exists" % t)

    def create_index(self, node):
        ix, t, cols = unname(node[1]), self.table(node[2]), node[3][1:]
        self.check_ident(ix, "index name")
        have = {n for n, _ty in t.cols}
        seen = set()
        for c in map(unname, cols):
            if c not in have:
                raise name_err("table %s has no column %s" % (t.name, c[:60]))
            if c in seen:
                raise name_err("column %s repeated in the index" % c)
            seen.add(c)
        if self.indexes.name_taken(ix):
            raise name_err("an index named %s already exists" % ix)

    def add_rv(self, name, t):
        if any(r[0] == name for r in self.rvs):
            raise name_err("table name %s used twice in FROM; give one an alias" % name[:60])
        self.rvs.append((name, t, {n: (i, ty) for i, (n, ty) in enumerate(t.cols)}))
        return len(self.rvs) - 1

    def insert(self, node):
        t = self.table(node[1])
        cols = [unname(c) for c in node[2][1:]]
        types = dict(t.cols)
        if cols:
            seen = set()
            for c in cols:
                if c not in types:
                    raise name_err("table %s has no column %s" % (t.name, c[:60]))
                if c in seen:
                    raise name_err("column %s listed twice" % c)
                seen.add(c)
            targets = [types[c] for c in cols]
        else:
            targets = [ty for _n, ty in t.cols]
        self.scope = []
        for row in node[3:]:
            if len(row) - 1 != len(targets):
                raise type_err("expected %d values, got %d" % (len(targets), len(row) - 1))
            for want, e in zip(targets, row[1:]):
                got, _r = self.ex(e, False)
                if not assignable(want, got):
                    raise type_err("cannot store %s in %s %s column" % (got, "an" if want == "INTEGER" else "a", want))

    def update(self, node):
        t = self.table(node[1])
        self.scope = [self.add_rv(t.name, t)]
        seen = set()
        types = dict(t.cols)
        for c, e in node[2][1:]:
            c = unname(c)
            if c not in types:
                raise name_err("table %s has no column %s" % (t.name, c[:60]))
            if c in seen:
                raise name_err("column %s assigned twice" % c)
            seen.add(c)
            got, _r = self.ex(e, False)
            if not assignable(types[c], got):
                raise type_err("cannot assign %s to %s column %s" % (got, types[c], c))
        for part in node[3:]:
            self.boolean(part[1], "WHERE")

    def delete(self, node):
        t = self.table(node[1])
        self.scope = [self.add_rv(t.name, t)]
        for part in node[2:]:
            self.boolean(part[1], "WHERE")

    # ---- select -------------------------------------------------------------------------
    def boolean(self, e, what, agg_ok=False):
        ty, r = self.ex(e, agg_ok)
        if ty not in ("BOOLEAN", "NULL"):
            raise type_err("%s must be BOOLEAN, not %s" % (what, ty))
        return r

    def select(self, node):
        distinct = "distinct" in node[1:2]
        part = {p[0]: p for p in node[1:] if isinstance(p, tuple)}
        self.rvs, self.has_agg = [], False
        for src in part["from"][1:]:
            self.source(src)
        self.scope = list(range(len(self.rvs)))
        if "where" in part:
            self.boolean(part["where"][1], "WHERE")
        groups = []
        for e in part.get("group-by", ("group-by",))[1:]:
            groups.append(self.ex(e, False)[1])
        having = None
        if "having" in part:
            having = self.boolean(part["having"][1], "HAVING", True)
        out = []          # (name, type, resolved, alias or None)
        for it in part["items"][1:]:
            self.item(it, out)
        aliases = {}
        for o in out:
            if o[3] is not None:
                aliases.setdefault(o[3], []).append(o[2])
        order = []
        for d, e in part.get("order-by", ("order-by",))[1:]:
            order.append(self.order_key(e, aliases))
        for k in ("limit", "offset"):
            if k in part and int(part[k][1]) > INT_MAX:
                raise type_err("%s %s is out of range" % (k.upper(), part[k][1][:30]))
        if groups or self.has_agg:
            gset = set(groups)
            for r in [o[2] for o in out] + ([having] if having else []) + order:
                self.grouped(r, gset)
        if distinct:
            shown = {o[2] for o in out}
            for r in order:
                if r not in shown:
                    raise type_err("with DISTINCT, ORDER BY must use the selected expressions")
        return [(n, ty) for n, ty, _r, _a in out]

    def source(self, src):
        chain = []
        while src[0] == "join":
            chain.append((src[2], src[3]))
            src = src[1]
        seen = [self.tref(src)]
        for tref, on in reversed(chain):
            seen.append(self.tref(tref))
            self.scope = list(seen)
            self.boolean(on, "ON")

    def tref(self, tr):
        t = self.table(tr[1])
        return self.add_rv(unname(tr[2]) if len(tr) > 2 else t.name, t)

    def item(self, it, out):
        if it[0] == "star":
            if len(it) == 1:
                idx = range(len(self.rvs))
            else:
                n = unname(it[1])
                idx = [i for i, r in enumerate(self.rvs) if r[0] == n]
                if not idx:
                    raise name_err("no table or alias named %s in FROM" % n[:60])
            for i in idx:
                for cname, (_p, ty) in self.rvs[i][2].items():
                    out.append((cname, ty, ("colref", i, cname), None))
            return
        alias = None
        if it[0] == "as":
            alias, it = unname(it[2]), it[1]
        ty, r = self.ex(it, True)
        if alias is not None:
            name = alias
        elif it[0] == "col":
            name = unname(it[-1])
        elif it[0] == "call":
            name = unname(it[1])
        else:
            name = "?column?"
        out.append((name, ty, r, alias))

    def order_key(self, e, aliases):
        if e[0] == "col" and len(e) == 2:
            hits = aliases.get(unname(e[1]), [])
            if len(hits) > 1:
                raise name_err("ORDER BY %s is ambiguous: several outputs have that alias" % unname(e[1])[:60])
            if hits:
                return hits[0]
        return self.ex(e, True)[1]

    def grouped(self, r, gset):
        stack = [r]
        while stack:
            x = stack.pop()
            if x in gset or x[0] == "agg":
                continue
            if x[0] == "colref":
                raise type_err("column %s must appear in GROUP BY or inside an aggregate" % x[2])
            stack.extend(c for c in x[1:] if isinstance(c, tuple))

    # ---- expressions ----------------------------------------------------------------------
    def column(self, e):
        if len(e) == 3:
            q, c = unname(e[1]), unname(e[2])
            hits = [i for i in self.scope if self.rvs[i][0] == q]
            if not hits:
                raise name_err("no table or alias named %s here" % q[:60])
            if c not in self.rvs[hits[0]][2]:
                raise name_err("%s has no column %s" % (q[:60], c[:60]))
            i = hits[0]
        else:
            c = unname(e[1])
            hits = [i for i in self.scope if c in self.rvs[i][2]]
            if not hits:
                raise name_err("no such column: %s" % c[:60])
            if len(hits) > 1:
                raise name_err("column %s is ambiguous" % c[:60])
            i = hits[0]
        return self.rvs[i][2][c][1], ("colref", i, c)

    def ex(self, e, agg_ok, in_agg=False):
        h = e[0]
        if h == "int":
            if int(e[1]) > INT_MAX:
                raise type_err("integer literal %s out of range" % e[1][:30])
            return "INTEGER", e
        if h == "real":
            try:
                v = float(e[1])
            except OverflowError:
                v = float("inf")
            if v in (float("inf"), float("-inf")):
                raise type_err("real literal %s out of range" % e[1][:30])
            return "REAL", e
        if h == "str":
            return "TEXT", e
        if h in ("true", "false"):
            return "BOOLEAN", e
        if h == "null":
            return "NULL", e
        if h == "col":
            return self.column(e)
        if h == "neg":
            c = e[1]
            if c[0] == "int":
                if int(c[1]) > INT_MAX + 1:
                    raise type_err("integer literal %s out of range" % c[1][:30])
                return "INTEGER", (h, c)
            ty, r = self.ex(c, agg_ok, in_agg)
            if ty not in NUMERIC + ("NULL",):
                raise type_err("cannot negate %s" % ty)
            return ty, (h, r)
        if h in ("+", "-", "*", "/", "%"):
            ta, ra = self.ex(e[1], agg_ok, in_agg)
            tb, rb = self.ex(e[2], agg_ok, in_agg)
            for t in (ta, tb):
                if t not in NUMERIC + ("NULL",):
                    raise type_err("operator %s needs numbers, not %s" % (h, t))
            if h == "%":
                if "REAL" in (ta, tb):
                    raise type_err("operator % needs INTEGER operands")
                return "INTEGER", (h, ra, rb)
            return unify(ta, tb), (h, ra, rb)
        if h in ("=", "<>", "<", "<=", ">", ">="):
            ta, ra = self.ex(e[1], agg_ok, in_agg)
            tb, rb = self.ex(e[2], agg_ok, in_agg)
            if unify(ta, tb) is None:
                raise type_err("cannot compare %s with %s" % (ta, tb))
            return "BOOLEAN", (h, ra, rb)
        if h in ("and", "or", "not"):
            got = [self.ex(c, agg_ok, in_agg) for c in e[1:]]
            for t, _r in got:
                if t not in ("BOOLEAN", "NULL"):
                    raise type_err("%s needs BOOLEAN operands, not %s" % (h.upper(), t))
            return "BOOLEAN", (h,) + tuple(r for _t, r in got)
        if h in ("is-null", "is-not-null"):
            return "BOOLEAN", (h, self.ex(e[1], agg_ok, in_agg)[1])
        if h in ("between", "not-between", "in", "not-in"):
            got = [self.ex(c, agg_ok, in_agg) for c in e[1:]]
            common = "NULL"
            for t, _r in got:
                common = unify(common, t)
                if common is None:
                    raise type_err("%s mixes incompatible types" % h.upper().replace("-", " "))
            return "BOOLEAN", (h,) + tuple(r for _t, r in got)
        if h in ("like", "not-like"):
            got = [self.ex(c, agg_ok, in_agg) for c in e[1:]]
            for t, _r in got:
                if t not in ("TEXT", "NULL"):
                    raise type_err("LIKE needs TEXT operands, not %s" % t)
            return "BOOLEAN", (h,) + tuple(r for _t, r in got)
        if h == "call":
            return self.call(e, agg_ok, in_agg)
        raise AssertionError("unknown node %r" % (h,))

    def call(self, e, agg_ok, in_agg):
        f = unname(e[1])
        if f not in AGGS:
            raise name_err("no such function: %s" % f[:60])
        if in_agg:
            raise type_err("aggregates cannot be nested")
        if not agg_ok:
            raise type_err("aggregate %s is not allowed here" % f)
        args = e[2:]
        if args == ("*",):
            if f != "count":
                raise type_err("%s(*) is not allowed; only count(*)" % f)
            self.has_agg = True
            return "INTEGER", ("agg", f, "*")
        if len(args) != 1:
            raise type_err("%s takes exactly one argument" % f)
        ty, r = self.ex(args[0], False, True)
        if ty == "NULL":
            raise type_err("%s of NULL has no type" % f)
        if f in ("sum", "avg") and ty not in NUMERIC:
            raise type_err("%s needs a number, not %s" % (f, ty))
        self.has_agg = True
        res = {"count": "INTEGER", "avg": "REAL"}.get(f, ty)
        return res, ("agg", f, r)


def bind(tree, catalog, indexes):
    """Return [(name, type)] for a SELECT, else None. Raises BindError."""
    return Binder(catalog, indexes).statement(tree)
