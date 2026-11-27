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

Chapter 17 adds joins (joins.py): a FROM with several range variables runs as a left-deep chain of join steps, each by the
algorithm `.set join` names (nested loop, block nested loop, index nested loop, hash join with Grace partitioning).

Chapter 18 turns the construction of those operators into planning (planner.py and the planner section below): a SELECT, and the WHERE of
an UPDATE or DELETE, becomes a tree of Plan nodes (constant folding, Empty, conjuncts pushed down to their table, IndexScan by the best
index a `col op literal` condition fits, a rule for `.set join auto`) that EXPLAIN prints and that is then built into the operators above.
`.set opt off` skips the rewrites and the index choice, which gives the plans of chapters 15 to 17.

Chapter 19 adds statistics (ANALYZE, stats.py) and a cost-based choice (costing.py) of access path, join order and join algorithm
when every table of a statement has statistics; EXPLAIN then prints `rows=` estimates.

Chapter 27 adds cursors (cursors.py): DECLARE plans a SELECT (with the first-rows rule, ordered_scan), FETCH runs the suspended tree.
"""
import codec
import costing
import cursors
import index as ixmod
import joins
import locks as lk
import planner
import sortagg
import stats
from planner import Plan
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
    """The columns an expression may name: one or more range variables, laid side by side in a row
    (chapter 17: the row of a join is the concatenation of one row of each range variable, in FROM order)."""

    def __init__(self, rv=None, table=None, rvs=None):
        if rvs is None:
            rvs = [(rv, table)] if table else []
        self.rv = rv
        self.rvs, off = [], 0                      # (name, table, offset of its first column)
        for name, t in rvs:
            self.rvs.append((name, t, off))
            off += len(t.cols)
        self.width = off
        self.names = [{n: i for i, (n, _t) in enumerate(t.cols)} for _n, t, _o in self.rvs]

    def resolve(self, e):
        """Absolute position in the row of a ('col', [table,] name) node (the binder has checked it is unambiguous)."""
        cname = unname(e[-1])
        if len(e) == 3:
            q = unname(e[1])
            for (name, _t, off), cols in zip(self.rvs, self.names):
                if name == q:
                    return off + cols[cname]
        else:
            for (_n, _t, off), cols in zip(self.rvs, self.names):
                if cname in cols:
                    return off + cols[cname]
        raise AssertionError("unresolved column %r" % (e,))

    def rv_of(self, pos):
        for k in range(len(self.rvs) - 1, -1, -1):
            if pos >= self.rvs[k][2]:
                return k

    def type_at(self, pos):
        k = self.rv_of(pos)
        return self.rvs[k][1].cols[pos - self.rvs[k][2]][1]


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
        i = sc.resolve(e)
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


class Empty:
    """Chapter 18: a row source that is known to return nothing (a condition that is false for every row). Reads no page."""

    def open(self):
        pass

    def next(self):
        return None

    def close(self):
        pass


class IndexScan:
    """Chapter 18: the rows of a table found through an index, in index order (key, then RID), fetched from the heap by RID.
    A B+tree is read as the key range [lo, hi] leaf by leaf (lazily, so a LIMIT above stops it early); a hash index answers
    its one equality key. Chapter 27: a cursor suspends the scan between FETCHes; the scan then keeps only the last key it
    returned and, when asked again, descends from the root to the first key after it."""

    def __init__(self, table, access, ims):
        self.table, self.a, self.ims = table, access, ims
        self.last = None

    def _tree_iter(self, after):
        a = self.a
        lo = a.lo if after is None else after
        for k, v in a.ix.tree.range_iter(lo, a.hi):
            if after is not None and k <= after:
                continue
            yield k, (v >> 16, v & 0xFFFF)

    def open(self):
        a = self.a
        self.last = None
        if a.hashed:
            self.it = iter(self.ims.matches(a.ix, a.prefix))
        else:
            self.it = self._tree_iter(None)

    def suspend(self):
        if not self.a.hashed:
            self.it = None

    def next(self):
        if self.it is None:                            # resumed: find the place again by key
            self.it = self._tree_iter(self.last)
        h = self.table.heap
        for key, rid in self.it:
            if not self.a.hashed:
                self.last = key
            if hasattr(h, "try_get"):                  # chapter 26: skip the versions this transaction does not see
                d = h.try_get(rid)
                if d is None:
                    continue
                return rid, codec.dec_row(self.table.types, d)
            return rid, codec.dec_row(self.table.types, h.get(rid))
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
        self.mv = srv.mvcc
        self.first_rows = False       # chapter 27: plan a cursor's SELECT for its first rows (ordered access paths)

    def execute(self, tree):
        h = tree[0]
        t = self.srv.txn
        fn = {"begin": lambda _n: (t.begin(), ([], "OK"))[1], "commit": lambda _n: (t.commit(), ([], "OK"))[1],
              "rollback": lambda _n: (t.rollback(), ([], "OK"))[1], "select": self.select, "explain": self.explain, "insert": self.insert, "update": self.update, "delete": self.delete,
              "create-table": self.create_table, "create-index": self.create_index,
              "create-unique-index": self.create_index, "drop-table": self.drop_table,
              "drop-index": self.drop_index, "analyze": self.analyze, "vacuum": self.vacuum,
              "declare": self.declare, "fetch": self.fetch, "close": self.close_cursor}.get(h)
        self.cbo, self.choice = False, None
        if h == "declare" and not t.active:
            raise ExecError("txn", "a cursor needs an open transaction: BEGIN first")
        if t.cursors and h in ("insert", "update", "delete", "drop-table", "drop-index"):
            self.srv.guard_cursor_tables(self.written_table(h, tree))
        if self.mv is not None and h in self.DDL + ("vacuum",):
            self.mv.gate("maint" if h in ("analyze", "vacuum") else "ddl")
        self.lock_statement(h, tree)
        self.cbo, self.choice = False, None
        return fn(tree)

    # ---- locks (chapter 25) ---------------------------------------------------------------
    DDL = ("create-table", "create-index", "create-unique-index", "drop-table", "drop-index", "analyze")

    def lock_statement(self, h, tree):
        """Take the locks a statement needs before it changes anything; a lock that cannot be granted raises locks.Wait and the
        statement runs again from the start when it is. UPDATE and DELETE take their row locks after they have found their rows."""
        lm, s = self.srv.lm, self.srv.txn
        if lm.off:
            return
        if h in self.DDL:
            lm.acquire(s, lk.CATALOG, lk.X)
            self.take_writer()
        elif h in ("select", "insert", "update", "delete", "declare"):
            lm.acquire(s, lk.CATALOG, lk.IS)
            if h == "declare":
                self.lock_select(tree[2])         # chapter 27: the locks of the SELECT, kept to the end of the transaction
            elif h == "select":
                self.lock_select(tree)
            elif h == "insert":
                t = self.table(tree[1])
                n = len(tree) - 3
                if lm.escalation and lm.row_x_count(s, t.name) + n > lm.escalation:
                    lm.acquire(s, lk.table_res(t.name), lk.X)
                else:
                    lm.acquire(s, lk.table_res(t.name), lk.IX)
                self.take_writer()

    def take_writer(self):
        s = self.srv.txn
        self.srv.lm.acquire(s, lk.WRITER, lk.X)
        s.on_writer()

    def lock_select(self, node):
        part = {p[0]: p for p in node[1:] if isinstance(p, tuple)}
        rvs = self.flatten(part["from"][1:])
        lm, s = self.srv.lm, self.srv.txn
        if len(rvs) == 1:                         # a point lookup (one row through a unique index) locks the row, not the table
            n, t, on = rvs[0]
            self.cbo = self.stats_ok([t])
            fp = self.from_plan([(n, t, on)], Scope(rvs=[(n, t)]), self.where_of(node))
            if fp.single:
                found = drain(fp.build())
                if found:
                    lm.acquire(s, lk.table_res(t.name), lk.IS)
                    for rid, _row in found:
                        lm.acquire(s, lk.row_res(t.name, rid), lk.S)
                    return
        for _n, t, _on in rvs:
            lm.acquire(s, lk.table_res(t.name), lk.S)

    def lock_changes(self, t, fp, found):
        """UPDATE/DELETE: the table lock (IX for a point, SIX for a scan), then X on each row found, or X on the table past the
        escalation threshold; then the writer lock."""
        lm, s = self.srv.lm, self.srv.txn
        if lm.off:
            return
        tr = lk.table_res(t.name)
        if not found:
            if fp.single:
                lm.acquire(s, tr, lk.SIX)         # the absence of the row was read
            return
        if lm.held(s, tr) != lk.X:
            if lm.escalation and lm.row_x_count(s, t.name) + len(found) > lm.escalation:
                lm.acquire(s, tr, lk.X)
            else:
                for rid, _row in found:
                    lm.acquire(s, lk.row_res(t.name, rid), lk.X)
        self.take_writer()

    def new_row_lock(self, t, rid):
        lm, s = self.srv.lm, self.srv.txn
        if lm.off:
            return
        if lm.held(s, lk.table_res(t.name)) != lk.X:
            lm.force(s, lk.row_res(t.name, rid), lk.X)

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

    # ---- the planner (chapter 18) -----------------------------------------------------------
    def const(self, e):
        return compile_expr(e, Scope())([])

    @staticmethod
    def chain(conds):
        e = conds[0]
        for c in conds[1:]:
            e = ("and", e, c)
        return e

    def text(self, e):
        t = planner.sql_text(e, unname)
        if t.startswith("(") and t.endswith(")"):          # the outermost parentheses add nothing
            depth, quoted = 0, False
            for i, ch in enumerate(t):
                if ch == "'":
                    quoted = not quoted
                elif not quoted:
                    depth += (ch == "(") - (ch == ")")
                    if depth == 0 and i < len(t) - 1:
                        return t
            return t[1:-1]
        return t

    # ---- statistics and costs (chapter 19) ----------------------------------------------------
    def stats_ok(self, tables):
        """True if the optimizer is on and every table has statistics: only then is a statement planned by cost."""
        return self.srv.opt and all(self.srv.stats.get(t) is not None for t in tables)

    def cond_ctx(self, name, t, st):
        sc = Scope(rvs=[(name, t)])

        def fit(pos, node):
            if not planner.is_lit(node):
                return None
            v = planner.literal_for(t.cols[pos][1], node, unname)
            return None if v is None else v[0]
        return costing.CondCtx(lambda c: planner.search_terms(c, sc.resolve, lambda p: t.cols[p][1], unname),
                               lambda pos: st.cols[t.cols[pos][0]], sc.resolve, fit)

    def cbo_access(self, name, t, st, conds):
        """Cost-based access path of one table: (Access or None, rows of the scan, rows after all conjuncts, cost).
        The sequential scan costs the pages ANALYZE saw; each usable index costs what its range costs, and the cheapest wins; a tie
        goes to the sequential scan, then to chapter 18's order among indexes."""
        cx = self.cond_ctx(name, t, st)
        R = float(st.rows)
        rows_f = R * costing.table_sel(conds, cx)
        best, best_cost, best_rows = None, float(st.pages), R
        if conds:
            ps = self.pool.page_size
            for acc in planner.candidates(t, self.ims.of_table(t), conds, cx.terms_of, unname):
                m = R * costing.table_sel(acc.used, cx)
                if acc.hashed:
                    cost = costing.hash_cost(m)
                else:
                    cost = costing.btree_cost(R, costing.half_leaf(ps, [t.cols[[n for n, _y in t.cols].index(c)][1] for c in acc.ix.cols]), m)
                if cost < best_cost:
                    best, best_cost, best_rows = acc, cost, m
        return best, best_rows, rows_f, best_cost

    def scan_of(self, name, t, conds):
        """A Plan that reads table `t` (range variable `name`) and keeps the rows for which every conjunct in `conds`
        (each over this table alone) is true: an IndexScan when a search condition fits an index, else a SeqScan.
        With statistics (chapter 19) the access path is the cheapest by the cost model instead of chapter 18's rule."""
        sc = Scope(rvs=[(name, t)])
        access, scan_rows, rows_f = None, None, None
        if self.cbo:
            access, scan_rows, rows_f, _cost = self.cbo_access(name, t, self.srv.stats.get(t), conds)
        elif conds and self.srv.opt:
            access = planner.choose_access(
                t, self.ims.of_table(t), conds,
                lambda c: planner.search_terms(c, sc.resolve, lambda p: t.cols[p][1], unname), unname)
        if access is not None:
            ims = self.ims
            scan = Plan("IndexScan", "%s.%s" % (t.name, access.ix.name), [], lambda k: IndexScan(t, access, ims),
                        note="[%s]" % " AND ".join(self.text(c) for c in access.used), single=access.single, est=scan_rows)
            conds = [c for c in conds if c not in access.used]
        else:
            scan = Plan("SeqScan", t.name, [], lambda k: SeqScan(t), est=scan_rows)
        if conds:
            f = compile_expr(self.chain(conds), sc)
            scan = Plan("Filter", self.text(self.chain(conds)), [scan], lambda k: Filter(k[0], f), single=scan.single, est=rows_f)
        return scan

    def classify(self, rvs, sc, where):
        """Chapter 18: the pool of conjuncts of a FROM list and its WHERE, placed. Returns (per_table, steps, rest, empty):
        the conjuncts of each range variable, those of each join step, the conjuncts left above the joins (optimizer off),
        and whether a conjunct is never true."""
        opt = self.srv.opt
        n = len(rvs)
        per_table, steps, rest = [[] for _ in rvs], [[] for _ in rvs], []
        raw = []
        for k, (_n, _t, on) in enumerate(rvs):
            if on is not None:
                raw += [(c, k) for c in self.conjuncts(on)]
        if where is not None:
            raw += [(c, None) for c in self.conjuncts(where)]
        empty = False
        for c, k in raw:
            if opt:
                for c2 in planner.conjuncts(planner.fold(c, self.const, ExecError)):
                    if c2 == ("true",):
                        continue
                    if c2 in (("false",), ("null",)):
                        empty = True
                        continue
                    where_ = {sc.rv_of(sc.resolve(x)) for x in planner.cols_in(c2)}
                    if len(where_) <= 1:
                        per_table[min(where_) if where_ else 0].append(c2)
                    else:
                        steps[max(where_)].append(c2)
            elif k is not None:
                steps[k].append(c)
            else:
                p = self.column_pair(c, sc)
                if p:
                    steps[max(sc.rv_of(p[0]), sc.rv_of(p[1]))].append(c)
                else:
                    rest.append(c)
        return per_table, steps, rest, empty

    def choose_order(self, rvs, sc, where):
        """Chapter 19: with statistics for every table, the order of the join chain and the algorithm of each step, by cost.
        Returns the new order of `rvs` (a list of indexes) and remembers the choice for from_plan; None if the statement is not
        planned by cost, has no join, or is empty."""
        self.cbo, self.choice = False, None
        if not self.stats_ok([t for _n, t, _on in rvs]):
            return None
        self.cbo = True
        if len(rvs) < 2:
            return None
        per_table, steps, _rest, empty = self.classify(rvs, sc, where)
        if empty:
            return None
        srv, ps = self.srv, self.pool.page_size
        rels, edges = [], []
        for k, (name, t, _on) in enumerate(rvs):
            st = srv.stats.get(t)
            _acc, _sr, rows_f, cost = self.cbo_access(name, t, st, per_table[k])
            ndv = {i: st.cols[cn].distinct for i, (cn, _ty) in enumerate(t.cols)}
            nulls = {i: (st.cols[cn].nulls / st.rows if st.rows else 0.0) for i, (cn, _ty) in enumerate(t.cols)}
            width = max(8.0, st.pages * ps / max(1, st.rows))
            rels.append(costing.Rel(k, name, st.rows, st.pages, width, rows_f, cost, ndv, nulls, self.make_probe(t, st)))
        for k in range(len(rvs)):
            for c in steps[k]:
                rv_set = {sc.rv_of(sc.resolve(x)) for x in planner.cols_in(c)}
                key, p = None, self.column_pair(c, sc)
                if p is not None:
                    a, b = p
                    key = (sc.rv_of(a), a - sc.rvs[sc.rv_of(a)][2], sc.rv_of(b), b - sc.rvs[sc.rv_of(b)][2],
                           sc.type_at(a) != sc.type_at(b))
                edges.append(costing.Edge(rv_set, key))
        self.choice = costing.order_joins(rels, edges, srv.join_mode, ps, srv.work_mem)
        return self.choice.order

    def make_probe(self, t, st):
        """probe(keycols): the page reads of one index nested loop probe of table t by the join key columns, or None if no index
        qualifies (chapter 17, P.5.3)."""
        ps = self.pool.page_size

        def probe(keycols):
            pick = self.pick_index(t, [(0, ic, mixed) for ic, mixed in keycols])
            if pick is None:
                return None
            ix, used = pick
            names = [n for n, _ty in t.cols]
            if (ix.unique or ix.primary) and len(used) == len(ix.cols):
                m = 1.0
            else:
                nd = 1.0
                for _o, ic, _m in used:
                    nd *= max(1, st.cols[names[ic]].distinct)
                m = st.rows / max(1.0, min(float(st.rows), nd)) if st.rows else 0.0
            if ix.hash:
                return costing.hash_cost(m)
            return costing.btree_cost(st.rows, costing.half_leaf(ps, [t.cols[names.index(c)][1] for c in ix.cols]), m)
        return probe

    def from_plan(self, rvs, sc, where):
        """The plan of a FROM list with its conditions: scans (maybe through indexes), filters, and a left-deep chain of joins."""
        n = len(rvs)
        per_table, steps, rest, empty = self.classify(rvs, sc, where)
        if empty:
            return Plan("Empty", "", [], lambda k: Empty(), single=True, est=0.0 if self.cbo else None)
        plan = self.scan_of(rvs[0][0], rvs[0][1], per_table[0])
        for k in range(1, n):
            plan = self.join_plan(plan, sc, k, steps[k], per_table[k])
        if rest:
            f = compile_expr(self.chain(rest), sc)
            plan = Plan("Filter", self.text(self.chain(rest)), [plan], lambda k: Filter(k[0], f))
        return plan

    def join_plan(self, outer, sc, k, conds, inner_conds):
        """Step k of the chain: the outer plan joined with base table k by the algorithm `.set join` names (auto: a rule)."""
        name, t, off = sc.rvs[k]
        keys, residual = [], []
        for c in conds:
            p = self.column_pair(c, sc)
            if p is not None:
                a, b = p
                if sc.rv_of(a) == k and sc.rv_of(b) < k:
                    a, b = b, a
                if sc.rv_of(b) == k and sc.rv_of(a) < k:
                    keys.append((a, b - off, sc.type_at(a) != sc.type_at(b)))
                    continue
            residual.append(c)
        fns = [compile_expr(c, sc) for c in conds]
        resid_fns = [compile_expr(c, sc) for c in residual]
        srv = self.srv
        mode = srv.join_mode
        pick = self.pick_index(t, keys) if keys else None
        est = self.choice.rows_after[k] if self.choice is not None else None
        if mode == "auto":
            if self.choice is not None:
                algo = self.choice.algos[k]     # chapter 19: the cheapest algorithm by the cost model
            elif srv.opt and outer.single and pick is not None:
                algo = "index"                  # rule: at most one outer row, so one probe beats scanning or hashing the inner table
            else:
                algo = "hash" if keys else "block"
        else:
            algo = mode
        if algo == "index" and pick is None:
            algo = "block"
        if algo == "hash" and not keys:
            algo = "block"
        text = " AND ".join(self.text(c) for c in conds) or "true"
        if algo == "index":
            ix, used = pick
            ctypes = [t.cols[ic][1] for _o, ic, _m in used]
            local = Scope(rvs=[(name, t)])
            ipred = [compile_expr(c, local) for c in inner_conds] or None
            opos = [o for o, _i, _m in used]
            single = outer.single and (ix.unique or ix.primary) and len(used) == len(ix.cols)
            note = "[%s]" % " AND ".join(self.text(c) for c in conds + inner_conds)
            return Plan("IndexNestedLoopJoin", "%s.%s" % (t.name, ix.name), [outer],
                        lambda kids: joins.IndexNestedLoop(kids[0], t, ix, self.ims, opos, ctypes, fns, ipred), note=note, single=single,
                        est=est)
        inner = self.scan_of(name, t, inner_conds)
        B, ps = srv.work_mem, self.pool.page_size
        if algo == "nested":
            return Plan("NestedLoopJoin", text, [outer, inner], lambda kids: joins.NestedLoop(kids[0], kids[1], fns),
                        single=outer.single and inner.single, est=est)
        if algo == "block":
            return Plan("BlockNestedLoopJoin", text, [outer, inner],
                        lambda kids: joins.BlockNestedLoop(kids[0], kids[1], keys, resid_fns if keys else fns, B, ps),
                        single=outer.single and inner.single, est=est)
        return Plan("HashJoin", text, [outer, inner],
                    lambda kids: joins.HashJoin(kids[0], kids[1], keys, resid_fns, srv.temp, B, ps), single=outer.single and inner.single,
                    est=est)

    # ---- joins (chapter 17) ---------------------------------------------------------------
    def flatten(self, srcs):
        """The FROM list as [(range variable name, table, ON condition or None)] in FROM order: the left-deep order in which
        the join steps run. A comma item and the first table of a JOIN chain have no ON."""
        out = []
        for s in srcs:
            chain = []
            while s[0] == "join":
                chain.append((s[2], s[3]))
                s = s[1]
            for tr, on in [(s, None)] + list(reversed(chain)):
                t = self.table(tr[1])
                out.append((unname(tr[2]) if len(tr) > 2 else t.name, t, on))
        return out

    @staticmethod
    def conjuncts(e):
        if e[0] == "and":
            return Executor.conjuncts(e[1]) + Executor.conjuncts(e[2])
        return [e]

    @staticmethod
    def column_pair(c, sc):
        """(position, position) of a conjunct `col = col` over two different range variables, else None."""
        if c[0] == "=" and c[1][0] == "col" and c[2][0] == "col":
            a, b = sc.resolve(c[1]), sc.resolve(c[2])
            if sc.rv_of(a) != sc.rv_of(b):
                return a, b
        return None

    def pick_index(self, t, keys):
        """The index of t whose leading columns are all equated to outer columns of the same type (a hash index: all its
        columns); the longest such prefix wins, ties go to the smaller name. Returns (index, [(outer, inner col, mixed)])."""
        best = None
        for ix in self.ims.of_table(t):
            cols = [[n for n, _ty in t.cols].index(c) for c in ix.cols]
            used = []
            for ic in cols:
                hit = next((kk for kk in keys if kk[1] == ic and not kk[2]), None)
                if hit is None:
                    break
                used.append(hit)
            if not used or (ix.hash and len(used) < len(cols)):
                continue
            if best is None or len(used) > len(best[1]):
                best = (ix, used)
        return best

    # ---- SELECT -------------------------------------------------------------------------
    def norm(self, e):
        """A comparable form of an expression: a column is its absolute position in the row (so t.a and a are equal)."""
        if e[0] == "col":
            return ("col", self.nsc.resolve(e))
        return (e[0],) + tuple(self.norm(x) if isinstance(x, tuple) else x for x in e[1:])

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


    def plan_select(self, node):
        part = {p[0]: p for p in node[1:] if isinstance(p, tuple)}
        distinct = "distinct" in node[1:2]
        srcs = part["from"][1:]
        rvs = self.flatten(srcs)
        sc = Scope(rvs=[(n, t) for n, t, _on in rvs])
        from_order = [(n, t) for n, t, _on in rvs]
        order = self.choose_order(rvs, sc, self.where_of(node))      # chapter 19: join order by cost (None: the FROM order)
        if order is not None and order != list(range(len(rvs))):
            rvs = [rvs[i] for i in order]
            sc = Scope(rvs=[(n, t) for n, t, _on in rvs])
        self.nsc = sc
        srv = self.srv
        space, B = srv.temp, srv.work_mem
        # the select list: * expands to column references; an alias names its item
        items, aliases = [], {}
        for it in part["items"][1:]:
            if it[0] == "star":
                for name, t in from_order:                 # `*` lists the columns in FROM order, whatever the join order
                    if len(it) == 1 or unname(it[1]) == name:
                        for cname, _ty in t.cols:
                            items.append(("col", name, cname))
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
        items_txt = ", ".join(self.text(e) for e in items)
        orders_txt = ", ".join(self.text(e) + (" DESC" if d else "") for e, d in orders)
        plan = self.from_plan(rvs, sc, self.where_of(node))
        if self.first_rows and srv.opt and orders and not aggregating and not distinct and len(rvs) == 1:
            ordered = self.ordered_scan(plan, rvs[0], sc, orders)
            if ordered is not None:
                plan, orders = ordered, []
        est = plan.est                                  # chapter 19: rows the operators above return (None without statistics)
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
            feed = infns + argfns
            plan = Plan("Project", "", [plan], lambda k: Project(k[0], feed), hidden=True, est=est)
            if est is not None:
                est = self.group_rows(group, est)
            agg_txt = "; ".join(x for x in (", ".join(self.text(g) for g in group), ", ".join(self.text(c) for c in calls)) if x)
            if srv.agg_mode == "sort":
                plan = Plan("SortAggregate", agg_txt, [plan], lambda k: sortagg.SortAggregate(k[0], nk, aggs, space, B), est=est)
            else:
                plan = Plan("HashAggregate", agg_txt, [plan], lambda k: sortagg.HashAggregate(k[0], nk, aggs, space, B), est=est)
            # after aggregation every expression is over the group row: [keys..., aggregate results...]
            sub = lambda e: self.subst(e, keymap, aggmap)
            empty = Scope()
            if having is not None:
                hf = compile_expr(sub(having), empty)
                if est is not None:
                    est = est * costing.DEFAULT
                plan = Plan("Filter", self.text(having), [plan], lambda k: Filter(k[0], hf), est=est)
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
        pfns = [compile_expr(e, scope) for e in items_c + hidden]
        plan = Plan("Project", items_txt, [plan], lambda k: Project(k[0], pfns), est=est)
        if distinct:
            if est is not None and not aggregating:
                est = self.group_rows(items, est)
            plan = Plan("HashDistinct", "", [plan], lambda k: sortagg.HashDistinct(k[0], space, B), est=est)
        limit = int(part["limit"][1]) if "limit" in part else None
        offset = int(part["offset"][1]) if "offset" in part else 0
        if spec:
            if limit is not None:
                if est is not None:
                    est = min(est, float(limit + offset))
                plan = Plan("TopN", "%s; %d" % (orders_txt, limit + offset), [plan],
                            lambda k: sortagg.TopN(k[0], spec, limit + offset, space, B), est=est)
            else:
                plan = Plan("Sort", orders_txt, [plan], lambda k: sortagg.Sort(k[0], spec, space, B), est=est)
            if hidden:
                plan = Plan("Strip", "", [plan], lambda k: sortagg.Strip(k[0], ncols), hidden=True, est=est)
        if limit is not None:
            if est is not None:
                est = 0.0 if est <= 0 else max(1.0, min(float(limit), est - offset))
            plan = Plan("Limit", "%d" % limit + (" offset %d" % offset if offset else ""), [plan],
                        lambda k: Limit(k[0], limit, offset), est=est)
        return plan

    def group_rows(self, exprs, rows):
        """Estimated groups (or distinct rows) for these expressions over `rows` input rows: the product of the distinct counts
        of the plain columns, at most the input; any other expression counts as the input."""
        if not exprs:
            return 1.0
        if rows <= 0:
            return 0.0
        prod = 1.0
        for x in exprs:
            if x[0] != "col":
                return rows
            pos = self.nsc.resolve(x)
            k = self.nsc.rv_of(pos)
            _n, t, off = self.nsc.rvs[k]
            prod *= max(1, self.srv.stats.get(t).cols[t.cols[pos - off][0]].distinct)
        return min(rows, prod)

    def ordered_scan(self, plan, rv, sc, orders):
        """Chapter 27, first-rows planning of a cursor: if the ORDER BY is the ascending leading columns of a B+tree index and the
        table is read by a sequential scan, read the table through the whole index instead; the rows then arrive in order and
        no sort is needed. Returns the new plan, or None."""
        _n, t, _on = rv
        if any(d for _e, d in orders):
            return None
        cols = []
        for e, _d in orders:
            if e[0] != "col":
                return None
            try:
                cols.append(t.cols[sc.resolve(e)][0])
            except Exception:
                return None
        cand = [ix for ix in self.ims.of_table(t) if not ix.hash and list(ix.cols[:len(cols)]) == cols]
        if not cand:
            return None
        ix = min(cand, key=lambda i: (len(i.cols), i.name))
        filt = plan if plan.name == "Filter" and plan.kids and plan.kids[0].name == "SeqScan" else None
        scan = filt.kids[0] if filt else plan
        if scan.name != "SeqScan":
            return None
        acc = planner.Access(ix, None, None, [], False, [], False, 0, False)
        ims = self.ims
        new = Plan("IndexScan", "%s.%s" % (t.name, ix.name), [], lambda k: IndexScan(t, acc, ims), est=scan.est)
        if filt:
            filt.kids[0] = new
            return filt
        return new

    # ---- cursors (chapter 27) ---------------------------------------------------------------
    def written_table(self, h, tree):
        if h == "drop-index":
            ix = self.ims.get(unname(tree[1]))
            return next((n for n in self.cat.names() if self.cat.get(n).id == ix.table_id), None)
        return self.table(tree[1]).name

    def declare(self, node):
        sess = self.srv.txn
        name = unname(node[1])
        if name in sess.cursors:
            raise ExecError("name", "cursor %s is already open" % name)
        self.first_rows = True
        try:
            plan = self.plan_select(node[2])
        finally:
            self.first_rows = False
        part = {p[0]: p for p in node[2][1:] if isinstance(p, tuple)}
        tables = sorted({t.name for _n, t, _on in self.flatten(part["from"][1:])})
        sess.cursors[name] = cursors.Cursor(name, plan, tables)
        return [], "OK"

    def cursor(self, raw):
        c = self.srv.txn.cursors.get(unname(raw))
        if c is None:
            raise ExecError("name", "no open cursor named %s" % unname(raw)[:60])
        return c

    def fetch(self, node):
        c = self.cursor(node[1])
        n = 1 if node[2] is None else int(node[2])
        try:
            rows = c.fetch(n, self.srv)
        except sortagg.AggError as e:                  # a runtime error ends the cursor (and not the transaction)
            self.srv.txn.cursors.pop(c.name, None)
            c.close()
            raise type_err(str(e))
        except BaseException:
            self.srv.txn.cursors.pop(c.name, None)
            c.close()
            raise
        self.srv.cursor_rows += len(rows)
        return [self.fmt_row(r[1]) for r in rows], "OK %d rows" % len(rows)

    def close_cursor(self, node):
        c = self.cursor(node[1])
        del self.srv.txn.cursors[c.name]
        c.close()
        return [], "OK"

    def select(self, node):
        plan = self.plan_select(node)
        try:
            rows = drain(plan.build())
        except sortagg.AggError as e:
            raise type_err(str(e))
        return [self.fmt_row(r[1]) for r in rows], "OK %d rows" % len(rows)

    def explain(self, node):
        """Chapter 18: the plan of a SELECT, one row line per operator, indented two spaces per level. Nothing runs."""
        return [self.fmt_row([line]) for line in self.plan_select(node[1]).lines()], "OK"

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
    def validate(self, t, changes, caps_first=False):
        """changes: [(new_vals, old_vals or None, own_rid or None)]. The rows that will exist after the statement
        must satisfy every index: capacity, NULL in a primary key, and uniqueness over the final state.
        caps_first: the order of the chapter 10 meta-commands (every capacity check before any constraint check);
        otherwise the chapter 15 order (per index: NULL in a primary key, capacity, uniqueness)."""
        ims = self.ims
        replaced = {rid for _n, _o, rid in changes if rid is not None}
        for ix in (ims.of_table(t) if caps_first else ()):
            for new, old, _rid in changes:
                k, _cols = ims.key_of(t, ix, new)
                if old is not None and ims.key_of(t, ix, old)[0] == k:
                    continue
                if len(k) + (0 if ix.hash else ixmod.RID_BYTES) > self.pool.page_size // 4:
                    raise ExecError("capacity", "key of index %s is too large for %d-byte pages"
                                    % (ix.name, self.pool.page_size))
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
                        if rid not in replaced and self.mv is not None:
                            why = self.mv.blocking(t, rid, self.mv.active_others())
                            if why:
                                raise ExecError(why, "duplicate key in unique index %s" % ix.name if why == "constraint"
                                                else "a transaction that has not ended holds the key of unique index %s" % ix.name)
                        elif rid not in replaced:
                            self.srv.lm.force(self.srv.txn, lk.row_res(t.name, rid), lk.S)     # the failure read this row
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
        if self.mv is not None:
            for vals in rows:
                self.mv.insert_row(t, vals)
            return [], "OK %d" % len(rows)
        for vals in rows:
            rid = t.heap.insert(codec.enc_row(t.types, vals))
            self.new_row_lock(t, rid)
            self.ims.add_row(t, vals, rid)
        return [], "OK %d" % len(rows)

    def update(self, node):
        t = self.table(node[1])
        sc = Scope(t.name, t)
        sets = [(sc.names[0][unname(c)], compile_expr(e, sc)) for c, e in node[2][1:]]
        self.cbo = self.stats_ok([t])
        fp = self.from_plan([(t.name, t, None)], sc, self.where_of(node))
        self.srv.lm.acquire(self.srv.txn, lk.table_res(t.name), lk.IX if fp.single else lk.SIX)
        found = drain(fp.build())    # Halloween: read everything first
        self.lock_changes(t, fp, found)
        changes = []
        for rid, old in found:
            new = list(old)
            for pos, f in sets:
                new[pos] = f(old)                                          # every expression sees the old row
            changes.append((new, old, rid))
        changes = [(self.store(t, new), old, rid) for new, old, rid in changes]   # ERR type of every match first
        if self.mv is not None:
            self.mv.check_rows(t, [rid for _n, _o, rid in changes])
            self.validate(t, changes)
            for new, _old, rid in changes:
                self.mv.update_row(t, rid, new)
            return [], "OK %d" % len(changes)
        self.validate(t, changes)
        for new, old, rid in changes:
            if new != old or any(type(a) is not type(b) for a, b in zip(new, old)):
                t.heap.update(rid, codec.enc_row(t.types, new))
                self.ims.change_row(t, old, new, rid)
        return [], "OK %d" % len(changes)

    def delete(self, node):
        t = self.table(node[1])
        self.cbo = self.stats_ok([t])
        fp = self.from_plan([(t.name, t, None)], Scope(t.name, t), self.where_of(node))
        self.srv.lm.acquire(self.srv.txn, lk.table_res(t.name), lk.IX if fp.single else lk.SIX)
        found = drain(fp.build())
        self.lock_changes(t, fp, found)
        if self.mv is not None:
            self.mv.check_rows(t, [rid for rid, _o in found])
            for rid, _old in found:
                self.mv.delete_row(t, rid)
            return [], "OK %d" % len(found)
        for rid, old in found:
            t.heap.delete(rid)
            self.ims.remove_row(t, old, rid)
        return [], "OK %d" % len(found)

    def analyze(self, node):
        """Chapter 19: read each named table (all tables if none is named) once and store its statistics."""
        tables = [self.table(node[1])] if len(node) > 1 else [self.cat.get(n) for n in self.cat.names()]
        for t in tables:
            rows = [codec.dec_row(t.types, d) for _rid, d in t.heap.scan()]
            self.srv.stats.put(t, stats.collect(t, rows, len(t.heap.fsm)))
        return [], "OK"

    def vacuum(self, node):
        """Chapter 26: remove the versions no snapshot can see any more (and their index entries). `OK <n>`: how many."""
        tables = [self.table(node[1])] if len(node) > 1 else [self.cat.get(n) for n in self.cat.names()]
        return [], "OK %d" % (self.mv.vacuum(tables) if self.mv is not None else 0)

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
