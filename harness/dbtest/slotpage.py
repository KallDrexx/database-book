"""Helpers for chapter 4 tests: a model of one slotted page and a thin command wrapper.

The model knows only what the book guarantees (Chapter 4, Project): which slots are live, their
bytes, the lowest-free-slot rule, and the free-space bounds. It knows nothing about byte layout.
"""
from .assertions import TestFailure

HEADER_BUDGET = 64      # bytes of page overhead the book allows (Chapter 4, P.4)
ENTRY_BUDGET = 8        # bytes of slot overhead per directory entry


def expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


class PageModel:
    def __init__(self, page_size):
        self.ps = page_size
        self.recs = {}          # slot -> bytes
        self.top = 0            # 1 + highest slot number ever handed out

    def next_slot(self):
        s = 0
        while s in self.recs:
            s += 1
        return s

    def live_bytes(self):
        return sum(len(v) for v in self.recs.values())

    def min_free_after_compact(self):
        """Smallest `.slot free` right after `.slot compact` that the overhead budget permits."""
        return self.ps - HEADER_BUDGET - self.live_bytes() - ENTRY_BUDGET * self.top


class Slots:
    """Wraps a DB for one page: sends the .slot commands and checks the shape of replies."""

    def __init__(self, db, pid):
        self.db, self.pid = db, pid

    def _c(self, sub, *args):
        return self.db.send(".slot %s %d %s" % (sub, self.pid, " ".join(str(a) for a in args)) if args
                            else ".slot %s %d" % (sub, self.pid))

    def init(self):
        r = self._c("init")
        expect(r.status == "OK" and not r.rows, ".slot init", "OK", r.text())

    def insert(self, data):
        return self._c("insert", data.hex())

    def update(self, slot, data):
        return self._c("update", slot, data.hex())

    def delete(self, slot):
        return self._c("delete", slot)

    def get(self, slot):
        return self._c("get", slot)

    def compact(self):
        r = self._c("compact")
        expect(r.status == "OK" and not r.rows, ".slot compact", "OK", r.text())

    def free(self):
        r = self._c("free")
        expect(r.kind == "OK" and not r.rows and r.detail.isdigit(), ".slot free reply",
               "OK <bytes>", r.text())
        return int(r.detail)

    def slot_of(self, r, what):
        expect(r.kind == "OK" and not r.rows and r.detail.isdigit(), "%s should return OK <slot>" % what,
               "OK <slot>", r.text())
        return int(r.detail)

    def free_after_compact(self):
        self.compact()
        return self.free()

    def verify(self, model, what):
        """Every live slot reads back exactly; every other slot below the highest used is ERR name."""
        for s in range(max(model.top, max(model.recs, default=-1) + 1) + 1):
            r = self.get(s)
            if s in model.recs:
                expect(r.ok and r.cells() == [[model.recs[s].hex()]], "%s: slot %d content" % (what, s),
                       "| " + model.recs[s].hex()[:60], r.text()[:80])
            else:
                expect(r.kind == "ERR" and r.category == "name", "%s: slot %d is not live" % (what, s),
                       "ERR name", r.status)
