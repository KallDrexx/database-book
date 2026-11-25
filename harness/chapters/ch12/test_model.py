"""Chapter 12: the tokenizer against an oracle built by construction (Project P.2 to P.4)."""
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect


def _tokens(db, src, timeout=None):
    return db.send(".tokens " + T.encode_arg(src), timeout=timeout)


def test_random_token_streams_come_back_exactly(ctx):
    """1,500 seeded sources made of random tokens, whitespace and comments; the rows equal the generating list."""
    db = ctx.new_db()
    for i in range(1500):
        tokens, src, _ = T.render(ctx.rng, ctx.rng.randint(0, 25), dense=ctx.rng.choice([0.1, 0.5, 0.9]))
        r = _tokens(db, src)
        want = T.expected_rows(tokens)
        expect(r.status == "OK" and r.rows == want, "stream #%d for source %r" % (i, src),
               "\n".join(want + ["OK"]), r.text())


def test_every_error_is_reported_at_its_line_and_column(ctx):
    """1,500 seeded sources: a valid prefix (with newlines, tabs, multi-byte characters), then one broken piece."""
    db = ctx.new_db()
    for i in range(1500):
        src, pos = T.render_with_error(ctx.rng, ctx.rng.randint(0, 20))
        r = _tokens(db, src)
        expect(r.kind == "ERR" and r.category == "syntax", "error #%d for source %r" % (i, src),
               "ERR syntax ... at " + pos, r.status)
        expect(not r.rows, "an ERR response carries no row lines", "(no rows)", r.rows)
        expect(r.status.endswith(" at " + pos), "position of the first error in %r" % src,
               "... at " + pos, r.status)
    expect(db.send(".ping").status == "OK pong", "the process keeps running after errors")


def test_every_keyword_in_every_case(ctx):
    """Each of the keywords of Appendix A in four spellings; as a prefix, suffix or quoted form it is an identifier."""
    db = ctx.new_db()
    for w in T.KEYWORDS:
        for spelling in (w, w.lower(), w.capitalize(), T.mixed_case(ctx.rng, w)):
            r = db.send(".tokens " + spelling)
            expect(r.rows == ["| KEYWORD " + w, "| EOF"] and r.status == "OK", "keyword %s spelled %s" % (w, spelling),
                   "| KEYWORD " + w, r.text())
        for src, want in (('"%s"' % w, w), ('"%s"' % w.lower(), w.lower()), (w.lower() + "_", w.lower() + "_"),
                          ("_" + w.lower(), "_" + w.lower()), (w.lower() + "1", w.lower() + "1"),
                          (w.lower() + "s", w.lower() + "s")):
            r = db.send(".tokens " + src)
            expect(r.rows == ["| IDENT " + want, "| EOF"] and r.status == "OK", "identifier %s" % src,
                   "| IDENT " + want, r.text())


def test_words_that_are_not_keywords_are_identifiers(ctx):
    """The keyword list is closed: common SQL words outside it, and the aggregate names, are plain identifiers."""
    db = ctx.new_db()
    words = ("all any case cross default end else exists full left outer right natural union with when then int "
             "float varchar number view column add alter check foreign references constraint grant rename to top "
             "count sum min max avg date time value name id key_ rows row offset_ limits").split()
    r = db.send(".tokens " + " ".join(w.upper() for w in words))
    expect(r.status == "OK" and r.rows == ["| IDENT " + w for w in words] + ["| EOF"],
           "words outside the keyword list", "all IDENT", r.text())


def test_whitespace_and_comments_around_a_stream_change_nothing(ctx):
    """A leading block comment, a leading newline, and a trailing line comment (no final newline) add no tokens."""
    db = ctx.new_db()
    for i in range(300):
        tokens, src, _ = T.render(ctx.rng, ctx.rng.randint(0, 15))
        want = T.expected_rows(tokens)
        for wrapped in ("/* lead */" + src, "\n\t " + src, src + " -- tail", src + "\n/* a */ -- b\n"):
            r = _tokens(db, wrapped)
            expect(r.status == "OK" and r.rows == want, "stream #%d wrapped as %r" % (i, wrapped[:20]),
                   "\n".join(want), r.text())
