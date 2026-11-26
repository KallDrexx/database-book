"""Chapter 17: the join operators. Each takes an outer operator (the rows produced so far: the concatenated rows of the earlier
range variables) and one base table (the inner), and produces the concatenated rows for which every condition is true.

  NestedLoop       for each outer row, scan the whole inner table.                      M + m * N pages
  BlockNestedLoop  take outer rows a block at a time (B - 2 pages of payload), scan the inner table once per block.
  IndexNestedLoop  for each outer row, probe an index on the inner table, fetch the matching rows.
  HashJoin         build a hash table on the inner table, stream the outer rows through it; Grace partitioning when the
                   build side exceeds the budget.

`keys` is [(outer position, inner column, mixed)]: the equality conjuncts of the step that compare a plain outer column with a
plain inner column (`mixed`: one is INTEGER and the other REAL, so both sides are compared as REAL). `conds` is every
condition of the step, compiled, applied to the concatenated row. NULL never equals anything, so a NULL key never matches.
"""
import codec
from sortagg import GenOp, payload


def key_of(vals, positions, mixed):
    """The hashable comparison key of the cells at `positions`, or None if one is NULL."""
    out = []
    for p, m in zip(positions, mixed):
        v = vals[p]
        if v is None:
            return None
        out.append(float(v) if m else v)
    return tuple(out)


def inner_rows(op):
    """The value lists of an inner operator (a scan, maybe under a filter), opened afresh: one pass over the inner side."""
    op.open()
    try:
        while True:
            r = op.next()
            if r is None:
                return
            yield r[1]
    finally:
        op.close()


def all_true(conds, row):
    for c in conds:
        if c(row) is not True:
            return False
    return True


class NestedLoop(GenOp):
    def __init__(self, outer, inner, conds):
        self.outer, self.inner, self.conds = outer, inner, conds

    def run(self):
        conds = self.conds
        self.outer.open()
        try:
            while True:
                o = self.outer.next()
                if o is None:
                    return
                for iv in inner_rows(self.inner):
                    row = o[1] + iv
                    if all_true(conds, row):
                        yield None, row
        finally:
            self.outer.close()


class BlockNestedLoop(GenOp):
    def __init__(self, outer, inner, keys, conds, work_mem, page_size):
        self.outer, self.inner, self.keys, self.conds = outer, inner, keys, conds
        self.cap = max(1, max(3, work_mem) - 2) * page_size

    def run(self):
        conds, keys = self.conds, self.keys
        opos = [k[0] for k in keys]
        ipos = [k[1] for k in keys]
        mixed = [k[2] for k in keys]
        self.outer.open()
        try:
            carry, done = None, False
            while not done:
                block, mem = [], 0
                if carry is not None:
                    block, mem, carry = [carry], payload(carry), None
                while True:
                    o = self.outer.next()
                    if o is None:
                        done = True
                        break
                    p = payload(o[1])
                    if block and mem + p > self.cap:
                        carry = o[1]
                        break
                    block.append(o[1])
                    mem += p
                if not block:
                    break
                if keys:
                    table = {}
                    for ov in block:
                        k = key_of(ov, opos, mixed)
                        if k is not None:
                            table.setdefault(k, []).append(ov)
                    if not table:
                        continue
                    for iv in inner_rows(self.inner):
                        k = key_of(iv, ipos, mixed)
                        if k is None:
                            continue
                        for ov in table.get(k, ()):
                            row = ov + iv
                            if all_true(conds, row):
                                yield None, row
                else:
                    for iv in inner_rows(self.inner):
                        for ov in block:
                            row = ov + iv
                            if all_true(conds, row):
                                yield None, row
        finally:
            self.outer.close()


