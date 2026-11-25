"""Helpers for chapter 6: a command wrapper for `.pool`, and an exact LRU model of the buffer pool.

The model knows only what Chapter 6 specifies (Project P.3 to P.5): a page table, pin counts, dirty
bits, LRU by time of last pin, write-back on eviction, flush and clear.
"""
from .assertions import TestFailure

KEYS = ("disk_reads", "disk_writes", "pool_hits", "pool_misses", "evictions", "dirty_writes")


def expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


class Pool:
    """Wraps a DB: sends `.pool` commands, allocates pages, reads the counters."""

    def __init__(self, db):
        self.db = db

    def alloc(self, n):
        ids = []
        for _ in range(n):
            r = self.db.send(".page alloc")
            expect(r.kind == "OK" and r.detail.isdigit(), ".page alloc", "OK <id>", r.status)
            ids.append(int(r.detail))
        return ids

    def reset(self):
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")

    def stats(self):
        s = self.db.stats()
        for k in KEYS:
            expect(k in s, "`.stats` must report %s from chapter 6 on" % k, "key present", sorted(s))
        return {k: s[k] for k in KEYS}

    def pin(self, pid):
        return self.db.send(".pool pin %d" % pid)

    def unpin(self, pid, dirty=False):
        return self.db.send(".pool unpin %d%s" % (pid, " dirty" if dirty else ""))

    def flush(self):
        return self.db.send(".pool flush")

    def clear(self):
        return self.db.send(".pool clear")


class LruModel:
    """Exact model of the LRU pool of Chapter 6. Counters match `.stats` after `.stats reset`."""

    def __init__(self, size, npages):
        self.size, self.npages = size, npages    # valid page ids: 1 .. npages
        self.frames = {}                         # pid -> [pins, dirty, last_pin_tick]
        self.tick = 0
        self.hits = self.misses = self.evictions = self.dirty_writes = 0

    def pin(self, pid):
        """Return 'OK' or the error category."""
        if pid < 1 or pid > self.npages:
            return "io"
        f = self.frames.get(pid)
        if f is None:
            if len(self.frames) == self.size:
                cand = [(v[2], p) for p, v in self.frames.items() if v[0] == 0]
                if not cand:
                    return "capacity"
                victim = min(cand)[1]
                if self.frames[victim][1]:
                    self.dirty_writes += 1
                del self.frames[victim]
                self.evictions += 1
            self.misses += 1
            f = self.frames[pid] = [0, False, 0]
        else:
            self.hits += 1
        self.tick += 1
        f[0] += 1
        f[2] = self.tick
        return "OK"

    def unpin(self, pid, dirty):
        f = self.frames.get(pid)
        if f is None or f[0] == 0:
            return "name"
        f[0] -= 1
        f[1] = f[1] or dirty
        return "OK"

    def flush(self):
        n = sum(1 for f in self.frames.values() if f[1])
        for f in self.frames.values():
            f[1] = False
        self.dirty_writes += n
        return n

    def clear(self):
        self.flush()
        gone = [p for p, f in self.frames.items() if f[0] == 0]
        for p in gone:
            del self.frames[p]
        return len(gone)

    def counters(self):
        """The `.stats` view, assuming every disk read is a miss and every disk write a dirty write."""
        return {"disk_reads": self.misses, "disk_writes": self.dirty_writes, "pool_hits": self.hits,
                "pool_misses": self.misses, "evictions": self.evictions, "dirty_writes": self.dirty_writes}


def belady_hits(seq, size):
    """Most hits any policy can get on a sequence of page ids (pin then unpin at once), pool of `size`."""
    pool, hits = set(), 0
    nxt = {}
    nxt_of = [0] * len(seq)
    for i in range(len(seq) - 1, -1, -1):
        nxt_of[i] = nxt.get(seq[i], float("inf"))
        nxt[seq[i]] = i
    when = {}                                    # resident page -> index of its next use
    for i, p in enumerate(seq):
        if p in when:
            hits += 1
        elif len(when) == size:
            victim = max(when, key=lambda q: when[q])
            del when[victim]
        when[p] = nxt_of[i]
    return hits
