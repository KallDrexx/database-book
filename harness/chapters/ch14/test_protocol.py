"""Chapter 14: how .bind reads its argument and answers (Project P.2, P.3, P.7)."""
from dbtest import protocol
from dbtest import tokenmodel as T
from dbtest.heapmodel import expect

SETUP = [".table create users id:INTEGER:pk name:TEXT score:REAL", ".table create orders id:INTEGER user_id:INTEGER"]
Q = "select id, name from users"
Q_ROWS = ["| id:INTEGER", "| name:TEXT"]


def _db(ctx, setup=True, flags=()):
    db = ctx.new_db(flags)
    if setup:
        for c in SETUP:
            expect(db.send(c).ok, c)
    return db


def _ok(db, line, rows):
    r = db.send(line)
    expect(r.status == "OK" and r.rows == rows, "command %r" % line, "\n".join(rows + ["OK"]), r.text())


def test_the_argument_is_everything_after_one_space(ctx):
    """Like .tokens and .ast: one separating space; every later space, tab or comment belongs to the SQL text."""
    db = _db(ctx)
    _ok(db, ".bind " + Q, Q_ROWS)
    _ok(db, ".bind     " + Q + "    ", Q_ROWS)
    _ok(db, ".bind \t" + Q, Q_ROWS)
    _ok(db, ".bind /* a */ select id, name /* b */ from users -- end", Q_ROWS)
    for line, col in ((".bind", "1:1"), (".bind ", "1:1"), (".bind    ", "1:4")):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax" and r.status.endswith(" at " + col) and not r.rows,
               "request %r: the text is empty" % line, "ERR syntax ... at " + col, r.status)


def test_the_two_escapes_of_the_argument(ctx):
    r"""\n is a newline and \\ is one backslash, exactly as for .tokens and .ast."""
    db = _db(ctx)
    _ok(db, ".bind select id\\nfrom users", ["| id:INTEGER"])
    _ok(db, ".bind select 'a\\\\b' as s from users", ["| s:TEXT"])
    _ok(db, ".bind select id as \"a\\nb\" from users", ["| a\\nb:INTEGER"])        # a newline inside a quoted alias
    r = db.send(".bind select id\\\\ from users")
    expect(r.kind == "ERR" and r.category == "syntax" and r.status.endswith(" at 1:10"), "a decoded backslash is an illegal character", "... at 1:10", r.status)


def test_the_schema_is_one_row_per_column_with_the_row_escapes(ctx):
    """Row `| name:TYPE`; the name goes through the row escapes (| and backslash and newline); a bare OK follows."""
    db = _db(ctx)
    r = db.send('.bind select id as "a|b", name as "c\\\\d", score as "x:y" from users')
    expect(r.status == "OK" and len(r.rows) == 3, "three rows and a bare OK", "3 rows", r.text())
    cells = [protocol.parse_row(x) for x in r.rows]
    expect(cells == [["a|b:INTEGER"], ["c\\d:TEXT"], ["x:y:REAL"]], "decoded cells", "a|b:INTEGER / c\\d:TEXT / x:y:REAL", cells)
    expect(r.rows[0] == "| a\\|b:INTEGER", "the vertical bar is escaped", "| a\\|b:INTEGER", r.rows[0])
    r = db.send('.bind select id as "Mixed Case" from users')
    expect(r.rows == ["| Mixed Case:INTEGER"], "a quoted alias keeps its case and spaces", "| Mixed Case:INTEGER", r.rows)


def test_statements_that_are_not_queries_answer_a_bare_ok(ctx):
    db = _db(ctx)
    for src in ("insert into users values (1, 'a', 1.5)", "update users set id = 1", "delete from users", "create table z (a integer)",
                "create index ix on users (name)", "drop table users", "drop index users_pk", "explain select * from users",
                "declare c cursor for select id from users", "fetch 3 from c", "close c", "begin", "commit", "rollback",
                "analyze", "analyze users", "vacuum", "vacuum users"):
        r = db.send(".bind " + src)
        expect(r.status == "OK" and not r.rows, "bind of %s" % src, "OK, no rows", r.text())


def test_syntax_errors_are_the_parsers_own(ctx):
    """Anything .ast refuses, .bind refuses with the same answer, position included; lexical errors too."""
    db = _db(ctx)
    for src in ("select", "select from users", "select 'abc from users", "a b", "select id from users where", "()",
                "select id from users; select 1", ";", "select id from users where id = 1 = 2", "select 1 from users /* x",
                "select $ from users", "insert into users values", "create table t (a integer, a", "select * from users join orders",
                "select id\nfrom users where"):
        a = db.send(".ast " + T.encode_arg(src))
        b = db.send(".bind " + T.encode_arg(src))
        expect(a.kind == "ERR" and b.status == a.status and not b.rows, "source %r" % src, a.status, b.status)
    expect(db.send(".ping").status == "OK pong", "alive")


