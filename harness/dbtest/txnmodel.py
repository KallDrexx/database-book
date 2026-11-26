"""Chapter 24 helpers: `.txn status`, `.fail`, the log records of one transaction, and a model of a random SQL workload with
transactions around it.

What the book guarantees (Chapter 24, Project): a transaction's changes are all present after COMMIT and all absent after ROLLBACK, a
crash, or a graceful exit with it open; a command that fails is reverted, alone, and leaves an open transaction open. The model knows
only that: the rows as of the last COMMIT (or autocommit statement) and the rows as the open transaction sees them.
"""
import re

from .heapmodel import expect, trunc
from .walmodel import Log, Table

STATUS_KEYS = ["active", "txid", "first_lsn", "records", "commits", "rollbacks", "statement_undos", "undo_records"]
PAGE_TYPES = ("PAGE", "ALLOC", "FREE")


def txn_status(db):
    """`.txn status` as a dict (numbers as ints, `active` as a bool), after checking the shape of the reply."""
    r = db.send(".txn status")
    expect(r.status == "OK", ".txn status answers a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=(\S+)", row)
        expect(m is not None, ".txn status rows are `key=value`", "| active=false", trunc(row))
        out[m.group(1)] = m.group(2)
    expect(list(out) == STATUS_KEYS, ".txn status prints exactly these keys, in this order", STATUS_KEYS, list(out))
    expect(out["active"] in ("true", "false"), "active is true or false", "true|false", out["active"])
    out["active"] = out["active"] == "true"
    for k in STATUS_KEYS[1:]:
        expect(re.fullmatch(r"[0-9]+", out[k]) is not None, "%s is a decimal number" % k, "a number", out[k])
        out[k] = int(out[k])
    return out


def ok(db, sql, want="OK", timeout=None):
    r = db.send(sql, timeout=timeout or max(db.timeout, 30.0))
    expect(r.status == want or (want.endswith("*") and r.status.startswith(want[:-1])) or (want.startswith("ERR") and r.status.startswith(want)), "reply to %s" % trunc(sql, 90), want, trunc(r.text()))
    return r


def fail_after(db, n):
    ok(db, ".fail after %d" % n)


def fail_off(db):
    ok(db, ".fail off")


def log_after(db, lsn):
    """The records of the log with LSN > lsn, as [(lsn, type, page, size)]."""
    log = Log(db)
    n = log.stats()["lsn"] - lsn
    if n <= 0:
        return []
    return [r for r in log.dump(n) if r[0] > lsn]


def types_of(recs):
    return [r[1] for r in recs]


def page_records(recs):
    return [r for r in recs if r[1] in PAGE_TYPES]


def wal_lsn(db):
    return Log(db).stats()["lsn"]


class TxTable(Table):
    """walmodel.Table plus transactions. `rows` is what the connection sees; `committed` is what survives a crash right now."""

    def __init__(self):
        super().__init__()
        self.committed = {}
        self.open = False

    def create(self, db):
        super().create(db)

    def begin(self, db):
        ok(db, "BEGIN")
        self.open = True
        self.committed = dict(self.rows)

    def commit(self, db):
        ok(db, "COMMIT")
        self.open = False
        self.committed = dict(self.rows)

    def rollback(self, db):
        ok(db, "ROLLBACK")
        self.open = False
        self.rows = dict(self.committed)

    def autocommit_done(self):
        """Call after an autocommit statement was acknowledged."""
        if not self.open:
            self.committed = dict(self.rows)

    def lose_open_transaction(self):
        self.open = False
        self.rows = dict(self.committed)
