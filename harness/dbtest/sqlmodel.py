"""Chapter 15 helpers: a model of SQL expression evaluation and of one table under SELECT, INSERT, UPDATE, DELETE.

The model implements exactly what chapter 15 (Concepts 3 to 5 and Project P.4 to P.8) specifies and nothing the book
leaves open: three-valued logic, the arithmetic rules (truncating INTEGER division, overflow and division by zero are
`ERR type`), widening, left-to-right evaluation with AND and OR the only operators that may skip an operand, and
statement-level atomicity (a failing statement changes nothing; unique constraints hold on the final state).

Generators build an expression as a tree that knows both its SQL text and its value for a row (a dict), so the
expected answer comes from construction, not from a second parser.
"""
from . import gen

INT_MIN, INT_MAX = -2**63, 2**63 - 1


class SqlError(Exception):
    """An error the database must report: category is 'type' (run time) or 'constraint'."""

    def __init__(self, category, message=""):
        super().__init__(message or category)
        self.category = category


def check_int(v):
    if not INT_MIN <= v <= INT_MAX:
        raise SqlError("type", "integer overflow")
    return v


def check_real(v):
    if v != v or v in (float("inf"), float("-inf")):
        raise SqlError("type", "real overflow")
    return v


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def arith(op, a, b):
    if a is None or b is None:
        return None
    if isinstance(a, int) and isinstance(b, int):
        if op == "+":
            return check_int(a + b)
        if op == "-":
            return check_int(a - b)
        if op == "*":
            return check_int(a * b)
        if b == 0:
            raise SqlError("type", "division by zero")
        q = abs(a) // abs(b)
        if op == "/":
            return check_int(-q if (a < 0) != (b < 0) else q)
        return (-1 if a < 0 else 1) * (abs(a) % abs(b))      # the remainder has the sign of the dividend
    a, b = float(a), float(b)
    if op == "/":
        if b == 0.0:
            raise SqlError("type", "division by zero")
        return check_real(a / b)
    return check_real({"+": a + b, "-": a - b, "*": a * b}[op])


def cmp(op, a, b):
    if a is None or b is None:
        return None
    if is_num(a) and is_num(b) and type(a) is not type(b):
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
    return None if a is None else (not a)


def like(s, p):
    """LIKE by recursion over the pattern: % is any run (possibly empty), _ is one character, others literal."""
    memo = {}

    def m(i, j):
        if (i, j) in memo:
            return memo[i, j]
        if j == len(p):
            r = i == len(s)
        elif p[j] == "%":
            r = m(i, j + 1) or (i < len(s) and m(i + 1, j))
        else:
            r = i < len(s) and (p[j] == "_" or p[j] == s[i]) and m(i + 1, j + 1)
        memo[i, j] = r
        return r
    return m(0, 0)


def widen(typ, v):
    return float(v) if typ == "REAL" and isinstance(v, int) and not isinstance(v, bool) else v


# ---------------------------------------------------------------------------------------------- expression trees

class Node:
    typ = None          # INTEGER, REAL, TEXT, BOOLEAN or NULL

    def sql(self):
        raise NotImplementedError

    def ev(self, row):
        raise NotImplementedError


class Lit(Node):
    def __init__(self, typ, v):
        self.typ, self.v = typ, v

    def sql(self):
        if self.v is None:
            return "NULL"
        if self.typ == "TEXT":
            return gen.sql_quote(self.v)
        if self.typ == "BOOLEAN":
            return "true" if self.v else "false"
        if self.typ == "REAL":
            return "%.3f" % self.v if abs(self.v) < 1e6 else repr(self.v)
        return str(self.v)

    def ev(self, row):
        return float("%.3f" % self.v) if self.typ == "REAL" and self.v is not None and abs(self.v) < 1e6 else self.v


class Col(Node):
    def __init__(self, name, typ):
        self.name, self.typ = name, typ

    def sql(self):
        return self.name

    def ev(self, row):
        return row[self.name]


class Neg(Node):
    def __init__(self, x):
        self.x, self.typ = x, x.typ

    def sql(self):
        inner = self.x.sql()
        return "(- %s)" % inner if inner.startswith("-") else "(-%s)" % inner     # never "--": that starts a comment

    def ev(self, row):
        v = self.x.ev(row)
        if v is None:
            return None
        return check_int(-v) if isinstance(v, int) else -v


