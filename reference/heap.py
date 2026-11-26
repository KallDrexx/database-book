"""Chapter 5: heap file over slotted pages, with a free-space map and overflow chains.

Layout decisions (the book recommends them; the harness does not check them):
  page 0, offset 32      : u32 root = page id of the first directory page (0 = no heap yet)
  directory page         : u32 next-directory-page | entries (u32 page id, u8 class) from offset 4;
                           an entry with page id 0 ends the list. The class is the free-space map value:
                           floor(free_bytes / step), step = page_size // 32; a lower bound of the free space.
  heap page              : a slotted page of chapter 4. Every stored record starts with a kind byte:
        0x10|pad  NORMAL    payload, then `pad` zero bytes so that a stored record is at least 9 bytes
        0x20      FORWARD   target page u32 | target slot u32            (a stub left at the home slot)
        0x30      MOVED     home page u32 | home slot u32 | payload     (the relocated record)
        0x40      OVERFLOW  total length u32 | first chunk page u32     (a stub; the payload is in a chain)
  overflow chunk page    : u32 next | u32 chunk length | bytes
A record longer than page_size // 4 bytes is stored as OVERFLOW.
"""
import struct

import pager
import slotted

ROOT_OFF = 32
NORMAL, FORWARD, MOVED, OVERFLOW = 0x10, 0x20, 0x30, 0x40
MIN_STORED = 9
ENTRY = 5


class HeapError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def name_err(msg):
    return HeapError("name", msg)


def total_free(page):
    """Free bytes after a compaction: what `.slot free` would report right then."""
    n = slotted.slot_count(page)
    live = sum(slotted._entry(page, s)[1] for s in range(n) if slotted._entry(page, s)[0])
    return len(page) - slotted.HEADER - slotted.ENTRY * n - live


