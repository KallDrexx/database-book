"""Chapter 16: the blocking operators. Sort (in memory, then external merge sort), TopN (a bounded heap),
HashAggregate (with hybrid spilling), SortAggregate, and HashDistinct.

Operators speak chapter 15's interface: open(), next() -> (rid, values) or None, close(). The ones here are written as
generators: open() creates the generator, next() advances it, close() runs its `finally` blocks, which delete temp files.

Memory is accounted in *payload bytes* (Project P.2 of chapter 16): 8 for an INTEGER or REAL, 1 for a BOOLEAN, the UTF-8
length for TEXT, 0 for NULL. The budget is M = work_mem * page_size. Temp data is written to DATA_DIR/tmp/ in
page-size units and counted in temp_pages_written.
"""
import heapq
import os
import struct

import codec

INT_MIN, INT_MAX = -2**63, 2**63 - 1
_INV = bytes(255 - i for i in range(256))
_Q = struct.Struct(">q")
_D = struct.Struct(">d")
_U8 = struct.Struct(">Q")


class AggError(Exception):
    """Raised by accumulators; the executor turns it into ERR type."""


# ------------------------------------------------------------------------------------ payload and encoding

def cell_size(v):
    if v is None:
        return 0
    if v is True or v is False:
        return 1
    if isinstance(v, str):
        return len(v) if v.isascii() else len(v.encode("utf-8"))
    return 8


def payload(vals):
    n = 0
    for v in vals:
        if v is not None:
            n += cell_size(v)
    return n


def ser_row(vals):
    """One temp record: uvarint length, then a tagged cell per value."""
    out = bytearray()
    for v in vals:
        if v is None:
            out.append(0)
        elif v is True:
            out.append(4)
        elif v is False:
            out.append(3)
        elif isinstance(v, int):
            out.append(1)
            out += _Q.pack(v)
        elif isinstance(v, float):
            out.append(2)
            out += _D.pack(v)
        else:
            b = v.encode("utf-8")
            out.append(5)
            out += codec.enc_uvarint(len(b))
            out += b
    return codec.enc_uvarint(len(out)) + bytes(out)


def de_row(buf):
    vals, i, n = [], 0, len(buf)
    while i < n:
        t = buf[i]
        i += 1
        if t == 0:
            vals.append(None)
        elif t == 1:
            vals.append(_Q.unpack_from(buf, i)[0])
            i += 8
        elif t == 2:
            vals.append(_D.unpack_from(buf, i)[0])
            i += 8
        elif t == 3:
            vals.append(False)
        elif t == 4:
            vals.append(True)
        else:
            ln, i = codec.dec_uvarint(buf, i)
            vals.append(buf[i:i + ln].decode("utf-8"))
            i += ln
    return vals


def read_rows(path):
    with open(path, "rb", buffering=1 << 16) as f:
        while True:
            ln = 0
            shift = 0
            while True:
                b = f.read(1)
                if not b:
                    if shift == 0:
                        return
                    raise IOError("truncated temp file")
                ln |= (b[0] & 0x7F) << shift
                if b[0] < 0x80:
                    break
                shift += 7
            yield de_row(f.read(ln))


# ------------------------------------------------------------------------------------ temp files

class TempSpace:
    """DATA_DIR/tmp: spill files, and the page counter behind `temp_pages_written`."""

    def __init__(self, data_dir, page_size):
        self.dir = os.path.join(data_dir, "tmp")
        self.page_size = page_size
        self.pages_written = 0
        self.n = 0
        os.makedirs(self.dir, exist_ok=True)
        for name in os.listdir(self.dir):
            try:
                os.unlink(os.path.join(self.dir, name))
            except OSError:
                pass

    def reset(self):
        self.pages_written = 0

    def spool(self):
        self.n += 1
        return Spool(self, os.path.join(self.dir, "spill-%06d" % self.n))


class Spool:
    """A temp file written sequentially, then read back once."""

    def __init__(self, space, path):
        self.space, self.path = space, path
        self.f = open(path, "wb", buffering=1 << 16)
        self.bytes = self.counted = 0
        self.rows = 0
        self.done = False

    def add(self, vals):
        b = ser_row(vals)
        self.f.write(b)
        self.bytes += len(b)
        self.rows += 1
        full = self.bytes // self.space.page_size
        if full > self.counted:
            self.space.pages_written += full - self.counted
            self.counted = full

    def finish(self):
        if not self.done:
            self.done = True
            self.f.close()
            if self.bytes > self.counted * self.space.page_size:
                self.space.pages_written += 1
                self.counted += 1
        return self

    def rows_iter(self):
        return read_rows(self.path)

    def delete(self):
        if not self.done:
            self.done = True
            self.f.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


