"""Chapter 13: how .ast reads its argument and answers (Project P.2 and P.6)."""
from dbtest import protocol
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

Q = "select 1 from t"
Q_ROW = "| (select (items (int 1)) (from (table t)))"


def _ok(db, line, rows):
    r = db.send(line)
    expect(r.status == "OK" and r.rows == rows, "command %r" % line, "\n".join(rows + ["OK"]), r.text())


def test_the_argument_is_everything_after_one_space(ctx):
    """Like .tokens: one separating space; every later space, tab or comment belongs to the SQL text."""
    db = ctx.new_db()
    _ok(db, ".ast " + Q, [Q_ROW])
    _ok(db, ".ast     " + Q + "    ", [Q_ROW])
    _ok(db, ".ast \t" + Q, [Q_ROW])
    _ok(db, ".ast /* a  b */" + Q + " -- end", [Q_ROW])
    r = db.send(".ast")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:1"), "no argument: the text is empty", "ERR syntax ... at 1:1", r.status)
    r = db.send(".ast ")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:1"), "an empty argument", "ERR syntax ... at 1:1", r.status)
    r = db.send(".ast    ")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:4"), "three spaces of text: the end is at column 4", "... at 1:4", r.status)


def test_the_two_escapes_of_the_argument(ctx):
    r"""\n is a newline and \\ is one backslash, exactly as for .tokens."""
    db = ctx.new_db()
    _ok(db, ".ast select 'a\\nb' from t", ['| (select (items (str "a\\\\nb")) (from (table t)))'])     # LF in the value
    _ok(db, ".ast select 'a\\\\b' from t", ['| (select (items (str "a\\\\\\\\b")) (from (table t)))'])   # one backslash
    _ok(db, ".ast select 'a\\\\nb' from t", ['| (select (items (str "a\\\\\\\\nb")) (from (table t)))'])  # backslash, n
    _ok(db, ".ast select a\\nfrom t", ["| (select (items (col a)) (from (table t)))"])
    r = db.send(".ast select a\\\\ from t")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:9"), "a decoded backslash is an illegal character", "... at 1:9", r.status)
    r = db.send(".ast select a\\x from t")
    expect(r.kind == "ERR" and r.status.endswith(" at 1:9"), "any other backslash pair stays as typed", "... at 1:9", r.status)


def test_the_answer_is_one_row_with_the_row_escapes(ctx):
    """| becomes \\|, a backslash \\\\, a newline \\n; the one row decodes to one cell holding the S-expression."""
    db = ctx.new_db()
    r = db.send(".ast select 'a|b', \"x|y\" from t")
    expect(r.status == "OK" and len(r.rows) == 1, "one row and a bare OK", "one row", r.text())
    expect(r.rows[0] == '| (select (items (str "a\\|b") (col "x\\|y")) (from (table t)))', "escaped row", "...", r.rows)
    expect(protocol.parse_row(r.rows[0]) == ['(select (items (str "a|b") (col "x|y")) (from (table t)))'], "cell", "...", r.rows)
    r = db.send(".ast select \"a\\nb\" from t")
    expect(protocol.parse_row(r.rows[0]) == ['(select (items (col "a\\nb")) (from (table t)))'], "a quoted name holding a newline", "...", r.rows)


def test_errors_carry_no_rows_and_the_process_continues(ctx):
    db = ctx.new_db()
    for src in ("select", "select from t", "select 'abc", "a b", "select 1 from t where", "()", "select a from t; x", ";"):
        r = db.send(".ast " + src)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "source %r" % src, "ERR syntax, no rows", r.text())
        expect(" at " in r.status, "the message names a position", "... at <line>:<col>", r.status)
        _ok(db, ".ast " + Q, [Q_ROW])


def test_ast_is_a_meta_command_like_the_others(ctx):
    """Exact, case-sensitive name; a line that is not a statement is ERR syntax (from chapter 15 a valid statement would run)."""
    db = ctx.new_db()
    for line in (".AST x", ".Ast " + Q, ".astx " + Q, ".as " + Q, "select;", "select from t;"):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "line %r" % line, "ERR syntax", r.text())
    expect(db.send(".ping").status == "OK pong", "still alive")


def test_crlf_and_pipelined_requests(ctx):
    db = ctx.new_db()
    db.send_raw(".ast " + Q + "\r")
    r = db.read_response()
    expect(r.rows == [Q_ROW] and r.status == "OK", "CRLF terminated request", Q_ROW, r.text())
    cmds = [".ast " + T.encode_arg(s) for s in ("begin", "select", "commit;", "", "select 1 from t where a in (1)", "@")]
    out = db.send_pipelined(cmds)
    kinds = [x.kind for x in out]
    expect(kinds == ["OK", "ERR", "OK", "ERR", "OK", "ERR"], "pipelined answers in order", "OK ERR OK ERR OK ERR", kinds)
    expect(out[0].rows == ["| (begin)"] and out[2].rows == ["| (commit)"], "answers belong to their requests", "(begin) (commit)", [x.rows for x in out])


def test_parsing_needs_no_catalog_and_changes_nothing(ctx):
    """Unknown tables and columns are fine for the parser (chapter 14 checks names); tables and counters stay as they were."""
    db = ctx.new_db()
    _ok(db, ".ast select nosuch from nowhere where zip = 1", ["| (select (items (col nosuch)) (from (table nowhere)) (where (= (col zip) (int 1))))"])
    expect(db.send(".table create t id:INTEGER v:TEXT").ok, "create")
    expect(db.send(".insert t 1 'x'").ok, "insert")
    before = db.send(".scan t").text()
    for _ in range(20):
        db.send(".ast insert into t values (2, 'y')")
        db.send(".ast drop table t")
    expect(db.send(".scan t").text() == before, "the table is unchanged by .ast", before, db.send(".scan t").text())
    expect(db.send(".table list").text().count("t") >= 1, "the table still exists", "t listed", db.send(".table list").text())
    db.restart()
    _ok(db, ".ast " + Q, [Q_ROW])
