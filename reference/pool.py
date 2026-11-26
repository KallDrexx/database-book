"""Chapter 6: the buffer pool. Sits between every higher layer and the disk manager.

A fixed array of frames; a page table (dict) from page id to frame; pin counts; dirty bits;
write-back on eviction, flush and clear; LRU or Clock replacement.

Page 0 (the file header) is never cached. The raw `.page` commands bypass the pool but stay
coherent with it (raw_read / raw_write / free below).

Counters: pool_hits, pool_misses, evictions, dirty_writes. A write-back of a dirty frame counts one
dirty_write and one disk_write. A miss counts one disk_read (through the disk manager).
"""
import struct

import pager
import wal as walmod


class PoolError(pager.PagerError):
    pass


class Frame:
    __slots__ = ("pid", "data", "pins", "dirty", "ref", "last")

    def __init__(self, pid, data):
        self.pid, self.data = pid, data
        self.pins, self.dirty, self.ref, self.last = 0, False, 0, 0


class BufferPool:
    def __init__(self, disk, size, policy):
        self.disk, self.size, self.policy = disk, size, policy
        self.wal = None                  # chapter 20
        self.table = {}                  # page id -> Frame
        self.slots = [None] * size       # frame slot -> Frame (clock order)
        self.where = {}                  # page id -> slot index
        self.hand = 0
        self.tick = 0
        self.stats_reset()

    # passthroughs so the heap can treat the pool as "the disk". Chapter 21: the layers above see a page's payload,
    # the bytes after the 12-byte prefix; offsets they pass to read/write are payload offsets (page 0 is physical).
    @property
    def page_size(self):
        return self.disk.usable

    @property
    def count(self):
        return self.disk.count

    def stats_reset(self):
        self.hits = self.misses = self.evictions = self.dirty_writes = 0

    # -- replacement ---------------------------------------------------------
    def _write_back(self, f):
        if self.wal is not None:         # the WAL rule: the log reaches the disk before the page it describes
            self.wal.flush_to(pager.page_lsn_of(f.pid, f.data))
        self.disk.write_image(f.pid, f.data)      # stamps the checksum
        f.dirty = False
        self.dirty_writes += 1

    def _find_slot(self):
        """A slot index for a new page: lowest free slot, else evict a victim. Raises ERR capacity."""
        for i, f in enumerate(self.slots):
            if f is None:
                return i
        if self.policy == "lru":
            cand = [f for f in self.slots if f.pins == 0]
            if not cand:
                raise pager.PagerError("capacity", "every frame is pinned")
            victim = min(cand, key=lambda f: f.last)
            i = self.where[victim.pid]
        else:
            if all(f.pins for f in self.slots):
                raise pager.PagerError("capacity", "every frame is pinned")
            while True:
                f = self.slots[self.hand]
                if f.pins == 0:
                    if f.ref:
                        f.ref = 0
                    else:
                        victim, i = f, self.hand
                        self.hand = (self.hand + 1) % self.size
                        break
                self.hand = (self.hand + 1) % self.size
        if victim.dirty:
            self._write_back(victim)
        del self.table[victim.pid]
        del self.where[victim.pid]
        self.slots[i] = None
        self.evictions += 1
        return i

    # -- the pin protocol ------------------------------------------------------
    def pin(self, pid):
        if pid == 0:
            raise pager.io_err("page 0 is the file header and is not cached")
        if pid >= self.disk.count:
            raise pager.io_err("page %d is out of range (page count %d)" % (pid, self.disk.count))
        f = self.table.get(pid)
        if f is not None:
            self.hits += 1
        else:
            i = self._find_slot()            # may raise ERR capacity: an error changes no counter
            self.misses += 1
            f = Frame(pid, self.disk.read_page(pid))
            self.table[pid], self.where[pid], self.slots[i] = f, i, f
        self.tick += 1
        f.pins += 1
        f.ref = 1
        f.last = self.tick
        return f

    def unpin(self, pid, dirty=False):
        f = self.table.get(pid)
        if f is None or f.pins == 0:
            raise pager.PagerError("name", "page %d is not pinned" % pid)
        f.pins -= 1
        if dirty:
            f.dirty = True

    def flush(self):
        n = 0
        for pid in sorted(self.table):
            f = self.table[pid]
            if f.dirty:
                self._write_back(f)
                n += 1
        return n

    def clear(self):
        n = self.flush()
        dropped = 0
        for pid in list(self.table):
            f = self.table[pid]
            if f.pins == 0:
                i = self.where.pop(pid)
                self.slots[i] = None
                del self.table[pid]
                dropped += 1
        return n, dropped

    # -- chapter 22: a secondary changes pages underneath the pool (redo of the primary's log) ------------------
    def invalidate(self, pids):
        """Forget the frames of these pages (and of any page past the end of the file); the next access reads the new bytes."""
        for pid in list(self.table):
            if pid in pids or pid >= self.disk.count:
                f = self.table[pid]
                if f.pins:
                    continue
                i = self.where.pop(pid)
                self.slots[i] = None
                del self.table[pid]

    def reset(self):
        self.table.clear()
        self.where.clear()
        self.slots = [None] * self.size
        self.hand = 0

    # -- the interface the heap and slot layers use (they never touch the disk manager) -------
    def _check_usable(self, pid, off, n):
        if pid >= self.disk.count:
            raise pager.io_err("page %d is out of range (page count %d)" % (pid, self.disk.count))
        if off + n > self.disk.usable:
            raise pager.io_err("bytes %d..%d are outside a %d-byte page" % (off, off + n, self.disk.usable))

    def read(self, pid, off, n):
        if pid == 0:
            return self.disk.read(pid, off, n)
        self._check_usable(pid, off, n)
        f = self.pin(pid)
        try:
            o = pager.PREFIX + off
            return bytes(f.data[o:o + n])
        finally:
            self.unpin(pid)

    def write(self, pid, off, data):
        if pid == 0:
            raise pager.io_err("page 0 is the file header and cannot be written")
        self._check_usable(pid, off, len(data))
        f = self.pin(pid)
        try:
            o = pager.PREFIX + off
            if self.wal is not None:
                runs = walmod.diff_runs(f.data[o:o + len(data)], data, o)
                if runs:
                    self.wal.fpi_before(pid, f.data)
                    lsn = self.wal.log_page(pid, runs)
                    struct.pack_into("<Q", f.data, 0, lsn)      # the page-LSN lives in the page
            f.data[o:o + len(data)] = data
        finally:
            self.unpin(pid, True)

    # -- chapter 24: run-time undo through the pool ------------------------------------------------------------
    def undo_runs(self, pid, undo_next, runs):
        """Revert a change of a page: log a CLR, then write the before-bytes (`runs` = [(physical offset, bytes)]) into the frame."""
        f = self.pin(pid)
        try:
            self.wal.fpi_before(pid, f.data)
            lsn = self.wal.log_clr_page(pid, undo_next, runs)
            for off, before in runs:
                f.data[off:off + len(before)] = before
            struct.pack_into("<Q", f.data, 0, lsn)
        finally:
            self.unpin(pid, True)

    def forget(self, pid):
        """Drop the frame of a page without writing it (the page is about to mean something else)."""
        f = self.table.get(pid)
        if f is not None:
            if f.pins:
                raise pager.io_err("page %d is pinned" % pid)
            i = self.where.pop(pid)
            self.slots[i] = None
            del self.table[pid]

    def alloc(self):
        return self.disk.alloc()

    def write_root(self, off, data):
        self.disk.write_root(off, data)

    def free(self, pid):
        f = self.table.get(pid)
        if f is not None and f.pins:
            raise pager.io_err("page %d is pinned and cannot be freed" % pid)
        self.disk.free(pid, f.data if f is not None else None)   # range checks first; then forget the frame without writing it
        if f is not None:
            i = self.where.pop(pid)
            self.slots[i] = None
            del self.table[pid]

    # -- raw `.page` access: bypasses the pool's counters, stays coherent with it ----------
    def raw_read(self, pid, off, n):
        f = self.table.get(pid)
        if f is not None:
            self.disk._check_range(pid, off, n)
            img = pager.stamp(pid, bytearray(f.data))      # the prefix a reader sees is always consistent
            return bytes(img[off:off + n])
        return self.disk.read(pid, off, n)

    def raw_write(self, pid, off, data):
        f = self.table.get(pid)
        self.disk.write(pid, off, data, base=f.data if f is not None else None)   # exactly one disk write; the frame mirrors it

    def page_lsn(self, pid):
        """The page-LSN, from the frame if the page is cached, else from the page on disk (not counted as I/O)."""
        f = self.table.get(pid)
        img = f.data if f is not None else self.disk.peek(pid)
        return pager.page_lsn_of(pid, img)
