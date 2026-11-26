"""Chapter 13: recursive-descent parser for the ByoDB SQL subset (.ast).

Text -> tokens (tokenizer.py) -> one S-expression string (Appendix B). Predictive, one token of
lookahead (three at the start of a select item), precedence by one function per level.
"""
import re

import tokenizer

MAX_DEPTH = 10000          # nesting of parentheses, NOT and unary minus
_BARE = re.compile(r"[a-z_][a-z0-9_]*\Z")
_CMP = {"=": "=", "<>": "<>", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_TYPES = {"INTEGER": "integer", "REAL": "real", "TEXT": "text", "BOOLEAN": "boolean"}


class ParseError(Exception):
    def __init__(self, message, pos):
        super().__init__(message)
        self.message, self.pos = message, pos


def quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def name(s):
    return s if _BARE.match(s) else quote(s)


def render(node):
    """Iteratively print a tree of tuples (heads and atoms are already-rendered strings)."""
    out, stack = [], [node]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            out.append(x)
        elif x is None:
            continue
        else:
            out.append("(")
            stack.append(")")
            for c in reversed(x):
                stack.append(c)
    # join with single spaces, none after "(" or before ")"
    parts, prev = [], "("
    for t in out:
        if t != ")" and prev != "(":
            parts.append(" ")
        parts.append(t)
        prev = t
    return "".join(parts)


class Parser:
    def __init__(self, toks, starts):
        self.t, self.s, self.i, self.depth = toks, starts, 0, 0

    # ---- token helpers -------------------------------------------------------------------
    def peek(self, k=0):
        j = min(self.i + k, len(self.t) - 1)
        return self.t[j]

    def kw(self, *w, k=0):
        kind, x = self.peek(k)
        return kind == "KEYWORD" and x in w

    def op(self, *o, k=0):
        kind, x = self.peek(k)
        return kind == "OP" and x in o

    def pu(self, c, k=0):
        kind, x = self.peek(k)
        return kind == "PUNCT" and x == c

    def fail(self, expected, k=0):
        j = min(self.i + k, len(self.t) - 1)
        kind, x = self.t[j]
        word = {"OP": "operator", "PUNCT": "punctuation"}.get(kind, kind.lower())
        got = "end of input" if kind == "EOF" else "%s %s" % (word, x[:30])
        raise ParseError("unexpected %s, expected %s" % (got, expected), self.s[j])

    def take_kw(self, w):
        if not self.kw(w):
            self.fail(w)
        self.i += 1

    def take_pu(self, c):
        if not self.pu(c):
            self.fail("'%s'" % c)
        self.i += 1

    def accept_kw(self, w):
        if self.kw(w):
            self.i += 1
            return True
        return False

    def accept_pu(self, c):
        if self.pu(c):
            self.i += 1
            return True
        return False

    def ident(self, what="a name"):
        kind, x = self.peek()
        if kind != "IDENT":
            self.fail(what)
        self.i += 1
        return name(x)

    def integer(self):
        kind, x = self.peek()
        if kind != "INTEGER":
            self.fail("an integer")
        self.i += 1
        return x

    def enter(self):
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise ParseError("nesting too deep", self.s[min(self.i, len(self.s) - 1)])

    def leave(self):
        self.depth -= 1

    # ---- statements ----------------------------------------------------------------------
    def statement(self):
        kind, x = self.peek()
        fn = {"SELECT": self.select, "INSERT": self.insert, "UPDATE": self.update,
              "DELETE": self.delete, "CREATE": self.create, "DROP": self.drop,
              "EXPLAIN": self.explain, "ANALYZE": self.maint, "VACUUM": self.maint,
              "BEGIN": self.simple, "COMMIT": self.simple, "ROLLBACK": self.simple,
              "DECLARE": self.declare, "FETCH": self.fetch, "CLOSE": self.close}.get(x) if kind == "KEYWORD" else None
        if fn is None:
            self.fail("a statement")
        node = fn()
        self.accept_pu(";")
        if self.peek()[0] != "EOF":
            self.fail("end of statement")
        return node

    def simple(self):
        w = self.peek()[1].lower()
        self.i += 1
        return (w,)

    def maint(self):
        w = self.peek()[1].lower()
        self.i += 1
        if self.peek()[0] == "IDENT":
            return (w, self.ident())
        return (w,)

    def explain(self):
        self.i += 1
        if not self.kw("SELECT"):
            self.fail("SELECT")
        return ("explain", self.select())

    def declare(self):
        self.i += 1
        c = self.ident("a cursor name")
        self.take_kw("CURSOR")
        self.take_kw("FOR")
        if not self.kw("SELECT"):
            self.fail("SELECT")
        return ("declare", c, self.select())

    def fetch(self):
        self.i += 1
        n = None
        if self.peek()[0] == "INTEGER":
            n = self.integer()
        self.take_kw("FROM")
        return ("fetch", self.ident("a cursor name"), n)

    def close(self):
        self.i += 1
        return ("close", self.ident("a cursor name"))

    def create(self):
        self.i += 1
        if self.kw("TABLE"):
            self.i += 1
            t = self.ident()
            self.take_pu("(")
            cols = [self.column_def()]
            while self.accept_pu(","):
                cols.append(self.column_def())
            self.take_pu(")")
            return ("create-table", t) + tuple(cols)
        unique = self.accept_kw("UNIQUE")
        if not self.kw("INDEX"):
            self.fail("TABLE, INDEX or UNIQUE")
        self.i += 1
        ix = self.ident()
        self.take_kw("ON")
        t = self.ident()
        cols = self.name_list()
        method = "btree"
        if self.accept_kw("USING"):
            if not self.kw("BTREE", "HASH"):
                self.fail("BTREE or HASH")
            method = self.peek()[1].lower()
            self.i += 1
        return ("create-unique-index" if unique else "create-index", ix, t, cols, method)

    def column_def(self):
        n = self.ident("a column name")
        kind, x = self.peek()
        if kind != "KEYWORD" or x not in _TYPES:
            self.fail("a type (INTEGER, REAL, TEXT or BOOLEAN)")
        self.i += 1
        nn = pk = False
        while True:
            if self.kw("NOT") and not nn:
                self.i += 1
                self.take_kw("NULL")
                nn = True
            elif self.kw("PRIMARY") and not pk:
                self.i += 1
                self.take_kw("KEY")
                pk = True
            else:
                break
        flags = (["not-null"] if nn else []) + (["primary-key"] if pk else [])
        return ("column-def", n, _TYPES[x]) + tuple(flags)

    def name_list(self):
        self.take_pu("(")
        names = [self.ident("a column name")]
        while self.accept_pu(","):
            names.append(self.ident("a column name"))
        self.take_pu(")")
        return ("columns",) + tuple(names)

    def drop(self):
        self.i += 1
        if self.kw("TABLE"):
            self.i += 1
            return ("drop-table", self.ident())
        if self.kw("INDEX"):
            self.i += 1
            return ("drop-index", self.ident())
        self.fail("TABLE or INDEX")

    def insert(self):
        self.i += 1
        self.take_kw("INTO")
        t = self.ident()
        cols = self.name_list() if self.pu("(") else ("columns",)
        self.take_kw("VALUES")
        rows = [self.row()]
        while self.accept_pu(","):
            rows.append(self.row())
        return ("insert", t, cols) + tuple(rows)

    def row(self):
        self.take_pu("(")
        es = [self.expr()]
        while self.accept_pu(","):
            es.append(self.expr())
        self.take_pu(")")
        return ("row",) + tuple(es)

    def update(self):
        self.i += 1
        t = self.ident()
        self.take_kw("SET")
        sets = []
        while True:
            c = self.ident("a column name")
            if not self.op("="):
                self.fail("'='")
            self.i += 1
            sets.append((c, self.expr()))
            if not self.accept_pu(","):
                break
        node = ("update", t, ("set",) + tuple(sets))
        if self.accept_kw("WHERE"):
            node += (("where", self.expr()),)
        return node

    def delete(self):
        self.i += 1
        self.take_kw("FROM")
        node = ("delete", self.ident())
        if self.accept_kw("WHERE"):
            node += (("where", self.expr()),)
        return node

    def select(self):
        self.i += 1
        node = ["select"]
        if self.accept_kw("DISTINCT"):
            node.append("distinct")
        items = [self.item()]
        while self.accept_pu(","):
            items.append(self.item())
        node.append(("items",) + tuple(items))
        self.take_kw("FROM")
        srcs = [self.from_item()]
        while self.accept_pu(","):
            srcs.append(self.from_item())
        node.append(("from",) + tuple(srcs))
        if self.accept_kw("WHERE"):
            node.append(("where", self.expr()))
        if self.accept_kw("GROUP"):
            self.take_kw("BY")
            es = [self.expr()]
            while self.accept_pu(","):
                es.append(self.expr())
            node.append(("group-by",) + tuple(es))
            if self.accept_kw("HAVING"):
                node.append(("having", self.expr()))
        if self.accept_kw("ORDER"):
            self.take_kw("BY")
            keys = []
            while True:
                e = self.expr()
                d = "asc"
                if self.accept_kw("DESC"):
                    d = "desc"
                else:
                    self.accept_kw("ASC")
                keys.append((d, e))
                if not self.accept_pu(","):
                    break
            node.append(("order-by",) + tuple(keys))
        if self.accept_kw("LIMIT"):
            node.append(("limit", self.integer()))
            if self.accept_kw("OFFSET"):
                node.append(("offset", self.integer()))
        return tuple(node)

    def item(self):
        if self.op("*"):
            self.i += 1
            return ("star",)
        if self.peek()[0] == "IDENT" and self.pu(".", k=1) and self.op("*", k=2):
            t = self.ident()
            self.i += 2
            return ("star", t)
        e = self.expr()
        if self.accept_kw("AS"):
            return ("as", e, self.ident("an alias"))
        if self.peek()[0] == "IDENT":
            return ("as", e, self.ident())
        return e

    def table_ref(self):
        t = self.ident("a table name")
        if self.accept_kw("AS"):
            return ("table", t, self.ident("an alias"))
        if self.peek()[0] == "IDENT":
            return ("table", t, self.ident())
        return ("table", t)

    def from_item(self):
        left = self.table_ref()
        while True:
            if self.kw("INNER"):
                self.i += 1
                if not self.kw("JOIN"):
                    self.fail("JOIN")
            elif not self.kw("JOIN"):
                return left
            self.i += 1
            right = self.table_ref()
            self.take_kw("ON")
            left = ("join", left, right, self.expr())

    # ---- expressions: one function per precedence level -----------------------------------
    def expr(self):
        left = self.and_expr()
        while self.kw("OR"):
            self.i += 1
            left = ("or", left, self.and_expr())
        return left

    def and_expr(self):
        left = self.not_expr()
        while self.kw("AND"):
            self.i += 1
            left = ("and", left, self.not_expr())
        return left

    def not_expr(self):
        if self.kw("NOT"):
            self.i += 1
            self.enter()
            e = self.not_expr()
            self.leave()
            return ("not", e)
        return self.predicate()

    def predicate(self):
        left = self.additive()
        kind, x = self.peek()
        if kind == "OP" and x in _CMP:
            self.i += 1
            return (_CMP[x], left, self.additive())
        if self.kw("IS"):
            self.i += 1
            neg = self.accept_kw("NOT")
            self.take_kw("NULL")
            return ("is-not-null" if neg else "is-null", left)
        neg = False
        if self.kw("NOT"):
            if not self.kw("BETWEEN", "IN", "LIKE", k=1):
                self.fail("BETWEEN, IN or LIKE", k=1)
            self.i += 1
            neg = True
        pre = "not-" if neg else ""
        if self.kw("BETWEEN"):
            self.i += 1
            lo = self.additive()
            self.take_kw("AND")
            return (pre + "between", left, lo, self.additive())
        if self.kw("IN"):
            self.i += 1
            self.take_pu("(")
            es = [self.expr()]
            while self.accept_pu(","):
                es.append(self.expr())
            self.take_pu(")")
            return (pre + "in", left) + tuple(es)
        if self.kw("LIKE"):
            self.i += 1
            return (pre + "like", left, self.additive())
        return left

    def additive(self):
        left = self.mult()
        while self.op("+", "-"):
            o = self.peek()[1]
            self.i += 1
            left = (o, left, self.mult())
        return left

    def mult(self):
        left = self.unary()
        while self.op("*", "/", "%"):
            o = self.peek()[1]
            self.i += 1
            left = (o, left, self.unary())
        return left

    def unary(self):
        if self.op("-"):
            self.i += 1
            self.enter()
            e = self.unary()
            self.leave()
            return ("neg", e)
        return self.primary()

    def primary(self):
        kind, x = self.peek()
        if kind == "INTEGER":
            self.i += 1
            return ("int", x)
        if kind == "REAL":
            self.i += 1
            return ("real", x)
        if kind == "STRING":
            self.i += 1
            return ("str", quote(x))
        if kind == "KEYWORD" and x in ("NULL", "TRUE", "FALSE"):
            self.i += 1
            return (x.lower(),)
        if kind == "IDENT":
            if self.pu("(", k=1):
                self.i += 2
                if self.op("*"):
                    self.i += 1
                    args = ("*",)
                elif self.pu(")"):
                    args = ()
                else:
                    args = [self.expr()]
                    while self.accept_pu(","):
                        args.append(self.expr())
                    args = tuple(args)
                self.take_pu(")")
                return ("call", name(x)) + args
            self.i += 1
            if self.pu("."):
                self.i += 1
                return ("col", name(x), self.ident("a column name"))
            return ("col", name(x))
        if kind == "PUNCT" and x == "(":
            self.i += 1
            self.enter()
            e = self.expr()
            self.leave()
            self.take_pu(")")
            return e
        self.fail("an expression")


def parse_tree(text):
    """Return the tree of tuples for one statement (chapter 14 binds it). Raises tokenizer.TokenError or ParseError."""
    toks, starts = tokenizer.tokenize_pos(text)
    try:
        return Parser(toks, starts).statement()
    except RecursionError:
        raise ParseError("nesting too deep", 0)


def parse(text):
    """Return the S-expression for one statement. Raises tokenizer.TokenError or ParseError."""
    return render(parse_tree(text))


def error_message(text, e):
    line, col = tokenizer.line_col(text, e.pos)
    return "%s at %d:%d" % (e.message, line, col)