# ------------------------------------------------------------------------------------ sort keys

def key_part(v, desc):
    if v is None:
        p = b"\x00"
    elif v is True or v is False:
        p = codec.enc_key_part("BOOLEAN", v)
    elif isinstance(v, int):
        p = codec.enc_key_part("INTEGER", v)
    elif isinstance(v, float):
        p = codec.enc_key_part("REAL", v)
    else:
        p = codec.enc_key_part("TEXT", v)
    return p.translate(_INV) if desc else p


def make_key(spec):
    """spec: [(column index, descending)]. The last cell of an item is its arrival number (a stable tie-break)."""
    def key(item):
        return b"".join([key_part(item[i], d) for i, d in spec]) + _U8.pack(item[-1])
    return key


# ------------------------------------------------------------------------------------ the sorter

class Sorter:
    """External merge sort. add() rows, then results(): rows in key order, ties in arrival order. Run generation
    sorts up to M payload bytes at a time; merging has fan-in B - 1 (B = work_mem pages)."""

    def __init__(self, space, spec, work_mem):
        self.space, self.key = space, make_key(spec)
        self.B = max(3, work_mem)
        self.M = self.B * space.page_size
        self.fan = min(self.B - 1, 200)
        self.buf, self.bytes, self.seq = [], 0, 0
        self.runs = []

    def add(self, vals):
        self.seq += 1
        item = list(vals)
        item.append(self.seq)
        self.buf.append(item)
        self.bytes += payload(vals)
        if self.bytes >= self.M:
            self._spill()

    def _spill(self):
        self.buf.sort(key=self.key)
        sp = self.space.spool()
        for item in self.buf:
            sp.add(item)
        self.runs.append(sp.finish())
        self.buf, self.bytes = [], 0

    def results(self):
        if not self.runs:
            self.buf.sort(key=self.key)
            for item in self.buf:
                yield item[:-1]
            return
        if self.buf:
            self._spill()
        while len(self.runs) > self.fan:
            group, self.runs = self.runs[:self.fan], self.runs[self.fan:]
            out = self.space.spool()
            for item in heapq.merge(*[r.rows_iter() for r in group], key=self.key):
                out.add(item)
            out.finish()
            for r in group:
                r.delete()
            self.runs.append(out)
        for item in heapq.merge(*[r.rows_iter() for r in self.runs], key=self.key):
            yield item[:-1]

    def cleanup(self):
        for r in self.runs:
            r.delete()
        self.runs = []
        self.buf = []


class _Rev:
    __slots__ = ("k",)

    def __init__(self, k):
        self.k = k

    def __lt__(self, other):
        return self.k > other.k


# ------------------------------------------------------------------------------------ operators

class GenOp:
    """open() builds the generator; next() pulls from it; close() releases whatever the generator holds."""

    def open(self):
        self.gen = self.run()

    def next(self):
        try:
            return next(self.gen)
        except StopIteration:
            return None

    def close(self):
        gen = getattr(self, "gen", None)
        if gen is not None:
            gen.close()
        self.gen = iter(())


class Sort(GenOp):
    def __init__(self, child, spec, space, work_mem):
        self.child, self.spec, self.space, self.work_mem = child, spec, space, work_mem

    def run(self):
        s = Sorter(self.space, self.spec, self.work_mem)
        self.child.open()
        try:
            try:
                while True:
                    row = self.child.next()
                    if row is None:
                        break
                    s.add(row[1])
            finally:
                self.child.close()
            for vals in s.results():
                yield None, vals
        finally:
            s.cleanup()


