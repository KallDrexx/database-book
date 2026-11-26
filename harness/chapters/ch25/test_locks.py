"""Chapter 25 (Project P.3, P.4, P.8, P.9, P.10.1): which locks a statement takes, in `.locks`; the counters in `.stats`; escalation."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import locks, mine, ok


def _setup(db, n=3):
    ok(db, "CREATE TABLE acct (id INTEGER PRIMARY KEY, bal INTEGER)")
    ok(db, "INSERT INTO acct VALUES " + ", ".join("(%d, %d)" % (i, i * 100) for i in range(1, n + 1)), "OK %d" % n)


def test_autocommit_holds_nothing_afterwards(ctx):
    """P.3.5: locks last to the end of the transaction; an autocommit statement is one."""
    db = ctx.new_db()
    _setup(db)
    for sql in ("SELECT bal FROM acct WHERE id = 1", "SELECT SUM(bal) FROM acct", "UPDATE acct SET bal = 5 WHERE id = 1",
                "DELETE FROM acct WHERE bal > 1000", "INSERT INTO acct VALUES (9, 9)", "CREATE TABLE z (a INTEGER)"):
        ok(db, sql, "OK*")
        expect(locks(db) == [], "no lock is held after the autocommit statement %s" % sql, [], locks(db))


def test_locks_of_each_statement(ctx):
    """P.4: the table of statements and locks, one transaction each."""
    db = ctx.new_db()
    _setup(db)
    cases = [
        ("SELECT bal FROM acct WHERE id = 1", {("catalog", "IS"), ("table:acct", "IS"), ("row:acct:*", "S")}),
        ("SELECT bal FROM acct WHERE id = 99", {("catalog", "IS"), ("table:acct", "S")}),
        ("SELECT SUM(bal) FROM acct", {("catalog", "IS"), ("table:acct", "S")}),
        ("SELECT bal FROM acct WHERE id BETWEEN 1 AND 2", {("catalog", "IS"), ("table:acct", "S")}),
        ("SELECT bal FROM acct WHERE bal = 100", {("catalog", "IS"), ("table:acct", "S")}),
        ("UPDATE acct SET bal = bal + 1 WHERE id = 2",
         {("catalog", "IS"), ("table:acct", "IX"), ("row:acct:*", "X"), ("writer", "X")}),
        ("UPDATE acct SET bal = bal + 1 WHERE bal > 0",
         {("catalog", "IS"), ("table:acct", "SIX"), ("row:acct:*", "X"), ("writer", "X")}),
        ("DELETE FROM acct WHERE id = 3",
         {("catalog", "IS"), ("table:acct", "IX"), ("row:acct:*", "X"), ("writer", "X")}),
        ("DELETE FROM acct WHERE bal < 0", {("catalog", "IS"), ("table:acct", "SIX")}),
        ("INSERT INTO acct VALUES (10, 1)", {("catalog", "IS"), ("table:acct", "IX"), ("row:acct:*", "X"), ("writer", "X")}),
        ("CREATE TABLE z (a INTEGER)", {("catalog", "X"), ("writer", "X")}),
        ("CREATE INDEX acct_bal ON acct (bal)", {("catalog", "X"), ("writer", "X")}),
        ("EXPLAIN SELECT bal FROM acct WHERE id = 1", set()),
    ]
    for sql, want in cases:
        ok(db, "BEGIN")
        ok(db, sql, "OK*")
        got = mine(db, 1)
        expect(got == want, "the locks after %s" % sql, sorted(want), sorted(got))
        ok(db, "ROLLBACK")
        expect(locks(db) == [], "ROLLBACK releases every lock", [], locks(db))
    # the second statement of a transaction adds to the first; a lock is upgraded, not repeated
    ok(db, "BEGIN")
    ok(db, "SELECT bal FROM acct WHERE id = 1", "OK*")
    ok(db, "SELECT SUM(bal) FROM acct", "OK*")
    got = mine(db, 1)
    expect(got == {("catalog", "IS"), ("table:acct", "S"), ("row:acct:*", "S")}, "IS upgraded to S, the row lock kept", "IS,S,row S", sorted(got))
    ok(db, "UPDATE acct SET bal = 1 WHERE id = 1", "OK*")
    got = mine(db, 1)
    expect(got == {("catalog", "IS"), ("table:acct", "SIX"), ("row:acct:*", "X"), ("writer", "X")}, "S plus IX is SIX; S on a row upgraded to X",
           "IS,SIX,row X,writer", sorted(got))
    ok(db, "COMMIT")
    # a failed uniqueness check read the row it collided with
    ok(db, "BEGIN")
    ok(db, "INSERT INTO acct VALUES (1, 5)", "ERR constraint*")
    got = mine(db, 1)
    expect(("row:acct:*", "S") in got and ("table:acct", "IX") in got, "a duplicate key leaves S on the colliding row", "row S, table IX", sorted(got))
    ok(db, "COMMIT")


def test_waiting_locks_are_listed(ctx):
    """P.5 and P.9: a request that waits is listed as `waiting` with the mode it asks for; the waiter keeps what it has."""
    db = ctx.new_db()
    _setup(db)
    ok(db, "BEGIN")
    ok(db, "SELECT SUM(bal) FROM acct", "OK*")
    ok(db, ".session 2")
    r = db.send("UPDATE acct SET bal = 0 WHERE id = 1")
    expect(r.status == "WAIT", "the writer waits for the scan", "WAIT", r.status)
    ok(db, ".session 3")                                  # a waiting session answers nothing but .session
    ls = locks(db)
    expect((2, "table:acct", "IX", "waiting") in ls, "session 2 waits for IX on the table", "(2, table:acct, IX, waiting)", ls)
    expect((2, "catalog", "IS", "granted") in ls and (1, "table:acct", "S", "granted") in ls, "the rest is granted", ls, ls)
    expect(not any(l[0] == 2 and l[3] == "granted" and l[1].startswith("row") for l in ls), "no row lock yet", ls, ls)
    ok(db, ".session 1")
    r = db.send("COMMIT")
    expect(r.status == "OK" and r.async_for(2)[-1] == "OK 1", "COMMIT frees the writer, whose answer follows", "OK + [s2] OK 1", r.text())
    expect(locks(db) == [], "all released", [], locks(db))


def test_lock_counters(ctx):
    """P.9 and Performance 1: `lock_grants` counts locks taken or upgraded; a scan of any size takes two, a point lookup three; `lock_waits`
    and `deadlocks` count requests that waited and victims chosen."""
    db = ctx.new_db()
    ok(db, "CREATE TABLE big (id INTEGER PRIMARY KEY, v INTEGER)")
    for lo in range(0, 3000, 500):
        ok(db, "INSERT INTO big VALUES " + ", ".join("(%d, %d)" % (i, i) for i in range(lo, lo + 500)), "OK 500")
    st = db.stats()
    for k in ("lock_grants", "lock_waits", "deadlocks"):
        expect(k in st, ".stats has %s" % k, k, sorted(st))
    ok(db, ".stats reset")
    st = db.stats()
    expect((st["lock_grants"], st["lock_waits"], st["deadlocks"]) == (0, 0, 0), ".stats reset zeroes the lock counters", (0, 0, 0), st)
    ok(db, "SELECT SUM(v) FROM big", "OK 1 rows")
    expect(db.stats()["lock_grants"] == 2, "a scan of 3000 rows takes 2 locks (catalog IS, table S)", 2, db.stats()["lock_grants"])
    ok(db, ".stats reset")
    ok(db, "SELECT v FROM big WHERE id = 7", "OK 1 rows")
    expect(db.stats()["lock_grants"] == 3, "a point lookup takes 3 locks", 3, db.stats()["lock_grants"])
    ok(db, ".stats reset")
    ok(db, "UPDATE big SET v = v + 1 WHERE id = 7", "OK 1")
    expect(db.stats()["lock_grants"] == 4, "a point update takes 4 locks (catalog, table, row, writer)", 4, db.stats()["lock_grants"])
    ok(db, ".stats reset")
    ok(db, "UPDATE big SET v = v + 1 WHERE id < 20", "OK 20")
    expect(db.stats()["lock_grants"] == 3 + 20, "a scan update of 20 rows: 3 + one X per row", 23, db.stats()["lock_grants"])
    # waits and deadlocks
    ok(db, ".stats reset")
    ok(db, "BEGIN")
    ok(db, "SELECT v FROM big WHERE id = 1", "OK 1 rows")
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "SELECT v FROM big WHERE id = 1", "OK 1 rows")
    ok(db, ".session 1")
    expect(db.send("UPDATE big SET v = 0 WHERE id = 1").status == "WAIT", "session 1 waits", "WAIT", "")
    ok(db, ".session 2")
    r = db.send("UPDATE big SET v = 1 WHERE id = 1")
    expect(r.status.startswith("ERR deadlock"), "session 2 is the victim", "ERR deadlock", r.status)
    st = db.stats()
    expect(st["lock_waits"] == 2 and st["deadlocks"] == 1, "two requests waited, one deadlock", (2, 1), (st["lock_waits"], st["deadlocks"]))


def test_escalation(ctx):
    """P.8: when a transaction would hold more than N row X locks on a table it takes X on the table instead (N from --lock-escalation,
    default 1000, 0 = never)."""
    db = ctx.new_db(["--lock-escalation", "5"])
    _setup(db, 4)
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET bal = bal + 1 WHERE bal > 0", "OK 4")
    got = mine(db, 1)
    expect(("table:acct", "SIX") in got and sum(1 for r, m in got if r.startswith("row")) >= 1, "4 rows: row locks and SIX", got, got)
    n_rows = len([1 for s, r, m, st in locks(db) if r.startswith("row:")])
    expect(n_rows == 4, "four row locks", 4, n_rows)
    ok(db, "UPDATE acct SET bal = bal + 1 WHERE bal > 0", "OK 4")      # 4 held + 4 needed > 5
    got = mine(db, 1)
    expect(("table:acct", "X") in got, "4 + 4 > 5: the table is locked X", sorted(got), sorted(got))
    ok(db, "ROLLBACK")
    # an insert of more rows than the threshold never takes row locks
    ok(db, "BEGIN")
    ok(db, "INSERT INTO acct VALUES (10, 1), (11, 1), (12, 1), (13, 1), (14, 1), (15, 1)", "OK 6")
    got = mine(db, 1)
    expect(got == {("catalog", "IS"), ("table:acct", "X"), ("writer", "X")}, "6 rows > 5: X on the table, no row locks", sorted(got), sorted(got))
    ok(db, "ROLLBACK")
    # the default threshold is 1000, and 0 turns escalation off
    for flags, expect_table_x in (([], True), (["--lock-escalation", "0"], False)):
        d2 = ctx.new_db(flags)
        ok(d2, "CREATE TABLE b (id INTEGER PRIMARY KEY)")
        ok(d2, "BEGIN")
        ok(d2, "INSERT INTO b VALUES " + ", ".join("(%d)" % i for i in range(1200)), "OK 1200")
        ls = [l for l in locks(d2) if l[0] == 1]
        if expect_table_x:
            expect(len(ls) == 3 and (1, "table:b", "X", "granted") in ls, "1200 rows > 1000: three locks", 3, len(ls))
        else:
            expect(len(ls) == 1203, "no escalation: 1200 row locks and 3 more", 1203, len(ls))
        ok(d2, "ROLLBACK")
    for bad in ("x", "-1"):
        d3 = ctx.new_db(["--lock-escalation", bad], start=False)
        try:
            d3.start()
            started = True
        except Exception:
            started = False
        expect(not started, "--lock-escalation %s is refused at startup" % bad, "refused", "started")


def _txn_status(db):
    r = db.send(".txn status")
    expect(r.status == "OK", ".txn status answers OK", "OK", r.text())
    return dict(row[2:].split("=", 1) for row in r.rows)


def test_locks_takes_no_argument(ctx):
    """P.9.1: `.locks` with an argument is a syntax error."""
    db = ctx.new_db()
    r = db.send(".locks all")
    expect(r.kind == "ERR" and r.category == "syntax", ".locks all is ERR syntax", "ERR syntax", r.text())


def test_txn_status_per_session(ctx):
    """P.10.1 and P.6.4: `.txn status` answers for the current session; the counters are the process's; a victim counts as a rollback."""
    db = ctx.new_db()
    _setup(db)
    ok(db, "BEGIN")
    ok(db, "UPDATE acct SET bal = 1 WHERE id = 1", "OK 1")
    s1 = _txn_status(db)
    expect(s1["active"] == "true" and int(s1["records"]) > 0, "session 1's own transaction is active with records", "active, records > 0", s1)
    ok(db, ".session 2")
    s2 = _txn_status(db)
    expect(s2["active"] == "false" and s2["records"] == "0" and s2["first_lsn"] == "0", "session 2 has no transaction", "inactive", s2)
    expect(s2["commits"] == s1["commits"] and s2["rollbacks"] == s1["rollbacks"], "the counters are shared", s1, s2)
    ok(db, "BEGIN")
    ok(db, "SELECT bal FROM acct WHERE id = 2", "OK 1 rows")
    s2 = _txn_status(db)
    expect(s2["active"] == "true" and s2["records"] == "0" and s2["txid"] != s1["txid"], "a read-only transaction of its own, another id",
           "active, records=0, new txid", s2)
    before = int(s2["rollbacks"])
    ok(db, ".session 1")
    expect(db.send("UPDATE acct SET bal = 2 WHERE id = 2").status == "WAIT", "session 1 waits for session 2's S", "WAIT", "")
    ok(db, ".session 2")
    r = db.send("UPDATE acct SET bal = 3 WHERE id = 1")
    expect(r.kind == "ERR" and r.category == "deadlock", "session 2 closes the cycle", "ERR deadlock", r.text())
    s2 = _txn_status(db)
    expect(s2["active"] == "false" and int(s2["rollbacks"]) == before + 1, "the victim's transaction is gone and counted as a rollback",
           "inactive, rollbacks=%d" % (before + 1), s2)
    ok(db, ".session 1")
    ok(db, "COMMIT")
    expect(int(_txn_status(db)["commits"]) >= 1 and _txn_status(db)["active"] == "false", "session 1 committed", "inactive", _txn_status(db))
