"""Chapter 12: an oracle for the tokenizer built by construction, not by a second lexer.

A test generates a list of tokens (kind, text) it knows the right answer for, renders them
into SQL source with random whitespace and comments between them, and checks that .tokens
returns exactly the generating list. Error cases append one broken piece to a valid prefix
and track the line and column of the piece while rendering.
"""

KEYWORDS = """
ANALYZE AND AS ASC BEGIN BETWEEN BOOLEAN BTREE BY CLOSE COMMIT CREATE CURSOR DECLARE DELETE DESC
DISTINCT DROP EXPLAIN FALSE FETCH FOR FROM GROUP HASH HAVING IN INDEX INNER INSERT INTEGER INTO IS
JOIN KEY LIKE LIMIT NOT NULL OFFSET ON OR ORDER PRIMARY REAL ROLLBACK SELECT SET TABLE TEXT TRUE
UNIQUE UPDATE USING VACUUM VALUES WHERE
""".split()
OPERATORS = ["=", "<>", "!=", "<", "<=", ">", ">=", "+", "-", "*", "/", "%"]
PUNCT = list("(),;.")
WHITESPACE = [" ", "  ", "\t", "\n", " \n ", "\t\t"]
LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
WORD_CHARS = LETTERS + "0123456789"
STRING_CHARS = "abcXYZ 019_-.,;:!?*#$%&()[]{}<>=+~`/^|\\é日🙂\n\t'"


def encode_arg(src):
    """Source text -> the argument of .tokens (only backslash and newline need escapes)."""
    return src.replace("\\", "\\\\").replace("\n", "\\n")


def row_escape(s):
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


def expected_rows(tokens):
    """[(kind, text)] -> the '| ...' lines .tokens must print before OK, with the EOF line."""
    rows = ["| %s %s" % (k, row_escape(t)) for k, t in tokens]
    return rows + ["| EOF"]


def parse_rows(rows):
    return [r[2:] if r.startswith("| ") else r for r in rows]


def word(rng, lo=1, hi=12):
    w = rng.choice(LETTERS) + "".join(rng.choice(WORD_CHARS) for _ in range(rng.randint(lo - 1, hi - 1)))
    return w


def mixed_case(rng, w):
    return "".join(rng.choice((c.lower(), c.upper())) for c in w)


def gen_token(rng):
    """Return (kind, expected_text, source_text)."""
    k = rng.random()
    if k < 0.18:
        w = rng.choice(KEYWORDS)
        return "KEYWORD", w, mixed_case(rng, w)
    if k < 0.40:
        w = word(rng)
        if w.upper() in KEYWORDS:
            w += "_x"
        return "IDENT", w.lower(), mixed_case(rng, w)
    if k < 0.48:
        text = "".join(rng.choice(STRING_CHARS + '"') for _ in range(rng.randint(1, 10)))
        return "IDENT", text, '"' + text.replace('"', '""') + '"'
    if k < 0.60:
        s = "".join(rng.choice(["0", "1", "7", "42", "9", "123456789012345678901234567890"])
                    for _ in range(rng.randint(1, 3)))
        return "INTEGER", s, s
    if k < 0.70:
        exp = rng.choice(["", "", "e3", "E-3", "e+10", "e0"])
        if rng.random() < 0.3:                       # no integer part: .5, .25e3
            s = "." + rng.choice(["5", "25", "000"]) + exp
        else:                                        # 1.  1.5  007.25
            s = rng.choice(["0", "1", "12", "007"]) + "." + rng.choice(["", "5", "25"]) + exp
        return "REAL", s, s
    if k < 0.74:
        a = rng.choice(["1", "22", "300"])
        e = rng.choice(["e5", "E-2", "e+7"])
        return "REAL", a + e, a + e
    if k < 0.88:
        text = "".join(rng.choice(STRING_CHARS) for _ in range(rng.randint(0, 12)))
        return "STRING", text, "'" + text.replace("'", "''") + "'"
    if k < 0.95:
        o = rng.choice(OPERATORS)
        return "OP", o, o
    p = rng.choice(PUNCT)
    return "PUNCT", p, p


def needs_separator(prev_src, next_src):
    """Two adjacent pieces may only touch when no longer match could form."""
    safe = "(),;"
    return not (prev_src[-1] in safe or next_src[0] in safe)


def gen_comment(rng):
    k = rng.random()
    body = "".join(rng.choice("abc -*/'\"|\\é日😀.,") for _ in range(rng.randint(0, 8)))
    if k < 0.5:
        return "/*" + body.replace("*/", "*_") + "*/"
    return "--" + body + "\n"


def gen_separator(rng):
    if rng.random() < 0.7:
        return rng.choice(WHITESPACE)
    # a comment must itself be fenced by whitespace-free-safe neighbors; add a space for safety
    return " " + gen_comment(rng) + rng.choice([" ", ""])


class Source:
    """Accumulates source text and tracks the line and column (1-based, in characters)."""

    def __init__(self):
        self.parts, self.line, self.col = [], 1, 1

    def add(self, s):
        self.parts.append(s)
        n = s.count("\n")
        if n:
            self.line += n
            self.col = len(s) - s.rfind("\n")
        else:
            self.col += len(s)

    def text(self):
        return "".join(self.parts)


def render(rng, count, dense=0.3):
    """Generate `count` tokens and their source. Returns (tokens, source_text, Source)."""
    tokens, src, last = [], Source(), ""
    if rng.random() < 0.3:
        src.add(gen_separator(rng))
        last = " "
    for _ in range(count):
        kind, text, s = gen_token(rng)
        if last and (needs_separator(last, s) or rng.random() > dense):
            sep = gen_separator(rng)
            src.add(sep)
        tokens.append((kind, text))
        src.add(s)
        last = s
    if rng.random() < 0.3:
        src.add(gen_separator(rng))
    return tokens, src.text(), src


BROKEN = [
    ("string", "'abc"),
    ("string", "'it''s"),
    ("string", "'"),
    ("quoted identifier", '"abc'),
    ("quoted identifier", '"a""b'),
    ("empty quoted identifier", '""'),
    ("comment", "/* never closed"),
    ("comment", "/*"),
    ("character", "#"),
    ("character", "@"),
    ("character", "!"),
    ("character", "?"),
    ("character", "$1"),
    ("character", "|"),
    ("character", "\\"),
    ("character", "é"),
    ("character", "~"),
    ("character", "&"),
    ("character", "^"),
    ("character", "[x]"),
    ("character", "{"),
    ("character", ":"),
    ("number", "12abc"),
    ("number", "1e"),
    ("number", "1e+"),
    ("number", "0x1F"),
    ("number", "1.5e"),
    ("number", "3_000"),
    ("number", ".5x"),
]


def render_with_error(rng, count):
    """A valid prefix, then one broken piece. Returns (source, 'line:col' of the piece)."""
    tokens, text, src = render(rng, count)
    if text and text[-1] not in " \t\n(),;":
        src.add(rng.choice([" ", "\n", "\t"]))
    _, piece = rng.choice(BROKEN)
    pos = "%d:%d" % (src.line, src.col)
    src.add(piece)
    # anything may follow a break: it must not change the reported position
    if rng.random() < 0.5:
        src.add(rng.choice([" select 1", "\nfrom t", ")"]))
    return src.text(), pos
