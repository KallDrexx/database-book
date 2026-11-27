#!/usr/bin/env python3
"""Private reference implementation of ByoDB. Python 3 stdlib only.

Chapter 1: process skeleton, flag parsing, line protocol, .ping/.echo/.exit.
Chapter 2: value, row and key codecs (.encode, .decode, .encode_row, .decode_row, .encode_key).
Chapter 3: disk manager over DATA_DIR/db.byo (.page ..., .stats, .stats reset).
Chapter 4: slotted pages (.slot init|insert|get|update|delete|free|compact).
Chapter 5: heap files, RIDs, free-space map, overflow chains (.heap insert|get|update|delete|scan).
Chapter 6: buffer pool (.pool pin|unpin|flush|clear, pool counters in .stats; --pool-size, --eviction).
Chapter 7: system catalog and typed tables (.table create|list|describe|drop, .insert, .scan).
Chapter 8: B+trees (.btree create|insert|get|stats|check).
Chapter 9: B+tree delete, range scans, bulk loading (.btree delete|range|bulkload).
Chapter 10: table indexes (:pk columns, .index create|drop|stats, .lookup, .delete, .update, heap_reads).
Chapter 11: extendible hashing (.hash create|insert|get|delete|stats, .index create ... hash).
Chapter 12: SQL tokenizer (.tokens).
Chapter 13: SQL parser (.ast).
Chapter 14: binder (.bind).
Chapter 15: the executor: SQL statements run (SELECT with WHERE/LIMIT/OFFSET, INSERT, UPDATE, DELETE, DDL).
Chapter 16: ORDER BY, DISTINCT, GROUP BY, aggregates, temp spill (--work-mem, .set agg).
Chapter 17: joins (.set join nested|block|index|hash|auto).
Chapter 20: write-ahead log (wal.py): .wal stats|dump, .page lsn, flushes, --fsync, --group-commit-us.
Chapter 21: crash recovery (recovery.py): page prefix with page-LSN and checksum, full-page images, checkpoints
            (.checkpoint, --checkpoint-bytes), analysis/redo/undo with CLRs, .recovery stats, fault injection flags.
Chapter 22: log shipping (replication.py): --listen, --replicate-from, .replication status|stats, base snapshots.
Chapter 23: ERR readonly on secondaries, --sync-commit, .promote, timelines (timeline.py), ERR replication: diverged.
Chapter 24: BEGIN/COMMIT/ROLLBACK (txn.py), run-time undo of failed commands and of rollbacks, .txn status, .fail.
Chapter 25: sessions and locks (locks.py). Chapter 26: MVCC (mvcc.py), VACUUM.
Chapter 27: cursors (cursors.py): DECLARE/FETCH/CLOSE, .cursors, .cursor plan, cursor counters in .stats.
"""
import argparse
import os
import re
import select
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codec  # noqa: E402
import pager  # noqa: E402
import slotted  # noqa: E402
import heap  # noqa: E402
import pool as poolmod  # noqa: E402
import catalog as catmod  # noqa: E402
import btree as btmod  # noqa: E402
import index as ixmod  # noqa: E402
import hashidx as hashmod  # noqa: E402
import tokenizer  # noqa: E402
import sqlparser  # noqa: E402
import binder  # noqa: E402
import executor  # noqa: E402
import sortagg  # noqa: E402
import stats as statsmod  # noqa: E402
import wal as walmod  # noqa: E402
import recovery as recmod  # noqa: E402
import replication as replmod  # noqa: E402
import timeline as tlmod  # noqa: E402
import txn as txnmod  # noqa: E402
import locks as lockmod  # noqa: E402
import mvcc as mvccmod  # noqa: E402
import cursors as cursormod  # noqa: E402

VALUE_FLAGS = ["--data-dir", "--page-size", "--pool-size", "--eviction", "--work-mem",
               "--fsync", "--group-commit-us", "--listen", "--replicate-from",
               "--concurrency", "--crash-after-page-writes", "--crash-after-wal-flushes",
               "--torn-write-at", "--checkpoint-bytes", "--lock-escalation"]
SWITCH_FLAGS = ["--sync-commit"]


def parse_args(argv):
    ap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for f in VALUE_FLAGS:
        ap.add_argument(f, default=None)
    for f in SWITCH_FLAGS:
        ap.add_argument(f, action="store_true")
    ns, _extra = ap.parse_known_args(argv)  # unknown flags: accepted and ignored
    return ns


def escape(s):
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