class Arith(Node):
    def __init__(self, op, l, r):
        self.op, self.l, self.r = op, l, r
        self.typ = "REAL" if "REAL" in (l.typ, r.typ) else "INTEGER" if "INTEGER" in (l.typ, r.typ) else "NULL"

    def sql(self):
        return "(%s %s %s)" % (self.l.sql(), self.op, self.r.sql())

    def ev(self, row):
        a, b = self.l.ev(row), self.r.ev(row)           # both operands are evaluated, left first
        return arith(self.op, a, b)


class Cmp(Node):
    typ = "BOOLEAN"

    def __init__(self, op, l, r):
        self.op, self.l, self.r = op, l, r

    def sql(self):
        return "(%s %s %s)" % (self.l.sql(), self.op, self.r.sql())

    def ev(self, row):
        a, b = self.l.ev(row), self.r.ev(row)
        return cmp(self.op, a, b)


class And(Node):
    typ = "BOOLEAN"

    def __init__(self, l, r):
        self.l, self.r = l, r

    def sql(self):
        return "(%s AND %s)" % (self.l.sql(), self.r.sql())

    def ev(self, row):
        a = self.l.ev(row)
        if a is False:
            return False                                 # the right operand is not evaluated
        return and3(a, self.r.ev(row))


class Or(Node):
    typ = "BOOLEAN"

    def __init__(self, l, r):
        self.l, self.r = l, r

    def sql(self):
        return "(%s OR %s)" % (self.l.sql(), self.r.sql())

    def ev(self, row):
        a = self.l.ev(row)
        if a is True:
            return True
        return or3(a, self.r.ev(row))


class Not(Node):
    typ = "BOOLEAN"

    def __init__(self, x):
        self.x = x

    def sql(self):
        return "(NOT %s)" % self.x.sql()

    def ev(self, row):
        return not3(self.x.ev(row))


class IsNull(Node):
    typ = "BOOLEAN"

    def __init__(self, x, negated):
        self.x, self.negated = x, negated

    def sql(self):
        return "(%s IS %sNULL)" % (self.x.sql(), "NOT " if self.negated else "")

    def ev(self, row):
        return (self.x.ev(row) is None) != self.negated


class Between(Node):
    typ = "BOOLEAN"

    def __init__(self, x, lo, hi, negated):
        self.x, self.lo, self.hi, self.negated = x, lo, hi, negated

    def sql(self):
        return "(%s %sBETWEEN %s AND %s)" % (self.x.sql(), "NOT " if self.negated else "", self.lo.sql(), self.hi.sql())

    def ev(self, row):
        x, lo, hi = self.x.ev(row), self.lo.ev(row), self.hi.ev(row)
        r = and3(cmp(">=", x, lo), cmp("<=", x, hi))
        return not3(r) if self.negated else r


class In(Node):
    typ = "BOOLEAN"

    def __init__(self, x, items, negated):
        self.x, self.items, self.negated = x, items, negated

    def sql(self):
        return "(%s %sIN (%s))" % (self.x.sql(), "NOT " if self.negated else "", ", ".join(i.sql() for i in self.items))

    def ev(self, row):
        x = self.x.ev(row)
        vals = [i.ev(row) for i in self.items]
        r = False
        for v in vals:
            r = or3(r, cmp("=", x, v))
        return not3(r) if self.negated else r


class Like(Node):
    typ = "BOOLEAN"

    def __init__(self, x, pat, negated):
        self.x, self.pat, self.negated = x, pat, negated

    def sql(self):
        return "(%s %sLIKE %s)" % (self.x.sql(), "NOT " if self.negated else "", self.pat.sql())

    def ev(self, row):
        s, p = self.x.ev(row), self.pat.ev(row)
        r = None if s is None or p is None else like(s, p)
        return not3(r) if self.negated else r


# ---------------------------------------------------------------------------------------------- generators

