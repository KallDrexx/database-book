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


class Txn:
    def __init__(self, srv):
        self.srv = srv
        self.active = False
        self.txid = 0
        self.next_id = 1
        self.commits = self.rollbacks = self.statement_undos = self.undo_records = 0
        self.stmt_start = 0

    # -- the statements ---------------------------------------------------------------------------------------
    def begin(self):
        if self.active:
            raise TxnError("a transaction is already open")
        w = self.srv.wal
        self.txid = max(self.next_id, w.lsn + 1)
        self.next_id = self.txid + 1
        self.active = True
        if self.srv.repl is None or not self.srv.repl.source:     # a secondary logs nothing of its own
            w.begin_txid = self.txid

    def commit(self):
        if not self.active:
            raise TxnError("no transaction is open")
        w = self.srv.wal
        if w.uncommitted:
            w.log_commit()
            self.srv.flush_wanted = True
        self._end()
        self.commits += 1

    def rollback(self):
        if not self.active:
            raise TxnError("no transaction is open")
        self._abort()
        self.rollbacks += 1

    def _abort(self):
        w = self.srv.wal
        if w.track or w.uncommitted:
            self.undo_to(0)
            w.log_abort()
            self.srv.flush_wanted = True
        self._end()

    def _end(self):
        self.active = False
        self.txid = 0
        self.srv.wal.begin_txid = None

    def abort_on_exit(self):
        """Graceful exit with a transaction open: roll it back."""
        if self.active:
            self._abort()
            self.srv.wal.flush()

    # -- state shown by .txn status ---------------------------------------------------------------------------
    def status_rows(self):
        w = self.srv.wal
        logged = self.active and w.begin_txid is None and bool(w.track)
        return [("active", "true" if self.active else "false"), ("txid", self.txid),
                ("first_lsn", w.track[0][0] if logged else 0), ("records", len(w.track) if logged else 0),
                ("commits", self.commits), ("rollbacks", self.rollbacks),
                ("statement_undos", self.statement_undos), ("undo_records", self.undo_records)]

    # -- commands ---------------------------------------------------------------------------------------------
    def command_started(self):
        self.stmt_start = self.srv.wal.lsn

    def command_failed(self):
        """A command answered ERR. If it logged anything, revert it: only its own records, whatever else the transaction holds."""
        w = self.srv.wal
        if w.lsn == self.stmt_start:
            return
        n = self.undo_to(self.stmt_start)
        if n:
            self.statement_undos += 1
        if not self.active:                    # autocommit: the failed command is its own, aborted, transaction
            w.log_abort()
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
        self.undo_records += n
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
