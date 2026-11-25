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
