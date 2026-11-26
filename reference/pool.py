"""Chapter 6: the buffer pool. Sits between every higher layer and the disk manager.

A fixed array of frames; a page table (dict) from page id to frame; pin counts; dirty bits;
write-back on eviction, flush and clear; LRU or Clock replacement.

Page 0 (the file header) is never cached. The raw `.page` commands bypass the pool but stay
coherent with it (raw_read / raw_write / free below).

Counters: pool_hits, pool_misses, evictions, dirty_writes. A write-back of a dirty frame counts one
dirty_write and one disk_write. A miss counts one disk_read (through the disk manager).
"""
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

    # passthroughs so the heap can treat the pool as "the disk"
    @property
    def page_size(self):
        return self.disk.page_size

    @property
    def count(self):
        return self.disk.count

    def stats_reset(self):
        self.hits = self.misses = self.evictions = self.dirty_writes = 0

    # -- replacement ---------------------------------------------------------
    def _write_back(self, f):
        if self.wal is not None:         # the WAL rule: the log reaches the disk before the page it describes
            self.wal.flush_to(self.wal.page_lsn.get(f.pid, 0))
        self.disk._pwrite(f.pid, 0, bytes(f.data))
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
            f = Frame(pid, bytearray(self.disk._pread(pid, 0, self.disk.page_size)))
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

    # -- the interface the heap and slot layers use (they never touch the disk manager) -------
    def read(self, pid, off, n):
        if pid == 0:
            return self.disk.read(pid, off, n)
        self.disk._check_range(pid, off, n)
        f = self.pin(pid)
        try:
            return bytes(f.data[off:off + n])
        finally:
            self.unpin(pid)

    def write(self, pid, off, data):
        if pid == 0:
            raise pager.io_err("page 0 is the file header and cannot be written")
        self.disk._check_range(pid, off, len(data))
        f = self.pin(pid)
        try:
            if self.wal is not None:
                runs = walmod.diff_runs(f.data[off:off + len(data)], data, off)
                if runs:
                    self.wal.log_page(pid, runs)
            f.data[off:off + len(data)] = data
        finally:
            self.unpin(pid, True)

    def alloc(self):
        return self.disk.alloc()

    def write_root(self, off, data):
        self.disk.write_root(off, data)

    def free(self, pid):
        f = self.table.get(pid)
        if f is not None and f.pins:
            raise pager.io_err("page %d is pinned and cannot be freed" % pid)
        self.disk.free(pid)              # range checks first; then forget the frame without writing it
        if f is not None:
            i = self.where.pop(pid)
            self.slots[i] = None
            del self.table[pid]

    # -- raw `.page` access: bypasses the pool's counters, stays coherent with it ----------
    def raw_read(self, pid, off, n):
        f = self.table.get(pid)
        if f is not None:
            self.disk._check_range(pid, off, n)
            return bytes(f.data[off:off + n])
        return self.disk.read(pid, off, n)

    def raw_write(self, pid, off, data):
        if self.wal is not None:
            self.disk._check_range(pid, off, len(data))
            if pid != 0:
                self.wal.log_page(pid, [(off, bytes(data), b"")])
                self.wal.flush()
        self.disk.write(pid, off, data)          # exactly one disk write
        f = self.table.get(pid)
        if f is not None:
            f.data[off:off + len(data)] = data   # the frame mirrors it; its dirty bit is unchanged