class ExprGen:
    """Random well-typed expressions over a column list [(name, TYPE)].

    small=True keeps INTEGER magnitudes small so overflow is rare; zero_p is the chance a divisor is the literal 0
    (division by zero is an error the model predicts)."""

    TEXTS = ["", "a", "ab", "abc", "ba", "b%", "a_c", "é", "日本", "x y", "A", "it's", "p|q", "back\\slash"]
    PATTERNS = ["%", "a%", "%c", "_b%", "a_c", "%b%", "", "___", "%é%", "a%c", "_", "%|%", "%\\%", "it''s"]

    def __init__(self, rng, cols, small=True, null_p=0.06, zero_p=0.04, edge_p=0.03):
        self.rng, self.cols = rng, cols
        self.small, self.null_p, self.zero_p, self.edge_p = small, null_p, zero_p, edge_p

    def of(self, typ, d=3):
        return {"INTEGER": self.integer, "REAL": self.real, "TEXT": self.text, "BOOLEAN": self.boolean}[typ](d)

    def _cols(self, typ):
        return [c for c in self.cols if c[1] == typ]

    def _null(self, typ):
        return Lit(typ, None)

    def integer(self, d):
        r = self.rng
        k = r.random()
        if d <= 0 or k < 0.3:
            if self._cols("INTEGER") and r.random() < 0.6:
                n, t = r.choice(self._cols("INTEGER"))
                return Col(n, t)
            if r.random() < self.null_p:
                return self._null("INTEGER")
            if r.random() < self.edge_p:
                return Lit("INTEGER", r.choice([INT_MAX, INT_MIN, INT_MAX - 1, INT_MIN + 1, 2**62, -2**62, 2**32]))
            return Lit("INTEGER", r.randint(-20, 20) if self.small else r.randint(-10**6, 10**6))
        if k < 0.4:
            return Neg(self.integer(d - 1))
        op = r.choice(["+", "-", "*", "/", "%", "+", "-"])
        right = self.integer(d - 1)
        if op in "/%" and r.random() < self.zero_p:
            right = Lit("INTEGER", 0)
        return Arith(op, self.integer(d - 1), right)

    def real(self, d):
        r = self.rng
        k = r.random()
        if d <= 0 or k < 0.3:
            if self._cols("REAL") and r.random() < 0.6:
                n, t = r.choice(self._cols("REAL"))
                return Col(n, t)
            if r.random() < self.null_p:
                return self._null("REAL")
            if r.random() < self.edge_p:
                return Lit("REAL", r.choice([1e300, -1e300, 1e-300, 0.0]))
            return Lit("REAL", round(r.uniform(-50, 50), 3))
        if k < 0.4:
            return Neg(self.real(d - 1))
        op = r.choice(["+", "-", "*", "/"])
        a, b = self.real(d - 1), self.of(r.choice(["REAL", "INTEGER"]), d - 1)
        if r.random() < 0.5:
            a, b = b, a
        if "REAL" not in (a.typ, b.typ):
            a = self.real(d - 1)
        if op == "/" and r.random() < self.zero_p:
            b = Lit("REAL", 0.0)
        return Arith(op, a, b)

    def text(self, d):
        r = self.rng
        if self._cols("TEXT") and r.random() < 0.6:
            n, t = r.choice(self._cols("TEXT"))
            return Col(n, t)
        if r.random() < self.null_p:
            return self._null("TEXT")
        return Lit("TEXT", r.choice(self.TEXTS))

    def boolean(self, d):
        r = self.rng
        k = r.random()
        if d <= 0 or k < 0.12:
            if self._cols("BOOLEAN") and r.random() < 0.6:
                n, t = r.choice(self._cols("BOOLEAN"))
                return Col(n, t)
            if r.random() < self.null_p:
                return self._null("BOOLEAN")
            return Lit("BOOLEAN", r.random() < 0.5)
        if k < 0.42:
            return self._compare(d)
        if k < 0.55:
            return And(self.boolean(d - 1), self.boolean(d - 1))
        if k < 0.68:
            return Or(self.boolean(d - 1), self.boolean(d - 1))
        if k < 0.75:
            return Not(self.boolean(d - 1))
        if k < 0.83:
            return IsNull(self.of(r.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"]), d - 1), r.random() < 0.5)
        if k < 0.90:
            kind = r.choice(["INTEGER", "REAL", "TEXT"])
            return Between(self.of(kind, d - 1), self._like_typed(kind, d - 1), self._like_typed(kind, d - 1), r.random() < 0.3)
        if k < 0.96:
            kind = r.choice(["INTEGER", "REAL", "TEXT"])
            return In(self.of(kind, d - 1), [self._like_typed(kind, d - 1) for _ in range(r.randint(1, 4))], r.random() < 0.3)
        return Like(self.text(d - 1), Lit("TEXT", r.choice(self.PATTERNS).replace("''", "'")) if r.random() < 0.9 else self.text(0),
                    r.random() < 0.3)

    def _like_typed(self, kind, d):
        """An operand of a numeric or text comparison: the same kind, or the other numeric type."""
        if kind in ("INTEGER", "REAL"):
            return self.of(self.rng.choice(["INTEGER", "REAL"]), d)
        return self.of(kind, d)

    def _compare(self, d):
        r = self.rng
        kind = r.choice(["INTEGER", "REAL", "TEXT", "TEXT", "BOOLEAN", "NUM"])
        if kind == "NUM":
            kind = "INTEGER"
        op = r.choice(["=", "<>", "<", "<=", ">", ">="])
        if kind in ("INTEGER", "REAL"):
            return Cmp(op, self._like_typed(kind, d - 1), self._like_typed(kind, d - 1))
        return Cmp(op, self.of(kind, d - 1), self.of(kind, d - 1))


# ---------------------------------------------------------------------------------------------- statements on one table

def cell(typ, v):
    """The text of a value as the protocol prints it (None for NULL)."""
    if v is None:
        return None
    if typ == "BOOLEAN":
        return "true" if v else "false"
    if typ == "REAL":
        return repr(float(v))
    return v if typ == "TEXT" else str(v)


class Model:
    """One table: columns [(name, TYPE)], NOT NULL names, unique column lists (the primary key among them), rows as dicts."""

    def __init__(self, name, cols, notnull=(), unique=()):
        self.name, self.cols = name, list(cols)
        self.notnull, self.unique = set(notnull), [list(u) for u in unique]
        self.rows = []

    def names(self):
        return [n for n, _t in self.cols]

    def type_of(self, name):
        return dict(self.cols)[name]

    def row_cells(self, row):
        return [cell(t, row[n]) for n, t in self.cols]

    def table_cells(self):
        return [self.row_cells(r) for r in self.rows]

    def _check(self, rows):
        """NOT NULL, then uniqueness over the final state (rows with a NULL in a unique column never conflict)."""
        for r in rows:
            for n in self.notnull:
                if r[n] is None:
                    raise SqlError("constraint", "%s may not be NULL" % n)
        for u in self.unique:
            seen = set()
            for r in rows:
                k = tuple(r[c] for c in u)
                if any(v is None for v in k):
                    continue
                k = tuple((type(v) is bool, v) for v in k)
                if k in seen:
                    raise SqlError("constraint", "duplicate key")
                seen.add(k)

    def select(self, items, where=None, limit=None, offset=0):
        """items: expression Nodes; returns the list of cell lists in table order (before LIMIT is applied
        the order is the table's order; the database may use another)."""
        out = []
        for r in self.rows:
            if where is not None and where.ev(r) is not True:
                continue
            out.append([cell(i.typ if i.typ != "NULL" else "TEXT", i.ev(r)) for i in items])
        return out

    def matches(self, where):
        found = []
        for r in self.rows:
            if where is None or where.ev(r) is True:
                found.append(r)
        return found

    def insert(self, columns, rows_of_nodes):
        """Apply an INSERT; returns the number of rows. Raises SqlError and leaves the table unchanged."""
        new = []
        for nodes in rows_of_nodes:
            row = {n: None for n in self.names()}
            for c, node in zip(columns, nodes):
                row[c] = node.ev({})
            new.append({n: widen(self.type_of(n), v) for n, v in row.items()})
        self._check(self.rows + new)
        self.rows += new
        return len(new)

    def update(self, sets, where):
        """sets: [(column, Node)]; every expression sees the old row."""
        found = self.matches(where)
        replaced = []
        for r in found:
            n = dict(r)
            for c, node in sets:
                n[c] = widen(self.type_of(c), node.ev(r))
            replaced.append(n)
        new_rows, k = [], 0
        ids = {id(r): i for i, r in enumerate(found)}
        for r in self.rows:
            if id(r) in ids:
                new_rows.append(replaced[ids[id(r)]])
            else:
                new_rows.append(r)
        self._check(new_rows)
        self.rows = new_rows
        return len(found)

    def delete(self, where):
        found = self.matches(where)
        keep = {id(r) for r in found}
        self.rows = [r for r in self.rows if id(r) not in keep]
        return len(found)
