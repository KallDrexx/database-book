"""Chapter 20: the write-ahead log.

Files: DATA_DIR/wal/wal-<first lsn, 16 digits>.log, each at most 1 MiB (a segment holds at least one record).
The files hold nothing but records. A record is  u32 body length | u32 crc32(body) | body,  with
body = u64 lsn | u8 type | payload. The LSN of a record is a sequence number: 1 for the first record ever, then +1.

Types and payloads (all little endian):
  PAGE   (1)  u32 page | u16 nruns | per run: u32 offset | u32 n_after | u32 n_before | after | before
  ALLOC  (2)  u32 page | u32 page count after | u32 free-list head after
  FREE   (3)  u32 page | u32 previous free-list head
  COMMIT (4)  (empty)

Recovery (redo from the start): read every record up to the first damaged one, drop the records after the last
COMMIT, apply the rest in order. A graceful shutdown flushes every page and retires the log (an empty segment
named after the next LSN keeps the numbering going).
"""
import os
import struct
import time
import zlib

SEGMENT_MAX = 1 << 20
T_PAGE, T_ALLOC, T_FREE, T_COMMIT = 1, 2, 3, 4
NAMES = {T_PAGE: "PAGE", T_ALLOC: "ALLOC", T_FREE: "FREE", T_COMMIT: "COMMIT"}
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
        self.page_lsn = {}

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
        """Read the retained log, cut a damaged tail and everything after the last COMMIT; return the records to redo."""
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
        keep = len(recs)
        while keep and recs[keep - 1][1] != T_COMMIT:
            keep -= 1
        if keep < len(recs):
            name, pos = cuts[keep]
            with open(self._path(name), "r+b") as fh:
                fh.truncate(pos)
            for later in self._segments():
                if later > name:
                    os.unlink(self._path(later))
            recs = recs[:keep]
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
        return self.lsn

    def log_page(self, pid, runs):
        parts = [PAGE_HEAD.pack(pid, len(runs))]
        for off, after, before in runs:
            parts.append(RUN_HEAD.pack(off, len(after), len(before)))
            parts.append(after)
            parts.append(before)
        self.uncommitted = True
        lsn = self._append(T_PAGE, b"".join(parts))
        self.page_lsn[pid] = lsn
        return lsn

    def log_alloc(self, pid, count_after, head_after):
        self.uncommitted = True
        lsn = self._append(T_ALLOC, struct.pack("<III", pid, count_after, head_after))
        self.page_lsn[pid] = lsn
        return lsn

    def log_free(self, pid, prev_head):
        self.uncommitted = True
        lsn = self._append(T_FREE, struct.pack("<II", pid, prev_head))
        self.page_lsn[pid] = lsn
        return lsn

    def log_commit(self):
        lsn = self._append(T_COMMIT, b"")
        self.uncommitted = False
        return lsn

    def flush(self):
        if not self.buf:
            return
        self._write_all()
        if self.fsync:
            os.fsync(self.fd)
        self.seg_size += len(self.buf)
        self.buf.clear()
        self.flushes += 1
        self.flushed = self.lsn

    def _write_all(self):
        view = memoryview(bytes(self.buf))
        while view:
            n = os.write(self.fd, view)
            view = view[n:]

    def flush_to(self, lsn):
        if lsn > self.flushed:
            self.flush()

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
        self.page_lsn.clear()


def redo(disk, records, wal):
    """Apply the records in order to the data file (not counted as I/O) and rebuild the page-LSN table."""
    import pager
    fd, ps = disk.fd, disk.page_size
    count, head = disk.count, disk.free_head
    for lsn, typ, payload, _ in records:
        if typ == T_PAGE:
            pid, nruns = PAGE_HEAD.unpack_from(payload, 0)
            pos = PAGE_HEAD.size
            for _ in range(nruns):
                off, na, nb = RUN_HEAD.unpack_from(payload, pos)
                pos += RUN_HEAD.size
                os.pwrite(fd, payload[pos:pos + na], pid * ps + off)
                pos += na + nb
            wal.page_lsn[pid] = lsn
        elif typ == T_ALLOC:
            pid, count, head = struct.unpack("<III", payload)
            os.pwrite(fd, bytes(ps), pid * ps)
            wal.page_lsn[pid] = lsn
        elif typ == T_FREE:
            pid, prev = struct.unpack("<II", payload)
            os.pwrite(fd, struct.pack("<I", prev), pid * ps)
            head = pid
            wal.page_lsn[pid] = lsn
    if records:
        os.pwrite(fd, pager.HEADER.pack(pager.MAGIC, ps, count, head), 0)
        os.ftruncate(fd, count * ps)
        disk.count, disk.free_head = count, head
