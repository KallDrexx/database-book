"""Chapter 25: the lock manager.

Resources:  ("catalog",)  ("writer",)  ("table", name)  ("row", table, page, slot)
Modes:      IS IX S SIX X, with the usual compatibility matrix and least-upper-bound table for upgrades.

A request is granted at once if it is compatible with every other holder and nobody is queued ahead of it (an upgrade by a
holder skips the queue). Otherwise it is queued, a waits-for search starts at the requester, and the requester either waits
(`Wait`) or is the victim of a deadlock (`Deadlock`). Locks are held until `release_all` (strict two-phase locking); releasing
promotes the queues in FIFO order and lists the sessions whose waiting request was granted in `woken`.
"""

IS, IX, S, SIX, X = "IS", "IX", "S", "SIX", "X"

_Y, _N = True, False
COMPAT = {
    IS: {IS: _Y, IX: _Y, S: _Y, SIX: _Y, X: _N},
    IX: {IS: _Y, IX: _Y, S: _N, SIX: _N, X: _N},
    S: {IS: _Y, IX: _N, S: _Y, SIX: _N, X: _N},
    SIX: {IS: _Y, IX: _N, S: _N, SIX: _N, X: _N},
    X: {IS: _N, IX: _N, S: _N, SIX: _N, X: _N},
}
# the weakest mode that covers both
_COVERS = {IS: {IS}, IX: {IS, IX}, S: {IS, S}, SIX: {IS, IX, S, SIX}, X: {IS, IX, S, SIX, X}}
_ORDER = [IS, IX, S, SIX, X]


def lub(a, b):
    for m in _ORDER:
        if a in _COVERS[m] and b in _COVERS[m]:
            return m
    raise ValueError((a, b))


CATALOG = ("catalog",)
WRITER = ("writer",)


def table_res(name):
    return ("table", name)


def row_res(table, rid):
    return ("row", table, rid[0], rid[1])


def res_name(res):
    if res[0] in ("catalog", "writer"):
        return res[0]
    if res[0] == "table":
        return "table:%s" % res[1]
    return "row:%s:%d:%d" % (res[1], res[2], res[3])


class Wait(Exception):
    """The statement must wait; its request is queued. Nothing has been changed yet."""


class Deadlock(Exception):
    category = "deadlock"

    def __init__(self, message="deadlock detected: this transaction was chosen as the victim and rolled back"):
        super().__init__(message)
        self.message = message


class LockManager:
    def __init__(self, escalation=1000):
        self.escalation = escalation
        self.off = False      # chapter 26: with mvcc nothing is locked
        self.holders = {}     # resource -> {session: mode}
        self.queues = {}      # resource -> [(session, mode)]
        self.by_sess = {}     # session -> {resource: mode}
        self.waiting = {}     # session -> (resource, mode)
        self.xrows = {}       # (session, table) -> number of row X locks
        self.woken = []
        self.grants = self.waits = self.deadlocks = 0

    def reset_stats(self):
        self.grants = self.waits = self.deadlocks = 0

    # -- queries -----------------------------------------------------------------------------------------------
    def held(self, sess, res):
        return self.by_sess.get(sess, {}).get(res)

    def writer(self):
        h = self.holders.get(WRITER)
        return next(iter(h)) if h else None

    def row_x_count(self, sess, table):
        return self.xrows.get((sess, table), 0)

    def snapshot(self):
        """[(session number, resource name, mode, 'granted'|'waiting')] for every session."""
        out = []
        for s, locks in self.by_sess.items():
            for res, mode in locks.items():
                out.append((s.num, res_name(res), mode, "granted"))
        for s, (res, mode) in self.waiting.items():
            out.append((s.num, res_name(res), mode, "waiting"))
        return sorted(out)

    # -- acquiring ---------------------------------------------------------------------------------------------
    def _grant(self, sess, res, mode):
        self.holders.setdefault(res, {})[sess] = mode
        self.by_sess.setdefault(sess, {})[res] = mode
        self.grants += 1
        if res[0] == "row" and mode == X:
            k = (sess, res[1])
            self.xrows[k] = self.xrows.get(k, 0) + 1

    def force(self, sess, res, mode):
        """Record a lock that cannot conflict (a row this statement just created, a row a failed uniqueness check read)."""
        if self.off:
            return
        cur = self.held(sess, res)
        want = mode if cur is None else lub(cur, mode)
        if want != cur:
            self._grant(sess, res, want)

    def acquire(self, sess, res, mode):
        if self.off:
            return
        cur = self.held(sess, res)
        want = mode if cur is None else lub(cur, mode)
        if want == cur:
            return
        others = [m for s, m in self.holders.get(res, {}).items() if s is not sess]
        q = self.queues.get(res, [])
        if all(COMPAT[want][m] for m in others) and (cur is not None or not q):
            self._grant(sess, res, want)
            return
        if cur is not None:                       # an upgrade goes ahead of the new requests
            i = 0
            while i < len(q) and self.held(q[i][0], res) is not None:
                i += 1
            q.insert(i, (sess, want))
        else:
            q.append((sess, want))
        self.queues[res] = q
        self.waiting[sess] = (res, want)
        self.waits += 1
        if self._cycle(sess):
            self._dequeue(sess)
            self.deadlocks += 1
            raise Deadlock()
        raise Wait()

    def _dequeue(self, sess):
        res, _m = self.waiting.pop(sess)
        q = self.queues.get(res, [])
        self.queues[res] = [e for e in q if e[0] is not sess]
        if not self.queues[res]:
            del self.queues[res]

    # -- deadlocks ---------------------------------------------------------------------------------------------
    def _edges(self, sess):
        res, mode = self.waiting[sess]
        out = []
        for s, m in self.holders.get(res, {}).items():
            if s is not sess and not COMPAT[mode][m]:
                out.append(s)
        for s, m in self.queues.get(res, []):
            if s is sess:
                break
            if not COMPAT[mode][m]:
                out.append(s)
        return out

    def _cycle(self, start):
        seen, stack = set(), [start]
        while stack:
            s = stack.pop()
            if s not in self.waiting:
                continue
            for t in self._edges(s):
                if t is start:
                    return True
                if t not in seen:
                    seen.add(t)
                    stack.append(t)
        return False

    # -- releasing ---------------------------------------------------------------------------------------------
    def release_all(self, sess):
        if sess in self.waiting:
            self._dequeue(sess)
        locks = self.by_sess.pop(sess, {})
        for res in locks:
            h = self.holders.get(res)
            if h is not None:
                h.pop(sess, None)
                if not h:
                    del self.holders[res]
        for k in [k for k in self.xrows if k[0] is sess]:
            del self.xrows[k]
        for res in list(locks):            # in the order the locks were taken: the wake-up order is deterministic
            self._promote(res)

    def _promote(self, res):
        q = self.queues.get(res)
        while q:
            s, m = q[0]
            others = [mm for ss, mm in self.holders.get(res, {}).items() if ss is not s]
            if not all(COMPAT[m][o] for o in others):
                break
            q.pop(0)
            self.waiting.pop(s, None)
            self.holders.setdefault(res, {})[s] = m
            self.by_sess.setdefault(s, {})[res] = m
            self.grants += 1
            if res[0] == "row" and m == X:
                k = (s, res[1])
                self.xrows[k] = self.xrows.get(k, 0) + 1
            self.woken.append(s)
        if not q:
            self.queues.pop(res, None)
