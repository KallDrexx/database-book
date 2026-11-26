"""Chapter 18: the pure parts of the planner. Plan nodes, constant folding, predicate analysis, and access-path selection.

A plan is a tree of Plan nodes. Each node has a name (the EXPLAIN operator), a detail text, its children and a function
`make(child operators)` that builds the Volcano operator. `EXPLAIN` prints the tree; running a statement builds and drains it.

The rewrite rules (all of them only when `.set opt on`, the default):
  1. constant folding of conditions (only where the folded expression cannot fail) and removal of `true` conjuncts;
  2. a conjunct that is false or NULL for every row replaces the whole row source by Empty;
  3. every conjunct moves to the lowest place where all its columns exist: a Filter over one table's scan, or a condition of the
     join step that brings in its last table;
  4. a comparison of a column with a literal (`x = 4`, `5 < x`, `x BETWEEN 1 AND 9`) is a search condition: the table is read
     through the best index whose leading columns it fits (IndexScan), else by a SeqScan.
"""
import codec
import index as ixmod

INT_MIN, INT_MAX = -2**63, 2**63 - 1
FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "="}
LEAF = ("col", "call", "slot")


class Plan:
    def __init__(self, name, detail, kids, make, note="", hidden=False, single=False, est=None):
        self.name, self.detail, self.kids, self.make = name, detail, list(kids), make
        self.note, self.hidden, self.single = note, hidden, single
        self.est = est            # chapter 19: estimated number of rows this operator returns (None: no statistics)

    def build(self):
        return self.make([k.build() for k in self.kids])

    def lines(self, depth=0, out=None):
        out = [] if out is None else out
        if not self.hidden:
            tail = (" " + self.note) if self.note else ""
            if self.est is not None:
                tail += " rows=%d" % shown(self.est)
            out.append("  " * depth + "%s(%s)%s" % (self.name, self.detail, tail))
            depth += 1
        for k in self.kids:
            k.lines(depth, out)
        return out


def shown(est):
    """The estimate as printed: a whole number, at least 1 unless the operator is known to return nothing (0)."""
    return 0 if est <= 0 else max(1, int(est + 0.5))


# ------------------------------------------------------------------------------------ literals and folding

def is_lit(e):
    return e[0] in ("int", "real", "str", "true", "false", "null") or (e[0] == "neg" and e[1][0] in ("int", "real"))


def lit_of(v):
    """A literal tree for a folded value (None, bool, int or float)."""
    if v is None:
        return ("null",)
    if v is True or v is False:
        return ("true",) if v else ("false",)
    if isinstance(v, int):
        return ("int", str(v)) if v >= 0 else ("neg", ("int", str(-v)))
    r = repr(v)
    return ("real", r) if not r.startswith("-") else ("neg", ("real", r[1:]))


def lit_value(e):
    """(True, python value) of a literal tree; the string form needs `unname`, passed by the caller."""
    raise NotImplementedError


def const_tree(e):
    if e[0] in LEAF:
        return False
    return all(const_tree(x) for x in e[1:] if isinstance(x, tuple))


def fold(e, ev, err):
    """Fold the constant subtrees of a condition. `ev(tree)` evaluates a constant tree; if it raises `err` the tree stays
    as it is (a division by zero must fail when the statement runs, not when it is planned, and only if a row is read)."""
    if is_lit(e) or e[0] in LEAF:
        return e
    e = (e[0],) + tuple(fold(x, ev, err) if isinstance(x, tuple) else x for x in e[1:])
    if const_tree(e):
        try:
            v = ev(e)
        except err:
            return e
        return lit_of(v)
    h = e[0]
    if h == "and":
        a, b = e[1], e[2]
        if a == ("false",) or b == ("false",):
            return ("false",)
        if a == ("true",):
            return b
        if b == ("true",):
            return a
    if h == "or":
        a, b = e[1], e[2]
        if a == ("true",) or b == ("true",):
            return ("true",)
        if a == ("false",):
            return b
        if b == ("false",):
            return a
    return e