class Heap:
    def __init__(self, disk, root_off=ROOT_OFF, root=0):
        """root_off: where in page 0 this heap's root pointer lives (chapter 5's lone heap and the
        catalog heaps). Or root: the directory page id of a heap whose root the catalog stores."""
        self.d = disk
        self.root_off = None if root else root_off
        self.ps = disk.page_size
        self.step = max(1, self.ps // 32)
        self.limit = self.ps // 4            # largest payload kept inside a heap page
        self.cap = (self.ps - 4) // ENTRY    # directory entries per directory page
        self.loaded = False
        self.root = root
        self.fsm = {}                        # heap page id -> class
        self.where = {}                      # heap page id -> (directory page, byte offset)
        self.dir_last = 0
        self.dir_used = 0
        self.cache, self.dirty = {}, set()

    @classmethod
    def create(cls, pool):
        """A new, empty heap whose root the caller records (a table's heap, chapter 7)."""
        return cls(pool, root=pool.alloc())

    def destroy(self):
        """Free every page the heap owns: heap pages, overflow chains, directory pages."""
        self.begin()
        try:
            for hp in sorted(self.fsm):
                page = self.page(hp)
                for s in range(slotted.slot_count(page)):
                    off, ln = slotted._entry(page, s)
                    if off and page[off] & 0xF0 == OVERFLOW:
                        self.free_chain(struct.unpack_from("<I", page, off + 5)[0])
                self.cache.pop(hp, None)
            dirs, pid = [], self.root
            while pid:
                dirs.append(pid)
                pid = struct.unpack("<I", self.d.read(pid, 0, 4))[0]
            for hp in sorted(self.fsm):
                self.d.free(hp)
            for dp in dirs:
                self.d.free(dp)
        finally:
            self.abort()
        self.fsm, self.where, self.root, self.loaded = {}, {}, 0, True
        self.d.write_root(self.root_off, bytes(4)) if self.root_off is not None else None

    # -- directory / free-space map ------------------------------------------------
    def load(self):
        if self.loaded:
            return
        if self.root_off is not None:
            self.root = struct.unpack("<I", self.d.read(0, self.root_off, 4))[0]
        pid = self.root
        while pid:
            raw = self.d.read(pid, 0, self.ps)
            used = 0
            for i in range(self.cap):
                off = 4 + ENTRY * i
                hp, cls = struct.unpack_from("<IB", raw, off)
                if hp == 0:
                    break
                self.fsm[hp] = cls
                self.where[hp] = (pid, off)
                used += 1
            self.dir_last, self.dir_used = pid, used
            pid = struct.unpack_from("<I", raw, 0)[0]
        self.loaded = True

    def _ensure_root(self):
        if self.root:
            return
        self.root = self.d.alloc()
        self.d.write_root(self.root_off, struct.pack("<I", self.root))
        self.dir_last, self.dir_used = self.root, 0

    def _register(self, pid, cls):
        self._ensure_root()
        if self.dir_used == self.cap:
            nxt = self.d.alloc()
            self.d.write(self.dir_last, 0, struct.pack("<I", nxt))
            self.dir_last, self.dir_used = nxt, 0
        off = 4 + ENTRY * self.dir_used
        self.d.write(self.dir_last, off, struct.pack("<IB", pid, cls))
        self.where[pid] = (self.dir_last, off)
        self.fsm[pid] = cls
        self.dir_used += 1

    def _cls(self, page):
        return total_free(page) // self.step

    def _sync(self, pid, page):
        cls = self._cls(page)
        if self.fsm[pid] != cls:
            dpid, off = self.where[pid]
            self.d.write(dpid, off, struct.pack("<IB", pid, cls))
            self.fsm[pid] = cls

    # -- per-command page cache: each page is read at most once and written at most once -----
    def begin(self):
        self.load()
        self.cache, self.dirty = {}, set()

    def abort(self):
        self.cache, self.dirty = {}, set()

    def commit(self):
        for pid in sorted(self.dirty):
            page = self.cache[pid]
            self.d.write(pid, 0, bytes(page))
            self._sync(pid, page)
        self.cache, self.dirty = {}, set()

    def page(self, pid):
        p = self.cache.get(pid)
        if p is None:
            p = self.cache[pid] = bytearray(self.d.read(pid, 0, self.ps))
        return p

    def touch(self, pid):
        self.dirty.add(pid)

    # -- stored forms -----------------------------------------------------------------
    @staticmethod
    def normal(data):
        pad = max(0, MIN_STORED - 1 - len(data))
        return bytes([NORMAL | pad]) + data + bytes(pad)

    @staticmethod
    def moved(home, data):
        return bytes([MOVED]) + struct.pack("<II", *home) + data

    @staticmethod
    def forward(rid):
        return bytes([FORWARD]) + struct.pack("<II", *rid)

    # -- finding room -----------------------------------------------------------------
    def insert_stored(self, stored):
        self._ensure_root()
        need = len(stored) + slotted.ENTRY
        want = -(-need // self.step)
        while True:
            pid = None
            best = None
            for hp, cls in self.fsm.items():
                if cls >= want and (best is None or (cls, hp) < best):
                    best, pid = (cls, hp), hp
            if pid is None:
                pid = self.d.alloc()
                page = slotted.init_page(self.ps)
                self.cache[pid] = page
                self._register(pid, self._cls(page))
            page = self.page(pid)
            try:
                slot = slotted.insert(page, stored)
            except slotted.SlotError:               # a stale class: repair it and look again
                self.fsm[pid] = self._cls(page)
                if self.fsm[pid] >= want:
                    raise
                continue
            self.touch(pid)
            return (pid, slot)

    # -- overflow chains ------------------------------------------------------------
    def write_chain(self, data):
        cs = self.ps - 8
        chunks = [data[i:i + cs] for i in range(0, len(data), cs)]
        pids = [self.d.alloc() for _ in chunks]
        for i, (pid, ch) in enumerate(zip(pids, chunks)):
            nxt = pids[i + 1] if i + 1 < len(pids) else 0
            self.d.write(pid, 0, struct.pack("<II", nxt, len(ch)) + ch)
        return pids[0]

    def read_chain(self, first, total):
        out, pid = [], first
        while pid:
            raw = self.d.read(pid, 0, self.ps)
            nxt, ln = struct.unpack_from("<II", raw, 0)
            out.append(raw[8:8 + ln])
            pid = nxt
        data = b"".join(out)
        if len(data) != total:
            raise pager.io_err("overflow chain is corrupt")
        return data

    def free_chain(self, first):
        pid = first
        while pid:
            nxt = struct.unpack("<I", self.d.read(pid, 0, 4))[0]
            self.d.free(pid)
            pid = nxt

    @staticmethod
    def try_update(page, slot, stored):
        """slotted.update, but a refused update leaves the page exactly as it was."""
        backup = bytes(page)
        try:
            slotted.update(page, slot, stored)
            return True
        except slotted.SlotError:
            page[:] = backup
            return False

    # -- record access ----------------------------------------------------------------
    def _home(self, rid):
        pid, slot = rid
        if pid not in self.fsm:
            raise name_err("no record at %d:%d" % rid)
        page = self.page(pid)
        try:
            stored = slotted.get(page, slot)
        except slotted.SlotError:
            raise name_err("no record at %d:%d" % rid)
        if stored[0] & 0xF0 == MOVED:
            raise name_err("no record at %d:%d" % rid)
        return page, stored

    def _payload(self, stored):
        kind = stored[0] & 0xF0
        if kind == NORMAL:
            return stored[1:len(stored) - (stored[0] & 0x0F)]
        if kind == FORWARD:
            tp, ts = struct.unpack_from("<II", stored, 1)
            return slotted.get(self.page(tp), ts)[9:]
        total, first = struct.unpack_from("<II", stored, 1)
        return self.read_chain(first, total)

    def get(self, rid):
        self.begin()
        try:
            _page, stored = self._home(rid)
            data = self._payload(stored)
        except Exception:
            self.abort()
            raise
        self.commit()
        return data

    def insert(self, data):
        self.begin()
        try:
            if len(data) > self.limit:
                stored = bytes([OVERFLOW]) + struct.pack("<II", len(data), self.write_chain(data))
            else:
                stored = self.normal(data)
            rid = self.insert_stored(stored)
        except Exception:
            self.abort()
            raise
        self.commit()
        return rid

    def _release(self, stored):
        """Free what a stored home record owns outside its own slot."""
        kind = stored[0] & 0xF0
        if kind == FORWARD:
            tp, ts = struct.unpack_from("<II", stored, 1)
            slotted.delete(self.page(tp), ts)
            self.touch(tp)
        elif kind == OVERFLOW:
            self.free_chain(struct.unpack_from("<II", stored, 1)[1])

    def delete(self, rid):
        self.begin()
        try:
            page, stored = self._home(rid)
            self._release(stored)
            slotted.delete(page, rid[1])
            self.touch(rid[0])
        except Exception:
            self.abort()
            raise
        self.commit()

    def update(self, rid, data):
        self.begin()
        try:
            page, old = self._home(rid)
            pid, slot = rid
            if len(data) > self.limit:                    # becomes (or stays) an overflow record
                new = bytes([OVERFLOW]) + struct.pack("<II", len(data), self.write_chain(data))
                self._release(old)
                slotted.update(page, slot, new)           # a stub is never longer than any stored record
                self.touch(pid)
            elif old[0] & 0xF0 == FORWARD:
                tp, ts = struct.unpack_from("<II", old, 1)
                mv = self.moved(rid, data)
                if self.try_update(self.page(tp), ts, mv):
                    self.touch(tp)
                else:                                     # no room at the old target: pick another
                    nt = self.insert_stored(mv)
                    slotted.update(page, slot, self.forward(nt))
                    slotted.delete(self.page(tp), ts)
                    self.touch(tp)
                    self.touch(pid)
            else:
                self._release(old)                        # an overflow chain, if any
                if not self.try_update(page, slot, self.normal(data)):
                    nt = self.insert_stored(self.moved(rid, data))   # does not fit at home: forward it
                    slotted.update(page, slot, self.forward(nt))
                self.touch(pid)
        except Exception:
            self.abort()
            raise
        self.commit()

    def scan_iter(self):
        """Like scan(), but lazy: one heap page is read when the previous one is used up, so a consumer that
        stops early (LIMIT, chapter 15) never reads the rest. Not safe against changes made while iterating."""
        self.load()
        for pid in sorted(self.fsm):
            self.cache, self.dirty = {}, set()
            out = []
            try:
                page = self.page(pid)
                for s in range(slotted.slot_count(page)):
                    off, ln = slotted._entry(page, s)
                    if not off:
                        continue
                    stored = bytes(page[off:off + ln])
                    kind = stored[0] & 0xF0
                    if kind == FORWARD:
                        continue
                    if kind == MOVED:
                        hp, hs = struct.unpack_from("<II", stored, 1)
                        out.append(((hp, hs), stored[9:]))
                    else:
                        out.append(((pid, s), self._payload(stored)))
            finally:
                self.cache, self.dirty = {}, set()
            yield from out

    def scan(self):
        """Every live record once, as (home rid, payload), in page then slot order."""
        self.begin()
        out = []
        try:
            for pid in sorted(self.fsm):
                page = self.page(pid)
                for s in range(slotted.slot_count(page)):
                    off, ln = slotted._entry(page, s)
                    if not off:
                        continue
                    stored = bytes(page[off:off + ln])
                    kind = stored[0] & 0xF0
                    if kind == FORWARD:
                        continue
                    if kind == MOVED:
                        hp, hs = struct.unpack_from("<II", stored, 1)
                        out.append(((hp, hs), stored[9:]))
                    else:
                        out.append(((pid, s), self._payload(stored)))
                self.cache.pop(pid, None)                 # keep memory flat during long scans
        except Exception:
            self.abort()
            raise
        self.commit()
        return out