class Server:
    def __init__(self, args, out):
        self.args, self.out = args, out
        self.done = False
        self.disk = None   # opened by main() (chapter 3)
        self.wal = None    # chapter 20
        self.held = []     # responses wait here until the command's COMMIT record is on disk
        self.group_deadline = None
        self.recovery_stats = {}
        self.ckpt_bytes = 0
        self.repl = None   # chapter 22
        self.net = None
        self.timelines = None   # chapter 23
        self.txn = None         # chapter 24: the current session's transaction state (chapter 25: one per session)
        self.sessions = {}      # chapter 25
        self.lm = None
        self.mvcc = None        # chapter 26: the version rules, with --concurrency mvcc
        self.tag = ""           # "[sN] " while a statement that waited is being completed
        self.flush_wanted = False   # a COMMIT or ABORT was logged by a command and must reach the disk before the reply
        self.cmd_failed = False
        self.cursor_rows = 0    # chapter 27: rows returned by FETCH

    def emit(self, *lines):
        if lines and lines[-1].startswith("ERR"):
            self.cmd_failed = True
        self.held.append("".join(self.tag + l + "\n" for l in lines))

    def sync_wait(self):
        """Chapter 23: with --sync-commit, a reply waits until a secondary has applied everything the command logged."""
        r = self.repl
        if r is None or not r.sync_requested or r.source:
            return
        w = self.wal
        # chapter 24: the records of a transaction that is still open cannot be applied by a secondary yet; the wait for them is the COMMIT's
        lsn = w.last_end if self.open_changes() else w.lsn
        if lsn > r.sync_mark:
            r.wait_applied(lsn)
            r.sync_mark = lsn

    def release(self):
        if self.held:
            self.sync_wait()
            self.out.write("".join(self.held))
            self.out.flush()
            self.held.clear()

    def finish_command(self):
        """Autocommit (chapter 20): a command that logged changes ends with a COMMIT record, flushed before the reply. Chapter 24:
        inside a transaction nothing is committed between commands; COMMIT and ROLLBACK (and a failed autocommit command) end theirs."""
        w = self.wal
        want, self.flush_wanted = self.flush_wanted, False
        if self.mvcc is not None:
            s = self.txn
            if w.uncommitted:
                if s.active:
                    w.log_stmt()                       # chapter 26: the unit that recovery would have to undo ends here
                else:
                    w.log_commit(s.xid or None)
                    s.xid = 0
                    want = True
        elif not self.txn.active and w.uncommitted and self.txn.owns():
            w.log_commit()
            want = True
        if want:
            us = self.group_us
            if us > 0:
                if self.group_deadline is None:
                    self.group_deadline = time.monotonic() + us / 1e6
                return
            w.flush()
            if self.repl is not None and self.repl.hellos:
                self.repl.release_hellos()
        if self.group_deadline is None:
            self.release()

    def close_group(self):
        if self.wal.flushed < self.wal.lsn:
            self.wal.flush()
        self.group_deadline = None
        self.release()

    def syntax(self, msg):
        self.emit("ERR syntax: " + msg)

    def open_changes(self):
        """Chapter 24/25: an explicit transaction (of some session) has logged records and has not ended."""
        if self.mvcc is not None:
            return any(s.active and s.xid for s in self.sessions.values())
        w = self.lm.writer()
        return self.wal.uncommitted and w is not None and w.active

    def handle(self, line):
        if self.txn.pending is not None and not line.startswith(".session"):
            self.cmd_failed = False
            self.emit("ERR txn: session busy")
            self.finish_command()
            return
        self.run_command(line)
        self.after_command()
        self.wakeups()
        self.maybe_checkpoint()

    def run_command(self, line):
        self.txn.command_started()
        self.cmd_failed = False
        try:
            self.dispatch(line)
            if self.cmd_failed:
                self.txn.command_failed()     # chapter 24: a command that failed after changing pages is reverted
        finally:
            self.finish_command()

    def after_command(self):
        """Chapter 25: an autocommit statement that has finished releases its locks (a waiting one keeps them)."""
        s = self.txn
        if not s.active and s.pending is None:
            self.release_locks(s)

    def release_locks(self, sess):
        self.lm.release_all(sess)

    def wakeups(self):
        """The statements whose awaited lock was granted run now, in the order of the grants, their output tagged [sN]."""
        lm = self.lm
        while lm.woken:
            s = lm.woken.pop(0)
            if s.pending is None:
                continue
            line, s.pending = s.pending, None
            cur, self.txn, self.tag = self.txn, s, "[s%d] " % s.num
            try:
                self.run_command(line)
                self.after_command()
            finally:
                self.txn, self.tag = cur, ""

    def abort_all(self):
        for s in list(self.sessions.values()):
            s.abort_on_exit()

    def maybe_checkpoint(self):
        """Chapter 21: the automatic checkpoint, between commands, once enough log has been written since the last one."""
        w = self.wal
        if self.repl is not None and self.repl.source:     # a secondary writes no log of its own
            return
        if self.ckpt_bytes and w.since_ckpt >= self.ckpt_bytes and self.group_deadline is None \
                and not self.held and not w.uncommitted and not self.open_changes():
            recmod.checkpoint(self.pool, self.disk, w)

    def dispatch(self, line):
        """Dispatch one non-blank request line (no line terminator)."""
        r = self.repl
        if r is not None and r.diverged and not self.allowed_when_diverged(line):
            return self.emit("ERR replication: diverged: this secondary's history is not the primary's")
        if not line.startswith("."):
            return self.run_sql(line)
        name, sep, rest = line.partition(" ")
        if r is not None and r.source and self.is_write_command(name, rest):
            return self.emit("ERR readonly: this process is a secondary")
        if name == ".session":
            return self.cmd_session(rest.strip())
        if name == ".cursors":
            if sep:
                return self.syntax(".cursors takes no arguments")
            cs = self.txn.cursors
            return self.emit(*["| %s|%d|%s" % (n, cs[n].fetched, "true" if cs[n].exhausted else "false") for n in sorted(cs)], "OK")
        if name == ".cursor":
            toks = rest.split()
            if len(toks) != 2 or toks[0] != "plan":
                return self.syntax("usage: .cursor plan <name>")
            c = self.txn.cursors.get(toks[1].lower())
            if c is None:
                return self.emit("ERR name: no open cursor named %s" % toks[1][:60])
            return self.emit(*["| " + escape(l) for l in c.plan.lines()], "OK")
        if self.txn.cursors and name in (".insert", ".update", ".delete", ".table", ".index"):
            try:
                self.guard_cursor_tables(self.dot_written_table(name, rest.split()))
            except executor.ExecError as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
        if name == ".locks":
            if sep:
                return self.syntax(".locks takes no arguments")
            return self.emit(*["| %d %s %s %s" % row for row in self.lm.snapshot()], "OK")
        if self.mvcc is not None and name != ".checkpoint" and self.is_write_command(name, rest):
            if name not in (".insert", ".update", ".delete"):
                try:
                    self.mvcc.gate("ddl" if name in (".table", ".index") else "maint")
                except mvccmod.MvccError as e:
                    return self.emit("ERR %s: %s" % (e.category, e.message))
        elif name != ".checkpoint" and self.is_write_command(name, rest):
            w = self.lm.writer()
            if w is not None and w is not self.txn:
                return self.emit("ERR txn: session %d has an open transaction with changes" % w.num)
            self.lm.force(self.txn, lockmod.WRITER, lockmod.X)
            self.txn.on_writer()
        if name == ".ping":
            if sep:
                return self.syntax(".ping takes no arguments")
            return self.emit("OK pong")
        if name == ".echo":
            return self.emit("| " + escape(rest), "OK")
        if name == ".exit":
            if sep:
                return self.syntax(".exit takes no arguments")
            self.done = True
            return self.emit("OK")
        if name in (".page", ".stats"):
            try:
                rows, status = (self.cmd_page if name == ".page" else self.cmd_stats)(rest if sep else "")
            except (pager.PagerError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".pool":
            try:
                rows, status = self.cmd_pool(rest if sep else "")
            except (pager.PagerError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".slot":
            try:
                rows, status = self.cmd_slot(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".heap":
            try:
                rows, status = self.cmd_heap(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name in (".table", ".insert", ".scan", ".index", ".lookup", ".delete", ".update"):
            try:
                rows, status = getattr(self, "cmd_" + name[1:])(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError, executor.ExecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name in (".btree", ".hash"):
            try:
                rows, status = getattr(self, "cmd_" + name[1:])(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".wal":
            try:
                rows, status = self.cmd_wal(rest if sep else "")
            except (pager.PagerError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".txn":
            if rest.strip() != "status":
                return self.syntax("usage: .txn status")
            return self.emit(*["| %s=%s" % kv for kv in self.txn.status_rows()], "OK")
        if name == ".fail":
            toks = rest.split()
            if toks == ["off"]:
                self.wal.fail_after = 0
            elif len(toks) == 2 and toks[0] == "after" and toks[1].isdigit() and int(toks[1]) >= 1:
                self.wal.fail_after = int(toks[1])
            else:
                return self.syntax("usage: .fail after <n> | .fail off")
            return self.emit("OK")
        if name == ".checkpoint":
            if sep:
                return self.syntax(".checkpoint takes no arguments")
            if self.open_changes():
                return self.emit("ERR txn: a transaction with changes is open")
            recmod.checkpoint(self.pool, self.disk, self.wal)
            return self.emit("OK")
        if name == ".promote":
            return self.cmd_promote(rest if sep else "")
        if name == ".replication":
            return self.cmd_replication(rest.strip())
        if name == ".recovery":
            if rest.strip() != "stats":
                return self.syntax("usage: .recovery stats")
            st = self.recovery_stats
            return self.emit(*["| %s=%d" % (k, st[k]) for k in
                               ("redo_records", "redo_skipped", "undo_records", "start_lsn", "torn_pages")], "OK")
        if name == ".set":
            return self.cmd_set(rest if sep else "")
        if name == ".tokens":
            return self.cmd_tokens(rest if sep else "")
        if name == ".ast":
            return self.cmd_ast(rest if sep else "")
        if name == ".bind":
            return self.cmd_bind(rest if sep else "")
        if name in self.CODEC_COMMANDS:
            try:
                rows = getattr(self, self.CODEC_COMMANDS[name])(rest if sep else "")
            except codec.CodecError as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, "OK")
        return self.syntax("unknown command: %s" % name[:60])

    WRITE_SUBCOMMANDS = {".table": ("create", "drop"), ".index": ("create", "drop"),
                         ".btree": ("create", "insert", "delete", "bulkload"), ".hash": ("create", "insert", "delete"),
                         ".heap": ("insert", "update", "delete"), ".slot": ("init", "insert", "update", "delete", "compact"),
                         ".page": ("alloc", "free", "write")}
    WRITE_COMMANDS = (".insert", ".update", ".delete", ".checkpoint")
    WRITE_SQL = ("insert", "update", "delete", "create-table", "create-index", "create-unique-index", "drop-table",
                 "drop-index", "analyze", "vacuum")
    DIVERGED_OK = (".ping", ".echo", ".exit", ".replication", ".wal", ".recovery")

    @classmethod
    def is_write_command(cls, name, rest):
        """Chapter 23: the meta-commands that change the database (refused on a secondary)."""
        if name in cls.WRITE_COMMANDS:
            return True
        subs = cls.WRITE_SUBCOMMANDS.get(name)
        return bool(subs) and bool(rest.split()) and rest.split()[0] in subs

    @classmethod
    def allowed_when_diverged(cls, line):
        return line.split(" ", 1)[0] in cls.DIVERGED_OK

    def cmd_promote(self, rest):
        r = self.repl
        if rest.strip():
            return self.syntax(".promote takes no arguments")
        if r is None or not r.source:
            return self.emit("ERR replication: this process is not a secondary")
        try:
            lost = set(r.remote_active)
            r.promote()
        except replmod.ReplError as e:
            return self.emit("ERR replication: %s" % e)
        if self.mvcc is not None:
            r.remote_active = set()
            self.mvcc.abort_open(lost)        # transactions of the old primary that never finished
        self.emit("OK")

    def run_sql(self, line):
        """Chapter 15: a line that does not start with a dot is one SQL statement."""
        try:
            tree = sqlparser.parse_tree(line)
        except tokenizer.TokenError as e:
            return self.emit("ERR syntax: %s" % e)
        except sqlparser.ParseError as e:
            return self.emit("ERR syntax: %s" % sqlparser.error_message(line, e))
        if self.repl is not None and self.repl.source and tree[0] in self.WRITE_SQL:
            return self.emit("ERR readonly: this process is a secondary")
        try:
            binder.bind(tree, self.catalog, self.indexes)
            rows, status = executor.Executor(self).execute(tree)
        except binder.BindError as e:
            return self.emit("ERR %s: %s" % (e.category, e.message.replace("\n", " ")))
        except lockmod.Wait:
            self.txn.pending = line               # nothing has changed yet; the statement runs again when the lock is granted
            if not self.tag:
                self.emit("WAIT")
            return
        except lockmod.Deadlock as e:
            self.txn.deadlock_victim()
            self.release_locks(self.txn)
            self.emit("ERR deadlock: " + e.message)
            self.cmd_failed = False
            return
        except RecursionError:
            return self.emit("ERR capacity: statement nests too deeply")
        except (executor.ExecError, txnmod.TxnError, pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
            return self.emit("ERR %s: %s" % (e.category, e.message.replace("\n", " ")))
        self.emit(*rows, status)

    def dot_written_table(self, name, toks):
        """Chapter 27: the table a row command or a drop changes (None if it changes none, or names nothing)."""
        try:
            if name in (".insert", ".update", ".delete"):
                return self.catalog.get(toks[0]).name
            if name == ".table" and toks[:1] == ["drop"]:
                return self.catalog.get(toks[1]).name
            if name == ".index" and toks[:1] == ["drop"]:
                tid = self.indexes.get(toks[1]).table_id
                return next(n for n in self.catalog.names() if self.catalog.get(n).id == tid)
        except Exception:
            pass
        return None

    def guard_cursor_tables(self, table):
        """Chapter 27: a session may not change, or drop, a table that one of its own open cursors reads."""
        for c in self.txn.cursors.values():
            if table is not None and table in c.tables:
                raise executor.ExecError("txn", "table %s is read by the open cursor %s" % (table, c.name))

    def cmd_session(self, rest):
        """Chapter 25: `.session <n>` makes session n (created on first use) the current one."""
        if not rest.isdigit() or int(rest) < 1:
            return self.syntax("usage: .session <n>  (n a positive integer)")
        n = int(rest)
        if n not in self.sessions:
            self.sessions[n] = txnmod.Txn(self, n, self.txn.c)
        self.txn = self.sessions[n]
        self.emit("OK")

    @staticmethod
    def decode_arg(rest):
        return re.sub(r"\\([n\\])", lambda m: "\n" if m.group(1) == "n" else "\\", rest)

    def cmd_replication(self, rest):
        """Chapter 22: `.replication status` and `.replication stats`."""
        r = self.repl
        if rest == "status":
            rows = r.status() if r is not None else [("role", "primary"), ("connected", "false"), ("primary_lsn", self.wal.lsn),
                                                     ("received_lsn", self.wal.lsn), ("applied_lsn", self.wal.lsn),
                                                     ("timeline", self.timelines.of(self.wal.lsn)), ("lag", 0), ("secondaries", 0),
                                                     ("sync_commit", "off"), ("diverged", "false")]
        elif rest == "stats":
            rows = r.stats() if r is not None else [(k, 0) for k in
                                                    ("records_sent", "bytes_sent", "snapshots_sent", "snapshot_pages_sent",
                                                     "records_applied", "snapshots_installed", "sync_waits")]
        else:
            return self.syntax("usage: .replication status | .replication stats")
        self.emit(*["| %s=%s" % kv for kv in rows], "OK")

    def rebuild_layers(self):
        """The layers above the pool cache what they read (catalog, free-space maps, tree roots); a secondary that changed
        pages underneath them starts them afresh."""
        build_layers(self)

    def cmd_set(self, rest):
        """Chapters 16 and 17: `.set agg hash|sort|auto`, `.set join nested|block|index|hash|auto`. Lasts until exit."""
        toks = rest.split()
        if len(toks) == 2 and toks[0] == "opt" and toks[1] in ("on", "off"):
            self.opt = toks[1] == "on"
            return self.emit("OK")
        if len(toks) == 2 and toks[0] == "agg" and toks[1] in ("hash", "sort", "auto"):
            self.agg_mode = toks[1]
            return self.emit("OK")
        if len(toks) == 2 and toks[0] == "join" and toks[1] in ("nested", "block", "index", "hash", "auto"):
            self.join_mode = toks[1]
            return self.emit("OK")
        self.syntax("usage: .set agg hash|sort|auto | .set join nested|block|index|hash|auto | .set opt on|off")

    def cmd_ast(self, rest):
        text = self.decode_arg(rest)
        try:
            sexp = sqlparser.parse(text)
        except tokenizer.TokenError as e:
            return self.emit("ERR syntax: %s" % e)
        except sqlparser.ParseError as e:
            return self.emit("ERR syntax: %s" % sqlparser.error_message(text, e))
        self.emit("| " + escape(sexp), "OK")

    def cmd_bind(self, rest):
        text = self.decode_arg(rest)
        try:
            tree = sqlparser.parse_tree(text)
        except tokenizer.TokenError as e:
            return self.emit("ERR syntax: %s" % e)
        except sqlparser.ParseError as e:
            return self.emit("ERR syntax: %s" % sqlparser.error_message(text, e))
        try:
            cols = binder.bind(tree, self.catalog, self.indexes)
        except binder.BindError as e:
            return self.emit("ERR %s: %s" % (e.category, e.message.replace("\n", " ")))
        except RecursionError:
            return self.emit("ERR capacity: statement nests too deeply")
        self.emit(*["| " + escape("%s:%s" % c) for c in cols or []], "OK")

    def cmd_tokens(self, rest):
        text = self.decode_arg(rest)
        try:
            toks = tokenizer.tokenize(text)
        except tokenizer.TokenError as e:
            return self.emit("ERR syntax: %s" % e)
        self.emit(*["| " + escape("EOF" if t[0] == "EOF" else "%s %s" % t) for t in toks], "OK")

    CODEC_COMMANDS = {".encode": "cmd_encode", ".decode": "cmd_decode",
                      ".encode_row": "cmd_encode_row", ".decode_row": "cmd_decode_row",
                      ".encode_key": "cmd_encode_key"}

    @staticmethod
    def _args(rest, n):
        toks = codec.tokenize(rest)
        if len(toks) != n:
            raise codec.syntax("expected %d arguments, got %d" % (n, len(toks)))
        return toks

    def cmd_encode(self, rest):
        t, lit = self._args(rest, 2)
        lit = codec.parse_literal(lit)
        if t == "VARINT":
            if lit[0] != "int" or not 0 <= lit[1] < 2**64:
                raise codec.type_err("VARINT needs an integer in 0 .. 2^64-1")
            return ["| " + codec.enc_value(t, lit[1]).hex()]
        if "," in t:
            raise codec.type_err("one type expected")
        codec.parse_types(t)
        return ["| " + codec.enc_value(t, codec.coerce(t, lit, False)).hex()]

    def cmd_decode(self, rest):
        t, h = self._args(rest, 2)
        if t != "VARINT":
            if "," in t:
                raise codec.type_err("one type expected")
            codec.parse_types(t)
        buf = codec.parse_hex(h)
        v, pos = codec.dec_value(t, buf)
        if pos != len(buf):
            raise codec.type_err("trailing bytes after value")
        return ["| " + codec.fmt_cell("INTEGER" if t == "VARINT" else t, v)]

    def _typed_literals(self, rest, allow_null):
        toks = codec.tokenize(rest)
        if len(toks) < 2:
            raise codec.syntax("expected <types> <literals...>")
        types = codec.parse_types(toks[0])
        lits = [codec.parse_literal(x) for x in toks[1:]]
        if len(lits) != len(types):
            raise codec.type_err("%d types but %d literals" % (len(types), len(lits)))
        return types, [codec.coerce(t, l, allow_null) for t, l in zip(types, lits)]

    def cmd_encode_row(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_row(types, vals).hex()]

    def cmd_decode_row(self, rest):
        t, h = self._args(rest, 2)
        types = codec.parse_types(t)
        vals = codec.dec_row(types, codec.parse_hex(h))
        return ["| " + "|".join(codec.fmt_cell(a, b) for a, b in zip(types, vals))]

    def cmd_encode_key(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_key(types, vals).hex()]

    # -- chapter 3 -------------------------------------------------------
    @staticmethod
    def _num(tok, what):
        if not re.fullmatch(r"[0-9]+", tok):
            raise codec.syntax("%s must be a non-negative decimal number" % what)
        return int(tok)

    def cmd_stats(self, rest):
        toks = rest.split()
        if toks == ["reset"]:
            self.disk.stats_reset()
            self.pool.stats_reset()
            self.lm.reset_stats()
            self.indexes.heap_reads = 0
            self.cursor_rows = 0
            self.temp.reset()
            self.wal.flushes = 0
            return [], "OK"
        if toks and toks[0] == "table":
            return self.stats_table(toks[1:])
        if toks:
            raise codec.syntax("usage: .stats [reset] | .stats table <t>")
        p = self.pool
        return (["| disk_reads=%d" % self.disk.reads, "| disk_writes=%d" % self.disk.writes,
                 "| pool_hits=%d" % p.hits, "| pool_misses=%d" % p.misses,
                 "| evictions=%d" % p.evictions, "| dirty_writes=%d" % p.dirty_writes,
                 "| heap_reads=%d" % self.indexes.heap_reads,
                 "| temp_pages_written=%d" % self.temp.pages_written,
                 "| flushes=%d" % self.wal.flushes,
                 "| lock_grants=%d" % self.lm.grants, "| lock_waits=%d" % self.lm.waits,
                 "| deadlocks=%d" % self.lm.deadlocks,
                 "| cursors_open=%d" % sum(len(x.cursors) for x in self.sessions.values()),
                 "| cursor_rows=%d" % self.cursor_rows,
                 "| pinned_frames=%d" % sum(1 for f in p.slots if f is not None and f.pins)], "OK")

    def stats_table(self, args):
        """Chapter 19: the statistics ANALYZE stored for a table, one key=value per row line."""
        if len(args) != 1:
            raise codec.syntax("usage: .stats table <t>")
        t = self.catalog.get(args[0])
        st = self.stats.get(t)
        extra = []
        if self.mvcc is not None:
            live, dead = self.mvcc.counts(t)
            extra = ["| live_versions=%d" % live, "| dead_versions=%d" % dead]
        if st is None:
            return ["| analyzed=false"] + extra, "OK"
        rows = ["| analyzed=true", "| rows=%d" % st.rows, "| pages=%d" % st.pages]
        for name, typ in t.cols:
            c = st.cols[name]
            cell = lambda v, typ=typ: codec.fmt_cell(typ, v)
            rows += ["| %s.distinct=%d" % (name, c.distinct), "| %s.nulls=%d" % (name, c.nulls),
                     "| %s.min=%s" % (name, cell(c.min)), "| %s.max=%s" % (name, cell(c.max))]
        return rows + extra, "OK"

    def cmd_page(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .page alloc|free|write|read|count")
        sub, args, d = toks[0], toks[1:], self.disk

        def arity(n):
            if len(args) != n:
                raise codec.syntax(".page %s takes %d argument(s)" % (sub, n))

        if sub == "alloc":
            arity(0)
            return [], "OK %d" % d.alloc()
        if sub == "count":
            arity(0)
            return [], "OK %d" % d.count
        if sub == "free":
            arity(1)
            self.pool.free(self._num(args[0], "page id"))
            return [], "OK"
        if sub == "write":
            arity(3)
            pid, off = self._num(args[0], "page id"), self._num(args[1], "offset")
            data = codec.parse_hex(args[2])
            if not data:
                raise codec.syntax("nothing to write")
            self.pool.raw_write(pid, off, data)
            return [], "OK"
        if sub == "lsn":
            arity(1)
            pid = self._num(args[0], "page id")
            if pid >= d.count:
                raise pager.io_err("page %d is out of range (page count %d)" % (pid, d.count))
            return [], "OK %d" % self.pool.page_lsn(pid)
        if sub == "read":
            arity(3)
            pid, off, n = (self._num(args[0], "page id"), self._num(args[1], "offset"),
                           self._num(args[2], "length"))
            if n == 0:
                raise codec.syntax("length must be at least 1")
            return ["| " + self.pool.raw_read(pid, off, n).hex()], "OK"
        raise codec.syntax("unknown .page subcommand: %s" % sub[:40])

    def cmd_wal(self, rest):
        """Chapter 20: `.wal stats` and `.wal dump [n]`."""
        toks = rest.split()
        w = self.wal
        if toks == ["stats"]:
            return (["| lsn=%d" % w.lsn, "| flushed_lsn=%d" % w.flushed, "| records=%d" % w.nrecords,
                     "| bytes=%d" % w.nbytes, "| flushes=%d" % w.flushes], "OK")
        if toks and toks[0] == "dump" and len(toks) <= 2:
            n = None
            if len(toks) == 2:
                n = self._num(toks[1], "n")
            recs = w.read_all()
            if n is not None:
                recs = recs[len(recs) - n:] if n < len(recs) else recs
            rows = []
            for lsn, typ, payload, size in recs:
                if typ in walmod.NO_PAGE:
                    page = "-"
                else:
                    page = str(struct.unpack_from("<I", payload, 0)[0])
                rows.append("| %d|%s|%s|%d" % (lsn, walmod.NAMES[typ], page, size))
            return rows, "OK %d rows" % len(rows)
        raise codec.syntax("usage: .wal stats | .wal dump [n]")

    # -- chapter 4 -------------------------------------------------------
    def _slot_page(self, pid):
        """Read page pid (one disk read) into a bytearray, after range checks."""
        d = self.disk
        if pid == 0:
            raise pager.io_err("page 0 is the file header, not a slotted page")
        if pid >= d.count:
            raise pager.io_err("page %d is out of range (page count %d)" % (pid, d.count))
        return bytearray(self.pool.read(pid, 0, self.pool.page_size))

    def cmd_slot(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .slot init|insert|get|update|delete|free|compact")
        sub, args = toks[0], toks[1:]
        arities = {"init": 1, "insert": 2, "get": 2, "update": 3, "delete": 2, "free": 1, "compact": 1}
        if sub not in arities:
            raise codec.syntax("unknown .slot subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".slot %s takes %d argument(s)" % (sub, arities[sub]))
        pid = self._num(args[0], "page id")
        slot = self._num(args[1], "slot number") if sub in ("get", "update", "delete") else None
        data = None
        if sub in ("insert", "update"):
            data = codec.parse_hex(args[-1])
            if not data:
                raise codec.syntax("a record needs at least one byte")
        d = self.disk
        if sub == "init":
            if pid == 0 or pid >= d.count:
                self._slot_page(pid)             # raises the io error
            self.pool.write(pid, 0, bytes(slotted.init_page(self.pool.page_size)))
            return [], "OK"
        page = self._slot_page(pid)
        if sub == "get":
            return ["| " + slotted.get(page, slot).hex()], "OK"
        if sub == "free":
            return [], "OK %d" % slotted.free_bytes(page)
        if sub == "insert":
            s = slotted.insert(page, data)
        elif sub == "update":
            slotted.update(page, slot, data)
        elif sub == "delete":
            slotted.delete(page, slot)
        else:
            slotted._check(page)
            slotted.compact(page)
        self.pool.write(pid, 0, bytes(page))     # whole page into the pool, only after success
        return [], ("OK %d" % s) if sub == "insert" else "OK"

    # -- chapter 5 -------------------------------------------------------
    @staticmethod
    def _rid(tok):
        m = re.fullmatch(r"([0-9]+):([0-9]+)", tok)
        if not m:
            raise codec.syntax("a RID is <page>:<slot>, two decimal numbers")
        return int(m.group(1)), int(m.group(2))

    def cmd_heap(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .heap insert|get|update|delete|scan")
        sub, args = toks[0], toks[1:]
        arities = {"insert": 1, "get": 1, "update": 2, "delete": 1, "scan": 0}
        if sub not in arities:
            raise codec.syntax("unknown .heap subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".heap %s takes %d argument(s)" % (sub, arities[sub]))
        rid = self._rid(args[0]) if sub in ("get", "update", "delete") else None
        data = None
        if sub in ("insert", "update"):
            data = codec.parse_hex(args[-1])
            if not data:
                raise codec.syntax("a record needs at least one byte")
        h = self.heap
        if sub == "insert":
            return [], "OK %d:%d" % h.insert(data)
        if sub == "get":
            return ["| " + h.get(rid).hex()], "OK"
        if sub == "update":
            h.update(rid, data)
            return [], "OK"
        if sub == "delete":
            h.delete(rid)
            return [], "OK"
        recs = h.scan()
        return ["| %d:%d|%s" % (p, s, d.hex()) for (p, s), d in recs], "OK %d rows" % len(recs)

    # -- chapter 6 -------------------------------------------------------
    def cmd_pool(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .pool pin|unpin|flush|clear")
        sub, args = toks[0], toks[1:]
        ok = {"pin": (1, 1), "unpin": (1, 2), "flush": (0, 0), "clear": (0, 0)}
        if sub not in ok:
            raise codec.syntax("unknown .pool subcommand: %s" % sub[:40])
        if not ok[sub][0] <= len(args) <= ok[sub][1]:
            raise codec.syntax(".pool %s takes %s argument(s)" % (sub, "1 or 2" if sub == "unpin" else ok[sub][0]))
        p = self.pool
        if sub in ("pin", "unpin"):
            pid = self._num(args[0], "page id")
            if sub == "unpin" and len(args) == 2 and args[1] != "dirty":
                raise codec.syntax("the optional second argument is the word dirty")
            if sub == "pin":
                p.pin(pid)
            else:
                p.unpin(pid, len(args) == 2)
            return [], "OK"
        if sub == "flush":
            n = p.flush()
            self.disk.sync()
            return [], "OK %d" % n
        n, dropped = p.clear()
        self.disk.sync()
        return [], "OK %d" % dropped

    # -- chapter 7 -------------------------------------------------------
    def cmd_table(self, rest):
        toks = rest.split()
        if not toks:
            raise codec.syntax("usage: .table create|list|describe|drop")
        sub, args = toks[0], toks[1:]
        cat = self.catalog
        if sub == "list":
            if args:
                raise codec.syntax(".table list takes no arguments")
            names = cat.names()
            return ["| " + n for n in names], "OK %d rows" % len(names)
        if sub in ("describe", "drop"):
            if len(args) != 1:
                raise codec.syntax(".table %s takes 1 argument" % sub)
            if sub == "drop":
                t = cat.get(args[0])
                self.indexes.drop_table(t)
                cat.drop(args[0])
                return [], "OK"
            t = cat.get(args[0])
            return ["| %s|%s" % (n, ty) for n, ty in t.cols], "OK %d rows" % len(t.cols)
        if sub == "create":
            if len(args) < 2:
                raise codec.syntax(".table create needs a name and at least one column")
            cat.check_ident(args[0], "a table name")
            cols, pk = [], []
            for a in args[1:]:
                parts = a.split(":")
                if len(parts) not in (2, 3) or not parts[1] or (len(parts) == 3 and parts[2] != "pk"):
                    raise codec.syntax("a column is <name>:<TYPE>[:pk], got %s" % a[:40])
                cat.check_ident(parts[0], "a column name")
                cols.append((parts[0], parts[1]))
                if len(parts) == 3:
                    pk.append(parts[0])
            cols = [(n, t.upper()) for n, t in cols]
            for _n, t in cols:
                codec.parse_types(t)
            if pk and self.indexes.name_taken(args[0] + "_pk"):
                raise codec.CodecError("name", "an index named %s_pk already exists" % args[0])
            t = cat.create(args[0], cols, pk)
            if pk:
                self.indexes.create(args[0] + "_pk", t, t.pk, ixmod.PRIMARY)
            return [], "OK"
        raise codec.syntax("unknown .table subcommand: %s" % sub[:40])

    def cmd_insert(self, rest):
        toks = codec.tokenize(rest)
        if not toks:
            raise codec.syntax("usage: .insert <table> <values...>")
        lits, bad = [], None
        for x in toks[1:]:
            try:
                lits.append(codec.parse_literal(x))
            except codec.CodecError as e:   # x'..' that is not UTF-8: a type error, reported after the name
                if e.category != "type":
                    raise
                bad = bad or e
        t = self.catalog.get(toks[0])
        if bad:
            raise bad
        vals = self.catalog.check_row(t, lits)
        if self.mvcc is not None:
            executor.Executor(self).validate(t, [(vals, None, None)], caps_first=True)
            return [], "OK %d:%d" % self.mvcc.insert_row(t, vals)
        self.indexes.check_insert(t, vals)
        rid = t.heap.insert(codec.enc_row(t.types, vals))
        self.indexes.add_row(t, vals, rid)
        return [], "OK %d:%d" % rid

    def cmd_scan(self, rest):
        toks = rest.split()
        if len(toks) != 1:
            raise codec.syntax("usage: .scan <table>")
        rows = self.catalog.scan(self.catalog.get(toks[0]))
        return ["| " + "|".join(r) for r in rows], "OK %d rows" % len(rows)

    # -- chapter 10 ------------------------------------------------------
    def cmd_index(self, rest):
        toks = rest.split()
        if not toks:
            raise codec.syntax("usage: .index create|drop|stats")
        sub, args = toks[0], toks[1:]
        ims = self.indexes
        if sub == "create":
            words = args[3:]
            if len(args) < 3 or len(words) > 2 or len(set(words)) != len(words) \
                    or any(w not in ("unique", "hash") for w in words):
                raise codec.syntax(".index create <name> <table> <col,...> [unique] [hash]")
            cols = args[2].split(",")
            if not all(cols) or len(set(cols)) != len(cols):
                raise codec.syntax("a column list is col,col,... without repeats")
            self.catalog.check_ident(args[0], "an index name")
            t = self.catalog.get(args[1])
            ims.create(args[0], t, cols, (ixmod.UNIQUE if "unique" in words else 0) | (ixmod.HASH if "hash" in words else 0))
            return [], "OK"
        if sub in ("drop", "stats"):
            if len(args) != 1:
                raise codec.syntax(".index %s takes 1 argument" % sub)
            if sub == "drop":
                ims.drop(args[0])
                return [], "OK"
            ix = ims.get(args[0])
            if ix.hash:
                g, b, sp, en, ov = ims.stats(ix)
                return ["| global_depth=%d" % g, "| buckets=%d" % b, "| splits=%d" % sp, "| entries=%d" % en,
                        "| overflow_pages=%d" % ov], "OK"
            h, n, l, k = ims.stats(ix)
            return ["| height=%d" % h, "| nodes=%d" % n, "| leaves=%d" % l, "| entries=%d" % k], "OK"
        raise codec.syntax("unknown .index subcommand: %s" % sub[:40])

    def _literals(self, toks):
        lits, bad = [], None
        for x in toks:
            try:
                lits.append(codec.parse_literal(x))
            except codec.CodecError as e:
                if e.category != "type":
                    raise
                bad = bad or e
        return lits, bad

    def cmd_lookup(self, rest):
        toks = codec.tokenize(rest)
        if len(toks) < 3:
            raise codec.syntax("usage: .lookup <table> <index> <values...>")
        lits, bad = self._literals(toks[2:])
        t = self.catalog.get(toks[0])
        ix = self.indexes.get(toks[1])
        if ix.table_id != t.id:
            raise codec.CodecError("name", "index %s is not on table %s" % (ix.name, t.name))
        if bad:
            raise bad
        res = self.indexes.lookup(t, ix, lits)
        return ["| %d:%d|%s" % (rid[0], rid[1], "|".join(cells)) for rid, cells in res], "OK %d rows" % len(res)

    def _live_row(self, t, rid):
        return codec.dec_row(t.types, t.heap.get(rid))

    def cmd_delete(self, rest):
        toks = rest.split()
        if len(toks) != 2:
            raise codec.syntax("usage: .delete <table> <rid>")
        rid = self._rid(toks[1])
        t = self.catalog.get(toks[0])
        old = self._live_row(t, rid)
        if self.mvcc is not None:
            self.mvcc.check_rows(t, [rid])
            self.mvcc.delete_row(t, rid)
            return [], "OK"
        t.heap.delete(rid)
        self.indexes.remove_row(t, old, rid)
        return [], "OK"

    def cmd_update(self, rest):
        toks = codec.tokenize(rest)
        if len(toks) < 3:
            raise codec.syntax("usage: .update <table> <rid> <values...>")
        rid = self._rid(toks[1])
        lits, bad = self._literals(toks[2:])
        t = self.catalog.get(toks[0])
        old = self._live_row(t, rid)
        if bad:
            raise bad
        new = self.catalog.check_row(t, lits)
        if self.mvcc is not None:
            self.mvcc.check_rows(t, [rid])
            executor.Executor(self).validate(t, [(new, old, rid)], caps_first=True)
            self.mvcc.update_row(t, rid, new)
            return [], "OK"
        self.indexes.check_update(t, old, new, rid)
        t.heap.update(rid, codec.enc_row(t.types, new))
        self.indexes.change_row(t, old, new, rid)
        return [], "OK"

    # -- chapter 8 -------------------------------------------------------
    def cmd_btree(self, rest):
        toks = codec.tokenize(rest)
        if not toks:
            raise codec.syntax("usage: .btree create|insert|get|delete|range|bulkload|stats|check")
        sub, args = toks[0], toks[1:]
        arities = {"create": 2, "insert": 3, "get": 2, "stats": 1, "check": 1, "delete": 2, "range": 3, "bulkload": 3}
        if sub not in arities:
            raise codec.syntax("unknown .btree subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".btree %s takes %d argument(s)" % (sub, arities[sub]))
        reg = self.btrees
        if sub == "create":
            self.catalog.check_ident(args[0], "a btree name")
            typ = args[1].upper()
            codec.parse_types(typ)
            if "," in typ:
                raise codec.type_err("one type expected")
            reg.create(args[0], typ)
            return [], "OK"
        lits, bad = [], None
        for x in args[1:]:
            if sub == "range" and x == "*":
                lits.append(None)
                continue
            try:
                lits.append(codec.parse_literal(x))
            except codec.CodecError as e:
                if e.category != "type":
                    raise
                bad = bad or e
        t = reg.get(args[0])
        if bad:
            raise bad
        if sub in ("stats", "check"):
            if sub == "check":
                t.check()
                return [], "OK"
            h, n, l, k = t.stats()
            return ["| height=%d" % h, "| nodes=%d" % n, "| leaves=%d" % l, "| keys=%d" % k], "OK"
        if sub == "bulkload":
            (k1, start), (k2, count) = lits
            if t.typ != "INTEGER":
                raise codec.type_err("bulkload needs an INTEGER tree")
            if k1 != "int" or k2 != "int" or count < 0 or not codec.INT64_MIN <= start <= codec.INT64_MAX \
                    or (count and start + count - 1 > codec.INT64_MAX):
                raise codec.type_err("bulkload takes an INTEGER start and a count with start + count - 1 in 64 bits")
            if not t.is_empty():
                raise codec.CodecError("constraint", "bulkload needs an empty tree")
            if count:
                t.bulkload(start, count)
            return [], "OK %d" % count
        if sub == "range":
            bounds = [None if l is None else codec.enc_key([t.typ], [codec.coerce(t.typ, l, False)]) for l in lits]
            rows = btmod.dec_key, t.range(*bounds)
            out = ["| %s|%d" % (codec.fmt_cell(t.typ, btmod.dec_key(t.typ, k)), v) for k, v in rows[1]]
            return out, "OK %d rows" % len(out)
        key = codec.enc_key([t.typ], [codec.coerce(t.typ, lits[0], False)])
        if sub == "delete":
            return [], "OK %d" % (1 if t.delete(key) else 0)
        if sub == "get":
            v = t.get(key)
            return (["| %d" % v], "OK 1 rows") if v is not None else ([], "OK 0 rows")
        kind, val = lits[1]
        if kind != "int" or not codec.INT64_MIN <= val <= codec.INT64_MAX:
            raise codec.type_err("a value is an INTEGER literal")
        t.insert(key, val)
        return [], "OK"

    # -- chapter 11 ------------------------------------------------------
    def cmd_hash(self, rest):
        toks = codec.tokenize(rest)
        if not toks:
            raise codec.syntax("usage: .hash create|insert|get|delete|stats")
        sub, args = toks[0], toks[1:]
        arities = {"create": 2, "insert": 3, "get": 2, "delete": 2, "stats": 1}
        if sub not in arities:
            raise codec.syntax("unknown .hash subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".hash %s takes %d argument(s)" % (sub, arities[sub]))
        hs = self.hashes
        if sub == "create":
            self.catalog.check_ident(args[0], "a hash index name")
            typ = args[1].upper()
            codec.parse_types(typ)
            if "," in typ:
                raise codec.type_err("one type expected")
            if hs.find(hashmod.STANDALONE, args[0]):
                raise codec.CodecError("name", "hash index %s already exists" % args[0])
            hs.create(hashmod.STANDALONE, args[0], typ)
            return [], "OK"
        lits, bad = self._literals(args[1:])
        t = hs.get(args[0])
        if bad:
            raise bad
        if sub == "stats":
            g, b, sp, en, ov = t.stats()
            return ["| global_depth=%d" % g, "| buckets=%d" % b, "| splits=%d" % sp, "| entries=%d" % en,
                    "| overflow_pages=%d" % ov], "OK"
        key = codec.enc_key([t.typ], [codec.coerce(t.typ, lits[0], False)])
        value = None
        if sub == "insert":
            kind, value = lits[1]
            if kind != "int" or not codec.INT64_MIN <= value <= codec.INT64_MAX:
                raise codec.type_err("a value is an INTEGER literal")
            if len(key) > self.pool.page_size // 4:
                raise codec.CodecError("capacity", "key is too large for %d-byte pages" % self.pool.page_size)
            if t.get(key):
                raise codec.CodecError("constraint", "duplicate key")
            t.insert(key, value)
            return [], "OK"
        if sub == "delete":
            return [], "OK %d" % (1 if t.delete(key) else 0)
        got = t.get(key)
        return (["| %d" % got[0]], "OK 1 rows") if got else ([], "OK 0 rows")

    TIMEOUT = object()

    def run(self, fd):
        buf = bytearray()
        eof = False

        def next_line(timeout):
            nonlocal eof
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                k = buf.find(b"\n")
                if k >= 0:
                    raw = bytes(buf[:k])
                    del buf[:k + 1]
                    return raw
                if eof:
                    if buf:
                        raw = bytes(buf)
                        buf.clear()
                        return raw
                    return None
                net = self.net
                if net is not None:
                    # chapter 22: the replication sockets are served in the gaps between commands
                    t = None if deadline is None else max(0.0, deadline - time.monotonic())
                    nt = net.timer()
                    if nt is not None:
                        t = nt if t is None else min(t, nt)
                    rr, ww, _ = select.select([fd] + net.rlist(), net.wlist(), [], t)
                    net.service(rr, ww)
                    if fd not in rr:
                        if deadline is not None and time.monotonic() >= deadline:
                            return self.TIMEOUT
                        continue
                elif timeout is not None:
                    ready, _, _ = select.select([fd], [], [], timeout)
                    if not ready:
                        return self.TIMEOUT
                chunk = os.read(fd, 65536)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)

        while True:
            timeout = None
            if self.group_deadline is not None:
                timeout = max(0.0, self.group_deadline - time.monotonic())
                if timeout == 0.0 and b"\n" not in buf:
                    self.close_group()
                    continue
            raw = next_line(timeout)
            if raw is self.TIMEOUT:
                self.close_group()
                continue
            if raw is None:
                break
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.syntax("request is not valid UTF-8")
                self.finish_command()
                continue
            if not line.strip(" \t"):
                continue
            self.handle(line)
            if self.done:
                break
        self.close_group()


def build_layers(srv):
    pool = srv.pool
    old = getattr(srv, "indexes", None)
    srv.heap = heap.Heap(pool)
    srv.catalog = catmod.Catalog(pool)
    if srv.mvcc is not None:
        srv.catalog.wrap = srv.mvcc.wrap
    srv.stats = statsmod.StatsStore(pool)
    srv.catalog.stats = srv.stats
    srv.btrees = btmod.Registry(pool)
    srv.hashes = hashmod.HashStore(pool)
    srv.indexes = ixmod.IndexManager(pool, srv.catalog, srv.hashes)
    if old is not None:
        srv.indexes.heap_reads = old.heap_reads


def parse_port(text, what):
    if not text.isdigit() or int(text) > 65535:
        raise ValueError("%s needs a port number from 0 to 65535" % what)
    return int(text)


def parse_source(text):
    host, sep, port = text.rpartition(":")
    if not sep or not host:
        raise ValueError("--replicate-from needs HOST:PORT")
    p = parse_port(port, "--replicate-from")
    if p == 0:
        raise ValueError("--replicate-from needs a port from 1 to 65535")
    return host, p


def main():
    sys.setrecursionlimit(1_000_000)   # deeply nested SQL (chapter 13)
    args = parse_args(sys.argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    tmp = None
    data_dir = args.data_dir
    if not data_dir:
        tmp = tempfile.TemporaryDirectory(prefix="byodb-")
        data_dir = tmp.name
    try:
        pool_size = int(args.pool_size) if args.pool_size is not None else 256
        if pool_size < 1:
            raise ValueError("--pool-size must be a positive integer")
        eviction = args.eviction or "clock"
        if eviction not in ("clock", "lru"):
            raise ValueError("--eviction must be clock or lru")
        page_size = int(args.page_size) if args.page_size else None
        def nonneg(v, name):
            n = int(v) if v else 0
            if n < 0:
                raise ValueError("%s must be a non-negative integer" % name)
            return n
        fault = pager.Fault(nonneg(args.crash_after_page_writes, "--crash-after-page-writes"),
                            nonneg(args.crash_after_wal_flushes, "--crash-after-wal-flushes"),
                            nonneg(args.torn_write_at, "--torn-write-at"))
        ckpt_bytes = nonneg(args.checkpoint_bytes, "--checkpoint-bytes") if args.checkpoint_bytes is not None \
            else 64 * 1024 * 1024
        escalation = nonneg(args.lock_escalation, "--lock-escalation") if args.lock_escalation is not None else 1000
        concurrency = args.concurrency if args.concurrency is not None else "locking"
        if concurrency not in ("locking", "mvcc"):
            raise ValueError("--concurrency must be locking or mvcc")
        listen_port = parse_port(args.listen, "--listen") if args.listen is not None else None
        source = parse_source(args.replicate_from) if args.replicate_from is not None else None
        disk = pager.DiskManager(data_dir, page_size, fault)
        fsync = (args.fsync or "on") != "off"
        disk.fsync = fsync
        wal = walmod.Wal(data_dir, fsync)
        records = wal.load()
        timelines = tlmod.Timelines(data_dir)
        role_file = os.path.join(data_dir, "role")  # chapter 23: present while the directory's last run was a primary's
        was_primary = os.path.exists(role_file)
        if source and not was_primary:
            records = wal.cut_unfinished(records)   # chapter 22: a statement of the primary that never finished was never applied
        # a directory last run as a primary may hold half a statement in its pages: chapter 21's full recovery (undo, CLRs) handles it
        if not source:
            with open(role_file, "w") as fh:
                fh.write("primary\n")
        if not records:
            wal.lsn = wal.flushed = max(wal.lsn, disk.lsn_floor())     # numbering never goes back, whatever happened to wal/
        timelines.reconcile(records, walmod.T_TIMELINE)
        wal.fault = fault
        rec = recmod.Recovery(disk, wal)
        recovery_stats = rec.run(records)   # chapter 21: analysis, redo, undo
        if source and was_primary:
            os.unlink(role_file)            # recovered in full: from here on this directory is a secondary's
        open_xids = rec.open_xids if concurrency == "mvcc" else []
        wal.flushes = 0
        disk.wal = wal
        group_us = max(0, int(args.group_commit_us)) if args.group_commit_us else 0
    except (pager.StartupError, ValueError, OSError) as e:
        print("byodb: cannot open database: %s" % e, file=sys.stderr)
        return 1
    srv = Server(args, sys.stdout)
    srv.disk = disk
    srv.timelines = timelines
    srv.wal, srv.group_us = wal, group_us
    srv.lm = lockmod.LockManager(escalation)
    if concurrency == "mvcc":
        srv.mvcc = mvccmod.Mvcc(srv)
        srv.lm.off = True
    srv.txn = txnmod.Txn(srv)
    srv.sessions = {1: srv.txn}
    srv.recovery_stats, srv.ckpt_bytes = recovery_stats, ckpt_bytes
    srv.pool = pool = poolmod.BufferPool(disk, pool_size, eviction)
    pool.wal = wal
    build_layers(srv)
    srv.temp = sortagg.TempSpace(data_dir, disk.page_size)
    srv.agg_mode = "auto"
    srv.join_mode = "auto"
    srv.opt = True
    try:
        srv.work_mem = max(3, int(args.work_mem)) if args.work_mem is not None else 64
    except ValueError:
        srv.work_mem = 64
    try:
        if listen_port is not None or source:
            srv.repl = replmod.Replication(srv, listen_port, source, args.sync_commit)
            srv.repl.start()
            srv.net = srv.repl if srv.repl.active() else None
            if source:
                srv.repl.remote_active = set(open_xids)
    except (pager.StartupError, OSError) as e:
        print("byodb: cannot open database: %s" % e, file=sys.stderr)
        return 1
    try:
        if open_xids and not source:
            srv.mvcc.abort_open(open_xids)   # chapter 26: transactions that were in progress at the crash are rolled back
        srv.finish_command()                 # whatever opening the catalog logged is its own commit
        srv.run(sys.stdin.fileno())
    finally:
        try:
            if srv.repl is not None and srv.repl.diverged:
                disk.close()                 # chapter 23: a diverged process writes nothing and leaves wal/ as it found it
            else:
                srv.abort_all()              # chapter 24: work that was never committed is not committed by leaving
                srv.close_group()
                if srv.repl is not None:
                    srv.repl.shutdown()
                pool.flush()
                wal.flush()
                disk.set_lsn_floor(wal.lsn)
                disk.close()
                wal.retire()                 # every page is in the data file: the log is no longer needed
        finally:
            if srv.repl is not None:
                srv.repl.close()
        if tmp:
            tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
