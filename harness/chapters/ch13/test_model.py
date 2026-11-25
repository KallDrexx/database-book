"""Chapter 13: the parser against an oracle built by construction (Project P.2 to P.5)."""
from dbtest import astmodel as A
from dbtest import protocol
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect


def _ast(db, src):
    return db.send(".ast " + T.encode_arg(src))


def _check_tree(r, tree, what):
    want = A.to_sexp(tree)
    expect(r.status == "OK" and len(r.rows) == 1, what, "OK and one row\n" + want, r.text())
    got = protocol.parse_row(r.rows[0])
    expect(len(got) == 1 and A.norm(got[0]) == A.norm(want), what, want, got)


def test_random_expressions_come_back_as_their_generating_trees(ctx):
    """1,500 seeded expression trees written with minimal parentheses by the precedence rules, plus random extra ones."""
    db = ctx.new_db()
    for i in range(1500):
        raw = A.gen_expr(ctx.rng, ctx.rng.randint(0, 5))
        tree = A.strip_raw(raw)
        w = A.Writer(ctx.rng)
        w.kw("SELECT")
        w.expr(raw)
        w.kw("FROM")
        w.p("t")
        text, _, _ = A.layout(ctx.rng, w.toks, dense=ctx.rng.choice([0.1, 0.5, 0.9]))
        _check_tree(_ast(db, text), ("select", ("items", tree), ("from", ("table", "t"))),
                    "expression #%d, source %r" % (i, text))


def test_random_statements_of_every_kind(ctx):
    """1,500 seeded statements: every statement type of the SQL subset, with aliases, joins, every clause."""
    db = ctx.new_db()
    kinds = set()
    for i in range(1500):
        tree, w = A.gen_statement(ctx.rng)
        kinds.add(tree[0])
        text, _, _ = A.layout(ctx.rng, w.toks, dense=ctx.rng.choice([0.1, 0.5, 0.9]))
        _check_tree(_ast(db, text), tree, "statement #%d, source %r" % (i, text))
    expect(len(kinds) >= 15, "the generator covers the statement types", ">= 15 kinds", sorted(kinds))


def test_a_token_no_statement_can_contain_is_an_error_exactly_there(ctx):
    """A valid statement with BEGIN, CREATE, ... inserted at a random place: the error is at that token."""
    db = ctx.new_db()
    for i in range(1500):
        tree, w = A.gen_statement(ctx.rng)
        k = ctx.rng.randint(0, len(w.toks))
        toks = w.toks[:k] + [ctx.rng.choice(A.STRAY).lower() if ctx.rng.random() < 0.5 else ctx.rng.choice(A.STRAY)] + w.toks[k:]
        text, starts, _ = A.layout(ctx.rng, toks)
        # at k == 0 the stray word starts a statement of its own and the real first token is the surprise
        pos = starts[1] if k == 0 and toks[0].upper() in ("BEGIN", "COMMIT", "ROLLBACK", "VACUUM", "ANALYZE") else starts[k]
        if k == 0 and pos == starts[0]:
            continue                                  # CLOSE/FETCH/... at the front would need arguments: skip
        r = _ast(db, text)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "case #%d, source %r" % (i, text),
               "ERR syntax ... at " + pos, r.text())
        expect(r.status.endswith(" at " + pos), "error position in %r" % text, "... at " + pos, r.status)
    expect(db.send(".ping").status == "OK pong", "the process keeps running after errors")


def test_a_lexical_error_is_reported_even_after_a_parse_error(ctx):
    """The whole text is tokenized first: a stray word, then a broken string, reports the string."""
    db = ctx.new_db()
    for i in range(500):
        tree, w = A.gen_statement(ctx.rng)
        toks = list(w.toks)
        if ctx.rng.random() < 0.7:
            toks.insert(ctx.rng.randint(1, len(toks)), ctx.rng.choice(A.STRAY))
        _, piece = ctx.rng.choice(T.BROKEN)
        toks.append(piece)
        text, starts, _ = A.layout(ctx.rng, toks, tail=False)   # a trailing comment could close the broken piece
        pos = starts[-1]
        r = _ast(db, text)
        expect(r.kind == "ERR" and r.status.endswith(" at " + pos), "case #%d, source %r" % (i, text),
               "ERR syntax ... at " + pos, r.text())


def test_the_same_statement_in_many_spellings_gives_one_tree(ctx):
    """Re-laying out one statement with other white space, comments and keyword case never changes the answer."""
    db = ctx.new_db()
    for i in range(150):
        tree, w = A.gen_statement(ctx.rng)
        want = A.to_sexp(tree)
        for _ in range(4):
            toks = [t.upper() if t.isalpha() and t.upper() in A.KEYWORDS and ctx.rng.random() < 0.5 else t for t in w.toks]
            text, _, _ = A.layout(ctx.rng, toks, dense=ctx.rng.random())
            _check_tree(_ast(db, text), tree, "statement #%d, source %r" % (i, text))
