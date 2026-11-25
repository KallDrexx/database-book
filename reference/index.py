"""Chapter 10: table-attached secondary, composite and primary-key indexes.

Catalog: a heap whose root pointer lives at page 0 offset 48; one row per index
  (name TEXT, table_id INTEGER, cols TEXT "a,b", flags INTEGER (1 = unique, 2 = primary key), root INTEGER).
Each index is a chapter 8/9 B+tree. An entry is
  key = enc_key(column types, column values) + page (u32, big-endian) + slot (u16, big-endian)
  value = the same RID packed as page * 65536 + slot
so equal column values order by RID and no two entries are ever equal. Equality and leftmost-prefix lookups scan
the key range [P, P + ff*8]. A unique index refuses a second entry whose columns are equal and contain no NULL.
"""
import struct

import btree as btmod
import codec
import heap as heapmod

INDEX_OFF = 44 + 4
I_TYPES = ["TEXT", "INTEGER", "TEXT", "INTEGER", "INTEGER"]
UNIQUE, PRIMARY = 1, 2
RID_BYTES = 6
HI_PAD = b"\xff" * 8


def err(cat, msg):
    return codec.CodecError(cat, msg)


def pack_rid(rid):
    return struct.pack(">IH", rid[0], rid[1])


def rid_int(rid):
    return rid[0] * 65536 + rid[1]


def split_key(types, key):
    """Decode the column values of an index key (inverse of codec.enc_key for a list of types)."""
    out, pos = [], 0
    for typ in types:
        tag = key[pos]
        pos += 1
        if tag == 0:
            out.append(None)
        elif typ == "TEXT":
            end = pos
            while True:
                if key[end] == 0:
                    if key[end + 1] == 0:
                        break
                    end += 2
                else:
                    end += 1
            out.append(key[pos:end].replace(b"\x00\xff", b"\x00").decode("utf-8"))
            pos = end + 2
        elif typ == "BOOLEAN":
            out.append(key[pos] == 1)
            pos += 1
        else:
            out.append(btmod.dec_key(typ, b"\x01" + key[pos:pos + 8]))
            pos += 8
    return out


class Index:
    def __init__(self, tree, table_id, cols, flags):
        self.tree, self.name, self.table_id, self.cols, self.flags = tree, tree.name, table_id, cols, flags

    @property
    def unique(self):
        return bool(self.flags & (UNIQUE | PRIMARY))

    @property
    def primary(self):
        return bool(self.flags & PRIMARY)