def conjuncts(e):
    if e[0] == "and":
        return conjuncts(e[1]) + conjuncts(e[2])
    return [e]


def cols_in(e, out=None):
    out = [] if out is None else out
    if e[0] == "col":
        out.append(e)
    else:
        for x in e[1:]:
            if isinstance(x, tuple):
                cols_in(x, out)
    return out


# ------------------------------------------------------------------------------------ printing

def sql_text(e, unname):
    """A readable SQL-ish text of an expression tree (for EXPLAIN)."""
    h = e[0]
    t = lambda x: sql_text(x, unname)
    if h == "int":
        return e[1]
    if h == "real":
        return e[1]
    if h == "str":
        return "'" + unname(e[1]).replace("'", "''") + "'"
    if h in ("true", "false", "null"):
        return h.upper()
    if h == "col":
        return ".".join(unname(x) for x in e[1:])
    if h == "slot":
        return "#%d" % e[1]
    if h == "neg":
        return "-" + t(e[1])
    if h == "call":
        return "%s(%s)" % (unname(e[1]), "*" if e[2] == "*" else t(e[2]))
    if h in ("+", "-", "*", "/", "%", "=", "<>", "<", "<=", ">", ">="):
        return "(%s %s %s)" % (t(e[1]), h, t(e[2]))
    if h in ("and", "or"):
        return "(%s %s %s)" % (t(e[1]), h.upper(), t(e[2]))
    if h == "not":
        return "NOT " + t(e[1])
    if h == "is-null":
        return "%s IS NULL" % t(e[1])
    if h == "is-not-null":
        return "%s IS NOT NULL" % t(e[1])
    if h in ("between", "not-between"):
        return "%s %s %s AND %s" % (t(e[1]), "BETWEEN" if h == "between" else "NOT BETWEEN", t(e[2]), t(e[3]))
    if h in ("in", "not-in"):
        return "%s %s (%s)" % (t(e[1]), "IN" if h == "in" else "NOT IN", ", ".join(t(x) for x in e[2:]))
    if h in ("like", "not-like"):
        return "%s %s %s" % (t(e[1]), "LIKE" if h == "like" else "NOT LIKE", t(e[2]))
    return h


# ------------------------------------------------------------------------------------ search conditions

def literal_for(typ, e, unname):
    """The python value of literal tree `e` as a key of a column of type `typ`, or None if the comparison cannot be a key:
    the literal must have the column's type (an INTEGER literal against a REAL column is widened, as the comparison itself does)."""
    h = e[0]
    if h == "null":
        return None
    neg = False
    if h == "neg":
        neg, e = True, e[1]
        h = e[0]
    if h == "int":
        v = -int(e[1]) if neg else int(e[1])
        if typ == "INTEGER":
            return (v,)
        if typ == "REAL":
            return (float(v),)
        return None
    if h == "real":
        v = -float(e[1]) if neg else float(e[1])
        return (v,) if typ == "REAL" else None
    if neg:
        return None
    if h == "str":
        return (unname(e[1]),) if typ == "TEXT" else None
    if h in ("true", "false"):
        return (h == "true",) if typ == "BOOLEAN" else None
    return None


def search_terms(c, local_pos, col_type, unname):
    """The bounds a conjunct states exactly, as [(column position, op, value)], or None if it is not a search condition.
    `local_pos(col node)` is the column's position in the table, `col_type(pos)` its type."""
    h = c[0]
    if h in FLIP:
        a, b = c[1], c[2]
        if a[0] == "col" and is_lit(b):
            col, lit, op = a, b, h
        elif b[0] == "col" and is_lit(a):
            col, lit, op = b, a, FLIP[h]
        else:
            return None
        pos = local_pos(col)
        v = literal_for(col_type(pos), lit, unname)
        return None if v is None else [(pos, op, v[0])]
    if h == "between" and c[1][0] == "col" and is_lit(c[2]) and is_lit(c[3]):
        pos = local_pos(c[1])
        lo, hi = literal_for(col_type(pos), c[2], unname), literal_for(col_type(pos), c[3], unname)
        if lo is None or hi is None:
            return None
        return [(pos, ">=", lo[0]), (pos, "<=", hi[0])]
    return None


