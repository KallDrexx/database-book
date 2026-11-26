"""Chapter 8: disk-based B+tree over order-preserving keys, with a registry of named trees.

Registry: a heap (ch 5) whose root pointer lives at page 0 offset 44; one row per tree
(name TEXT, key type TEXT, root INTEGER). The row is rewritten when the root changes.
Node page (every number little-endian):
  leaf     : u8 kind=1 | u16 n | u32 next leaf (0 = none) | pad to 8 | n x (u16 klen | key | i64 value)
  internal : u8 kind=2 | u16 n keys | pad to 8 | u32 child0 | n x (u16 klen | key | u32 child)
Child i of an internal node holds keys k with key[i-1] <= k < key[i]. A leaf split copies the first
key of the new right leaf up; an internal split moves the middle key up.
Keys are the chapter 2 order-preserving encoding of one value (compared as raw bytes).
"""
import bisect
import struct

import codec
import heap as heapmod

REGISTRY_OFF = 44
R_TYPES = ["TEXT", "TEXT", "INTEGER"]
LEAF, INTERNAL = 1, 2
HDR = 8


class Node:
    __slots__ = ("pid", "kind", "keys", "vals", "kids", "next")

    def __init__(self, pid, kind):
        self.pid, self.kind = pid, kind
        self.keys, self.vals, self.kids, self.next = [], [], [], 0

    def size(self):
        if self.kind == LEAF:
            return HDR + sum(2 + len(k) + 8 for k in self.keys)
        return HDR + 4 + sum(2 + len(k) + 4 for k in self.keys)

    def pack(self, ps):
        out = bytearray()
        if self.kind == LEAF:
            out += struct.pack("<BHI", LEAF, len(self.keys), self.next) + b"\0"
            for k, v in zip(self.keys, self.vals):
                out += struct.pack("<H", len(k)) + k + struct.pack("<q", v)
        else:
            out += struct.pack("<BH", INTERNAL, len(self.keys)) + bytes(5)
            out += struct.pack("<I", self.kids[0])
            for k, c in zip(self.keys, self.kids[1:]):
                out += struct.pack("<H", len(k)) + k + struct.pack("<I", c)
        assert len(out) <= ps
        return bytes(out) + bytes(ps - len(out))


def unpack(pid, raw):
    kind, n, nxt = struct.unpack_from("<BHI", raw, 0)
    nd = Node(pid, kind)
    pos = HDR
    if kind == LEAF:
        nd.next = nxt
        for _ in range(n):
            (kl,) = struct.unpack_from("<H", raw, pos)
            nd.keys.append(bytes(raw[pos + 2:pos + 2 + kl]))
            pos += 2 + kl
            nd.vals.append(struct.unpack_from("<q", raw, pos)[0])
            pos += 8
    else:
        nd.kids.append(struct.unpack_from("<I", raw, pos)[0])
        pos += 4
        for _ in range(n):
            (kl,) = struct.unpack_from("<H", raw, pos)
            nd.keys.append(bytes(raw[pos + 2:pos + 2 + kl]))
            pos += 2 + kl
            nd.kids.append(struct.unpack_from("<I", raw, pos)[0])
            pos += 4
    return nd


def dec_key(typ, b):
    """Inverse of codec.enc_key for one value (chapter 2 encoding)."""
    body = b[1:]
    if typ == "INTEGER":
        return struct.unpack(">Q", body)[0] - (1 << 63)
    if typ == "REAL":
        (bits,) = struct.unpack(">Q", body)
        bits = bits ^ (1 << 63) if bits >> 63 else ~bits & 0xFFFFFFFFFFFFFFFF
        return struct.unpack(">d", struct.pack(">Q", bits))[0]
    if typ == "BOOLEAN":
        return body == b"\x01"
    return body[:-2].replace(b"\x00\xff", b"\x00").decode("utf-8")


def err(cat, msg):
    return codec.CodecError(cat, msg)


