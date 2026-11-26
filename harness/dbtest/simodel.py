"""Chapter 26 helpers: a model of snapshot isolation over the table acct(id INTEGER PRIMARY KEY, v INTEGER, g INTEGER), and a driver that
runs random transactions of several sessions against a database started with `--concurrency mvcc`, checking every answer.

The model restates the rules of Chapter 26 (Project P.3 to P.6) with explicit versions:

* a transaction gets an id at its first change; its snapshot is the set of transactions that had committed when it began (an autocommit
  statement takes a new snapshot at its start);
* a version is visible if its creator is the reader or is in the snapshot, and its deleter is neither the reader nor in the snapshot;
* UPDATE and DELETE find rows in the snapshot; if any row found carries a deleter, the statement fails with `conflict` and changes
  nothing; otherwise it sets the deleter (and an UPDATE adds a new version);
* INSERT looks at every stored version of its key: a version that the reader deleted, or whose deleter has ended and which the reader's
  snapshot does not show, is ignored; a version whose creator or deleter is another open transaction is a `conflict`; a version that is
  live (and created by the reader or by an ended transaction) is a `constraint` error;
* ROLLBACK removes the versions the transaction created and clears the deleter it set; a crash is a rollback of every open transaction.
"""
from . import lockmodel
from .heapmodel import expect, trunc
from .lockmodel import ok, random_op, sql_of


class V:
    __slots__ = ("xmin", "xmax", "v", "g")

    def __init__(self, xmin, v, g):
        self.xmin, self.xmax, self.v, self.g = xmin, None, v, g


class T:
    def __init__(self, snap, explicit):
        self.xid, self.snap, self.explicit = None, snap, explicit


class SI:
    def __init__(self, initial):
        self.versions = {k: [V(0, v, g)] for k, (v, g) in initial.items()}
        self.committed = {0}
        self.next = 1
        self.open = {}              # session -> T of an explicit transaction

    # -- visibility ---------------------------------------------------------------------------------------
    @staticmethod
    def vis(ver, t):
        if not (ver.xmin == t.xid and t.xid is not None or ver.xmin in t.snap):
            return False
        if ver.xmax is None:
            return True
        return not ((ver.xmax == t.xid and t.xid is not None) or ver.xmax in t.snap)

    def others(self, t):
        return {o.xid for o in self.open.values() if o.xid is not None and o is not t}

    def seen(self, t):
        out = []
        for k, vs in self.versions.items():
            for ver in vs:
                if self.vis(ver, t):
                    out.append((k, ver))
        return out

    def xid_of(self, t):
        if t.xid is None:
            t.xid = self.next
            self.next += 1
        return t.xid

    # -- statements ------------------------------------------------------------------------------------------
    def run(self, t, op):
        """The answer of one statement of transaction `t`: ("rows", rows) | ("ok", n) | ("err", category)."""
        kind = op[0]
        seen = self.seen(t)
        if kind == "get":
            rows = [[str(ver.v)] for k, ver in seen if k == op[1]]
            expect(len(rows) <= 1, "the model sees one version of a key", 1, len(rows))
            return ("rows", rows)
        if kind in ("sum", "total"):
            vs = [ver.v for _k, ver in seen if kind == "total" or ver.g == op[1]]
            return ("rows", [[str(sum(vs)) if vs else None, str(len(vs))]])
        if kind in ("add", "addg", "del", "delg"):
            if kind in ("add", "del"):
                found = [(k, ver) for k, ver in seen if k == op[1]]
            else:
                found = [(k, ver) for k, ver in seen if ver.g == op[1]]
            if any(ver.xmax is not None for _k, ver in found):
                return ("err", "conflict")
            if found:
                xid = self.xid_of(t)
                for k, ver in found:
                    ver.xmax = xid
                    if kind in ("add", "addg"):
                        self.versions[k].append(V(xid, ver.v + op[2], ver.g))
            return ("ok", str(len(found)))
        if kind == "ins":
            k = op[1]
            others = self.others(t)
            for ver in self.versions.get(k, []):
                if ver.xmax is not None:
                    if ver.xmax == t.xid and t.xid is not None:
                        continue
                    if ver.xmax in others:
                        return ("err", "conflict")
                    if self.vis(ver, t):
                        return ("err", "conflict")
                    continue
                if ver.xmin == t.xid and t.xid is not None:
                    return ("err", "constraint")
                if ver.xmin in others:
                    return ("err", "conflict")
                return ("err", "constraint")
            xid = self.xid_of(t)
            self.versions.setdefault(k, []).append(V(xid, op[2], op[3]))
            return ("ok", "1")
        raise ValueError(op)

    # -- transactions ----------------------------------------------------------------------------------------
    def begin(self, s):
        self.open[s] = T(frozenset(self.committed), True)

    def statement(self, s, op):
        t = self.open.get(s)
        if t is not None:
            return self.run(t, op)
        t = T(frozenset(self.committed), False)
        res = self.run(t, op)
        if res[0] == "err" or t.xid is None:
            return res
        self.committed.add(t.xid)
        return res

    def commit(self, s):
        t = self.open.pop(s)
        if t.xid is not None:
            self.committed.add(t.xid)

    def rollback(self, s):
        self.end_aborted(self.open.pop(s))

    def end_aborted(self, t):
        if t.xid is None:
            return
        for k in list(self.versions):
            vs = [ver for ver in self.versions[k] if ver.xmin != t.xid]
            for ver in vs:
                if ver.xmax == t.xid:
                    ver.xmax = None
            if vs:
                self.versions[k] = vs
            else:
                del self.versions[k]

    def crash(self):
        for t in list(self.open.values()):
            self.end_aborted(t)
        self.open.clear()

    # -- what a table that nobody is changing holds ---------------------------------------------------------------
    def table(self):
        return {k: (ver.v, ver.g) for k, vs in self.versions.items() for ver in vs if ver.xmax is None}

    def counts(self):
        live = sum(1 for vs in self.versions.values() for ver in vs if ver.xmax is None)
        dead = sum(1 for vs in self.versions.values() for ver in vs if ver.xmax is not None)
        return live, dead


