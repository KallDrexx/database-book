"""Chapter 25 helpers: `.locks` parsing, and a driver for N interleaved sessions checked against a serial model.

What the book guarantees (Chapter 25, Project): under strict two-phase locking the transactions that commit behave as if they ran one
after the other in the order their COMMITs were acknowledged. The model therefore replays the committed transactions in that order
on a plain dictionary, and every answer a committed transaction got (rows, affected counts, constraint errors) must equal the
model's answer at that point. Transactions that rolled back or were chosen as deadlock victims leave no trace and are not checked.
"""
import re

from . import driver, protocol
from .heapmodel import expect, trunc

LOCK_ROW = re.compile(r"^\| ([0-9]+) (\S+) (IS|IX|S|SIX|X) (granted|waiting)$")


def ok(db, sql, want="OK", timeout=None):
    r = db.send(sql, timeout=timeout or max(db.timeout, 30.0))
    expect(r.status == want or (want.endswith("*") and r.status.startswith(want[:-1]))
           or (want.startswith("ERR") and r.status.startswith(want)), "reply to %s" % trunc(sql, 90), want, trunc(r.text()))
    return r


def locks(db):
    """`.locks` as a set of (session, resource, mode, state); a row resource is normalized to `row:<table>:*`."""
    r = db.send(".locks")
    expect(r.status == "OK", ".locks answers a bare OK", "OK", trunc(r.text()))
    out = []
    raw = set()
    for row in r.rows:
        m = LOCK_ROW.match(row)
        expect(m is not None, ".locks rows are `| <session> <resource> <mode> <granted|waiting>`", "| 1 table:t IS granted", trunc(row))
        res = m.group(2)
        expect((m.group(1), res, m.group(4)) not in raw, ".locks lists each lock once (one lock per session and resource)", "no duplicates", trunc(row))
        raw.add((m.group(1), res, m.group(4)))
        expect(re.fullmatch(r"catalog|writer|table:[^:\s]+|row:[^:\s]+:[0-9]+:[0-9]+", res) is not None,
               "resource names are catalog, writer, table:<t> or row:<t>:<page>:<slot>", res, res)
        if res.startswith("row:"):
            res = "row:" + res.split(":")[1] + ":*"
        out.append((int(m.group(1)), res, m.group(3), m.group(4)))
    return sorted(out)


def mine(db, session):
    return {(res, mode) for s, res, mode, st in locks(db) if s == session and st == "granted"}


# ---------------------------------------------------------------------------------------------------------------------------
# the serial model

class Model:
    """acct(id INTEGER PRIMARY KEY, v INTEGER, g INTEGER) as a dictionary id -> (v, g)."""

    def __init__(self, rows=None):
        self.rows = dict(rows or {})

    def apply(self, op):
        """Returns ("rows", [[...]]) or ("ok", detail) or ("err", category)."""
        kind = op[0]
        r = self.rows
        if kind == "get":
            return ("rows", [[str(r[op[1]][0])]] if op[1] in r else [])
        if kind == "sum":
            vs = [v for v, g in r.values() if g == op[1]]
            return ("rows", [[str(sum(vs)) if vs else None, str(len(vs))]])
        if kind == "total":
            return ("rows", [[str(sum(v for v, g in r.values())) if r else None, str(len(r))]])
        if kind == "add":
            if op[1] in r:
                v, g = r[op[1]]
                r[op[1]] = (v + op[2], g)
                return ("ok", "1")
            return ("ok", "0")
        if kind == "addg":
            n = 0
            for k, (v, g) in list(r.items()):
                if g == op[1]:
                    r[k] = (v + op[2], g)
                    n += 1
            return ("ok", str(n))
        if kind == "ins":
            if op[1] in r:
                return ("err", "constraint")
            r[op[1]] = (op[2], op[3])
            return ("ok", "1")
        if kind == "del":
            return ("ok", "1") if r.pop(op[1], None) is not None else ("ok", "0")
        if kind == "delg":
            ks = [k for k, (v, g) in r.items() if g == op[1]]
            for k in ks:
                del r[k]
            return ("ok", str(len(ks)))
        raise ValueError(op)


def sql_of(op):
    k = op[0]
    return {
        "get": lambda: "SELECT v FROM acct WHERE id = %d" % op[1],
        "sum": lambda: "SELECT SUM(v), COUNT(*) FROM acct WHERE g = %d" % op[1],
        "total": lambda: "SELECT SUM(v), COUNT(*) FROM acct",
        "add": lambda: "UPDATE acct SET v = v + %d WHERE id = %d" % (op[2], op[1]),
        "addg": lambda: "UPDATE acct SET v = v + %d WHERE g = %d" % (op[2], op[1]),
        "ins": lambda: "INSERT INTO acct VALUES (%d, %d, %d)" % (op[1], op[2], op[3]),
        "del": lambda: "DELETE FROM acct WHERE id = %d" % op[1],
        "delg": lambda: "DELETE FROM acct WHERE g = %d" % op[1],
    }[k]()


def random_op(rng, keys, groups):
    p = rng.random()
    k = rng.randrange(1, keys + 1)
    g = rng.randrange(groups)
    if p < 0.18:
        return ("get", k)
    if p < 0.26:
        return ("sum", g)
    if p < 0.30:
        return ("total",)
    if p < 0.50:
        return ("add", k, rng.randrange(-5, 6))
    if p < 0.56:
        return ("addg", g, rng.randrange(1, 4))
    if p < 0.78:
        return ("ins", k, rng.randrange(100), rng.randrange(groups))
    if p < 0.90:
        return ("del", k)
    return ("delg", g)


