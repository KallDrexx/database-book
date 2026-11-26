"""Chapter 15: the executor. Runs one bound SQL statement and returns (row lines, status line).

Pipeline: tokenizer -> parser -> binder (chapter 14, which has already accepted the statement) -> a plan of
Volcano iterators (open / next / close) -> the result. The plan for a SELECT is
    Limit( Project( Filter( SeqScan(table) ) ) )
with Filter and Limit left out when the statement has no WHERE or no LIMIT. Rows travel between operators as
(rid, values) pairs; values is a list in table column order, with None for NULL.

INSERT, UPDATE and DELETE are two-phase: the child pipeline is drained first (the Halloween rule), every new row
is evaluated and every constraint is checked on the final state, and only then are heap and indexes changed.
A statement that fails therefore changes nothing (there is no log yet).

Chapter 16 adds the blocking operators (sortagg.py): ORDER BY (Sort or TopN), DISTINCT, GROUP BY / HAVING and the
aggregates (HashAggregate or SortAggregate). The plan of a SELECT is
    Limit( Strip( Sort|TopN( HashDistinct( Project( Filter( Aggregate( Project( Filter( SeqScan ))))))))
with every stage optional.

Features of later chapters (joins, EXPLAIN, ANALYZE, VACUUM, transactions, cursors) are refused with ERR syntax.
"""
import codec
import index as ixmod
import sortagg
import sqlparser
from binder import unname

INT_MIN, INT_MAX = -2**63, 2**63 - 1


class ExecError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def type_err(msg):
    return ExecError("type", msg)


def later(what, chapter):
    return ExecError("syntax", "%s is not supported until chapter %d" % (what, chapter))


# ------------------------------------------------------------------------------------ values

def is_int(v):
    return type(v) is int


def check_int(v):
    if not INT_MIN <= v <= INT_MAX:
        raise type_err("integer overflow")
    return v


def check_real(v):
    if v != v or v in (float("inf"), float("-inf")):
        raise type_err("real overflow")
    return v


def arith(op, a, b):
    if a is None or b is None:
        return None
    if is_int(a) and is_int(b):
        if op == "+":
            return check_int(a + b)
        if op == "-":
            return check_int(a - b)
        if op == "*":
            return check_int(a * b)
        if b == 0:
            raise type_err("division by zero")
        q = abs(a) // abs(b)
        if op == "/":
            return check_int(q if (a < 0) == (b < 0) else -q)
        r = abs(a) % abs(b)           # "%": the sign of the dividend
        return -r if a < 0 else r
    a, b = float(a), float(b)
    if op == "+":
        return check_real(a + b)
    if op == "-":
        return check_real(a - b)
    if op == "*":
        return check_real(a * b)
    if b == 0.0:
        raise type_err("division by zero")
    return check_real(a / b)