class Tree:
    def __init__(self, mgr, name, typ, root, rid):
        self.mgr, self.name, self.typ, self.root, self.rid = mgr, name, typ, root, rid
        self.pool = mgr.pool

    def load(self, pid):
        # The pool is always asked (so the counters are honest); the parsed node is reused when
        # the page's bytes are unchanged since it was parsed.
        raw = self.pool.read(pid, 0, self.pool.page_size)
        hit = self.mgr.cache.get(pid)
        if hit is not None and hit[0] == raw:
            return hit[1]
        nd = unpack(pid, raw)
        self.mgr.remember(pid, raw, nd)
        return nd

    def store(self, nd):
        raw = nd.pack(self.pool.page_size)
        self.pool.write(nd.pid, 0, raw)
        self.mgr.remember(nd.pid, raw, nd)

    def find_leaf(self, key):
        nd = self.load(self.root)
        path = []
        while nd.kind == INTERNAL:
            i = bisect.bisect_right(nd.keys, key)
            path.append((nd, i))
            nd = self.load(nd.kids[i])
        return nd, path

    def get(self, key):
        nd, _ = self.find_leaf(key)
        i = bisect.bisect_left(nd.keys, key)
        if i < len(nd.keys) and nd.keys[i] == key:
            return nd.vals[i]
        return None

    @staticmethod
    def _split_at(sizes, total):
        acc = 0
        for i, s in enumerate(sizes):
            acc += s
            if acc * 2 >= total:
                return min(max(i + 1, 1), len(sizes) - 1)
        return len(sizes) - 1

    def insert(self, key, value):
        ps = self.pool.page_size
        if len(key) > ps // 4:
            raise codec.CodecError("capacity", "key of %d bytes is too large for %d-byte pages" % (len(key), ps))
        leaf, path = self.find_leaf(key)
        i = bisect.bisect_left(leaf.keys, key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            raise codec.CodecError("constraint", "duplicate key")
        leaf.keys.insert(i, key)
        leaf.vals.insert(i, value)
        self._grow(leaf, path)

    def _grow(self, nd, path):
        """Store `nd`, splitting it (and then its parent, and so on) while a node is too big."""
        ps = self.pool.page_size
        while nd.size() > ps:
            sizes = ([2 + len(k) + 8 for k in nd.keys] if nd.kind == LEAF else [2 + len(k) + 4 for k in nd.keys])
            right = Node(self.pool.alloc(), nd.kind)
            if nd.kind == LEAF:
                s = self._split_at(sizes, sum(sizes))
                right.keys, right.vals = nd.keys[s:], nd.vals[s:]
                nd.keys, nd.vals = nd.keys[:s], nd.vals[:s]
                right.next, nd.next = nd.next, right.pid
                up = right.keys[0]
            else:
                s = self._split_at(sizes, sum(sizes))
                s = min(max(s, 1), len(nd.keys) - 2) if len(nd.keys) > 2 else 1
                up = nd.keys[s]
                right.keys, right.kids = nd.keys[s + 1:], nd.kids[s + 1:]
                nd.keys, nd.kids = nd.keys[:s], nd.kids[:s + 1]
            self.store(nd)
            self.store(right)
            if not path:
                root = Node(self.pool.alloc(), INTERNAL)
                root.keys, root.kids = [up], [nd.pid, right.pid]
                self.store(root)
                self.root = root.pid
                self.mgr.set_root(self)
                return
            parent, idx = path.pop()
            parent.keys.insert(idx, up)
            parent.kids.insert(idx + 1, right.pid)
            nd = parent
        self.store(nd)

    # -- chapter 9: delete ------------------------------------------------------------
    def delete(self, key):
        """Remove a key; rebalance so every non-root node keeps at least a third of a page in use."""
        ps = self.pool.page_size
        nd, path = self.find_leaf(key)
        i = bisect.bisect_left(nd.keys, key)
        if i >= len(nd.keys) or nd.keys[i] != key:
            return False
        del nd.keys[i]
        del nd.vals[i]
        while True:
            if not path:
                if nd.kind == INTERNAL and not nd.keys:       # the root lost its last separator
                    self.root = nd.kids[0]
                    self.mgr.set_root(self)
                    self.pool.free(nd.pid)
                    self.mgr.cache.pop(nd.pid, None)
                elif nd.size() > ps:                        # a longer separator overflowed the root
                    self._grow(nd, path)
                else:
                    self.store(nd)
                return True
            if nd.size() * 3 >= ps and nd.size() <= ps:
                self.store(nd)
                return True
            if nd.size() > ps:                              # a longer separator overflowed this node
                self._grow(nd, path)
                return True
            parent, idx = path.pop()
            li = idx if idx + 1 < len(parent.kids) else idx - 1   # the left node of the pair
            a = nd if li == idx else self.load(parent.kids[li])
            b = self.load(parent.kids[li + 1]) if li == idx else nd
            sep = parent.keys[li]
            if a.kind == LEAF:
                keys, vals = a.keys + b.keys, a.vals + b.vals
                total = HDR + sum(2 + len(k) + 8 for k in keys)
            else:
                keys, kids = a.keys + [sep] + b.keys, a.kids + b.kids
                total = HDR + 4 + sum(2 + len(k) + 4 for k in keys)
            if total <= ps:                                 # merge b into a
                if a.kind == LEAF:
                    a.keys, a.vals, a.next = keys, vals, b.next
                else:
                    a.keys, a.kids = keys, kids
                self.store(a)
                self.pool.free(b.pid)
                self.mgr.cache.pop(b.pid, None)
                del parent.keys[li]
                del parent.kids[li + 1]
            else:                                           # borrow: redistribute evenly by bytes
                if a.kind == LEAF:
                    s = self._split_at([2 + len(k) + 8 for k in keys], total - HDR)
                    a.keys, a.vals, b.keys, b.vals = keys[:s], vals[:s], keys[s:], vals[s:]
                    parent.keys[li] = b.keys[0]
                else:
                    s = self._split_at([2 + len(k) + 4 for k in keys], total - HDR - 4)
                    s = min(max(s, 1), len(keys) - 2)
                    a.keys, a.kids = keys[:s], kids[:s + 1]
                    b.keys, b.kids = keys[s + 1:], kids[s + 1:]
                    parent.keys[li] = keys[s]
                self.store(a)
                self.store(b)
            nd = parent

    # -- chapter 9: range scan --------------------------------------------------------
    def range(self, lo, hi):
        """Entries with lo <= key <= hi in key order (None = unbounded)."""
        if lo is not None and hi is not None and lo > hi:
            return []
        nd = self.load(self.root)
        while nd.kind == INTERNAL:
            nd = self.load(nd.kids[0 if lo is None else bisect.bisect_right(nd.keys, lo)])
        out = []
        while True:
            i = 0 if lo is None else bisect.bisect_left(nd.keys, lo)
            for k, v in zip(nd.keys[i:], nd.vals[i:]):
                if hi is not None and k > hi:
                    return out
                out.append((k, v))
            if not nd.next or (hi is not None and nd.keys and nd.keys[-1] >= hi):
                return out
            nd = self.load(nd.next)

    def range_iter(self, lo, hi):
        """Like range(), but lazy: a leaf is read when the previous one is used up (chapter 18: an IndexScan under a LIMIT)."""
        if lo is not None and hi is not None and lo > hi:
            return
        nd = self.load(self.root)
        while nd.kind == INTERNAL:
            nd = self.load(nd.kids[0 if lo is None else bisect.bisect_right(nd.keys, lo)])
        while True:
            i = 0 if lo is None else bisect.bisect_left(nd.keys, lo)
            for k, v in list(zip(nd.keys[i:], nd.vals[i:])):
                if hi is not None and k > hi:
                    return
                yield k, v
            if not nd.next or (hi is not None and nd.keys and nd.keys[-1] >= hi):
                return
            nd = self.load(nd.next)

    # -- chapter 9: bulk load ---------------------------------------------------------
    FILL = 0.9

    def bulkload(self, start, count):
        """Load the INTEGER keys start .. start+count-1 (value = key) into this empty tree, bottom up."""
        ps = self.pool.page_size
        target = int(ps * self.FILL)
        per_leaf = max(2, (target - HDR) // (2 + 9 + 8))
        per_node = max(3, (target - HDR - 4) // (2 + 9 + 4) + 1)       # children per internal node

        def groups(n, m):
            g = -(-n // m)
            if g == 1:
                return [n]
            rest = n - (g - 2) * m
            return [m] * (g - 2) + [rest - rest // 2, rest // 2]

        sizes = groups(count, per_leaf)
        pids = [self.root] + [self.pool.alloc() for _ in sizes[1:]]
        level, k = [], start
        for j, (pid, n) in enumerate(zip(pids, sizes)):
            nd = Node(pid, LEAF)
            nd.keys = [codec.enc_key(["INTEGER"], [x]) for x in range(k, k + n)]
            nd.vals = list(range(k, k + n))
            nd.next = pids[j + 1] if j + 1 < len(pids) else 0
            self.store(nd)
            level.append((pid, nd.keys[0]))
            k += n
        while len(level) > 1:
            nxt, pos = [], 0
            for n in groups(len(level), per_node):
                chunk = level[pos:pos + n]
                pos += n
                nd = Node(self.pool.alloc(), INTERNAL)
                nd.kids = [c[0] for c in chunk]
                nd.keys = [c[1] for c in chunk[1:]]
                self.store(nd)
                nxt.append((nd.pid, chunk[0][1]))
            level = nxt
        if level[0][0] != self.root:
            self.root = level[0][0]
            self.mgr.set_root(self)

    def is_empty(self):
        root = self.load(self.root)
        return root.kind == LEAF and not root.keys

    # -- inspection -------------------------------------------------------------
    def stats(self):
        height, nd = 1, self.load(self.root)
        while nd.kind == INTERNAL:
            nd = self.load(nd.kids[0])
            height += 1
        nodes = leaves = keys = 0
        stack = [self.root]
        while stack:
            n = self.load(stack.pop())
            nodes += 1
            if n.kind == LEAF:
                leaves += 1
                keys += len(n.keys)
            else:
                stack.extend(n.kids)
        return height, nodes, leaves, keys

    def check(self):
        def bad(msg):
            raise codec.CodecError("constraint", "btree %s: %s" % (self.name, msg))

        leaves, depths = [], set()

        def walk(pid, lo, hi, depth):
            nd = self.load(pid)
            if nd.keys != sorted(set(nd.keys)):
                bad("keys of page %d are not strictly ascending" % pid)
            for k in nd.keys:
                if (lo is not None and k < lo) or (hi is not None and k >= hi):
                    bad("key of page %d outside its separator range" % pid)
            if nd.kind == LEAF:
                depths.add(depth)
                leaves.append(nd)
                return
            if len(nd.kids) != len(nd.keys) + 1 or len(nd.kids) < 2:
                bad("internal page %d has a wrong child count" % pid)
            bounds = [lo] + nd.keys + [hi]
            for i, c in enumerate(nd.kids):
                walk(c, bounds[i], bounds[i + 1], depth + 1)

        walk(self.root, None, None, 1)
        if len(depths) != 1:
            bad("leaves are at different depths")
        chain, pid = [], leaves[0].pid
        while pid:
            chain.append(pid)
            if len(chain) > len(leaves):
                bad("the leaf chain is longer than the tree (cycle?)")
            pid = self.load(pid).next
        if chain != [l.pid for l in leaves]:
            bad("the leaf chain does not visit the leaves in key order")
        if len(leaves) > 1 and any(not l.keys for l in leaves):
            bad("an empty leaf")


class Registry:
    def __init__(self, pool):
        self.pool = pool
        self.heap = heapmod.Heap(pool, root_off=REGISTRY_OFF)
        self.trees = None
        self.cache = {}

    def remember(self, pid, raw, nd):
        if len(self.cache) > 4000:
            self.cache.clear()
        self.cache[pid] = (raw, nd)

    def load(self):
        if self.trees is not None:
            return
        self.trees = {}
        for rid, data in self.heap.scan():
            name, typ, root = codec.dec_row(R_TYPES, data)
            self.trees[name] = Tree(self, name, typ, root, rid)

    def get(self, name):
        self.load()
        t = self.trees.get(name)
        if t is None:
            raise err("name", "no such btree: %s" % name[:60])
        return t

    def create(self, name, typ):
        self.load()
        if name in self.trees:
            raise err("name", "btree %s already exists" % name)
        root = Node(self.pool.alloc(), LEAF)
        self.pool.write(root.pid, 0, root.pack(self.pool.page_size))
        self.cache.pop(root.pid, None)
        rid = self.heap.insert(codec.enc_row(R_TYPES, [name, typ, root.pid]))
        self.trees[name] = Tree(self, name, typ, root.pid, rid)

    def set_root(self, t):
        self.heap.update(t.rid, codec.enc_row(R_TYPES, [t.name, t.typ, t.root]))
