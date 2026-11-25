"""Chapter 11: extendible hash indexes (standalone `.hash` tables and table-attached hash indexes).

Hash: FNV-1a, 64 bit, then the murmur3 finalizer fmix64, over the chapter 2 order-preserving key bytes. Slot of a key = the top `depth` bits of the hash.
MAX_DEPTH = 12: the directory never has more than 4096 slots.
Registry: a heap whose root pointer lives at page 0 offset 52; one row per structure
  (kind INTEGER (0 = `.hash` table, 1 = index of a table), name TEXT, key type TEXT, depth INTEGER, splits INTEGER,
   dirs TEXT "p1,p2,...").
Directory page i holds slots [i*E, (i+1)*E), E = page_size / 8, each a u32 bucket page id (little-endian). The rest of
the page is unused.
Bucket page: u16 count | u16 local depth | u32 next overflow page (0 = none) | count x (u16 klen | key | i64 value).
Only the first page of a chain has a meaningful local depth.
"""
import struct

import codec
import heap as heapmod

REGISTRY_OFF = 52
R_TYPES = ["INTEGER", "TEXT", "TEXT", "INTEGER", "INTEGER", "TEXT"]
MAX_DEPTH = 12
HDR = 8
FNV_OFFSET, FNV_PRIME, M64 = 0xCBF29CE484222325, 0x100000001B3, 0xFFFFFFFFFFFFFFFF
STANDALONE, ATTACHED = 0, 1


def err(cat, msg):
    return codec.CodecError(cat, msg)


def fnv1a(data):
    """FNV-1a 64 followed by the murmur3 64-bit finalizer (the finalizer is what spreads the last bytes into the top bits)."""
    h = FNV_OFFSET
    for b in data:
        h = ((h ^ b) * FNV_PRIME) & M64
    h ^= h >> 33
    h = (h * 0xFF51AFD7ED558CCD) & M64
    h ^= h >> 33
    h = (h * 0xC4CEB9FE1A85EC53) & M64
    return h ^ (h >> 33)


class Bucket:
    __slots__ = ("pid", "depth", "nxt", "ents", "size")

    def __init__(self, pid, depth=0):
        self.pid, self.depth, self.nxt = pid, depth, 0
        self.ents = []     # (key, value, blob)
        self.size = HDR

    def add(self, key, value):
        blob = struct.pack("<H", len(key)) + key + struct.pack("<q", value)
        self.ents.append((key, value, blob))
        self.size += len(blob)

    def fits(self, key, ps):
        return self.size + 2 + len(key) + 8 <= ps

    def pack(self, ps):
        out = struct.pack("<HHI", len(self.ents), self.depth, self.nxt) + b"".join(e[2] for e in self.ents)
        return out + bytes(ps - len(out))


def unpack(pid, raw):
    n, depth, nxt = struct.unpack_from("<HHI", raw, 0)
    b = Bucket(pid, depth)
    b.nxt = nxt
    pos = HDR
    for _ in range(n):
        (kl,) = struct.unpack_from("<H", raw, pos)
        key = bytes(raw[pos + 2:pos + 2 + kl])
        (val,) = struct.unpack_from("<q", raw, pos + 2 + kl)
        b.ents.append((key, val, bytes(raw[pos:pos + 10 + kl])))
        pos += 10 + kl
    b.size = pos
    return b


