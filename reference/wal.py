"""Chapter 20: the write-ahead log.

Files: DATA_DIR/wal/wal-<first lsn, 16 digits>.log, each at most 1 MiB (a segment holds at least one record).
The files hold nothing but records. A record is  u32 body length | u32 crc32(body) | body,  with
body = u64 lsn | u8 type | payload. The LSN of a record is a sequence number: 1 for the first record ever, then +1.

Types and payloads (all little endian; offsets of PAGE and CLR runs are physical offsets in the page):
  PAGE   (1)  u32 page | u16 nruns | per run: u32 offset | u32 n_after | u32 n_before | after | before
  ALLOC  (2)  u32 page | u32 page count after | u32 free-list head after | u8 reused (1: popped from the free list)
  FREE   (3)  u32 page | u32 previous free-list head | the page's payload before the free (P - 12 bytes; redo makes the
                payload the 4-byte pointer plus zeros)
  COMMIT (4)  (empty)
Chapter 21:
  FPI    (5)  u32 page | the whole page image as it was before the page's first change since the last checkpoint
  CLR    (6)  u32 page | u64 undo_next | u8 inner (1 PAGE as above with no before bytes, 10 SETHDR) | inner payload
                SETHDR: u32 page count | u32 free-list head | u32 n | n bytes that become the page's payload (zero padded)
  ABORT  (7)  (empty) ends a statement whose undo is complete
  CKPT_BEGIN (8)  (empty)
  CKPT_END   (9)  u64 LSN of the matching CKPT_BEGIN
Chapter 23:
  TIMELINE  (11)  u32 id of the timeline that starts with this record (the first record of a promoted primary)
Chapter 24:
  BEGIN     (12)  u64 transaction id; written lazily, just before the first record an explicit transaction appends

Recovery (chapter 21, recovery.py): analysis, redo from the last complete checkpoint, undo of the unfinished
transaction (one statement in autocommit, chapter 24: all the statements since BEGIN) with CLRs. A graceful shutdown flushes every page and retires the log (an empty segment named after
the next LSN keeps the numbering going).
"""
import os
import struct
import time
import zlib

import pager

SEGMENT_MAX = 1 << 20
T_PAGE, T_ALLOC, T_FREE, T_COMMIT = 1, 2, 3, 4
T_FPI, T_CLR, T_ABORT, T_CKPT_BEGIN, T_CKPT_END = 5, 6, 7, 8, 9
T_SETHDR = 10          # inner operation of a CLR
T_TIMELINE = 11
T_BEGIN = 12
T_STMT = 13            # chapter 26 (mvcc): the end of a statement of an open transaction
NAMES = {T_PAGE: "PAGE", T_ALLOC: "ALLOC", T_FREE: "FREE", T_COMMIT: "COMMIT", T_FPI: "FPI", T_CLR: "CLR",
         T_ABORT: "ABORT", T_CKPT_BEGIN: "CKPT_BEGIN", T_CKPT_END: "CKPT_END", T_TIMELINE: "TIMELINE", T_BEGIN: "BEGIN", T_STMT: "STMT"}
NO_PAGE = (T_COMMIT, T_ABORT, T_CKPT_BEGIN, T_CKPT_END, T_TIMELINE, T_BEGIN, T_STMT)
UNTRACKED = (T_CKPT_BEGIN, T_CKPT_END, T_TIMELINE)
ENDS_STATEMENT = (T_COMMIT, T_ABORT, T_TIMELINE, T_STMT)
BATCH_END = (T_COMMIT, T_ABORT, T_CKPT_BEGIN, T_CKPT_END, T_TIMELINE, T_STMT)
FRAME = struct.Struct("<II")
BODY = struct.Struct("<QB")
PAGE_HEAD = struct.Struct("<IH")
RUN_HEAD = struct.Struct("<III")
BLOCK = 32
GAP = 16


def diff_runs(old, new, base):
    """Runs (offset, after, before) where `new` differs from `old`; runs closer than GAP bytes are merged."""
    n = len(new)
    if old == new:
        return []
    spans = []
    for b in range(0, n, BLOCK):
        if old[b:b + BLOCK] != new[b:b + BLOCK]:
            e = min(b + BLOCK, n)
            if spans and spans[-1][1] == b:
                spans[-1][1] = e
            else:
                spans.append([b, e])
    runs = []
    for s, e in spans:
        while old[s] == new[s]:
            s += 1
        while old[e - 1] == new[e - 1]:
            e -= 1
        if runs and s - runs[-1][1] <= GAP:
            runs[-1][1] = e
        else:
            runs.append([s, e])
    return [(base + s, bytes(new[s:e]), bytes(old[s:e])) for s, e in runs]


