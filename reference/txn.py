"""Chapter 24: transactions and atomicity.

One transaction at a time (chapter 25 makes it one per session). The transaction manager keeps a few variables and uses the log
for the rest: `wal.track` is the list of records appended since the last COMMIT or ABORT, which is exactly the undo list of the
open transaction (or of the autocommit statement that is running).

  BEGIN      opens a transaction; its BEGIN record is written lazily, just before the first record it appends
  COMMIT     appends COMMIT (the server flushes before replying)
  ROLLBACK   reverts every record not yet reverted, newest first, one CLR each, then appends ABORT
  failed command   reverts the records after the LSN where the command started (the transaction stays open); in autocommit it
                   ends with ABORT

Undo is chapter 21's, run through the buffer pool: a CLR is logged before each page is changed, and a CLR is never undone; an
undo that meets a CLR jumps to its undo_next. Afterwards the layers above the pool (catalog, free-space maps, index roots) are
rebuilt from the restored pages.
"""
import struct

import pager
import recovery as recmod
import wal as W


class TxnError(Exception):
    category = "txn"

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class Counters:
    """Chapter 25: what every session adds to (`.txn status` counts the whole process)."""

    def __init__(self):
        self.next_id = 1
        self.commits = self.rollbacks = self.statement_undos = self.undo_records = 0


