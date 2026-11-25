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
        nd = leaf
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