class IndexNestedLoop(GenOp):
    """`ix` is an index of the inner table; `prefix_keys` are the (outer position, inner column) pairs for its leading columns."""

    def __init__(self, outer, table, ix, ims, opos, ctypes, conds, ipred=None):
        self.outer, self.t, self.ix, self.ims = outer, table, ix, ims
        self.opos, self.ctypes, self.conds = opos, ctypes, conds
        self.ipred = ipred          # chapter 18: the conditions on the inner table alone, tested on the fetched row

    def run(self):
        t, conds, ims, ix = self.t, self.conds, self.ims, self.ix
        mixed = [False] * len(self.opos)
        self.outer.open()
        try:
            while True:
                o = self.outer.next()
                if o is None:
                    return
                k = key_of(o[1], self.opos, mixed)
                if k is None:
                    continue
                prefix = codec.enc_key(self.ctypes, list(k))
                for _key, rid in ims.matches(ix, prefix):
                    d = t.heap.try_get(rid) if hasattr(t.heap, "try_get") else t.heap.get(rid)
                    if d is None:                       # chapter 26: a version this transaction does not see
                        continue
                    iv = codec.dec_row(t.types, d)
                    if self.ipred is not None and not all_true(self.ipred, iv):
                        continue
                    row = o[1] + iv
                    if all_true(conds, row):
                        yield None, row
        finally:
            self.outer.close()


MAX_LEVEL = 6


class HashJoin(GenOp):
    def __init__(self, outer, inner, keys, resid, space, work_mem, page_size):
        self.outer, self.inner, self.keys, self.resid, self.space = outer, inner, keys, resid, space
        self.B = max(3, work_mem)
        self.M = self.B * page_size
        self.F = max(2, self.B - 2)
        self.opos = [k[0] for k in keys]
        self.ipos = [k[1] for k in keys]
        self.mixed = [k[2] for k in keys]
        self.spools = []

    def spool(self):
        s = self.space.spool()
        self.spools.append(s)
        return s

    def probe(self, table, ov):
        k = key_of(ov, self.opos, self.mixed)
        if k is None:
            return
        for iv in table.get(k, ()):
            row = ov + iv
            if all_true(self.resid, row):
                yield None, row

    def run(self):
        F = self.F
        try:
            table, mem, parts = {}, 0, None
            for iv in inner_rows(self.inner):
                k = key_of(iv, self.ipos, self.mixed)
                if k is None:
                    continue                           # a NULL key never matches: the row is not kept
                if parts is None:
                    table.setdefault(k, []).append(iv)
                    mem += payload(iv)
                    if mem > self.M:                   # over budget: partition everything seen so far, and the rest
                        parts = [self.spool() for _ in range(F)]
                        for kk, rows in table.items():
                            for r in rows:
                                parts[hash((0, kk)) % F].add(r)
                        table = {}
                else:
                    parts[hash((0, k)) % F].add(iv)
            self.outer.open()
            try:
                if parts is None:                      # in memory: stream the outer rows through the table
                    while True:
                        o = self.outer.next()
                        if o is None:
                            return
                        yield from self.probe(table, o[1])
                else:
                    probes = [self.spool() for _ in range(F)]
                    while True:
                        o = self.outer.next()
                        if o is None:
                            break
                        k = key_of(o[1], self.opos, self.mixed)
                        if k is not None:
                            probes[hash((0, k)) % F].add(o[1])
            finally:
                self.outer.close()
            for p in parts + probes:
                p.finish()
            for b, p in zip(parts, probes):
                yield from self.partition(b, p, 1)
        finally:
            for s in self.spools:
                s.delete()

    def partition(self, build, probe, level):
        """Join one pair of partition files; a build file over the budget is split again with a new hash."""
        if not build.rows or not probe.rows:
            build.delete()
            probe.delete()
            return
        table, mem, big = {}, 0, False
        for iv in build.rows_iter():
            k = key_of(iv, self.ipos, self.mixed)
            table.setdefault(k, []).append(iv)
            mem += payload(iv)
            if mem > self.M and level < MAX_LEVEL:
                big = True
                break
        if not big:
            for ov in probe.rows_iter():
                yield from self.probe(table, ov)
            build.delete()
            probe.delete()
            return
        table = None
        F = self.F
        bs = [self.spool() for _ in range(F)]
        ps = [self.spool() for _ in range(F)]
        for iv in build.rows_iter():
            bs[hash((level, key_of(iv, self.ipos, self.mixed))) % F].add(iv)
        for ov in probe.rows_iter():
            ps[hash((level, key_of(ov, self.opos, self.mixed))) % F].add(ov)
        build.delete()
        probe.delete()
        for s in bs + ps:
            s.finish()
        for b, p in zip(bs, ps):
            yield from self.partition(b, p, level + 1)