class Txn:
    """One session's transaction state. Chapter 25: at most one session at a time holds the `writer` lock, so the log and the undo
    list (`wal.track`) always belong to that session; the others only read."""

    def __init__(self, srv, num=1, counters=None):
        self.srv = srv
        self.num = num
        self.c = counters or Counters()
        self.active = False
        self.txid = 0
        self.began = False       # the BEGIN record has been scheduled (the session took the writer lock)
        self.pending = None      # chapter 25: the statement this session waits to run
        self.stmt_start = 0
        self.xid = 0             # chapter 26 (mvcc): LSN of this transaction's BEGIN record; 0 until its first row change
        self.snap = None         # chapter 26: the snapshot (taken at BEGIN, or at the start of an autocommit statement)
        self.undo = []           # chapter 26: the transaction's row changes, for rollback and for a failed statement
        self.undo_mark = 0
        self.cursors = {}        # chapter 27: this session's open cursors (they end with the transaction)

    def owns(self):
        """True unless another session holds the writer lock: then the log is not this session's to commit or undo."""
        w = self.srv.lm.writer()
        return w is None or w is self

    # -- the statements ---------------------------------------------------------------------------------------
    def begin(self):
        if self.active:
            raise TxnError("a transaction is already open")
        if self.srv.mvcc is not None:
            self.active = True
            self.xid = self.txid = 0
            self.undo = []
            self.snap = self.srv.mvcc.snapshot()
            return
        w = self.srv.wal
        self.txid = max(self.c.next_id, w.lsn + 1)
        self.c.next_id = self.txid + 1
        self.active = True

    def on_writer(self):
        """The session just got (or already has) the writer lock: its BEGIN record is written before its first record."""
        if self.srv.mvcc is None and self.active and not self.began \
                and (self.srv.repl is None or not self.srv.repl.source):
            self.began = True
            self.srv.wal.begin_txid = self.txid

    def ensure_xid(self):
        """Chapter 26: the first row change of a transaction (or autocommit statement) logs its BEGIN; the LSN is its id."""
        if not self.xid:
            self.xid = self.txid = self.srv.wal.log_begin_now()
        return self.xid

    def commit(self):
        if not self.active:
            raise TxnError("no transaction is open")
        if self.srv.mvcc is not None:
            if self.xid:
                self.srv.wal.log_commit(self.xid)
                self.srv.flush_wanted = True
            self._end()
            self.c.commits += 1
            return
        w = self.srv.wal
        if w.uncommitted and self.owns():
            w.log_commit()
            self.srv.flush_wanted = True
        self._end()
        self.c.commits += 1

    def rollback(self):
        if not self.active:
            raise TxnError("no transaction is open")
        self._abort()
        self.c.rollbacks += 1

    def deadlock_victim(self):
        """Chapter 25: the whole transaction is rolled back (an autocommit statement has nothing to undo: it waited before changing)."""
        if self.active:
            self._abort()
            self.c.rollbacks += 1

    def _abort(self):
        w = self.srv.wal
        if self.srv.mvcc is not None:
            if self.xid:
                self.c.undo_records += len(self.undo)
                self.srv.mvcc.undo_all(self.undo, self.xid)
                w.log_abort(self.xid)
                self.srv.flush_wanted = True
            self._end()
            return
        if self.owns() and (w.track or w.uncommitted):
            self.undo_to(0)
            w.log_abort()
            self.srv.flush_wanted = True
        self._end()

    def close_cursors(self):
        cs, self.cursors = self.cursors, {}
        for c in cs.values():
            c.close()

    def _end(self):
        self.close_cursors()
        self.active = False
        self.txid = 0
        self.began = False
        self.xid, self.snap, self.undo = 0, None, []
        if self.owns():
            self.srv.wal.begin_txid = None
        self.srv.release_locks(self)

    def abort_on_exit(self):
        """Graceful exit with a transaction open: roll it back."""
        if self.active:
            self._abort()
            self.srv.wal.flush()

    # -- state shown by .txn status ---------------------------------------------------------------------------
    def status_rows(self):
        w = self.srv.wal
        if self.srv.mvcc is not None:
            c = self.c
            return [("active", "true" if self.active else "false"), ("txid", self.xid),
                    ("first_lsn", self.xid), ("records", len(self.undo)),
                    ("commits", c.commits), ("rollbacks", c.rollbacks),
                    ("statement_undos", c.statement_undos), ("undo_records", c.undo_records)]
        logged = self.active and self.owns() and w.begin_txid is None and bool(w.track)
        c = self.c
        return [("active", "true" if self.active else "false"), ("txid", self.txid),
                ("first_lsn", w.track[0][0] if logged else 0), ("records", len(w.track) if logged else 0),
                ("commits", c.commits), ("rollbacks", c.rollbacks),
                ("statement_undos", c.statement_undos), ("undo_records", c.undo_records)]

    # -- commands ---------------------------------------------------------------------------------------------
    def command_started(self):
        self.stmt_start = self.srv.wal.lsn
        if self.srv.mvcc is not None:
            self.undo_mark = len(self.undo)
            if not self.active:
                self.xid, self.undo = 0, []
                self.snap = self.srv.mvcc.snapshot()

    def command_failed(self):
        """A command answered ERR. If it logged anything, revert it: only its own records, whatever else the transaction holds."""
        w = self.srv.wal
        if self.srv.mvcc is not None:
            del self.undo[self.undo_mark:]
        if w.lsn == self.stmt_start:
            return
        n = self.undo_to(self.stmt_start)
        if n:
            self.c.statement_undos += 1
        if not self.active:                    # autocommit: the failed command is its own, aborted, transaction
            w.log_abort(self.xid or None)
            self.xid = 0
            self.srv.flush_wanted = True

    # -- undo ---------------------------------------------------------------------------------------------------
    def undo_to(self, stop):
        """Revert every page-changing record with LSN > stop that is not reverted yet. Returns how many were reverted."""
        srv, w = self.srv, self.srv.wal
        recs = w.track
        pos = {r[0]: i for i, r in enumerate(recs)}
        i = len(recs) - 1
        n = 0
        while i >= 0 and recs[i][0] > stop:
            lsn, typ, payload = recs[i]
            prev = recs[i - 1][0] if i else 0
            if typ == W.T_CLR:
                nxt = struct.unpack_from("<IQ", payload, 0)[1]
                if nxt <= stop or nxt not in pos:
                    break
                i = pos[nxt]
                continue
            if typ in (W.T_PAGE, W.T_ALLOC, W.T_FREE):
                self._undo_one(typ, payload, prev)
                n += 1
            i -= 1
        self.c.undo_records += n
        if n:
            srv.rebuild_layers()
        return n

    def _undo_one(self, typ, payload, undo_next):
        pool, disk = self.srv.pool, self.srv.disk
        if typ == W.T_PAGE:
            pid = struct.unpack_from("<I", payload, 0)[0]
            full = recmod.Recovery._runs(payload, 4)
            if any(len(b) != len(a) for _o, a, b in full):
                raise pager.StartupError("a log record without before-images cannot be undone")
            runs = [(off, before) for off, _a, before in full]
            if pid == 0:
                disk.undo_page0(runs, undo_next)
            else:
                pool.undo_runs(pid, undo_next, runs)
        elif typ == W.T_ALLOC:
            pid, count, head, reused = struct.unpack_from("<IIIB", payload, 0)
            pool.forget(pid)
            disk.undo_alloc(pid, count, head, reused, undo_next)
        else:
            pid, prev_head = struct.unpack_from("<II", payload, 0)
            pool.forget(pid)
            disk.undo_free(pid, prev_head, payload[8:], undo_next)