class TopN(GenOp):
    """The first k rows of the sorted input, in a heap of k rows. If the heap outgrows the memory budget the operator
    falls back to the external sort (the rows already dropped from the heap could not have been in the answer)."""

    def __init__(self, child, spec, k, space, work_mem):
        self.child, self.spec, self.k, self.space, self.work_mem = child, spec, k, space, work_mem

    def run(self):
        if self.k <= 0:
            return
        key = make_key(self.spec)
        M = max(3, self.work_mem) * self.space.page_size
        heap, seq, size, sorter = [], 0, 0, None     # heap of (_Rev(key), item); the root is the largest key kept
        self.child.open()
        try:
            try:
                while True:
                    row = self.child.next()
                    if row is None:
                        break
                    if sorter is not None:
                        sorter.add(row[1])
                        continue
                    seq += 1
                    item = list(row[1])
                    item.append(seq)
                    kk = key(item)
                    if len(heap) < self.k:
                        heapq.heappush(heap, (_Rev(kk), item))
                        size += payload(item)
                        if size > M:                      # k rows do not fit: become a full sort
                            sorter = Sorter(self.space, self.spec, self.work_mem)
                            sorter.seq = seq
                            for _r, it in heap:
                                sorter.seq = max(sorter.seq, it[-1])
                            raw = sorted(heap, key=lambda p: p[1][-1])
                            for _r, it in raw:
                                sorter.buf.append(it)
                                sorter.bytes += payload(it)
                                if sorter.bytes >= sorter.M:
                                    sorter._spill()
                            heap = []
                    elif kk < heap[0][0].k:
                        old = heapq.heapreplace(heap, (_Rev(kk), item))
                        size += payload(item) - payload(old[1])
            finally:
                self.child.close()
            if sorter is not None:
                for vals in sorter.results():
                    yield None, vals
            else:
                for _r, it in sorted(heap, key=lambda p: p[0].k):
                    yield None, it[:-1]
        finally:
            if sorter is not None:
                sorter.cleanup()


class Strip(GenOp):
    """Drops hidden trailing columns (sort keys that are not in the select list)."""

    def __init__(self, child, width):
        self.child, self.width = child, width

    def open(self):
        self.child.open()

    def next(self):
        row = self.child.next()
        return None if row is None else (None, row[1][:self.width])

    def close(self):
        self.child.close()


# ------------------------------------------------------------------------------------ aggregates

def check_int(v):
    if not INT_MIN <= v <= INT_MAX:
        raise AggError("integer overflow in SUM")
    return v


class Acc:
    """The state of one aggregate call in one group."""
    __slots__ = ("fn", "n", "s", "m")

    def __init__(self, fn):
        self.fn, self.n, self.s, self.m = fn, 0, 0, None

    def add(self, v):
        fn = self.fn
        if fn == "count*":
            self.n += 1
            return
        if v is None:
            return
        self.n += 1
        if fn == "sum" or fn == "avg":
            self.s += v
        elif fn == "min":
            if self.m is None or v < self.m:
                self.m = v
        elif fn == "max":
            if self.m is None or v > self.m:
                self.m = v

    def result(self):
        fn = self.fn
        if fn in ("count", "count*"):
            return self.n
        if self.n == 0:
            return None
        if fn == "sum":
            if isinstance(self.s, int):
                return check_int(self.s)
            if self.s != self.s or self.s in (float("inf"), float("-inf")):
                raise AggError("real overflow in SUM")
            return self.s
        if fn == "avg":
            if isinstance(self.s, int):
                return float(self.s) / self.n
            r = self.s / self.n
            if r != r or r in (float("inf"), float("-inf")):
                raise AggError("real overflow in AVG")
            return r
        return self.m


def new_accs(fns):
    return [Acc(f) for f in fns]


