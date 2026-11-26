"""Chapter 15: how SQL is carried by the line protocol (Project P.1, P.2, P.10, P.11): what is a statement, the shape of each
answer, and the promise that an error carries no rows and changes nothing."""
from dbtest.heapmodel import expect

LATER = ["select a from t order by a", "select a from t order by a desc limit 2", "select distinct a from t", "select count(*) from t",
         "select a, count(*) from t group by a", "select a, count(*) from t group by a having count(*) > 1", "select sum(a) from t",
         "select a from t, t u", "select t.a from t join t u on t.a = u.a", "explain select a from t", "analyze", "analyze t", "vacuum",
         "begin", "commit", "rollback", "declare c cursor for select a from t", "fetch 2 from c", "close c"]


def _t(db):
    expect(db.send("CREATE TABLE t (a INTEGER, b TEXT)").ok, "create")
    expect(db.send("INSERT INTO t VALUES (1, 'x'), (2, 'y'), (3, 'z')").status == "OK 3", "load")


def test_a_line_is_sql_unless_it_starts_with_a_dot(ctx):
    """P.1: every line that does not start with `.` is one SQL statement. A leading space or tab is white space, so a line
    that starts with a space is SQL, not a meta-command. Blank lines are still ignored."""
    db = ctx.new_db()
    _t(db)
    for line in ("select a from t where a = 1", "   select a from t where a = 1", "\tSELECT a FROM t WHERE a = 1 ;", "SELECT\ta\tFROM\tt\tWHERE a=1"):
        r = db.send(line)
        expect(r.status == "OK 1 rows" and r.rows == ["| 1"], "line %r" % line, "| 1 / OK 1 rows", r.text())
    for line in (" .ping", "\t.ping"):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax", "%r is SQL, and not a statement" % line, "ERR syntax", r.text())
    for line in (".select a from t", ".SELECT a FROM t", ".sql select 1"):
        r = db.send(line)
        expect(r.kind == "ERR" and r.category == "syntax", "%r is an unknown meta-command" % line, "ERR syntax", r.text())
    db.send_raw("")
    db.send_raw("   ")
    expect(db.send(".ping").status == "OK pong", "blank lines produce no output")


def test_the_shape_of_each_answer(ctx):
    """P.2: DDL answers a bare OK; INSERT, UPDATE and DELETE answer `OK <n>` (n = rows affected) with no row lines;
    SELECT answers its row lines and then `OK <n> rows`; an error answers one ERR line and no row lines."""
    db = ctx.new_db()
    r = db.send("CREATE TABLE t (a INTEGER, b TEXT)")
    expect(r.status == "OK" and not r.rows, "CREATE TABLE", "OK", r.text())
    r = db.send("CREATE INDEX ta ON t (a)")
    expect(r.status == "OK" and not r.rows, "CREATE INDEX", "OK", r.text())
    r = db.send("INSERT INTO t VALUES (1, 'x'), (2, 'y'), (3, 'z')")
    expect(r.status == "OK 3" and not r.rows, "INSERT", "OK 3", r.text())
    r = db.send("UPDATE t SET b = 'q' WHERE a > 1")
    expect(r.status == "OK 2" and not r.rows, "UPDATE", "OK 2", r.text())
    r = db.send("SELECT a, b FROM t WHERE a > 1")
    expect(r.status == "OK 2 rows" and sorted(r.rows) == ["| 2|q", "| 3|q"], "SELECT", "OK 2 rows", r.text())
    r = db.send("SELECT a FROM t WHERE a > 5")
    expect(r.status == "OK 0 rows" and not r.rows, "SELECT of nothing", "OK 0 rows", r.text())
    r = db.send("DELETE FROM t WHERE a < 3")
    expect(r.status == "OK 2" and not r.rows, "DELETE", "OK 2", r.text())
    r = db.send("DROP INDEX ta")
    expect(r.status == "OK" and not r.rows, "DROP INDEX", "OK", r.text())
    r = db.send("DROP TABLE t")
    expect(r.status == "OK" and not r.rows, "DROP TABLE", "OK", r.text())