class InjectedFailure(pager.PagerError):
    """Chapter 24: the failure `.fail after n` asks for."""


class Wal:
    def __init__(self, data_dir, fsync=True):
        self.dir = os.path.join(data_dir, "wal")
        os.makedirs(self.dir, exist_ok=True)
        self.fsync = fsync
        self.flushes = 0
        self.lsn = 0
        self.flushed = 0
        self.buf = bytearray()
        self.fd = None
        self.seg_size = 0
        self.nrecords = 0
        self.nbytes = 0
        self.uncommitted = False
        self.fpi_done = set()     # pages whose before-image is already in the log since the last checkpoint
        self.fault = None
        self.since_ckpt = 0       # bytes appended since the last checkpoint began
        self.on_flush = None      # chapter 22: called with the bytes of the records each flush made durable
        self.track = []           # chapter 24: (lsn, type, payload) of the records since the last COMMIT or ABORT (an FPI keeps no payload)
        self.begin_txid = None    # chapter 24: an explicit transaction whose BEGIN record is not written yet
        self.last_end = 0         # chapter 24: LSN of the last COMMIT or ABORT
        self.fail_after = 0       # chapter 24: `.fail after n`: the n-th page-changing record fails (0: not armed)

    # -- files ------------------------------------------------------------
    def _segments(self):
        return sorted(f for f in os.listdir(self.dir) if f.startswith("wal-") and f.endswith(".log"))

    def _path(self, name):
        return os.path.join(self.dir, name)

    @staticmethod
    def _fsync_dir(d):
        try:
            fd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    @staticmethod
    def parse(data, pos=0):
        """Yield (lsn, type, payload, size) for each intact record of `data`, stopping at the first damaged one."""
        n = len(data)
        while pos + FRAME.size + BODY.size <= n:
            ln, crc = FRAME.unpack_from(data, pos)
            end = pos + FRAME.size + ln
            if ln < BODY.size or end > n:
                return
            body = bytes(data[pos + FRAME.size:end])
            if zlib.crc32(body) != crc:
                return
            lsn, typ = BODY.unpack_from(body, 0)
            yield lsn, typ, body[BODY.size:], end - pos
            pos = end

    def load(self):
        """Read the retained log and cut a damaged tail; return every intact record (recovery decides what to redo and undo)."""
        recs = []            # (lsn, type, payload, size)
        cuts = []            # per record: (segment name, start offset)
        segs = self._segments()
        last_lsn_by_name = 0
        broken = False
        for name in segs:
            if broken:
                os.unlink(self._path(name))
                continue
            first = int(name[4:-4])
            last_lsn_by_name = first - 1
            with open(self._path(name), "rb") as fh:
                data = fh.read()
            pos = 0
            for lsn, typ, payload, size in self.parse(data):
                if recs and lsn != recs[-1][0] + 1:
                    break
                recs.append((lsn, typ, payload, size))
                cuts.append((name, pos))
                pos += size
            if pos != len(data):
                with open(self._path(name), "r+b") as fh:
                    fh.truncate(pos)
                broken = True
        self.nrecords = len(recs)
        self.nbytes = sum(r[3] for r in recs)
        if recs:
            self.lsn = recs[-1][0]
        else:
            segs = self._segments()
            self.lsn = (int(segs[-1][4:-4]) - 1) if segs else last_lsn_by_name
        self.flushed = self.lsn
        segs = self._segments()
        if segs:
            self.fd = os.open(self._path(segs[-1]), os.O_WRONLY | os.O_APPEND)
            self.seg_size = os.fstat(self.fd).st_size
            if self.seg_size >= SEGMENT_MAX:
                os.close(self.fd)
                self.fd, self.seg_size = None, 0
        return recs

    def read_all(self):
        """Every retained record (flushed or not), for `.wal dump`."""
        data = b""
        for name in self._segments():
            with open(self._path(name), "rb") as fh:
                data += fh.read()
        data += bytes(self.buf)
        return list(self.parse(data))

    # -- appending ----------------------------------------------------------
    def _append(self, typ, payload):
        self.lsn += 1
        body = BODY.pack(self.lsn, typ) + payload
        frame = FRAME.pack(len(body), zlib.crc32(body)) + body
        if self.fd is not None and self.seg_size + len(self.buf) + len(frame) > SEGMENT_MAX \
                and self.seg_size + len(self.buf) > 0:
            self.flush()
            os.close(self.fd)
            self.fd, self.seg_size = None, 0
        if self.fd is None:
            path = self._path("wal-%016d.log" % self.lsn)
            self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            self.seg_size = 0
            if self.fsync:
                self._fsync_dir(self.dir)
        self.buf += frame
        self.nrecords += 1
        self.nbytes += len(frame)
        self.since_ckpt += len(frame)
        if typ in (T_COMMIT, T_ABORT, T_STMT):
            self.track = []
            self.last_end = self.lsn
        elif typ not in UNTRACKED:
            self.track.append((self.lsn, typ, b"" if typ == T_FPI else payload))
        return self.lsn

    # -- chapter 24 -----------------------------------------------------------
    def _before_change(self):
        """Called before the first record of any change: writes the BEGIN of a transaction that has not logged yet."""
        if self.begin_txid is not None:
            txid, self.begin_txid = self.begin_txid, None
            self._append(T_BEGIN, struct.pack("<Q", txid))
            self.uncommitted = True

    def _check_fail(self):
        if self.fail_after:
            self.fail_after -= 1
            if self.fail_after == 0:
                raise InjectedFailure("io", "injected failure")

    def log_page(self, pid, runs):
        self._check_fail()
        self._before_change()
        parts = [PAGE_HEAD.pack(pid, len(runs))]
        for off, after, before in runs:
            parts.append(RUN_HEAD.pack(off, len(after), len(before)))
            parts.append(after)
            parts.append(before)
        self.uncommitted = True
        return self._append(T_PAGE, b"".join(parts))

    def log_alloc(self, pid, count_after, head_after, reused):
        self._check_fail()
        self._before_change()
        self.uncommitted = True
        self.fpi_done.add(pid)
        return self._append(T_ALLOC, struct.pack("<IIIB", pid, count_after, head_after, reused))

    def log_free(self, pid, prev_head, old_payload):
        self._check_fail()
        self._before_change()
        self.uncommitted = True
        self.fpi_done.add(pid)
        return self._append(T_FREE, struct.pack("<II", pid, prev_head) + old_payload)

    def log_commit(self, xid=None):
        lsn = self._append(T_COMMIT, b"" if xid is None else struct.pack("<Q", xid))
        self.uncommitted = False
        return lsn

    # -- chapter 26 (mvcc) -------------------------------------------------------
    def log_begin_now(self):
        """The transaction id of an mvcc transaction is the LSN of its BEGIN record, written just before its first row change."""
        self._check_fail()
        lsn = self._append(T_BEGIN, struct.pack("<Q", self.lsn + 1))
        self.uncommitted = True
        return lsn

    def log_stmt(self):
        lsn = self._append(T_STMT, b"")
        self.uncommitted = False
        return lsn

    def fpi_before(self, pid, img):
        """The first change to a page since the last checkpoint is preceded by a record holding the page as it was."""
        if pid in self.fpi_done:
            return
        self._before_change()
        self.fpi_done.add(pid)
        self.uncommitted = True
        self._append(T_FPI, struct.pack("<I", pid) + bytes(img))

    def log_clr_page(self, pid, undo_next, runs):
        parts = [struct.pack("<IQBH", pid, undo_next, T_PAGE, len(runs))]
        for off, after in runs:
            parts.append(RUN_HEAD.pack(off, len(after), 0))
            parts.append(after)
        return self._append(T_CLR, b"".join(parts))

    def log_clr_hdr(self, pid, undo_next, count, head, payload):
        return self._append(T_CLR, struct.pack("<IQBIII", pid, undo_next, T_SETHDR, count, head, len(payload)) + payload)

    def log_abort(self, xid=None):
        lsn = self._append(T_ABORT, b"" if xid is None else struct.pack("<Q", xid))
        self.uncommitted = False
        return lsn

    def log_ckpt_begin(self):
        self.since_ckpt = 0
        return self._append(T_CKPT_BEGIN, b"")

    def log_timeline(self, tl):
        return self._append(T_TIMELINE, struct.pack("<I", tl))

    def log_ckpt_end(self, begin_lsn):
        return self._append(T_CKPT_END, struct.pack("<Q", begin_lsn))

    def truncate_before(self, lsn):
        """Delete the segments that hold only records older than `lsn` (a segment is deleted if the next one starts at or before it)."""
        segs = self._segments()
        gone = [segs[i] for i in range(len(segs) - 1) if int(segs[i + 1][4:-4]) <= lsn]
        for name in gone:
            os.unlink(self._path(name))
        if gone and self.fsync:
            self._fsync_dir(self.dir)
        if gone:
            recs = self.read_all_flushed()
            self.nrecords = len(recs)
            self.nbytes = sum(r[3] for r in recs) + len(self.buf)

    def read_all_flushed(self):
        data = b""
        for name in self._segments():
            with open(self._path(name), "rb") as fh:
                data += fh.read()
        return list(self.parse(data))

    def flush(self):
        if not self.buf:
            return
        self._write_all()
        if self.fsync:
            os.fsync(self.fd)
        self.seg_size += len(self.buf)
        shipped = bytes(self.buf) if self.on_flush is not None else None
        self.buf.clear()
        self.flushes += 1
        self.flushed = self.lsn
        if self.fault is not None:
            self.fault.wal_flushed()
        if shipped is not None:
            self.on_flush(shipped, self.lsn)

    def _write_all(self):
        view = memoryview(bytes(self.buf))
        while view:
            n = os.write(self.fd, view)
            view = view[n:]

    def flush_to(self, lsn):
        if lsn > self.flushed:
            self.flush()

    # -- chapter 22: replication -----------------------------------------------------
    def oldest_lsn(self):
        """The LSN the first retained segment starts at (an empty log: the next LSN)."""
        segs = self._segments()
        return int(segs[0][4:-4]) if segs else self.lsn + 1

    def read_from(self, lsn):
        """The raw frames of every flushed record with LSN >= lsn, as [(lsn, frame bytes)]; `lsn` must be retained."""
        segs = self._segments()
        first = 0
        for i, name in enumerate(segs):
            if int(name[4:-4]) <= lsn:
                first = i
        out = []
        for name in segs[first:]:
            with open(self._path(name), "rb") as fh:
                data = fh.read()
            pos = 0
            for rl, _typ, _payload, size in self.parse(data):
                if rl >= lsn:
                    out.append((rl, data[pos:pos + size]))
                pos += size
        return out

    def append_received(self, lsn, typ, payload):
        """A secondary appends the primary's record under the primary's LSN (the LSNs of the two logs are the same numbers)."""
        self.lsn = lsn - 1
        return self._append(typ, payload)

    def _reopen_tail(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        recs = self.read_all_flushed()
        self.nrecords = len(recs)
        self.nbytes = sum(r[3] for r in recs)
        segs = self._segments()
        if segs:
            self.fd = os.open(self._path(segs[-1]), os.O_WRONLY | os.O_APPEND)
            self.seg_size = os.fstat(self.fd).st_size
            if self.seg_size >= SEGMENT_MAX:
                os.close(self.fd)
                self.fd, self.seg_size = None, 0

    def cut_after(self, keep):
        """Remove every record with LSN > keep from the files (the buffer must be empty) and make `keep` the last LSN."""
        broken = False
        for name in self._segments():
            path = self._path(name)
            if broken:
                os.unlink(path)
                continue
            with open(path, "rb") as fh:
                data = fh.read()
            pos = 0
            for lsn, _typ, _payload, size in self.parse(data):
                if lsn > keep:
                    break
                pos += size
            if pos < len(data):
                with open(path, "r+b") as fh:
                    fh.truncate(pos)
                broken = True
        self.lsn = self.flushed = keep
        self.track = []
        self._reopen_tail()

    def cut_unfinished(self, recs):
        """Secondary start: a statement whose COMMIT or ABORT never arrived was never applied; drop it from the log (the primary sends it again)."""
        bounds = BATCH_END
        last = -1
        for i, r in enumerate(recs):
            if r[1] in bounds:
                last = i
        if last == len(recs) - 1:
            return recs
        keep = recs[last][0] if last >= 0 else recs[0][0] - 1
        self.cut_after(keep)
        return recs[:last + 1]

    def reset_to(self, lsn):
        """Forget the whole log; the next record will be lsn + 1 (a base snapshot taken at `lsn` was installed)."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.buf.clear()
        for name in self._segments():
            os.unlink(self._path(name))
        self.lsn = self.flushed = lsn
        self.nrecords = self.nbytes = 0
        self.seg_size = 0
        self.fpi_done.clear()
        self.uncommitted = False
        self.track = []
        self.begin_txid = None

    def start_segment_after(self, lsn):
        fd = os.open(self._path("wal-%016d.log" % (lsn + 1)), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.close(fd)
        if self.fsync:
            self._fsync_dir(self.dir)

    # -- retiring ---------------------------------------------------------
    def retire(self):
        """Graceful shutdown, after every page is in the data file: the log is no longer needed."""
        self.flush()
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        old = self._segments()
        new = "wal-%016d.log" % (self.lsn + 1)
        fd = os.open(self._path(new), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.close(fd)
        if self.fsync:
            self._fsync_dir(self.dir)
        for name in old:
            if name != new:
                os.unlink(self._path(name))
        self.nrecords = self.nbytes = 0