class HashAggregate(GenOp):
    """Input rows are keys + arguments: [k1..kn, a1..am] (one argument cell per aggregate that has one). Output rows are
    keys + results. Groups live in a dict; when the dict's payload would pass the budget, rows of *new* groups are
    partitioned by a hash of the key into temp files and aggregated afterwards, recursively with a new hash salt. A group is
    either wholly in memory or wholly in a partition, because a group that has been seen is in memory."""

    def __init__(self, child, nkeys, aggs, space, work_mem, level=0, source=None):
        self.child, self.nkeys, self.aggs = child, nkeys, aggs      # aggs: [(fn, arg column or None)]
        self.space, self.work_mem, self.level, self.source = space, work_mem, level, source

    def rows(self):
        if self.source is not None:
            yield from self.source
            return
        self.child.open()
        try:
            while True:
                row = self.child.next()
                if row is None:
                    return
                yield row[1]
        finally:
            self.child.close()

    def run(self):
        nk, aggs = self.nkeys, self.aggs
        fns = [f for f, _c in aggs]
        cols = [c for _f, c in aggs]
        M = max(3, self.work_mem) * self.space.page_size
        F = max(2, min(self.work_mem - 1, 32))
        groups, mem, parts = {}, 0, None
        try:
            for vals in self.rows():
                key = tuple(vals[:nk])
                accs = groups.get(key)
                if accs is None:
                    gp = payload(key) + 8 * len(aggs)
                    if groups and mem + gp > M:
                        if parts is None:
                            parts = [self.space.spool() for _ in range(F)]
                        parts[hash((self.level, key)) % F].add(vals)
                        continue
                    accs = groups[key] = new_accs(fns)
                    mem += gp
                for a, c in zip(accs, cols):
                    a.add(None if c is None else vals[c])
            if parts is not None:
                for p in parts:
                    p.finish()
            if not groups and nk == 0 and parts is None and self.level == 0:
                yield None, [a.result() for a in new_accs(fns)]
                return
            for key, accs in groups.items():
                yield None, list(key) + [a.result() for a in accs]
            groups = {}
            if parts is not None:
                for p in parts:
                    if p.rows:
                        sub = HashAggregate(None, nk, aggs, self.space, self.work_mem, self.level + 1, p.rows_iter())
                        yield from sub.run()
                    p.delete()
        finally:
            if parts is not None:
                for p in parts:
                    p.delete()


class SortAggregate(GenOp):
    """Sort the input rows by the group key (external merge sort), then fold each run of equal keys."""

    def __init__(self, child, nkeys, aggs, space, work_mem):
        self.child, self.nkeys, self.aggs, self.space, self.work_mem = child, nkeys, aggs, space, work_mem

    def run(self):
        nk, aggs = self.nkeys, self.aggs
        fns = [f for f, _c in aggs]
        cols = [c for _f, c in aggs]
        if nk == 0:                              # one group: there is nothing to sort, just fold
            accs = new_accs(fns)
            self.child.open()
            try:
                while True:
                    row = self.child.next()
                    if row is None:
                        break
                    for a, c in zip(accs, cols):
                        a.add(None if c is None else row[1][c])
            finally:
                self.child.close()
            yield None, [a.result() for a in accs]
            return
        s = Sorter(self.space, [(i, False) for i in range(nk)], self.work_mem)
        try:
            self.child.open()
            try:
                while True:
                    row = self.child.next()
                    if row is None:
                        break
                    s.add(row[1])
            finally:
                self.child.close()
            cur, accs = None, None
            for vals in s.results():
                key = tuple(vals[:nk])
                if accs is None or key != cur:
                    if accs is not None:
                        yield None, list(cur) + [a.result() for a in accs]
                    cur, accs = key, new_accs(fns)
                for a, c in zip(accs, cols):
                    a.add(None if c is None else vals[c])
            if accs is not None:
                yield None, list(cur) + [a.result() for a in accs]
            elif nk == 0:
                yield None, [a.result() for a in new_accs(fns)]
        finally:
            s.cleanup()


class HashDistinct(GenOp):
    """Emits a row the first time it is seen, so a LIMIT above can stop the input early. Rows that arrive when the set of
    seen rows has reached the budget are partitioned to temp files, and each partition is deduplicated afterwards."""

    def __init__(self, child, space, work_mem, level=0, source=None):
        self.child, self.space, self.work_mem, self.level, self.source = child, space, work_mem, level, source

    def rows(self):
        if self.source is not None:
            yield from self.source
            return
        self.child.open()
        try:
            while True:
                row = self.child.next()
                if row is None:
                    return
                yield row[1]
        finally:
            self.child.close()

    def run(self):
        M = max(3, self.work_mem) * self.space.page_size
        F = max(2, min(self.work_mem - 1, 32))
        seen, mem, parts = set(), 0, None
        try:
            for vals in self.rows():
                key = tuple(vals)
                if key in seen:
                    continue
                gp = payload(key)
                if seen and mem + gp > M:
                    if parts is None:
                        parts = [self.space.spool() for _ in range(F)]
                    parts[hash((self.level, key)) % F].add(vals)
                    continue
                seen.add(key)
                mem += gp
                yield None, list(vals)
            if parts is not None:
                for p in parts:
                    p.finish()
                seen = set()
                for p in parts:
                    if p.rows:
                        yield from HashDistinct(None, self.space, self.work_mem, self.level + 1, p.rows_iter()).run()
                    p.delete()
        finally:
            if parts is not None:
                for p in parts:
                    p.delete()