def test_values_print_in_the_canonical_row_format(ctx):
    """P.2 and the row encoding of the contract: NULL is \\N, text escapes backslash, pipe and newline, REAL is its shortest
    round-trip form, BOOLEAN is true or false. The same cells that `.scan` prints."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE v (i INTEGER, r REAL, s TEXT, b BOOLEAN)").ok, "create")
    texts = ["plain", "a|b", "back\\slash", "it's", "日本語 🙂", "", "\\N", "|", "\\|", "x\\ny"]
    vals = [(-9223372036854775808, 1e-7, texts[0], True), (9223372036854775807, 12345678.5, texts[1], False), (0, -0.0, texts[2], None),
            (None, 1e22, texts[3], True), (7, None, texts[4], False), (1, 0.1, texts[5], True), (2, 5e-324, texts[6], None),
            (3, 1.7976931348623157e308, texts[7], False), (4, 2.0, texts[8], True), (5, 3.5, texts[9], False)]

    def lit(v):
        if v is None:
            return "NULL"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, str):
            return "'" + v.replace("'", "''") + "'"
        return repr(v)
    r = db.send("INSERT INTO v VALUES " + ", ".join("(" + ", ".join(lit(x) for x in row) + ")" for row in vals))
    expect(r.status == "OK %d" % len(vals), "insert", "OK %d" % len(vals), r.text())
    sel = db.send("SELECT i, r, s, b FROM v")
    scan = db.send(".scan v")
    expect(sorted(sel.rows) == sorted(scan.rows), "SELECT and .scan print the same cells", sorted(scan.rows)[:3], sorted(sel.rows)[:3])
    got = sorted(sel.cells(), key=lambda c: (c[0] is None, c[0] if c[0] is None else int(c[0])))
    want = sorted(vals, key=lambda v: (v[0] is None, 0 if v[0] is None else v[0]))
    for g, w in zip(got, want):
        expect(g[0] == (None if w[0] is None else str(w[0])), "INTEGER cell", w, g)
        expect((g[1] is None) == (w[1] is None) and (w[1] is None or float(g[1]) == w[1]), "REAL cell", w, g)
        expect(g[2] == w[2], "TEXT cell", w, g)
        expect(g[3] == (None if w[3] is None else "true" if w[3] else "false"), "BOOLEAN cell", w, g)


def test_big_values_and_long_statements(ctx):
    """P.2 and P.9: a statement of half a megabyte is accepted (lines of 1 MiB must be); a TEXT value larger than a page is stored
    and comes back byte for byte, and compares equal to itself."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE big (id INTEGER PRIMARY KEY, s TEXT)").ok, "create")
    for n in (10, 5000, 300_000):
        s = ("abc|déf'\\ " * (n // 10 + 1))[:n]
        r = db.send("INSERT INTO big VALUES (%d, '%s')" % (n, s.replace("'", "''")), timeout=30)
        expect(r.status == "OK 1", "insert of %d characters" % n, "OK 1", r.status)
    for n in (10, 5000, 300_000):
        s = ("abc|déf'\\ " * (n // 10 + 1))[:n]
        r = db.send("SELECT s FROM big WHERE id = %d" % n, timeout=30)
        expect(r.status == "OK 1 rows" and r.cells() == [[s]], "value of %d characters comes back unchanged" % n, "equal", r.status)
        r = db.send("SELECT id FROM big WHERE s = '%s'" % s.replace("'", "''"), timeout=30)
        expect(r.status == "OK 1 rows" and r.rows == ["| %d" % n], "a long literal compares equal to the stored value", "| %d" % n, r.status)
    r = db.send("DELETE FROM big WHERE id = 300000", timeout=30)
    expect(r.status == "OK 1", "delete of the large row", "OK 1", r.status)
    expect(db.send("SELECT id FROM big").status == "OK 2 rows", "two rows are left")


def test_sql_and_the_meta_commands_use_the_same_tables(ctx):
    """P.3.5 and P.11: a table made by `.table create` is a SQL table, and the other way round; `.insert`, `.update`, `.delete`, `.scan`,
    `.lookup` and `.index` see what SQL does, and SQL sees what they do. Names: SQL folds unquoted names to lower case."""
    db = ctx.new_db()
    expect(db.send(".table create Items id:INTEGER:pk label:TEXT").ok, ".table create")
    r = db.send("SELECT * FROM items")
    expect(r.kind == "ERR" and r.category == "name", "unquoted items is not the table Items", "ERR name", r.text())
    r = db.send('INSERT INTO "Items" VALUES (1, \'one\'), (2, \'two\')')
    expect(r.status == "OK 2", "quoted name", "OK 2", r.text())
    rid = db.send(".insert Items 3 'three'").detail
    r = db.send('SELECT label FROM "Items" WHERE id = 3')
    expect(r.rows == ["| three"], "a row inserted by .insert", "| three", r.text())
    expect(db.send(".update Items %s 3 'THREE'" % rid).ok, ".update")
    expect(db.send('SELECT label FROM "Items" WHERE id = 3').rows == ["| THREE"], "SQL sees .update")
    expect(db.send(".delete Items %s" % rid).ok, ".delete")
    expect(db.send('SELECT id FROM "Items"').status == "OK 2 rows", "SQL sees .delete")
    expect(db.send('UPDATE "Items" SET label = \'uno\' WHERE id = 1').status == "OK 1", "SQL update")
    r = db.send(".lookup Items Items_pk 1")
    expect(r.status == "OK 1 rows" and r.cells()[0][1:] == ["1", "uno"], ".lookup sees SQL's update", "1|uno", r.text())
    expect(db.send('CREATE TABLE "Sql" (a INTEGER, b REAL NOT NULL)').ok, "SQL create")
    r = db.send(".table describe Sql")
    expect(r.rows == ["| a|INTEGER", "| b|REAL"], ".table describe sees a SQL table", "a|INTEGER, b|REAL", r.text())
    r = db.send(".insert Sql 1 NULL")
    expect(r.kind == "ERR" and r.category == "constraint", ".insert enforces NOT NULL too", "ERR constraint", r.text())
    r = db.send(".insert Sql NULL 2.5")
    expect(r.kind == "OK", ".insert of a nullable column", "OK", r.text())
    expect(db.send('SELECT a, b FROM "Sql"').rows == ["| \\N|2.5"], "SQL sees .insert")
    r = db.send(".update Sql %s 1 NULL" % r.detail)
    expect(r.kind == "ERR" and r.category == "constraint", ".update enforces NOT NULL too", "ERR constraint", r.text())
    expect(db.send(".table drop Sql").ok, ".table drop")
    expect(db.send('SELECT a FROM "Sql"').category == "name", "a dropped table is gone for SQL")
    expect(db.send("DROP TABLE \"Items\"").ok, "SQL drop")
    expect(db.send(".table list").status == "OK 0 rows", "and for .table list")


def test_later_features_get_an_answer_and_do_not_stop_the_process(ctx):
    """P.10: ORDER BY, DISTINCT, GROUP BY, aggregates, joins, EXPLAIN, ANALYZE, VACUUM, transactions and cursors belong to
    later chapters. They parse and bind; what they answer now is not tested, except that it is a well-formed response, the
    process lives, and nothing changes."""
    db = ctx.new_db()
    _t(db)
    for sql in LATER:
        r = db.send(sql)
        expect(r.kind in ("OK", "ERR"), "%r: any well-formed answer" % sql, "OK or ERR", r.text())
        if r.kind == "ERR":
            expect(not r.rows, "%r: an error carries no rows" % sql, "no rows", r.text())
    expect(db.send(".ping").status == "OK pong", "still alive")
    r = db.send("SELECT a FROM t WHERE a > 0")
    expect(r.status == "OK 3 rows", "the table is unchanged", "OK 3 rows", r.text())


def test_pipelined_and_crlf_statements(ctx):
    """P.1: a CR before the LF is the terminator; statements sent back to back are answered in order."""
    db = ctx.new_db()
    lines = ["CREATE TABLE p (a INTEGER)", "INSERT INTO p VALUES (1), (2)", "SELECT a FROM p WHERE a = 2", "SELECT nope FROM p", "UPDATE p SET a = a + 1",
             "SELECT a FROM p WHERE a = 3", "DELETE FROM p", "SELECT a FROM p", ".ping"]
    rs = db.send_pipelined(lines)
    got = [r.text() for r in rs]
    want = ["OK", "OK 2", "| 2\nOK 1 rows", None, "OK 2", "| 3\nOK 1 rows", "OK 2", "OK 0 rows", "OK pong"]
    for line, g, w in zip(lines, got, want):
        if w is None:
            expect(g.startswith("ERR name"), "answer of %r" % line, "ERR name", g)
        else:
            expect(g == w, "answer of %r" % line, w, g)
    db.proc.stdin.write(b"SELECT a FROM p\r\n")
    db.proc.stdin.flush()
    r = db.read_response()
    expect(r.status == "OK 0 rows", "CRLF-terminated statement", "OK 0 rows", r.text())


def test_an_error_prints_no_rows_even_after_some_were_found(ctx):
    """P.2 and P.6.4: the answer to a SELECT is complete or it is an error: when row 3 of 1000 fails, the client sees one ERR line."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE r (id INTEGER, d INTEGER)").ok, "create")
    expect(db.send("INSERT INTO r VALUES " + ", ".join("(%d, %d)" % (i, 0 if i == 997 else 1) for i in range(1000))).status == "OK 1000", "load")
    for sql in ("SELECT id, 100 / d FROM r", "SELECT id FROM r WHERE 100 / d > 0"):
        r = db.send(sql)
        expect(r.kind == "ERR" and r.category == "type" and not r.rows, "%r: one ERR line, no rows" % sql, "ERR type", r.status)
    r = db.send("SELECT id, 100 / d FROM r WHERE d <> 0 LIMIT 999")
    expect(r.status == "OK 999 rows", "rows the WHERE rejects are never evaluated", "OK 999 rows", r.status)
    # The scan order is the implementation's (P.6.2): find where the bad row sits in it.
    order = [int(c[0]) for c in db.send("SELECT id FROM r").cells()]
    p = order.index(997)
    r = db.send("SELECT id, 100 / d FROM r LIMIT %d" % p)
    expect(r.status == "OK %d rows" % p, "pipelining: LIMIT %d stops the scan before the bad row (position %d in scan order) is "
           "ever evaluated" % (p, p), "OK %d rows" % p, r.status)
    r = db.send("SELECT id, 100 / d FROM r LIMIT %d" % (p + 1))
    expect(r.kind == "ERR" and r.category == "type" and not r.rows, "LIMIT %d reaches the bad row" % (p + 1), "ERR type", r.status)


def test_deep_and_long_expressions_evaluate(ctx):
    """P.4.9: expressions nested 1,000 levels deep and chains of 2,000 operators are evaluated, not refused."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE one (x INTEGER)").ok, "create")
    expect(db.send("INSERT INTO one VALUES (1)").ok, "load")
    r = db.send("SELECT " + "(" * 1000 + "x" + ")" * 1000 + " FROM one", timeout=30)
    expect(r.rows == ["| 1"], "1,000 nested parentheses", "| 1", r.text()[:100])
    r = db.send("SELECT x" + " + 1" * 2000 + " FROM one", timeout=30)
    expect(r.rows == ["| 2001"], "a chain of 2,000 additions", "| 2001", r.text()[:100])
    r = db.send("SELECT x FROM one WHERE " + "NOT " * 1000 + "x = 1", timeout=30)
    expect(r.rows == ["| 1"], "1,000 NOTs", "| 1", r.text()[:100])
    r = db.send("SELECT x FROM one WHERE x IN (" + ", ".join(str(i) for i in range(5000)) + ")", timeout=30)
    expect(r.rows == ["| 1"], "an IN list of 5,000 elements", "| 1", r.text()[:100])
    r = db.send("SELECT x FROM one WHERE x = 1" + " AND x = 1" * 2000, timeout=30)
    expect(r.rows == ["| 1"], "a chain of 2,000 ANDs", "| 1", r.text()[:100])


def test_like_does_not_backtrack_exponentially(ctx):
    """P.4.7 and Performance 6: a pattern with many % and a text that almost matches is answered in time O(text x pattern), not
    exponential time: 6,000 characters against '%a%a%a%a%a%a%a%a%b'."""
    db = ctx.new_db()
    expect(db.send("CREATE TABLE l (s TEXT)").ok, "create")
    expect(db.send("INSERT INTO l VALUES ('%s')" % ("a" * 6000)).ok, "load")
    pat = "%a" * 8 + "%b"
    r = db.send("SELECT s FROM l WHERE s LIKE '%s'" % pat, timeout=20)
    expect(r.status == "OK 0 rows", "no b in the text", "OK 0 rows", r.status)
    r = db.send("SELECT s FROM l WHERE s LIKE '%s'" % ("%a" * 8 + "%"), timeout=20)
    expect(r.status == "OK 1 rows", "the pattern without the b matches", "OK 1 rows", r.status)
    r = db.send("SELECT s FROM l WHERE s LIKE '%s'" % ("a" * 5999 + "_"), timeout=20)
    expect(r.status == "OK 1 rows", "5,999 letters and one _", "OK 1 rows", r.status)
