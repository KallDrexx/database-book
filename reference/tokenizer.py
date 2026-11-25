"""Chapter 12: the SQL tokenizer (.tokens). One pass, no backtracking, linear time."""
import re

KEYWORDS = frozenset("""
ANALYZE AND AS ASC BEGIN BETWEEN BOOLEAN BTREE BY CLOSE COMMIT CREATE CURSOR DECLARE DELETE DESC
DISTINCT DROP EXPLAIN FALSE FETCH FOR FROM GROUP HASH HAVING IN INDEX INNER INSERT INTEGER INTO IS
JOIN KEY LIKE LIMIT NOT NULL OFFSET ON OR ORDER PRIMARY REAL ROLLBACK SELECT SET TABLE TEXT TRUE
UNIQUE UPDATE USING VACUUM VALUES WHERE
""".split())

_SPACE = re.compile(r"[ \t\r\n]+")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_OP = re.compile(r"<=|>=|<>|!=|[=<>+\-*/%]")
_PUNCT = "(),;."
_TAIL = re.compile(r"[A-Za-z0-9_]")


class TokenError(Exception):
    def __init__(self, message, pos, text):
        line = text.count("\n", 0, pos) + 1
        col = pos - (text.rfind("\n", 0, pos) + 1) + 1
        super().__init__("%s at %d:%d" % (message, line, col))


def _quoted(text, i, q, what):
    """Scan a quote-delimited item starting at text[i] == q. Return (value, next index)."""
    parts, j = [], i + 1
    while True:
        k = text.find(q, j)
        if k < 0:
            raise TokenError("unterminated %s" % what, i, text)
        parts.append(text[j:k])
        if text.startswith(q, k + 1):       # doubled quote: one literal quote
            parts.append(q)
            j = k + 2
        else:
            return "".join(parts), k + 1


def tokenize(text):
    """Return a list of (kind, text) ending with ('EOF', ''). Raises TokenError."""
    return tokenize_pos(text)[0]


def line_col(text, pos):
    line = text.count("\n", 0, pos) + 1
    return line, pos - (text.rfind("\n", 0, pos) + 1) + 1


def tokenize_pos(text):
    """Like tokenize, but also return the start offset of every token (EOF: len(text))."""
    out, starts, i, n = [], [], 0, len(text)
    sp, word, num, op = _SPACE.match, _WORD.match, _NUMBER.match, _OP.match
    while i < n:
        c, s0, n0 = text[i], i, len(out)
        if c in " \t\r\n":
            i = sp(text, i).end()
        elif c == "-" and text.startswith("--", i):
            k = text.find("\n", i)
            i = n if k < 0 else k
        elif c == "/" and text.startswith("/*", i):
            k = text.find("*/", i + 2)
            if k < 0:
                raise TokenError("unterminated comment", i, text)
            i = k + 2
        elif c.isascii() and (c.isalpha() or c == "_"):
            m = word(text, i)
            w = m.group()
            up = w.upper()
            out.append(("KEYWORD", up) if up in KEYWORDS else ("IDENT", w.lower()))
            i = m.end()
        elif c in "0123456789" or (c == "." and text[i + 1:i + 2].isdigit() and text[i + 1].isascii()):
            m = num(text, i)
            e = m.end()
            if e < n and _TAIL.match(text, e):
                raise TokenError("malformed number", i, text)
            out.append(("INTEGER" if m.group().isdigit() else "REAL", m.group()))
            i = e
        elif c == "'":
            v, i2 = _quoted(text, i, "'", "string literal")
            out.append(("STRING", v))
            i = i2
        elif c == '"':
            v, i2 = _quoted(text, i, '"', "quoted identifier")
            if not v:
                raise TokenError("empty quoted identifier", i, text)
            out.append(("IDENT", v))
            i = i2
        elif c in _PUNCT:
            out.append(("PUNCT", c))
            i += 1
        else:
            m = op(text, i)
            if not m:
                raise TokenError("unexpected character %r" % c, i, text)
            out.append(("OP", m.group()))
            i = m.end()
        if len(out) > n0:
            starts.append(s0)
    out.append(("EOF", ""))
    starts.append(n)
    return out, starts
