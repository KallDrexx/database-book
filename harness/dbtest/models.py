"""Reference models used by randomized tests."""
import bisect


class SortedMapModel:
    """dict + sorted key list: model for heaps, B+trees and hash indexes."""

    def __init__(self):
        self.d, self.keys = {}, []

    def insert(self, k, v):
        if k in self.d:
            return False
        self.d[k] = v
        bisect.insort(self.keys, k)
        return True

    def put(self, k, v):
        if k not in self.d:
            bisect.insort(self.keys, k)
        self.d[k] = v

    def get(self, k):
        return self.d.get(k)

    def delete(self, k):
        if k not in self.d:
            return False
        del self.d[k]
        del self.keys[bisect.bisect_left(self.keys, k)]
        return True

    def range(self, lo=None, hi=None):
        i = 0 if lo is None else bisect.bisect_left(self.keys, lo)
        j = len(self.keys) if hi is None else bisect.bisect_right(self.keys, hi)
        return [(k, self.d[k]) for k in self.keys[i:j]]

    def __len__(self):
        return len(self.d)


class TableModel:
    """Rows as tuples; a minimal relational model for DML/SELECT checks."""

    def __init__(self, columns):
        self.columns, self.rows = list(columns), []

    def insert(self, row):
        self.rows.append(tuple(row))

    def delete_where(self, pred):
        n = len(self.rows)
        self.rows = [r for r in self.rows if not pred(r)]
        return n - len(self.rows)

    def update_where(self, pred, fn):
        n = 0
        for i, r in enumerate(self.rows):
            if pred(r):
                self.rows[i] = tuple(fn(r))
                n += 1
        return n

    def select(self, pred=lambda r: True, order=None):
        out = [r for r in self.rows if pred(r)]
        return sorted(out, key=order) if order else out


# ---- chapter 2: byte-exact varint model and size budgets --------------------------------------

def uvarint(n):
    """Unsigned LEB128 (Appendix C.1)."""
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def zigzag(n):
    return ((n << 1) ^ (n >> 63)) & (2**64 - 1)


def int_encoding(n):
    """INTEGER standalone encoding: zigzag varint (Appendix C.1)."""
    return uvarint(zigzag(n))


def value_budget(typ, v):
    """Largest allowed encoded size of one non-NULL value (chapter 2, Project P.5)."""
    if typ == "INTEGER":
        return len(int_encoding(v))
    if typ == "REAL":
        return 8
    if typ == "BOOLEAN":
        return 1
    n = len(v.encode("utf-8"))
    return n + len(uvarint(n))


def row_budget(types, vals):
    return (len(types) + 7) // 8 + sum(value_budget(t, v) for t, v in zip(types, vals)
                                         if v is not None)


def key_budget(types, vals):
    total = 0
    for t, v in zip(types, vals):
        total += 1
        if v is not None:
            total += {"INTEGER": 8, "REAL": 8, "BOOLEAN": 1}.get(t) or 2 * len(v.encode("utf-8")) + 2
    return total


def key_order(types, vals):
    """Python sort key equal to the book's key ordering: NULL first, then natural order."""
    return tuple((0, 0) if v is None else (1, v) for v in vals)