class Access:
    """The chosen index scan: which index, the key bounds, the conjuncts it fully answers, and whether it returns at most one row."""

    def __init__(self, ix, lo, hi, prefix, hashed, used, single, ncols, ranged):
        self.ix, self.lo, self.hi, self.prefix, self.hashed = ix, lo, hi, prefix, hashed
        self.used, self.single, self.ncols, self.ranged = used, single, ncols, ranged


def candidates(t, indexes, conds, terms_of, unname):
    """Every usable index of table `t` for its conjuncts, best first by chapter 18's order. `terms_of(c)` is search_terms for one
    conjunct. An index is usable if its leading columns carry equality conjuncts (a hash index: every column), optionally followed
    by range conjuncts on the next column. Order: a unique index with every column equated; more equated columns; a range after
    them; a hash index over a B+tree; the smaller name."""
    names = [n for n, _ty in t.cols]
    types = [ty for _n, ty in t.cols]
    parsed = [(c, terms_of(c)) for c in conds]
    found = []
    for ix in indexes:
        cols = [names.index(c) for c in ix.cols]
        used, eq, j = [], [], 0
        while j < len(cols):
            hit = next((c for c, tm in parsed if tm and len(tm) == 1 and tm[0][0] == cols[j] and tm[0][1] == "=" and c not in used), None)
            if hit is None:
                break
            used.append(hit)
            eq.append(next(tm for c, tm in parsed if c is hit)[0][2])
            j += 1
        if ix.hash:
            if j < len(cols):
                continue
            ranged, lower, upper = False, None, None
        else:
            lower = upper = None
            ranged = False
            if j < len(cols):
                for c, tm in parsed:
                    if not tm or c in used or any(p != cols[j] or op == "=" for p, op, _v in tm):
                        continue
                    slots = [("lo" if op in (">", ">=") else "hi") for _p, op, _v in tm]
                    if ("lo" in slots and lower is not None) or ("hi" in slots and upper is not None):
                        continue
                    for (_p, op, v), slot in zip(tm, slots):
                        if slot == "lo":
                            lower = (v, op == ">")
                        else:
                            upper = (v, op == "<")
                    used.append(c)
                    ranged = True
        if not used:
            continue
        uniq = (ix.unique or ix.primary) and j == len(cols)
        score = (not uniq, -j, not ranged, not ix.hash, ix.name)
        found.append((score, ix, cols, j, eq, lower, upper, used, uniq, ranged))
    found.sort(key=lambda f: f[0])
    return [_access(types, *f[1:]) for f in found]


def choose_access(t, indexes, conds, terms_of, unname):
    """The best usable index of the table (chapter 18's rule), or None."""
    found = candidates(t, indexes, conds, terms_of, unname)
    return found[0] if found else None


def _access(types, ix, cols, j, eq, lower, upper, used, uniq, ranged):
    prefix = codec.enc_key([types[p] for p in cols[:j]], eq)
    if ix.hash:
        return Access(ix, None, None, prefix, True, used, bool(uniq), j, False)
    lo = hi = None
    if ranged:
        typ = types[cols[j]]
        if lower is None:
            lo = prefix + b"\x01"                       # skip the NULL keys
        else:
            part = codec.enc_key_part(typ, lower[0])
            lo = prefix + part + (ixmod.HI_PAD if lower[1] else b"")
        if upper is None:
            hi = prefix + ixmod.HI_PAD
        else:
            part = codec.enc_key_part(typ, upper[0])
            hi = prefix + part + (b"" if upper[1] else ixmod.HI_PAD)
    else:
        lo, hi = prefix, prefix + ixmod.HI_PAD
    return Access(ix, lo, hi, prefix, False, used, bool(uniq), j, ranged)
