"""Chapter 13: an oracle for the parser built by construction, not by a second parser.

A test generates a syntax tree it knows, writes it out as SQL (minimal parentheses by the
precedence rules, extra parentheses, random case, comments, white space) and checks that .ast
answers the canonical S-expression of the generating tree. Error tests insert a token that no
statement can contain at that place and track its line and column while writing the source.
"""
import re

from . import tokenmodel as T

KEYWORDS = set(T.KEYWORDS)
_BARE = re.compile(r"[a-z_][a-z0-9_]*\Z")

# ---- canonical S-expression ------------------------------------------------------------------


def quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def atom_name(s):
    return s if _BARE.match(s) else quote(s)


def to_sexp(node):
    """Tree -> canonical text. A node is a tuple (head, child...); strings are atoms printed as given;
    Name objects print as a bare or quoted name; None is skipped."""
    if node is None:
        return None
    if isinstance(node, Name):
        return atom_name(node.canon)
    if isinstance(node, str):
        return node
    return "(" + " ".join(x for x in (to_sexp(c) for c in node) if x is not None) + ")"


def sexp_tokens(text):
    """Split S-expression text into ( ) atoms and "strings" (with their escapes kept)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c in "()":
            out.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()\"":
                j += 1
            out.append(text[i:j])
            i = j
    return out


def norm(text):
    """The comparison the harness uses: equal token lists, so white space does not matter."""
    return " ".join(sexp_tokens(text))


# ---- names -----------------------------------------------------------------------------------


class Name:
    """An identifier: the folded text (canon) and a way to write it in source."""

    def __init__(self, canon, forced_quote=False):
        self.canon, self.forced = canon, forced_quote

    def src(self, rng):
        c = self.canon
        if not self.forced and _BARE.match(c) and c.upper() not in KEYWORDS:
            return T.mixed_case(rng, c) if rng.random() < 0.7 else c
        return '"' + c.replace('"', '""') + '"'


def gen_name(rng):
    k = rng.random()
    if k < 0.75:
        w = T.word(rng, 1, 8).lower()
        if w.upper() in KEYWORDS:
            w += "_x"
        return Name(w)
    if k < 0.88:
        w = T.word(rng, 1, 6)                      # quoted, keeps its case (maybe upper-case letters)
        return Name(w, forced_quote=True)
    if k < 0.94:
        return Name(rng.choice(sorted(KEYWORDS)).lower(), True)   # a keyword, quoted
    chars = 'abc XYZ|"\\()*,.é日-\n\''
    return Name("".join(rng.choice(chars) for _ in range(rng.randint(1, 6))), True)


# ---- expressions -----------------------------------------------------------------------------
# Binding levels, low to high.
OR, AND, NOT, PRED, ADD, MUL, UNARY, PRIMARY = range(1, 9)
_ARITH = {"+": (ADD, "+"), "-": (ADD, "-"), "*": (MUL, "*"), "/": (MUL, "/"), "%": (MUL, "%")}
_CMP = ["=", "<>", "!=", "<", "<=", ">", ">="]


def level(node):
    h = node[0]
    if h == "or":
        return OR
    if h == "and":
        return AND
    if h == "not":
        return NOT
    if h in ("=", "<>", "<", "<=", ">", ">=", "is-null", "is-not-null", "between", "not-between",
             "in", "not-in", "like", "not-like"):
        return PRED
    if h in ("+", "-"):
        return ADD
    if h in ("*", "/", "%"):
        return MUL
    if h == "neg":
        return UNARY
    return PRIMARY


def gen_literal(rng):
    k = rng.random()
    if k < 0.3:
        return ("int", rng.choice(["0", "1", "7", "42", "007", "9223372036854775807", "99999999999999999999"]))
    if k < 0.45:
        return ("real", rng.choice(["1.5", ".5", "1.", "1e-3", "2.5E+2", "0.25", "3e4", "10.", ".75e1"]))
    if k < 0.75:
        s = "".join(rng.choice(T.STRING_CHARS) for _ in range(rng.randint(0, 8)))
        return ("str", quote(s), s)       # third item: the raw value, used to write the source
    return (rng.choice(["null", "true", "false"]),)


def gen_expr(rng, depth):
    if depth <= 0 or rng.random() < 0.25:
        k = rng.random()
        if k < 0.45:
            return gen_literal(rng)
        if k < 0.80:
            return ("col", gen_name(rng))
        if k < 0.90:
            return ("col", gen_name(rng), gen_name(rng))
        return ("call", gen_name(rng), "*") if rng.random() < 0.4 else \
            ("call", gen_name(rng)) + tuple(gen_expr(rng, 0) for _ in range(rng.randint(0, 2)))
    d = depth - 1
    k = rng.random()
    if k < 0.10:
        return ("or", gen_expr(rng, d), gen_expr(rng, d))
    if k < 0.20:
        return ("and", gen_expr(rng, d), gen_expr(rng, d))
    if k < 0.28:
        return ("not", gen_expr(rng, d))
    if k < 0.42:
        return (rng.choice(["=", "<>", "<", "<=", ">", ">="]), gen_expr(rng, d), gen_expr(rng, d))
    if k < 0.47:
        return (rng.choice(["is-null", "is-not-null"]), gen_expr(rng, d))
    if k < 0.52:
        return (rng.choice(["between", "not-between"]), gen_expr(rng, d), gen_expr(rng, d), gen_expr(rng, d))
    if k < 0.58:
        return (rng.choice(["in", "not-in"]), gen_expr(rng, d)) + tuple(gen_expr(rng, d) for _ in range(rng.randint(1, 4)))
    if k < 0.63:
        return (rng.choice(["like", "not-like"]), gen_expr(rng, d), gen_expr(rng, d))
    if k < 0.70:
        return ("neg", gen_expr(rng, d))
    if k < 0.74:
        return ("call", gen_name(rng)) + tuple(gen_expr(rng, d) for _ in range(rng.randint(1, 3)))
    return (rng.choice(["+", "-", "*", "/", "%"]), gen_expr(rng, d), gen_expr(rng, d))


class Writer:
    """Source tokens of one statement; each token is a string already spelled as in the source."""

    def __init__(self, rng):
        self.rng, self.toks = rng, []

    def kw(self, *words):
        for w in words:
            self.toks.append(T.mixed_case(self.rng, w) if self.rng.random() < 0.6 else w.lower() if self.rng.random() < 0.5 else w)

    def p(self, s):
        self.toks.append(s)

    def name(self, nm):
        self.toks.append(nm.src(self.rng))

    def names(self, nms):
        for i, n in enumerate(nms):
            if i:
                self.p(",")
            self.name(n)

    def paren_list(self, nms):
        self.p("(")
        self.names(nms)
        self.p(")")

    def expr(self, node, need=OR):
        """Write node so that it parses back to node when an operand of level >= need is required."""
        r = self.rng
        lv = level(node)
        wrap = lv < need or (r.random() < 0.08)
        if wrap:
            self.p("(")
        self._expr(node, lv)
        if wrap:
            self.p(")")

    def _expr(self, node, lv):
        h = node[0]
        w = self.expr
        if h in ("or", "and"):
            w(node[1], lv)
            self.kw(h.upper())
            w(node[2], lv + 1)
        elif h == "not":
            self.kw("NOT")
            w(node[1], NOT)
        elif h in ("=", "<>", "<", "<=", ">", ">="):
            w(node[1], ADD)
            self.p("!=" if h == "<>" and self.rng.random() < 0.4 else h)
            w(node[2], ADD)
        elif h in ("is-null", "is-not-null"):
            w(node[1], ADD)
            self.kw("IS", *(["NOT"] if h == "is-not-null" else []), "NULL")
        elif h in ("between", "not-between"):
            w(node[1], ADD)
            self.kw(*(["NOT"] if h.startswith("not") else []), "BETWEEN")
            w(node[2], ADD)
            self.kw("AND")
            w(node[3], ADD)
        elif h in ("in", "not-in"):
            w(node[1], ADD)
            self.kw(*(["NOT"] if h.startswith("not") else []), "IN")
            self.p("(")
            for i, x in enumerate(node[2:]):
                if i:
                    self.p(",")
                w(x, OR)
            self.p(")")
        elif h in ("like", "not-like"):
            w(node[1], ADD)
            self.kw(*(["NOT"] if h.startswith("not") else []), "LIKE")
            w(node[2], ADD)
        elif h in ("+", "-", "*", "/", "%"):
            w(node[1], lv)
            self.p(h)
            w(node[2], lv + 1)
        elif h == "neg":
            self.p("-")
            w(node[1], UNARY)
        elif h == "int" or h == "real":
            self.p(node[1])
        elif h == "str":
            self.p("'" + node[2].replace("'", "''") + "'")
        elif h in ("null", "true", "false"):
            self.kw(h.upper())
        elif h == "col":
            if len(node) == 3:
                self.name(node[1]); self.p("."); self.name(node[2])
            else:
                self.name(node[1])
        elif h == "call":
            self.name(node[1])
            self.p("(")
            if node[2:] == ("*",):
                self.p("*")
            else:
                for i, x in enumerate(node[2:]):
                    if i:
                        self.p(",")
                    w(x, OR)
            self.p(")")
        else:
            raise AssertionError(h)


def strip_raw(node):
    """Drop the raw string value (third item of a str node) so to_sexp prints the canonical form."""
    if isinstance(node, tuple) and node and node[0] == "str":
        return node[:2]
    if isinstance(node, tuple):
        return tuple(strip_raw(c) for c in node)
    return node


# ---- statements ------------------------------------------------------------------------------


def _names(rng, lo=1, hi=3):
    return [gen_name(rng) for _ in range(rng.randint(lo, hi))]


def gen_select(rng, w, depth=3):
    """Write a SELECT into w and return its tree (without raw string values)."""
    node = ["select"]
    w.kw("SELECT")
    if rng.random() < 0.2:
        w.kw("DISTINCT")
        node.append("distinct")
    items = []
    for i in range(rng.randint(1, 3)):
        if i:
            w.p(",")
        k = rng.random()
        if k < 0.12:
            w.p("*"); items.append(("star",))
        elif k < 0.22:
            t = gen_name(rng); w.name(t); w.p("."); w.p("*"); items.append(("star", t))
        else:
            e = gen_expr(rng, depth)
            w.expr(e)
            if rng.random() < 0.3:
                a = gen_name(rng)
                if rng.random() < 0.6:
                    w.kw("AS")
                w.name(a)
                e = ("as", e, a)
            items.append(e)
    node.append(("items",) + tuple(items))
    w.kw("FROM")
    srcs = []
    for i in range(rng.randint(1, 2)):
        if i:
            w.p(",")
        w_t = lambda: _table_ref(rng, w)
        left = w_t()
        for _ in range(rng.choice([0, 0, 1, 2])):
            if rng.random() < 0.5:
                w.kw("INNER")
            w.kw("JOIN")
            right = w_t()
            w.kw("ON")
            c = gen_expr(rng, 2)
            w.expr(c)
            left = ("join", left, right, c)
        srcs.append(left)
    node.append(("from",) + tuple(srcs))
    if rng.random() < 0.5:
        e = gen_expr(rng, depth); w.kw("WHERE"); w.expr(e); node.append(("where", e))
    if rng.random() < 0.3:
        gs = [gen_expr(rng, 1) for _ in range(rng.randint(1, 2))]
        w.kw("GROUP", "BY")
        for i, g in enumerate(gs):
            if i:
                w.p(",")
            w.expr(g)
        node.append(("group-by",) + tuple(gs))
        if rng.random() < 0.5:
            h = gen_expr(rng, 2); w.kw("HAVING"); w.expr(h); node.append(("having", h))
    if rng.random() < 0.4:
        w.kw("ORDER", "BY")
        keys = []
        for i in range(rng.randint(1, 3)):
            if i:
                w.p(",")
            e = gen_expr(rng, 1)
            w.expr(e)
            d = rng.choice(["asc", "desc", None])
            if d:
                w.kw(d.upper())
            keys.append((d or "asc", e))
        node.append(("order-by",) + tuple(keys))
    if rng.random() < 0.4:
        n = str(rng.randint(0, 1000)); w.kw("LIMIT"); w.p(n); node.append(("limit", n))
        if rng.random() < 0.5:
            m = rng.choice(["0", "5", "010"]); w.kw("OFFSET"); w.p(m); node.append(("offset", m))
    return tuple(node)


def _table_ref(rng, w):
    t = gen_name(rng)
    w.name(t)
    if rng.random() < 0.4:
        a = gen_name(rng)
        if rng.random() < 0.5:
            w.kw("AS")
        w.name(a)
        return ("table", t, a)
    return ("table", t)


TYPES = ["integer", "real", "text", "boolean"]


def gen_statement(rng):
    """Return (tree, Writer) for a random statement of any kind in the SQL subset."""
    w = Writer(rng)
    k = rng.random()
    if k < 0.35:
        node = gen_select(rng, w)
    elif k < 0.45:
        t = gen_name(rng); cols = _names(rng) if rng.random() < 0.6 else []
        w.kw("INSERT", "INTO"); w.name(t)
        if cols:
            w.paren_list(cols)
        w.kw("VALUES")
        rows = []
        for i in range(rng.randint(1, 3)):
            if i:
                w.p(",")
            es = [gen_expr(rng, 2) for _ in range(rng.randint(1, 3))]
            w.p("(")
            for j, e in enumerate(es):
                if j:
                    w.p(",")
                w.expr(e)
            w.p(")")
            rows.append(("row",) + tuple(es))
        node = ("insert", t, ("columns",) + tuple(cols)) + tuple(rows)
    elif k < 0.55:
        t = gen_name(rng)
        w.kw("UPDATE"); w.name(t); w.kw("SET")
        sets = []
        for i in range(rng.randint(1, 3)):
            if i:
                w.p(",")
            c, e = gen_name(rng), gen_expr(rng, 2)
            w.name(c); w.p("="); w.expr(e)
            sets.append((c, e))
        node = ("update", t, ("set",) + tuple(sets))
        if rng.random() < 0.6:
            e = gen_expr(rng, 3); w.kw("WHERE"); w.expr(e); node += (("where", e),)
    elif k < 0.62:
        t = gen_name(rng)
        w.kw("DELETE", "FROM"); w.name(t)
        node = ("delete", t)
        if rng.random() < 0.6:
            e = gen_expr(rng, 3); w.kw("WHERE"); w.expr(e); node += (("where", e),)
    elif k < 0.72:
        t = gen_name(rng)
        w.kw("CREATE", "TABLE"); w.name(t); w.p("(")
        cols = []
        for i in range(rng.randint(1, 4)):
            if i:
                w.p(",")
            c, ty = gen_name(rng), rng.choice(TYPES)
            w.name(c); w.kw(ty.upper())
            nn, pk = rng.random() < 0.4, rng.random() < 0.3
            order = [("NOT", "NULL"), ("PRIMARY", "KEY")]
            if rng.random() < 0.5:
                order.reverse()
            for ws in order:
                if (ws[0] == "NOT" and nn) or (ws[0] == "PRIMARY" and pk):
                    w.kw(*ws)
            cols.append(("column-def", c, ty) + (("not-null",) if nn else ()) + (("primary-key",) if pk else ()))
        w.p(")")
        node = ("create-table", t) + tuple(cols)
    elif k < 0.78:
        ix, t, cols = gen_name(rng), gen_name(rng), _names(rng)
        uniq = rng.random() < 0.4
        w.kw("CREATE", *(["UNIQUE"] if uniq else []), "INDEX"); w.name(ix); w.kw("ON"); w.name(t); w.paren_list(cols)
        m = rng.choice(["btree", "hash", None])
        if m:
            w.kw("USING", m.upper())
        node = ("create-unique-index" if uniq else "create-index", ix, t, ("columns",) + tuple(cols), m or "btree")
    elif k < 0.82:
        t = gen_name(rng)
        if rng.random() < 0.5:
            w.kw("DROP", "TABLE"); w.name(t); node = ("drop-table", t)
        else:
            w.kw("DROP", "INDEX"); w.name(t); node = ("drop-index", t)
    elif k < 0.87:
        w.kw("EXPLAIN")
        node = ("explain", gen_select(rng, w, 2))
    elif k < 0.91:
        v = rng.choice(["ANALYZE", "VACUUM"])
        w.kw(v)
        node = (v.lower(),)
        if rng.random() < 0.5:
            t = gen_name(rng); w.name(t); node += (t,)
    elif k < 0.94:
        v = rng.choice(["BEGIN", "COMMIT", "ROLLBACK"])
        w.kw(v); node = (v.lower(),)
    else:
        c = gen_name(rng)
        q = rng.random()
        if q < 0.4:
            w.kw("DECLARE"); w.name(c); w.kw("CURSOR", "FOR")
            node = ("declare", c, gen_select(rng, w, 2))
        elif q < 0.8:
            n = rng.choice([None, "1", "10", "007"])
            w.kw("FETCH")
            if n:
                w.p(n)
            w.kw("FROM"); w.name(c)
            node = ("fetch", c) + ((n,) if n else ())
        else:
            w.kw("CLOSE"); w.name(c); node = ("close", c)
    if rng.random() < 0.3:
        w.p(";")
    return strip_raw(node), w


def layout(rng, toks, dense=0.4, tail=True):
    """Join source tokens with white space and comments. Return (text, [(line, col) of each token], end)."""
    src = T.Source()
    starts, last = [], ""
    if rng.random() < 0.3:
        src.add(T.gen_separator(rng))
        last = " "
    for s in toks:
        if last and (T.needs_separator(last, s) or rng.random() > dense):
            src.add(T.gen_separator(rng))
        starts.append("%d:%d" % (src.line, src.col))
        src.add(s)
        last = s
    if tail and rng.random() < 0.3:
        src.add(T.gen_separator(rng))
    return src.text(), starts, "%d:%d" % (src.line, src.col)


# Tokens that begin a statement and can appear nowhere else: inserting one after the first token
# (or at the end) is an error exactly at that token.
STRAY = ["BEGIN", "COMMIT", "ROLLBACK", "VACUUM", "ANALYZE", "DECLARE", "FETCH", "CLOSE", "EXPLAIN",
         "INSERT", "UPDATE", "DELETE", "DROP", "CREATE"]