class HashTable:
    def __init__(self, store, kind, name, typ, depth, splits, dirs, rid):
        self.store, self.kind, self.name, self.typ = store, kind, name, typ
        self.depth, self.splits, self.dirs, self.rid = depth, splits, dirs, rid
        self.pool = store.pool
        self.ps = self.pool.page_size
        self.per = self.ps // 8     # directory slots per directory page

    # -- page access -----------------------------------------------------------------------------
    def load(self, pid):
        raw = self.pool.read(pid, 0, self.ps)
        hit = self.store.cache.get(pid)
        if hit is not None and hit[0] == raw:
            return hit[1]
        b = unpack(pid, raw)
        self.remember(pid, raw, b)
        return b

    def remember(self, pid, raw, b):
        if len(self.store.cache) > 4000:
            self.store.cache.clear()
        self.store.cache[pid] = (raw, b)

    def store_bucket(self, b):
        raw = b.pack(self.ps)
        self.pool.write(b.pid, 0, raw)
        self.remember(b.pid, raw, b)

    def new_page(self):
        pid = self.pool.alloc()
        self.store.cache.pop(pid, None)
        return pid

    def save_meta(self):
        self.store.heap.update(self.rid, self.store.row(self))

    # -- directory --------------------------------------------------------------------------------
    def slot_of(self, h):
        return h >> (64 - self.depth) if self.depth else 0

    def dir_get(self, slot):
        return struct.unpack("<I", self.pool.read(self.dirs[slot // self.per], (slot % self.per) * 4, 4))[0]

    def dir_set_range(self, lo, hi, pid):
        """Slots [lo, hi) all point to `pid`."""
        slot = lo
        while slot < hi:
            page, off = slot // self.per, slot % self.per
            n = min(hi - slot, self.per - off)
            self.pool.write(self.dirs[page], off * 4, struct.pack("<I", pid) * n)
            slot += n

    def dir_all(self):
        out = []
        for page in range(-(-(1 << self.depth) // self.per)):
            n = min(self.per, (1 << self.depth) - page * self.per)
            raw = self.pool.read(self.dirs[page], 0, n * 4)
            out.extend(struct.unpack("<%dI" % n, raw))
        return out

    def double(self):
        old = self.dir_all()
        new = [p for p in old for _ in (0, 1)]
        need = -(-len(new) // self.per)
        while len(self.dirs) < need:
            pid = self.new_page()
            self.pool.write(pid, 0, bytes(self.ps))
            self.dirs.append(pid)
        for page in range(need):
            chunk = new[page * self.per:(page + 1) * self.per]
            self.pool.write(self.dirs[page], 0, struct.pack("<%dI" % len(chunk), *chunk))
        self.depth += 1

    # -- chains -------------------------------------------------------------------------------------
    def chain(self, pid):
        out = []
        while pid:
            b = self.load(pid)
            out.append(b)
            pid = b.nxt
        return out

    def get(self, key):
        h = fnv1a(key)
        out = []
        for b in self.chain(self.dir_get(self.slot_of(h))):
            out.extend(v for k, v, _ in b.ents if k == key)
        return out

    def has_pair(self, key, value):
        return value in self.get(key)

    # -- insert -------------------------------------------------------------------------------------
    def insert(self, key, value):
        """Add the entry (the caller has checked uniqueness)."""
        h = fnv1a(key)
        while True:
            slot = self.slot_of(h)
            chain = self.chain(self.dir_get(slot))
            for b in chain:
                if b.fits(key, self.ps):
                    b.add(key, value)
                    self.store_bucket(b)
                    return
            head = chain[0]
            hashes = {fnv1a(k) for b in chain for k, _v, _ in b.ents}
            hashes.add(h)
            if head.depth < MAX_DEPTH and len(hashes) > 1:
                self.split(slot, chain)
                continue
            last = chain[-1]
            ov = Bucket(self.new_page())
            ov.add(key, value)
            last.nxt = ov.pid
            self.store_bucket(ov)
            self.store_bucket(last)
            return

    def split(self, slot, chain):
        head = chain[0]
        ld = head.depth
        entries = [(k, v) for b in chain for k, v, _ in b.ents]
        for b in chain[1:]:
            self.pool.free(b.pid)
            self.store.cache.pop(b.pid, None)
        if ld == self.depth:
            self.double()
        prefix = (fnv1a(entries[0][0]) >> (64 - ld)) if ld else 0
        zero, one = Bucket(head.pid, ld + 1), Bucket(self.new_page(), ld + 1)
        for k, v in entries:
            bit = (fnv1a(k) >> (64 - ld - 1)) & 1
            (one if bit else zero).add(k, v)
        for b in (zero, one):
            self.write_chain(b)
        span = 1 << (self.depth - ld)
        lo = prefix * span
        self.dir_set_range(lo + span // 2, lo + span, one.pid)
        self.splits += 1
        self.save_meta()

    def write_chain(self, b):
        """Write bucket `b`, spilling to overflow pages when its entries do not fit one page."""
        pages, cur = [], Bucket(b.pid, b.depth)
        for k, v, _ in b.ents:
            if not cur.fits(k, self.ps):
                pages.append(cur)
                cur = Bucket(self.new_page(), 0)
            cur.add(k, v)
        pages.append(cur)
        for a, nxt in zip(pages, pages[1:]):
            a.nxt = nxt.pid
        for p in pages:
            self.store_bucket(p)

    # -- delete -------------------------------------------------------------------------------------
    def delete(self, key, value=None):
        h = fnv1a(key)
        chain = self.chain(self.dir_get(self.slot_of(h)))
        for i, b in enumerate(chain):
            for j, (k, v, blob) in enumerate(b.ents):
                if k == key and (value is None or v == value):
                    del b.ents[j]
                    b.size -= len(blob)
                    if not b.ents and i > 0:
                        prev = chain[i - 1]
                        prev.nxt = b.nxt
                        self.store_bucket(prev)
                        self.pool.free(b.pid)
                        self.store.cache.pop(b.pid, None)
                    else:
                        self.store_bucket(b)
                    return True
        return False

    # -- whole structure ---------------------------------------------------------------------------
    def bucket_pids(self):
        return sorted(set(self.dir_all()))

    def stats(self):
        pids = self.bucket_pids()
        entries = overflow = 0
        for pid in pids:
            for i, b in enumerate(self.chain(pid)):
                entries += len(b.ents)
                overflow += 1 if i else 0
        return self.depth, len(pids), self.splits, entries, overflow

    def destroy(self):
        for pid in self.bucket_pids():
            for b in self.chain(pid):
                self.store.cache.pop(b.pid, None)
                self.pool.free(b.pid)
        for pid in self.dirs:
            self.pool.free(pid)
        self.store.heap.delete(self.rid)


class HashStore:
    def __init__(self, pool):
        self.pool = pool
        self.heap = heapmod.Heap(pool, root_off=REGISTRY_OFF)
        self.tables = None
        self.cache = {}

    def row(self, t):
        return codec.enc_row(R_TYPES, [t.kind, t.name, t.typ, t.depth, t.splits, ",".join(map(str, t.dirs))])

    def load(self):
        if self.tables is not None:
            return
        self.tables = {}
        for rid, data in self.heap.scan():
            kind, name, typ, depth, splits, dirs = codec.dec_row(R_TYPES, data)
            self.tables[(kind, name)] = HashTable(self, kind, name, typ, depth, splits,
                                                  [int(x) for x in dirs.split(",")], rid)

    def find(self, kind, name):
        self.load()
        return self.tables.get((kind, name))

    def get(self, name, kind=STANDALONE):
        t = self.find(kind, name)
        if t is None:
            raise err("name", "no such hash table: %s" % name[:60])
        return t

    def create(self, kind, name, typ):
        self.load()
        t = HashTable(self, kind, name, typ, 0, 0, [], None)
        bucket = Bucket(t.new_page(), 0)
        t.store_bucket(bucket)
        d = t.new_page()
        self.pool.write(d, 0, struct.pack("<I", bucket.pid) + bytes(t.ps - 4))
        t.dirs = [d]
        t.rid = self.heap.insert(self.row(t))
        self.tables[(kind, name)] = t
        return t

    def drop(self, t):
        t.destroy()
        del self.tables[(t.kind, t.name)]