class Session:
    def __init__(self, n, plan):
        self.n, self.plan = n, list(plan)       # plan: list of (ops, ending) with ending "commit" | "rollback" | None (autocommit)
        self.cmds = []                            # commands of the transaction in progress: (sql, op | marker)


def plan_for(rng, ntxn, keys, groups=3, max_ops=4):
    out = []
    for _ in range(ntxn):
        if rng.random() < 0.7:
            ops = [random_op(rng, keys, groups) for _ in range(rng.randrange(1, max_ops + 1))]
            out.append((ops, "commit" if rng.random() < 0.8 else "rollback"))
        else:
            out.append(([random_op(rng, keys, groups)], None))
    return out


def run_random(db, model, rng, nsessions, ntxn, keys, stop_after=None, groups=3):
    """Interleave random transactions of `nsessions` sessions one command at a time, comparing every answer with the model. With
    `stop_after`, stop after that many commands (some transactions are then still open). Returns the number of commands sent."""
    sessions = [Session(n, plan_for(rng, ntxn, keys, groups)) for n in range(1, nsessions + 1)]
    current = [None]
    sent = 0

    def refill(s):
        if s.cmds or not s.plan:
            return
        ops, ending = s.plan.pop(0)
        if ending is not None:
            s.cmds.append(("BEGIN", "begin"))
        for op in ops:
            s.cmds.append((sql_of(op), op))
        if ending is not None:
            s.cmds.append((ending.upper(), ending))

    while True:
        for s in sessions:
            refill(s)
        ready = [s for s in sessions if s.cmds]
        if not ready or (stop_after is not None and sent >= stop_after):
            break
        s = rng.choice(ready)
        sql, op = s.cmds.pop(0)
        if current[0] != s.n:
            ok(db, ".session %d" % s.n)
            current[0] = s.n
        r = db.send(sql, timeout=max(db.timeout, 30.0))
        sent += 1
        expect(r.status != "WAIT", "with --concurrency mvcc nothing waits", "no WAIT", trunc(r.text()))
        if op == "begin":
            model.begin(s.n)
            want = ("ok-plain",)
            expect(r.status == "OK", "BEGIN", "OK", r.status)
        elif op == "commit":
            model.commit(s.n)
            expect(r.status == "OK", "COMMIT", "OK", r.status)
        elif op == "rollback":
            model.rollback(s.n)
            expect(r.status == "OK", "ROLLBACK", "OK", r.status)
        else:
            want = model.statement(s.n, op)
            got = lockmodel._result(r.rows, r.status)
            expect(want == got, "answer of session %d to %s (model: snapshot isolation)" % (s.n, sql), want, got)
    return sent


def check_table(db, model, what):
    """The table and its version counts equal the model's (no transaction may be open)."""
    r = ok(db, "SELECT id, v, g FROM acct ORDER BY id", "OK*")
    rows = {int(c[0]): (int(c[1]), int(c[2])) for c in r.cells()}
    want = model.table()
    expect(rows == want, "%s: the table equals the model" % what, sorted(want.items()), sorted(rows.items()))
    live, dead = model.counts()
    st = {c[0].partition("=")[0]: int(c[0].partition("=")[2]) for c in ok(db, ".stats table acct").cells() if c[0].partition("=")[2].isdigit()}
    expect(st.get("live_versions") == live and st.get("dead_versions") == dead, "%s: live and dead versions equal the model's" % what,
           (live, dead), (st.get("live_versions"), st.get("dead_versions")))
    return dead