class IndexManager:
    def __init__(self, pool, catalog):
        self.pool, self.catalog = pool, catalog
        self.heap = heapmod.Heap(pool, root_off=INDEX_OFF)
        self.cache = {}
        self.indexes = None
        self.heap_reads = 0

    # -- the registry interface chapter 8's Tree expects ----------------------------------
    def remember(self, pid, raw, nd):
        if len(self.cache) > 4000:
            self.cache.clear()
        self.cache[pid] = (raw, nd)

    def set_root(self, tree):
        self.heap.update(tree.rid, self._row(tree.name, self._by_name(tree.name)))

    def _row(self, name, ix):
        return codec.enc_row(I_TYPES, [name, ix.table_id, ",".join(ix.cols), ix.flags, ix.tree.root])

    def _by_name(self, name):
        return self.indexes[name]

    # -- loading ------------------------------------------------------------------------------
    def load(self):
        if self.indexes is not None:
            return
        self.indexes = {}
        for rid, data in self.heap.scan():
            name, tid, cols, flags, root = codec.dec_row(I_TYPES, data)
            tree = btmod.Tree(self, name, "BYTES", root, rid)
            self.indexes[name] = Index(tree, tid, cols.split(","), flags)

    def of_table(self, t):
        self.load()
        return sorted((i for i in self.indexes.values() if i.table_id == t.id), key=lambda i: i.name)

    def get(self, name):
        self.load()
        ix = self.indexes.get(name)
        if ix is None:
            raise err("name", "no such index: %s" % name[:60])
        return ix

    def name_taken(self, name):
        self.load()
        return name in self.indexes

    # -- keys ---------------------------------------------------------------------------------
    @staticmethod
    def col_positions(t, cols):
        names = [n for n, _t in t.cols]
        return [names.index(c) for c in cols]

    def key_of(self, t, ix, vals):
        pos = self.col_positions(t, ix.cols)
        return codec.enc_key([t.cols[p][1] for p in pos], [vals[p] for p in pos]), [vals[p] for p in pos]

    def entry(self, t, ix, vals, rid):
        k, cols = self.key_of(t, ix, vals)
        return k + pack_rid(rid), cols, k

    def matches(self, ix, prefix):
        """Entries whose column bytes start with `prefix`: [(key, rid)] in key order."""
        out = []
        for k, v in ix.tree.range(prefix, prefix + HI_PAD):
            if k.startswith(prefix):
                out.append((k, (v >> 16, v & 0xFFFF)))
        return out

    def _check_row(self, t, ix, vals, own=None):
        """Raise for a row that this index would refuse; return its entry parts."""
        k, cols = self.key_of(t, ix, vals)
        if ix.primary and any(c is None for c in cols):
            raise err("constraint", "primary key column of %s may not be NULL" % t.name)
        if len(k) + RID_BYTES > self.pool.page_size // 4:
            raise err("capacity", "key of index %s is too large for %d-byte pages" % (ix.name, self.pool.page_size))
        if ix.unique and all(c is not None for c in cols):
            for _k, rid in self.matches(ix, k):
                if rid != own:
                    raise err("constraint", "duplicate key in unique index %s" % ix.name)

    # -- maintenance ----------------------------------------------------------------------------
    def check_insert(self, t, vals):
        for ix in self.of_table(t):
            self._check_row(t, ix, vals)

    def add_row(self, t, vals, rid):
        for ix in self.of_table(t):
            key = self.entry(t, ix, vals, rid)[0]
            ix.tree.insert(key, rid_int(rid))

    def check_update(self, t, old, new, rid):
        for ix in self.of_table(t):
            if self.key_of(t, ix, old)[0] != self.key_of(t, ix, new)[0]:
                self._check_row(t, ix, new, own=rid)
            elif len(self.key_of(t, ix, new)[0]) + RID_BYTES > self.pool.page_size // 4:
                self._check_row(t, ix, new, own=rid)

    def change_row(self, t, old, new, rid):
        for ix in self.of_table(t):
            ok = self.entry(t, ix, old, rid)[0]
            nk = self.entry(t, ix, new, rid)[0]
            if ok != nk:
                ix.tree.delete(ok)
                ix.tree.insert(nk, rid_int(rid))

    def remove_row(self, t, vals, rid):
        for ix in self.of_table(t):
            ix.tree.delete(self.entry(t, ix, vals, rid)[0])

    # -- DDL ------------------------------------------------------------------------------------
    def create(self, name, t, cols, flags):
        self.load()
        self.catalog.check_ident(name, "an index name")
        if name in self.indexes:
            raise err("name", "index %s already exists" % name)
        names = [n for n, _t in t.cols]
        for c in cols:
            if c not in names:
                raise err("name", "table %s has no column %s" % (t.name, c))
        if len(set(cols)) != len(cols):
            raise codec.syntax("a column appears twice in the index")
        probe = Index(btmod.Tree(self, name, "BYTES", 0, None), t.id, cols, flags)
        entries, seen = [], set()
        for rid, data in t.heap.scan():
            vals = codec.dec_row(t.types, data)
            e, colvals, k = self.entry(t, probe, vals, rid)
            if len(e) > self.pool.page_size // 4:
                raise err("capacity", "key of index %s is too large for %d-byte pages" % (name, self.pool.page_size))
            if probe.primary and any(c is None for c in colvals):
                raise err("constraint", "primary key column of %s holds NULL" % t.name)
            if probe.unique and all(c is not None for c in colvals):
                if k in seen:
                    raise err("constraint", "existing rows already violate unique index %s" % name)
                seen.add(k)
            entries.append((e, rid_int(rid)))
        root = btmod.Node(self.pool.alloc(), btmod.LEAF)
        self.pool.write(root.pid, 0, root.pack(self.pool.page_size))
        self.cache.pop(root.pid, None)
        row = codec.enc_row(I_TYPES, [name, t.id, ",".join(cols), flags, root.pid])
        rid = self.heap.insert(row)
        tree = btmod.Tree(self, name, "BYTES", root.pid, rid)
        self.indexes[name] = ix = Index(tree, t.id, cols, flags)
        for e, v in sorted(entries):
            tree.insert(e, v)
        return ix

    def _destroy(self, ix):
        stack = [ix.tree.root]
        while stack:
            pid = stack.pop()
            nd = ix.tree.load(pid)
            if nd.kind == btmod.INTERNAL:
                stack.extend(nd.kids)
            self.cache.pop(pid, None)
            self.pool.free(pid)
        self.heap.delete(ix.tree.rid)
        del self.indexes[ix.name]

    def drop(self, name):
        ix = self.get(name)
        if ix.primary:
            raise err("constraint", "the primary key index %s cannot be dropped" % name)
        self._destroy(ix)

    def drop_table(self, t):
        for ix in self.of_table(t):
            self._destroy(ix)

    # -- lookup ---------------------------------------------------------------------------------
    def lookup(self, t, ix, lits):
        """Rows whose leading index columns equal `lits`: [(rid, [cell text])] in index order."""
        names = [n for n, _t in t.cols]
        pos = self.col_positions(t, ix.cols)
        if len(lits) > len(pos):
            raise codec.type_err("index %s has %d columns, got %d values" % (ix.name, len(pos), len(lits)))
        vals, has_null = [], False
        for p, lit in zip(pos, lits):
            typ = t.cols[p][1]
            if lit[0] == "null":
                has_null = True
                vals.append(None)
            else:
                vals.append(codec.coerce(typ, lit, False))
        if has_null:
            return []
        prefix = codec.enc_key([t.cols[p][1] for p in pos[:len(vals)]], vals)
        found = self.matches(ix, prefix)
        covering = set(pos) == set(range(len(names)))
        out = []
        for key, rid in found:
            if covering:
                cv = split_key([t.cols[p][1] for p in pos], key)
                row = [None] * len(names)
                for p, v in zip(pos, cv):
                    row[p] = v
            else:
                row = codec.dec_row(t.types, t.heap.get(rid))
                self.heap_reads += 1
            out.append((rid, [codec.fmt_cell(ty, v) if v is not None else "\\N" for ty, v in zip(t.types, row)]))
        return out

    def stats(self, ix):
        return ix.tree.stats()
