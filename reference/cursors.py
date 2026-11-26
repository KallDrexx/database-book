"""Chapter 27: cursors.

A cursor is a suspended iterator tree. DECLARE plans a SELECT (with the first-rows rule of executor.ordered_scan) and keeps the
plan; the operators are built and opened by the first FETCH, so a cursor reads nothing until it is asked. Each FETCH pulls up to n
rows through the tree and stops. Between two FETCHes the cursor pins no page: a heap scan holds its position in a generator that
has copied the rows of its current page, and an index scan remembers the last key it returned and finds its place again by
a fresh descent from the root (so the tree may have been changed, or vacuumed, in the meantime). Before every resume the
operators are pointed at the catalog and index objects that are current, because a rollback of another session rebuilds them.

Stability comes from the layers below: with locking the SELECT's locks are taken by DECLARE and kept to the end of the
transaction; with mvcc the cursor reads through its transaction's snapshot. A session may not change a table one of its own
open cursors reads (executor.guard_cursor_tables).
"""
import copy


def _is_op(v):
    return hasattr(v, "open") and hasattr(v, "next") and hasattr(v, "close")


def walk(op, seen=None):
    """Every operator of the tree under (and including) op."""
    seen = set() if seen is None else seen
    if id(op) in seen:
        return
    seen.add(id(op))
    yield op
    for v in list(vars(op).values()):
        if _is_op(v):
            yield from walk(v, seen)
        elif isinstance(v, (list, tuple)):
            for x in v:
                if _is_op(x):
                    yield from walk(x, seen)


def rebind(op, srv):
    """Point every operator at the current catalog and index objects."""
    cat, ims = srv.catalog, srv.indexes
    for o in walk(op):
        for k, v in list(vars(o).items()):
            if type(v).__name__ == "Table" and hasattr(v, "heap"):
                setattr(o, k, cat.get(v.name))
            elif type(v).__name__ == "IndexManager":
                setattr(o, k, ims)
            elif type(v).__name__ == "Index":
                setattr(o, k, ims.get(v.name))
            elif type(v).__name__ == "Access":
                v2 = copy.copy(v)
                v2.ix = ims.get(v.ix.name)
                setattr(o, k, v2)


class Cursor:
    def __init__(self, name, plan, tables):
        self.name, self.plan, self.tables = name, plan, tables
        self.op = None
        self.fetched = 0
        self.exhausted = False

    def fetch(self, n, srv):
        if self.op is None:
            self.op = self.plan.build()
            self.op.open()
        else:
            rebind(self.op, srv)
        rows = []
        try:
            while len(rows) < n:
                r = self.op.next()
                if r is None:
                    self.exhausted = True
                    break
                rows.append(r)
        finally:
            for o in walk(self.op):
                if hasattr(o, "suspend"):
                    o.suspend()
        self.fetched += len(rows)
        return rows

    def close(self):
        op, self.op = self.op, None
        if op is not None:
            op.close()
