"""Chapter 26 (Project P.3.2, P.4.4, P.5.2, P.6.1, P.7.3, P.10.1, P.10.2): what a transaction writes to the log, and a few rules of the row
commands that the scripts do not reach."""
import re

from dbtest.heapmodel import expect
from dbtest.lockmodel import ok

FLAGS = ["--concurrency", "mvcc", "--page-size", "1024"]


def _dump(db):
    """The new `.wal dump` rows as [(lsn, type)] since the last call."""
    r = ok(db, ".wal dump", "OK*")
    out = []
    for row in r.rows:
        m = re.fullmatch(r"\| ([0-9]+)\|([A-Z_]+)\|(\S+)\|([0-9]+)", row)
        expect(m is not None, ".wal dump rows are `| lsn|TYPE|page|size`", "| 7|PAGE|3|60", row)
        out.append((int(m.group(1)), m.group(2)))
    return out


def _lsn(db):
    return int(ok(db, ".wal stats").rows[0].split("=")[1])


def test_units_of_the_log(ctx):
    """P.10.1, P.10.2, P.3.2: a transaction that only reads writes nothing; the first change of a transaction is preceded by its BEGIN, whose
    LSN is its id (`txid` of `.txn status`); each statement of an open transaction ends with STMT; COMMIT ends the transaction; an autocommit
    statement is BEGIN, its records, COMMIT, with no STMT."""
    db = ctx.new_db(FLAGS)
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (1, 1), (2, 2)", "OK 2")
    before = _lsn(db)
    ok(db, "BEGIN")
    ok(db, "SELECT * FROM t", "OK*")
    ok(db, "COMMIT")
    expect(_lsn(db) == before, "a transaction that only read writes no record", before, _lsn(db))
    base = _lsn(db)
    ok(db, "UPDATE t SET v = 5 WHERE id = 99", "OK 0")
    ok(db, "BEGIN")
    ok(db, "INSERT INTO t VALUES (1, 0)", "ERR constraint")
    ok(db, "ROLLBACK")
    expect(_lsn(db) == base, "statements that find nothing or fail before changing write no record, and neither does the ROLLBACK", base, _lsn(db))
    ok(db, "BEGIN")
    ok(db, "UPDATE t SET v = 10 WHERE id = 1", "OK 1")
    ok(db, "INSERT INTO t VALUES (3, 3)", "OK 1")
    txid = int(dict(r[2:].split("=") for r in ok(db, ".txn status").rows)["txid"])
    ok(db, "COMMIT")
    recs = [r for r in _dump(db) if r[0] > base]
    types = [t for _l, t in recs]
    expect(types[0] == "BEGIN" and recs[0][0] == txid, "BEGIN comes first and its LSN is the id of the transaction", (txid, "BEGIN"), recs[0])
    expect(types.count("BEGIN") == 1 and types.count("STMT") == 2 and types[-1] == "COMMIT",
           "one BEGIN, a STMT after each of the two statements, then COMMIT", "BEGIN ... STMT ... STMT COMMIT", types)
    i = types.index("STMT")
    expect(all(t in ("PAGE", "ALLOC", "FPI") for t in types[1:i]) and "COMMIT" not in types[:-1], "only page records between", types[1:i], types)
    mark = recs[-1][0]
    ok(db, "UPDATE t SET v = 11 WHERE id = 1", "OK 1")
    types = [t for l, t in _dump(db) if l > mark]
    expect(types[0] == "BEGIN" and types[-1] == "COMMIT" and "STMT" not in types, "an autocommit statement is BEGIN, its records, COMMIT", "BEGIN ... COMMIT", types)
    mark = _lsn(db)
    ok(db, "BEGIN")
    ok(db, "DELETE FROM t WHERE id = 1", "OK 1")
    ok(db, "ROLLBACK")
    types = [t for l, t in _dump(db) if l > mark]
    expect(types[0] == "BEGIN" and types[-1] == "ABORT" and "CLR" not in types, "a rolled back transaction ends with ABORT; its undo is ordinary changes, not CLRs",
           "BEGIN ... ABORT", types)


def test_every_row_found_gets_a_new_version(ctx):
    """P.5.2: an UPDATE stores a new version for every row it finds, even when no value changes; the old versions are dead."""
    db = ctx.new_db(FLAGS)
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (1, 1), (2, 2), (3, 3)", "OK 3")
    ok(db, "UPDATE t SET v = v", "OK 3")
    st = {r[2:].split("=")[0]: int(r[2:].split("=")[1]) for r in ok(db, ".stats table t").rows if r[2:].split("=")[1].isdigit()}
    expect(st["live_versions"] == 3 and st["dead_versions"] == 3, "3 live and 3 dead versions", (3, 3), st)
    ok(db, "DELETE FROM t WHERE id = 1", "OK 1")
    ok(db, "UPDATE t SET v = 7 WHERE id = 99", "OK 0")
    st = {r[2:].split("=")[0]: int(r[2:].split("=")[1]) for r in ok(db, ".stats table t").rows if r[2:].split("=")[1].isdigit()}
    expect(st["live_versions"] == 2 and st["dead_versions"] == 4, "a delete adds no version; a statement that finds no row changes nothing", (2, 4), st)


def test_lookup_fetches_every_version(ctx):
    """P.4.4: `.lookup` fetches the version of every index entry for the key, visible or not, and prints the visible one."""
    db = ctx.new_db(FLAGS)
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    ok(db, "INSERT INTO t VALUES (5, 0)", "OK 1")
    for _ in range(3):
        ok(db, "UPDATE t SET v = v + 1 WHERE id = 5", "OK 1")
    ok(db, ".stats reset")
    r = ok(db, ".lookup t t_pk 5", "OK 1 rows")
    expect(r.cells()[0][1:] == ["5", "3"], "the visible version", ["5", "3"], r.cells())
    hr = db.stats()["heap_reads"]
    expect(hr == 4, "four entries, four fetches (heap_reads)", 4, hr)
    ok(db, "VACUUM", "OK 3")
    ok(db, ".stats reset")
    ok(db, ".lookup t t_pk 5", "OK 1 rows")
    expect(db.stats()["heap_reads"] == 1, "after VACUUM one", 1, db.stats()["heap_reads"])


def test_update_and_delete_by_rid_need_a_visible_version(ctx):
    """P.7.3: `.delete` and `.update` take the RID of a version the session can see; a RID whose version was replaced is ERR name."""
    db = ctx.new_db(FLAGS)
    ok(db, ".table create t id:INTEGER:pk v:INTEGER")
    r = ok(db, ".insert t 1 10", "OK*")
    rid = r.status.split()[1]
    ok(db, ".update t %s 1 11" % rid)
    r = db.send(".delete t %s" % rid)
    expect(r.kind == "ERR" and r.category == "name", "the replaced version is not visible", "ERR name", r.text())
    r = db.send(".update t %s 1 12" % rid)
    expect(r.kind == "ERR" and r.category == "name", "nor can it be updated", "ERR name", r.text())
    row = ok(db, ".scan t", "OK 1 rows").rows
    expect(row == ["| 1|11"], "the table holds the new version", ["| 1|11"], row)
    cur = ok(db, ".lookup t t_pk 1", "OK 1 rows").cells()[0][0]
    ok(db, ".delete t %s" % cur)
    ok(db, ".scan t", "OK 0 rows")