def test_binding_follows_parsing_a_bad_name_never_hides_a_syntax_error(ctx):
    db = _db(ctx)
    r = db.send(".bind select nosuch from nowhere where")
    expect(r.kind == "ERR" and r.category == "syntax" and r.status.endswith(" at 1:33"), "syntax error first", "ERR syntax at 1:33", r.status)
    r = db.send(".bind select nosuch from nowhere")
    expect(r.kind == "ERR" and r.category == "name" and not r.rows, "a name error is a name error", "ERR name", r.status)


def test_errors_carry_no_rows_and_the_process_continues(ctx):
    db = _db(ctx)
    for src in ("select nosuch from users", "select 'a' + 1 from users", "select name, count(*) from users", "select * from nope",
                "insert into users values (1)", "select sum(name) from users", "select id from users where id"):
        r = db.send(".bind " + src)
        expect(r.kind == "ERR" and not r.rows, "source %r" % src, "ERR, no rows", r.text())
        _ok(db, ".bind " + Q, Q_ROWS)


def test_bind_is_a_meta_command_like_the_others(ctx):
    db = _db(ctx)
    for line in (".BIND " + Q, ".Bind " + Q, ".bindx " + Q, ".bin " + Q, ".binds"):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax" and not r.rows, "line %r" % line, "ERR syntax", r.text())
    expect(db.send(".ping").status == "OK pong", "still alive")


def test_crlf_and_pipelined_requests(ctx):
    db = _db(ctx)
    db.send_raw(".bind " + Q + "\r")
    r = db.read_response()
    expect(r.rows == Q_ROWS and r.status == "OK", "CRLF terminated request", Q_ROWS, r.text())
    cmds = [".bind select id from users", ".bind select nosuch from users", ".bind begin", ".bind", ".bind select name from users where active",
            ".bind select count(*) from orders"]
    out = db.send_pipelined(cmds)
    kinds = [x.kind for x in out]
    expect(kinds == ["OK", "ERR", "OK", "ERR", "ERR", "OK"], "pipelined answers in order", "OK ERR OK ERR ERR OK", kinds)
    expect(out[0].rows == ["| id:INTEGER"] and out[5].rows == ["| count:INTEGER"], "answers belong to their requests", "id, count", [x.rows for x in out])


def test_binding_changes_nothing_and_needs_no_rows(ctx):
    """.bind reads the catalog only: tables, rows, counters and the page count stay as they were; a restart keeps the schema."""
    db = _db(ctx)
    for i in range(30):
        expect(db.send(".insert users %d 'n%d' %d.5" % (i, i, i)).ok, "insert")
    before_rows = db.send(".scan users").text()
    for _ in range(10):
        for src in ("insert into users values (99, 'x', 1.5)", "update users set id = 0", "delete from users", "drop table users",
                    "create table users (a integer)", "create index ix on users (name)", "drop index users_pk", "select * from users"):
            db.send(".bind " + src)
    expect(db.send(".scan users").text() == before_rows, "no row changed", before_rows[:80], db.send(".scan users").text()[:80])
    expect(db.send(".table list").rows == ["| orders", "| users"], "both tables exist", "orders users", db.send(".table list").rows)
    expect(db.send(".index stats users_pk").ok, "the primary-key index is still there")
    _ok(db, ".bind select * from users", ["| id:INTEGER", "| name:TEXT", "| score:REAL"])
    db.restart()
    _ok(db, ".bind select * from users", ["| id:INTEGER", "| name:TEXT", "| score:REAL"])
    _ok(db, ".bind select o.id, u.name from users u join orders o on o.user_id = u.id", ["| id:INTEGER", "| name:TEXT"])


def test_an_empty_database_has_no_tables_and_binding_allocates_nothing(ctx):
    db = _db(ctx, setup=False)
    pages = db.send(".page count").status
    for src, cat in (("select 1 from t", "name"), ("insert into t values (1)", "name"), ("drop table t", "name"), ("drop index i", "name"),
                     ("analyze t", "name"), ("create index i on t (a)", "name")):
        r = db.send(".bind " + src)
        expect(r.kind == "ERR" and r.category == cat, "empty database: %s" % src, "ERR " + cat, r.text())
    for src in ("create table t (a integer)", "begin", "analyze", "commit"):
        _ok(db, ".bind " + src, [])
    expect(db.send(".page count").status == pages, "binding allocated no page", pages, db.send(".page count").status)
    expect(db.send(".table list").status == "OK 0 rows", "and created no table", "OK 0 rows", db.send(".table list").status)
