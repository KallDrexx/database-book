"""Chapter 21: crash recovery (ARIES-lite) and checkpoints.

Analysis  find the last complete checkpoint (its CKPT_BEGIN is where redo starts) and the unfinished statement, if any:
          the page-changing records after the last COMMIT or ABORT.
Redo      repeat history from the checkpoint: for each record, read its page; apply the record if the page does not have it
          yet (page-LSN < record LSN). A full-page image restores a page whose checksum fails (a torn write).
Undo      walk the unfinished statement backwards, reverting each change with its before-image, logging a compensation
          record (CLR) first; finish with an ABORT record.

Recovery works on the data file directly through a small page cache; the buffer pool does not exist yet.
"""
import os
import struct

import pager
import wal as W

CACHE_LIMIT = 64


class Entry:
    __slots__ = ("img", "dirty", "bad")

    def __init__(self, img, bad):
        self.img, self.dirty, self.bad = img, False, bad


class Recovery:
    def __init__(self, disk, wal):
        self.disk, self.wal = disk, wal
        self.cache = {}
        self.count, self.head = disk.count, disk.free_head
        self.stats = {"redo_records": 0, "redo_skipped": 0, "undo_records": 0, "start_lsn": 0, "torn_pages": 0}
        self.hdr_dirty = False
        self.open_xids = []      # chapter 26 (mvcc): transactions with a BEGIN and no COMMIT or ABORT in the log

    # -- the page cache ------------------------------------------------------------
    def get(self, pid):
        e = self.cache.get(pid)
        if e is None:
            if len(self.cache) >= CACHE_LIMIT:
                self._evict()
            img = self.disk.peek(pid)
            bad = not pager.intact(pid, img)
            if bad:
                self.stats["torn_pages"] += 1
            e = self.cache[pid] = Entry(img, bad)
        return e

    def _write(self, pid, e):
        self.wal.flush_to(pager.page_lsn_of(pid, e.img))      # the WAL rule holds in recovery too
        self.disk.write_image(pid, e.img, None, counted=False)
        e.dirty = False

    def _evict(self):
        pid = next(iter(self.cache))
        e = self.cache[pid]
        if e.dirty:
            self._write(pid, e)
        del self.cache[pid]

    def _set_header(self, count, head):
        self.count, self.head = count, head
        self.hdr_dirty = True

    def _flush_all(self):
        if self.hdr_dirty:
            e = self.get(0)
            if e.bad:
                self._need_image(0)
            e.img[:pager.HEADER.size] = pager.HEADER.pack(pager.MAGIC, self.disk.page_size, self.count, self.head)
            e.dirty = True
        for pid in sorted(self.cache):
            e = self.cache[pid]
            if e.dirty and pid < self.count:
                self._write(pid, e)
        self.disk.count, self.disk.free_head = self.count, self.head
        os.ftruncate(self.disk.fd, self.count * self.disk.page_size)
        if self.disk.fsync:
            os.fsync(self.disk.fd)

    @staticmethod
    def _need_image(pid):
        raise pager.StartupError("page %d fails its checksum and the log holds no image to repair it" % pid)

    @staticmethod
    def _lsn(pid, e):
        return pager.page_lsn_of(pid, e.img)

    @staticmethod
    def _setlsn(pid, e, lsn):
        struct.pack_into("<Q", e.img, pager.prefix_off(pid), lsn)
        e.dirty = True

    # -- redo ----------------------------------------------------------------------
    @staticmethod
    def _runs(payload, pos):
        """Runs of a PAGE-style payload from `pos`: [(offset, after, before)]."""
        n = struct.unpack_from("<H", payload, pos)[0]
        pos += 2
        out = []
        for _ in range(n):
            off, na, nb = W.RUN_HEAD.unpack_from(payload, pos)
            pos += W.RUN_HEAD.size
            out.append((off, payload[pos:pos + na], payload[pos + na:pos + na + nb]))
            pos += na + nb
        return out

    def _apply_runs(self, pid, lsn, runs):
        e = self.get(pid)
        if e.bad:
            self._need_image(pid)
        if self._lsn(pid, e) >= lsn:
            self.stats["redo_skipped"] += 1
            return
        for off, after, _ in runs:
            e.img[off:off + len(after)] = after
        self._setlsn(pid, e, lsn)
        self.stats["redo_records"] += 1

    def _set_payload(self, pid, lsn, payload):
        """Make `payload` (zero padded) the page's payload unless the page already has this record. Self-contained: it repairs
        a torn page too."""
        if pid >= self.count or pid == 0:
            return False
        e = self.get(pid)
        if not e.bad and self._lsn(pid, e) >= lsn:
            return False
        e.img[pager.PREFIX:] = payload + bytes(self.disk.usable - len(payload))
        e.bad = False
        self._setlsn(pid, e, lsn)
        return True

    def redo(self, lsn, typ, payload):
        st = self.stats
        if typ == W.T_PAGE:
            pid = struct.unpack_from("<I", payload, 0)[0]
            self._apply_runs(pid, lsn, self._runs(payload, 4))
        elif typ == W.T_FPI:
            pid = struct.unpack_from("<I", payload, 0)[0]
            e = self.get(pid)
            if e.bad:                                   # a torn page: the image repairs it
                e.img[:] = payload[4:4 + self.disk.page_size]
                e.bad = False
                self._setlsn(pid, e, lsn)
                st["redo_records"] += 1
            else:
                st["redo_skipped"] += 1
        elif typ == W.T_ALLOC:
            pid, count, head, _reused = struct.unpack_from("<IIIB", payload, 0)
            self._set_header(count, head)
            e = self.get(pid)
            if e.bad or self._lsn(pid, e) < lsn:
                e.img[:] = bytes(self.disk.page_size)
                e.bad = False
                self._setlsn(pid, e, lsn)
                st["redo_records"] += 1
            else:
                st["redo_skipped"] += 1
        elif typ == W.T_FREE:
            pid, prev = struct.unpack_from("<II", payload, 0)
            self._set_header(self.count, pid)
            if self._set_payload(pid, lsn, struct.pack("<I", prev)):
                st["redo_records"] += 1
            else:
                st["redo_skipped"] += 1
        elif typ == W.T_CLR:
            pid, _undo_next, inner = struct.unpack_from("<IQB", payload, 0)
            if inner == W.T_PAGE:
                self._apply_runs(pid, lsn, self._runs(payload, 13))
            else:
                count, head, n = struct.unpack_from("<III", payload, 13)
                body = payload[25:25 + n]
                self._set_header(count, head)
                for p in [q for q in self.cache if q >= count]:
                    del self.cache[p]
                if n and self._set_payload(pid, lsn, body):
                    st["redo_records"] += 1
                else:
                    st["redo_skipped"] += 1

    # -- undo ----------------------------------------------------------------------
    def undo(self, recs):
        """`recs`: the page-changing records of the unfinished statement, oldest first. Returns after logging the ABORT."""
        by = {r[0]: r for r in recs}
        prev = {r[0]: (recs[i - 1][0] if i else 0) for i, r in enumerate(recs)}
        cur = recs[-1][0]
        w = self.wal
        while cur:
            _lsn, typ, payload, _ = by[cur]
            if typ == W.T_CLR:
                nxt = struct.unpack_from("<IQ", payload, 0)[1]
                cur = nxt if nxt in by else 0
            elif typ == W.T_FPI:
                cur = prev[cur]
            else:
                self._undo_one(typ, payload, prev[cur])
                self.stats["undo_records"] += 1
                if self.stats["undo_records"] % 16 == 0:      # progress reaches the log in batches: a crash resumes from here
                    w.flush()
                cur = prev[cur]
        w.log_abort()
        w.flush()

    def _undo_one(self, typ, payload, undo_next):
        w = self.wal
        if typ == W.T_PAGE:
            pid = struct.unpack_from("<I", payload, 0)[0]
            full = self._runs(payload, 4)
            if any(len(b) != len(a) for _o, a, b in full):
                raise pager.StartupError("a log record without before-images cannot be undone")
            runs = [(off, before) for off, _a, before in full]
            clr = w.log_clr_page(pid, undo_next, runs)
            e = self.get(pid)
            if e.bad:
                self._need_image(pid)
            for off, before in runs:
                e.img[off:off + len(before)] = before
            self._setlsn(pid, e, clr)
        elif typ == W.T_ALLOC:
            pid, count, head, reused = struct.unpack_from("<IIIB", payload, 0)
            if reused:
                ncount, nhead, ptr = count, pid, struct.pack("<I", head)
            else:
                ncount, nhead, ptr = count - 1, head, b""
            clr = w.log_clr_hdr(pid, undo_next, ncount, nhead, ptr)
            self._set_header(ncount, nhead)
            for p in [q for q in self.cache if q >= ncount]:
                del self.cache[p]
            if ptr:
                self._set_payload(pid, clr, ptr)
        elif typ == W.T_FREE:
            pid, prev_head = struct.unpack_from("<II", payload, 0)
            old = payload[8:]
            clr = w.log_clr_hdr(pid, undo_next, self.count, prev_head, old)
            self._set_header(self.count, prev_head)
            self._set_payload(pid, clr, old)

    # -- the whole of recovery ---------------------------------------------------------
    def run(self, recs):
        w = self.wal
        w.fault = self.disk.fault
        if not recs:
            return self.stats
        # analysis
        start = recs[0][0]
        for lsn, typ, payload, _ in recs:
            if typ == W.T_CKPT_END:
                start = max(start, struct.unpack_from("<Q", payload, 0)[0])
        ends = [i for i, r in enumerate(recs) if r[1] in W.ENDS_STATEMENT]
        last_end = ends[-1] if ends else -1
        loser = [r for r in recs[last_end + 1:] if r[1] in (W.T_PAGE, W.T_ALLOC, W.T_FREE, W.T_FPI, W.T_CLR)]
        self.stats["start_lsn"] = start
        opened = set()
        for _lsn, typ, payload, _ in recs:
            if typ == W.T_BEGIN:
                opened.add(struct.unpack_from("<Q", payload, 0)[0])
            elif typ in (W.T_COMMIT, W.T_ABORT) and len(payload) == 8:
                opened.discard(struct.unpack_from("<Q", payload, 0)[0])
        self.open_xids = sorted(opened)
        w.since_ckpt = sum(r[3] for r in recs if r[0] >= start)
        # redo
        for lsn, typ, payload, _ in recs:
            if lsn >= start:
                self.redo(lsn, typ, payload)
        # undo
        if any(r[1] != W.T_FPI for r in loser):
            self.undo(loser)
        self._flush_all()
        return self.stats


def checkpoint(pool, disk, wal):
    """A checkpoint: log its beginning, write every dirty frame (the WAL rule applies), log its end, drop the old log.
    From CKPT_BEGIN on, the first change of every page is preceded by a full-page image again."""
    begin = wal.log_ckpt_begin()
    wal.fpi_done.clear()
    wal.flush()
    pool.flush()
    disk.sync()
    wal.log_ckpt_end(begin)
    wal.flush()
    wal.truncate_before(begin)
    return begin