class Txn:
    def __init__(self, ops, explicit, ending):
        self.ops, self.explicit, self.ending = ops, explicit, ending    # ending: "commit" | "rollback" (explicit only)
        self.results = []        # one per op, as observed: ("rows", rows) | ("ok", detail) | ("err", category)
        self.committed = None    # position in the global order of acknowledged commits
        self.dead = False        # deadlock victim


class Session:
    def __init__(self, n, txns):
        self.n, self.txns = n, list(txns)
        self.cur = None          # the Txn in progress
        self.pos = 0             # next op index; len(ops) means "send the end"; -1 means "send BEGIN"
        self.waiting = None      # the command line that got WAIT


def _result(rows, status):
    kind, cat, detail = protocol.parse_status(status)
    if kind == "OK":
        return ("rows", [protocol.parse_row(r) for r in rows]) if rows or detail.endswith("rows") else ("ok", detail)
    return ("err", cat)


def run_interleaved(db, rng, nsessions, ntxns, keys=12, groups=3, max_ops=4, grace=0.08):
    """Drive `nsessions` sessions with `ntxns` random transactions each, interleaved at random, one command at a time. Returns
    (committed Txns in acknowledgement order, all Txns)."""
    sessions = []
    all_txns = []
    for n in range(1, nsessions + 1):
        ts = []
        for _ in range(ntxns):
            explicit = rng.random() < 0.7
            ops = [random_op(rng, keys, groups) for _ in range(rng.randrange(1, max_ops + 1) if explicit else 1)]
            ts.append(Txn(ops, explicit, "commit" if rng.random() < 0.8 else "rollback"))
        sessions.append(Session(n, ts))
        all_txns += ts
    order = []
    old_grace = driver.WAIT_GRACE
    driver.WAIT_GRACE = grace
    try:
        cur_session = [None]

        def switch(s):
            if cur_session[0] != s.n:
                ok(db, ".session %d" % s.n)
                cur_session[0] = s.n

        def deliver(resp, sender):
            """Process the answer to a command of `sender` and the deferred answers that came with it."""
            if resp.status != "WAIT":
                finish(sender, resp.rows, resp.status)
            else:
                sender.waiting = True
            deliver_late(resp)

        def deliver_late(resp):
            by_session = {}
            for n, text in resp.async_lines:
                by_session.setdefault(n, []).append(text)
            for n, lines in by_session.items():
                st = [t for t in lines if protocol.is_status(t)]
                if st:
                    finish(sessions[n - 1], [t for t in lines if protocol.is_row(t)], st[-1])

        def finish(s, rows, status):
            """The statement `s` was running has an answer."""
            s.waiting = None
            t = s.cur
            if s.pos == -1:                            # BEGIN
                expect(status == "OK", "BEGIN", "OK", status)
                s.pos = 0
                return
            if s.pos == len(t.ops):                    # COMMIT or ROLLBACK
                expect(status == "OK", "%s answered %s" % (t.ending.upper(), status), "OK", status)
                if t.ending == "commit":
                    t.committed = len(order)
                    order.append(t)
                s.cur = None
                return
            res = _result(rows, status)
            if res[0] == "err" and res[1] == "deadlock":
                t.dead = True
                s.cur = None                           # the transaction is gone; so are its remaining statements
                return
            t.results.append(res)
            s.pos += 1
            if not t.explicit:                         # an autocommit statement is its own transaction
                if res[0] != "err" or res[1] != "deadlock":
                    t.committed = len(order)
                    order.append(t)
                s.cur = None

        def next_command(s):
            if s.cur is None:
                if not s.txns:
                    return None
                s.cur = s.txns.pop(0)
                s.pos = -1 if s.cur.explicit else 0
            t = s.cur
            if s.pos == -1:
                return "BEGIN"
            if s.pos < len(t.ops):
                return sql_of(t.ops[s.pos])
            return "COMMIT" if t.ending == "commit" else "ROLLBACK"

        for _step in range(100000):
            ready = [s for s in sessions if not s.waiting and (s.cur is not None or s.txns)]
            if not ready:
                if any(s.waiting for s in sessions):
                    late = driver.Response()           # output that is still on its way?
                    driver.WAIT_GRACE = 1.0
                    db._drain_async(late)
                    driver.WAIT_GRACE = grace
                    if late.async_lines:
                        deliver_late(late)
                        continue
                    raise AssertionError("every session with work left is waiting: a lock wait that nothing will end (a missed deadlock?)")
                break
            s = rng.choice(ready)
            line = next_command(s)
            switch(s)
            resp = db.send(line, timeout=max(db.timeout, 30.0))
            if resp.kind == "ERR" and resp.category == "txn" and "busy" in resp.detail:
                raise AssertionError("a session the harness thinks is idle was answered 'session busy'")
            deliver(resp, s)
        else:
            raise AssertionError("the workload did not finish")
    finally:
        driver.WAIT_GRACE = old_grace
    return order, all_txns


def check_serial(order, initial, final_rows):
    """Replay the committed transactions in commit order; compare every answer and the final table."""
    m = Model(initial)
    for i, t in enumerate(order):
        for j, op in enumerate(t.ops[:len(t.results)]):
            want = m.apply(op)
            got = t.results[j]
            expect(want == got or (want[0] == "rows" and got[0] == "rows" and want[1] == got[1]),
                   "transaction #%d in commit order, statement %d (%s) answered as in a serial run" % (i, j, sql_of(op)),
                   want, got)
    rows = {int(r[0]): (int(r[1]), int(r[2])) for r in final_rows}
    expect(rows == m.rows, "the final table equals the serial replay of the committed transactions", sorted(m.rows.items()), sorted(rows.items()))