def compare(op, a, b):
    if a is None or b is None:
        return None
    if type(a) is not type(b):       # INTEGER against REAL: widen the INTEGER
        a, b = float(a), float(b)
    return {"=": a == b, "<>": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def and3(a, b):
    if a is False or b is False:
        return False
    return None if a is None or b is None else True


def or3(a, b):
    if a is True or b is True:
        return True
    return None if a is None or b is None else False


def not3(a):
    return None if a is None else not a


def like(s, p):
    """SQL LIKE: % is any run of characters, _ is exactly one. No escape character."""
    i = j = 0
    star, mark = -1, 0
    while i < len(s):
        if j < len(p) and p[j] != "%" and (p[j] == "_" or p[j] == s[i]):
            i += 1
            j += 1
        elif j < len(p) and p[j] == "%":
            star, mark = j, i
            j += 1
        elif star != -1:
            j = star + 1
            mark += 1
            i = mark
        else:
            return False
    while j < len(p) and p[j] == "%":
        j += 1
    return j == len(p)


def widen(col_type, v):
    """The value to store in a column of type col_type (INTEGER into REAL widens)."""
    if col_type == "REAL" and is_int(v):
        return float(v)
    return v


# ------------------------------------------------------------------------------------ expressions

class Scope:
    def __init__(self, rv=None, table=None):
        self.rv = rv
        self.pos = {n: i for i, (n, _t) in enumerate(table.cols)} if table else {}


def compile_expr(e, sc):
    """Tree -> a function of one row (a list of values). Evaluation order is left to right."""
    h = e[0]
    if h == "int":
        v = int(e[1])
        return lambda r: v
    if h == "real":
        v = float(e[1])
        return lambda r: v
    if h == "str":
        v = unname(e[1])
        return lambda r: v
    if h in ("true", "false"):
        v = h == "true"
        return lambda r: v
    if h == "null":
        return lambda r: None
    if h == "col":
        i = sc.pos[unname(e[-1])]
        return lambda r: r[i]
    if h == "neg":
        if e[1][0] == "int":
            v = -int(e[1][1])
            return lambda r: v
        f = compile_expr(e[1], sc)

        def neg(r):
            x = f(r)
            return None if x is None else check_int(-x) if is_int(x) else -x
        return neg
    if h in ("+", "-", "*", "/", "%"):
        f, g = compile_expr(e[1], sc), compile_expr(e[2], sc)
        return lambda r: arith(h, f(r), g(r))
    if h in ("=", "<>", "<", "<=", ">", ">="):
        f, g = compile_expr(e[1], sc), compile_expr(e[2], sc)
        return lambda r: compare(h, f(r), g(r))
    if h == "and":
        f, g = compile_expr(e[1], sc), compile_expr(e[2], sc)

        def and_(r):
            a = f(r)
            if a is False:
                return False       # the right operand is not evaluated
            return and3(a, g(r))
        return and_
    if h == "or":
        f, g = compile_expr(e[1], sc), compile_expr(e[2], sc)

        def or_(r):
            a = f(r)
            if a is True:
                return True
            return or3(a, g(r))
        return or_
    if h == "not":
        f = compile_expr(e[1], sc)
        return lambda r: not3(f(r))
    if h == "is-null":
        f = compile_expr(e[1], sc)
        return lambda r: f(r) is None
    if h == "is-not-null":
        f = compile_expr(e[1], sc)
        return lambda r: f(r) is not None
    if h in ("between", "not-between"):
        f, lo, hi = (compile_expr(x, sc) for x in e[1:4])
        neg = h == "not-between"

        def between(r):
            x, a, b = f(r), lo(r), hi(r)
            res = and3(compare(">=", x, a), compare("<=", x, b))
            return not3(res) if neg else res
        return between
    if h in ("in", "not-in"):
        fs = [compile_expr(x, sc) for x in e[1:]]
        neg = h == "not-in"

        def in_(r):
            x, rest = fs[0](r), [g(r) for g in fs[1:]]
            res = False
            for v in rest:
                res = or3(res, compare("=", x, v))
            return not3(res) if neg else res
        return in_
    if h in ("like", "not-like"):
        f, g = compile_expr(e[1], sc), compile_expr(e[2], sc)
        neg = h == "not-like"

        def like_(r):
            s, p = f(r), g(r)
            res = None if s is None or p is None else like(s, p)
            return not3(res) if neg else res
        return like_
    if h == "slot":              # chapter 16: a group key or an aggregate, already computed (a column of the group row)
        i = e[1]
        return lambda r: r[i]
    if h == "call":
        raise AssertionError("aggregate call outside an aggregating query")
    raise AssertionError("unknown node %r" % (h,))


# ------------------------------------------------------------------------------------ operators

class SeqScan:
    def __init__(self, table):
        self.table = table

    def open(self):
        self.it = self.table.heap.scan_iter()

    def next(self):
        for rid, data in self.it:
            return rid, codec.dec_row(self.table.types, data)
        return None

    def close(self):
        self.it = iter(())


class Filter:
    def __init__(self, child, pred):
        self.child, self.pred = child, pred

    def open(self):
        self.child.open()

    def next(self):
        while True:
            row = self.child.next()
            if row is None:
                return None
            if self.pred(row[1]) is True:      # false and NULL both reject the row
                return row

    def close(self):
        self.child.close()


class Project:
    def __init__(self, child, exprs):
        self.child, self.exprs = child, exprs

    def open(self):
        self.child.open()

    def next(self):
        row = self.child.next()
        if row is None:
            return None
        return None, [f(row[1]) for f in self.exprs]

    def close(self):
        self.child.close()


class Limit:
    def __init__(self, child, limit, offset):
        self.child, self.limit, self.offset = child, limit, offset

    def open(self):
        self.child.open()
        self.skipped, self.given = 0, 0

    def next(self):
        if self.limit is not None and self.given >= self.limit:
            return None                         # done: the child is not asked again
        while self.skipped < self.offset:
            if self.child.next() is None:
                return None
            self.skipped += 1
        row = self.child.next()
        if row is not None:
            self.given += 1
        return row

    def close(self):
        self.child.close()


def drain(op):
    op.open()
    try:
        out = []
        while True:
            row = op.next()
            if row is None:
                return out
            out.append(row)
    finally:
        op.close()


# ------------------------------------------------------------------------------------ statements

class Executor:
    def __init__(self, srv):
        self.srv = srv
        self.cat, self.ims, self.pool = srv.catalog, srv.indexes, srv.pool

    def execute(self, tree):
        h = tree[0]
        fn = {"select": self.select, "insert": self.insert, "update": self.update, "delete": self.delete,
              "create-table": self.create_table, "create-index": self.create_index,
              "create-unique-index": self.create_index, "drop-table": self.drop_table,
              "drop-index": self.drop_index}.get(h)
        if fn is None:
            raise later({"explain": "EXPLAIN", "analyze": "ANALYZE", "vacuum": "VACUUM", "begin": "transactions",
                         "commit": "transactions", "rollback": "transactions", "declare": "cursors",
                         "fetch": "cursors", "close": "cursors"}[h], {"explain": 18, "analyze": 19, "vacuum": 26,
                                                                       "declare": 27, "fetch": 27, "close": 27}.get(h, 24))
        return fn(tree)

    # ---- queries ------------------------------------------------------------------------
    def table(self, name):
        return self.cat.get(unname(name))

    def source(self, table_ref):
        t = self.table(table_ref[1])
        return t, Scope(unname(table_ref[2]) if len(table_ref) > 2 else t.name, t)

    @staticmethod
    def where_of(node):
        for p in node:
            if isinstance(p, tuple) and p[0] == "where":
                return p[1]
        return None

    def scan_plan(self, t, sc, where):
        plan = SeqScan(t)
        if where is not None:
            plan = Filter(plan, compile_expr(where, sc))
        return plan

    # ---- SELECT -------------------------------------------------------------------------
    @staticmethod
    def norm(e):
        """A comparable form of an expression: a column is its bare name (one table, so qualifiers add nothing)."""
        if e[0] == "col":
            return ("col", unname(e[-1]))
        return (e[0],) + tuple(Executor.norm(x) if isinstance(x, tuple) else x for x in e[1:])

    @staticmethod
    def calls_in(e, out):
        if e[0] == "call":
            out.append(e)
            return
        for x in e[1:]:
            if isinstance(x, tuple):
                Executor.calls_in(x, out)

    def subst(self, e, keymap, aggmap):
        """Replace every subtree that is a group key, and every aggregate call, by a reference to its column of the group row."""
        n = self.norm(e)
        if n in keymap:
            return ("slot", keymap[n])
        if e[0] == "call":
            return ("slot", aggmap[n])
        return (e[0],) + tuple(self.subst(x, keymap, aggmap) if isinstance(x, tuple) else x for x in e[1:])

    def select(self, node):
        part = {p[0]: p for p in node[1:] if isinstance(p, tuple)}
        distinct = "distinct" in node[1:2]
        srcs = part["from"][1:]
        if len(srcs) != 1 or srcs[0][0] == "join":
            raise later("joins", 17)
        t, sc = self.source(srcs[0])
        srv = self.srv
        space, B = srv.temp, srv.work_mem
        # the select list: * expands to column references; an alias names its item
        items, aliases = [], {}
        for it in part["items"][1:]:
            if it[0] == "star":
                for _n, (cname, _ty) in zip(range(len(t.cols)), t.cols):
                    if len(it) == 1 or unname(it[1]) == sc.rv:
                        items.append(("col", cname))
            elif it[0] == "as":
                aliases.setdefault(unname(it[2]), it[1])
                items.append(it[1])
            else:
                items.append(it)
        orders = []                                    # (expression after alias substitution, descending)
        for d, e in part.get("order-by", ("order-by",))[1:]:
            if e[0] == "col" and len(e) == 2 and unname(e[1]) in aliases:
                e = aliases[unname(e[1])]
            orders.append((e, d == "desc"))
        group = list(part.get("group-by", ("group-by",))[1:])
        having = part["having"][1] if "having" in part else None
        calls = []
        for e in items + [x for x, _d in orders] + ([having] if having else []):
            self.calls_in(e, calls)
        aggregating = bool(group or calls)
        plan = self.scan_plan(t, sc, self.where_of(node))
        if aggregating:
            keymap = {}
            for g in group:
                keymap.setdefault(self.norm(g), len(keymap))
            aggmap, aggs, argfns = {}, [], []
            nk = len(keymap)
            for c in calls:
                n = self.norm(c)
                if n in aggmap:
                    continue
                f = unname(c[1])
                if c[2] == "*":
                    fn, col = "count*", None
                else:
                    fn = f
                    col = nk + len(argfns)
                    argfns.append(compile_expr(c[2], sc))
                aggmap[n] = nk + len(aggs)
                aggs.append((fn, col))
            seen = set()
            infns = []
            for g in group:
                n = self.norm(g)
                if n not in seen:
                    seen.add(n)
                    infns.append(compile_expr(g, sc))
            plan = Project(plan, infns + argfns)
            mode = srv.agg_mode
            if mode == "sort":
                plan = sortagg.SortAggregate(plan, nk, aggs, space, B)
            else:
                plan = sortagg.HashAggregate(plan, nk, aggs, space, B)
            # after aggregation every expression is over the group row: [keys..., aggregate results...]
            sub = lambda e: self.subst(e, keymap, aggmap)
            empty = Scope()
            if having is not None:
                plan = Filter(plan, compile_expr(sub(having), empty))
            items_c = [sub(e) for e in items]
            orders = [(sub(e), d) for e, d in orders]
            scope = empty
        else:
            items_c, scope = items, sc
        # sort keys: the select-list column with the same expression, else a hidden column after the items
        ncols = len(items_c)
        item_norm = {}
        for i, e in enumerate(items_c):
            item_norm.setdefault(self.norm(e) if e[0] != "slot" else e, i)
        hidden, spec = [], []
        for e, d in orders:
            n = self.norm(e) if e[0] != "slot" else e
            if n in item_norm:
                spec.append((item_norm[n], d))
            else:
                hidden.append(e)
                item_norm[n] = ncols + len(hidden) - 1
                spec.append((item_norm[n], d))
        plan = Project(plan, [compile_expr(e, scope) for e in items_c + hidden])
        if distinct:
            plan = sortagg.HashDistinct(plan, space, B)
        limit = int(part["limit"][1]) if "limit" in part else None
        offset = int(part["offset"][1]) if "offset" in part else 0
        if spec:
            if limit is not None:
                plan = sortagg.TopN(plan, spec, limit + offset, space, B)
            else:
                plan = sortagg.Sort(plan, spec, space, B)
            if hidden:
                plan = sortagg.Strip(plan, ncols)
        if limit is not None:
            plan = Limit(plan, limit, offset)
        try:
            rows = drain(plan)
        except sortagg.AggError as e:
            raise type_err(str(e))
        return [self.fmt_row(r[1]) for r in rows], "OK %d rows" % len(rows)

    @staticmethod
    def fmt_row(vals):
        cells = []
        for v in vals:
            if v is None:
                cells.append("\\N")
            elif v is True or v is False:
                cells.append("true" if v else "false")
            elif isinstance(v, float):
                cells.append(repr(v))
            elif isinstance(v, str):
                cells.append(v.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n"))
            else:
                cells.append(str(v))
        return "| " + "|".join(cells)

    # ---- data changes -------------------------------------------------------------------
    def validate(self, t, changes):
        """changes: [(new_vals, old_vals or None, own_rid or None)]. The rows that will exist after the statement
        must satisfy every index: capacity, NULL in a primary key, and uniqueness over the final state."""
        ims = self.ims
        replaced = {rid for _n, _o, rid in changes if rid is not None}
        for ix in ims.of_table(t):
            seen = set()
            for new, old, _rid in changes:
                k, cols = ims.key_of(t, ix, new)
                if old is not None and ims.key_of(t, ix, old)[0] == k:
                    continue                     # this index entry does not change
                if ix.primary and any(c is None for c in cols):
                    raise ExecError("constraint", "primary key column of %s may not be NULL" % t.name)
                if len(k) + (0 if ix.hash else ixmod.RID_BYTES) > self.pool.page_size // 4:
                    raise ExecError("capacity", "key of index %s is too large for %d-byte pages"
                                    % (ix.name, self.pool.page_size))
                if ix.unique and all(c is not None for c in cols):
                    if k in seen:
                        raise ExecError("constraint", "duplicate key in unique index %s" % ix.name)
                    seen.add(k)
                    for _k, rid in ims.matches(ix, k):
                        if rid not in replaced:
                            raise ExecError("constraint", "duplicate key in unique index %s" % ix.name)

    def store(self, t, vals):
        """Widen and check NOT NULL; the values are ready to encode."""
        vals = [widen(ty, v) for (_n, ty), v in zip(t.cols, vals)]
        return self.cat.check_not_null(t, vals)

    def insert(self, node):
        t = self.table(node[1])
        names = [unname(c) for c in node[2][1:]] or [n for n, _ty in t.cols]
        where = [[n for n, _ty in t.cols].index(c) for c in names]
        sc = Scope()
        rows = []
        for row in node[3:]:
            fs = [compile_expr(e, sc) for e in row[1:]]
            vals = [None] * len(t.cols)
            for pos, f in zip(where, fs):
                vals[pos] = f([])
            rows.append(vals)
        rows = [self.store(t, v) for v in rows]
        self.validate(t, [(v, None, None) for v in rows])
        for vals in rows:
            rid = t.heap.insert(codec.enc_row(t.types, vals))
            self.ims.add_row(t, vals, rid)
        return [], "OK %d" % len(rows)

    def update(self, node):
        t = self.table(node[1])
        sc = Scope(t.name, t)
        sets = [(sc.pos[unname(c)], compile_expr(e, sc)) for c, e in node[2][1:]]
        found = drain(self.scan_plan(t, sc, self.where_of(node)))       # Halloween: read everything first
        changes = []
        for rid, old in found:
            new = list(old)
            for pos, f in sets:
                new[pos] = f(old)                                          # every expression sees the old row
            changes.append((self.store(t, new), old, rid))
        self.validate(t, changes)
        for new, old, rid in changes:
            if new != old or any(type(a) is not type(b) for a, b in zip(new, old)):
                t.heap.update(rid, codec.enc_row(t.types, new))
                self.ims.change_row(t, old, new, rid)
        return [], "OK %d" % len(changes)

    def delete(self, node):
        t = self.table(node[1])
        found = drain(self.scan_plan(t, Scope(t.name, t), self.where_of(node)))
        for rid, old in found:
            t.heap.delete(rid)
            self.ims.remove_row(t, old, rid)
        return [], "OK %d" % len(found)

    # ---- definitions --------------------------------------------------------------------
    def create_table(self, node):
        name = unname(node[1])
        cols, pk, nn = [], [], []
        for cd in node[2:]:
            cname = unname(cd[1])
            cols.append((cname, cd[2].upper()))
            if "primary-key" in cd[3:]:
                pk.append(cname)
            if "not-null" in cd[3:]:
                nn.append(cname)
        if pk and self.ims.name_taken(name + "_pk"):
            raise codec.CodecError("name", "an index named %s_pk already exists" % name)
        t = self.cat.create(name, cols, pk, nn)
        if pk:
            self.ims.create(name + "_pk", t, t.pk, ixmod.PRIMARY)
        return [], "OK"

    def create_index(self, node):
        name, t, cols, method = unname(node[1]), self.table(node[2]), [unname(c) for c in node[3][1:]], node[4]
        flags = (ixmod.UNIQUE if node[0] == "create-unique-index" else 0) | (ixmod.HASH if method == "hash" else 0)
        self.ims.create(name, t, cols, flags)
        return [], "OK"

    def drop_table(self, node):
        t = self.table(node[1])
        self.ims.drop_table(t)
        self.cat.drop(t.name)
        return [], "OK"

    def drop_index(self, node):
        self.ims.drop(unname(node[1]))
        return [], "OK"
