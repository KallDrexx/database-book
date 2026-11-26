"""Chapter 12: how .tokens reads its argument and answers (Project P.2 and P.4)."""
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect


def _ok(db, line, rows):
    r = db.send(line)
    expect(r.status == "OK" and r.rows == rows, "command %r" % line, "\n".join(rows + ["OK"]), r.text())


def test_the_argument_is_everything_after_one_space(ctx):
    """Like .echo: one separating space; every later space, tab or comment belongs to the SQL text."""
    db = ctx.new_db()
    _ok(db, ".tokens", ["| EOF"])
    _ok(db, ".tokens ", ["| EOF"])
    _ok(db, ".tokens    ", ["| EOF"])
    _ok(db, ".tokens    a", ["| IDENT a", "| EOF"])
    _ok(db, ".tokens \ta\t", ["| IDENT a", "| EOF"])
    _ok(db, ".tokens 'a  b '", ["| STRING a  b ", "| EOF"])
    _ok(db, ".tokens ' '", ["| STRING  ", "| EOF"])
    _ok(db, ".tokens ''", ["| STRING ", "| EOF"])


def test_the_two_escapes_of_the_argument(ctx):
    r"""\n is a newline and \\ is one backslash; any other backslash pair stays as typed."""
    db = ctx.new_db()
    _ok(db, ".tokens 'a\\nb'", ["| STRING a\\nb", "| EOF"])           # newline in the value, printed as \n
    _ok(db, ".tokens 'a\\\\b'", ["| STRING a\\\\b", "| EOF"])          # one backslash, printed as \\
    _ok(db, ".tokens 'a\\\\nb'", ["| STRING a\\\\nb", "| EOF"])        # backslash then n: not a newline
    _ok(db, ".tokens 'a\\tb'", ["| STRING a\\\\tb", "| EOF"])          # \t stays two characters
    _ok(db, ".tokens '\\N'", ["| STRING \\\\N", "| EOF"])             # not read as NULL
    _ok(db, ".tokens '\\\\N'", ["| STRING \\\\N", "| EOF"])
    _ok(db, ".tokens a\\nb", ["| IDENT a", "| IDENT b", "| EOF"])
    r = db.send(".tokens a\\")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:2"), "a lone trailing backslash is an illegal character", "ERR syntax ... at 1:2", r.status)


def test_output_rows_use_the_row_escapes(ctx):
    """| becomes \\|, a backslash \\\\, a newline \\n; a row line holds exactly one token."""
    db = ctx.new_db()
    r = db.send(".tokens 'a|b\\\\c' \"x|y\\nz\"")
    expect(r.rows == ["| STRING a\\|b\\\\c", "| IDENT x\\|y\\nz", "| EOF"], "escaped rows", "...", r.rows)
    from dbtest import protocol
    expect([protocol.parse_row(x) for x in r.rows] == [["STRING a|b\\c"], ["IDENT x|y\nz"], ["EOF"]],
           "rows decode back to one cell each", "...", r.rows)


def test_errors_carry_no_rows_and_the_process_continues(ctx):
    db = ctx.new_db()
    for src in ("select 'abc", "a # b", "x /* y", "1e", '""', "ok ok ok 'unfinished"):
        r = db.send(".tokens " + src)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "source %r" % src, "ERR syntax, no rows", r.text())
        _ok(db, ".tokens x", ["| IDENT x", "| EOF"])


def test_tokens_is_a_meta_command_like_the_others(ctx):
    """Exact, case-sensitive name; a SQL line that is not a statement is ERR syntax (from chapter 15 a valid statement would run)."""
    db = ctx.new_db()
    for line in (".TOKENS x", ".Tokens x", ".tokensx", ".token x", "SELECT 1", "select from t;"):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "line %r" % line, "ERR syntax", r.text())
    expect(db.send(".ping").status == "OK pong", "still alive")


def test_crlf_and_pipelined_requests(ctx):
    """A \\r before the \\n is the terminator, not whitespace to tokenize; pipelined requests are answered in order."""
    db = ctx.new_db()
    db.send_raw(".tokens a\r")
    r = db.read_response()
    expect(r.rows == ["| IDENT a", "| EOF"] and r.status == "OK", "CRLF terminated request", "IDENT a", r.text())
    cmds = [".tokens " + T.encode_arg(w) for w in ("select", "'x", "a b", "", "1.", "@")]
    out = db.send_pipelined(cmds)
    kinds = [x.kind for x in out]
    expect(kinds == ["OK", "ERR", "OK", "OK", "OK", "ERR"], "pipelined answers in order", "OK ERR OK OK OK ERR", kinds)
    expect(out[2].rows == ["| IDENT a", "| IDENT b", "| EOF"], "third answer", "a b", out[2].rows)


def test_state_survives_nothing_and_changes_nothing(ctx):
    """.tokens works with no tables, after restarts, and does not alter what the earlier chapters see."""
    db = ctx.new_db()
    expect(db.send(".table create t id:INTEGER v:TEXT").ok, "create")
    expect(db.send(".insert t 1 'x'").ok, "insert")
    before = db.send(".scan t").text()
    for _ in range(20):
        db.send(".tokens select * from t where id = 1")
    expect(db.send(".scan t").text() == before, "the table is unchanged by .tokens", before, db.send(".scan t").text())
    db.restart()
    _ok(db, ".tokens a", ["| IDENT a", "| EOF"])
