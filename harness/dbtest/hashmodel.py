"""Helpers for chapter 11 tests: a wrapper for the `.hash` commands, the normative hash function, a key generator
for adversarial (same-bucket) keys, and the capacity, depth and cost formulas of the chapter's Performance section.

The model knows only what the book guarantees: a key maps to one INTEGER value, a duplicate key is refused,
`.hash get` finds exactly the keys inserted, and `.hash stats` reports the five numbers of Project P.2. The one
implementation detail it uses is the hash function, because the chapter fixes it (Project P.3.1): that is what
lets the harness build keys that land in the same bucket.
"""
import math
import struct

from . import gen
from .assertions import TestFailure
from .heapmodel import expect, trunc
from .models import SortedMapModel

STATS_KEYS = ["global_depth", "buckets", "splits", "entries", "overflow_pages"]
MAX_DEPTH = 12
HEADER_BUDGET, ENTRY_BUDGET, VALUE_BYTES = 32, 8, 8   # the overhead budget, as in chapter 8
M64 = 0xFFFFFFFFFFFFFFFF
FNV_OFFSET, FNV_PRIME = 0xCBF29CE484222325, 0x100000001B3


# -- the normative hash (Project P.3.1) -------------------------------------------------------------
def _fmix(h):
    h ^= h >> 33
    h = (h * 0xFF51AFD7ED558CCD) & M64
    h ^= h >> 33
    h = (h * 0xC4CEB9FE1A85EC53) & M64
    return h ^ (h >> 33)


def fnv_state(data, h=FNV_OFFSET):
    for b in data:
        h = ((h ^ b) * FNV_PRIME) & M64
    return h


def hash64(data):
    """FNV-1a (64 bit) over the key bytes, then the murmur3 finalizer."""
    return _fmix(fnv_state(data))


def top_bits(data, n):
    return hash64(data) >> (64 - n) if n else 0


def enc_key(typ, v):
    """Chapter 2 order-preserving key encoding of one non-NULL value."""
    if typ == "INTEGER":
        return b"\x01" + struct.pack(">Q", (v + (1 << 63)) & M64)
    if typ == "REAL":
        if v == 0.0:
            v = 0.0
        (bits,) = struct.unpack(">Q", struct.pack(">d", v))
        return b"\x01" + struct.pack(">Q", (~bits & M64) if bits >> 63 else bits | (1 << 63))
    if typ == "BOOLEAN":
        return b"\x01" + (b"\x01" if v else b"\x00")
    return b"\x01" + v.encode("utf-8").replace(b"\x00", b"\x00\xff") + b"\x00\x00"


def same_bucket_ints(count, bits=MAX_DEPTH, target=0, start=0):
    """`count` INTEGER keys (from `start` up, below 2^24) whose hashes agree in their top `bits` bits.

    About count * 2^bits hashes are computed, with the constant prefix of the key bytes done once."""
    prefix = fnv_state(enc_key("INTEGER", 0)[:6])
    out, i = [], start
    while len(out) < count:
        if i >= 1 << 24:
            raise TestFailure("same_bucket_ints ran out of candidates")
        h = fnv_state(struct.pack(">I", i)[1:], prefix)
        if _fmix(h) >> (64 - bits) == target:
            out.append(i)
        i += 1
    return out


# -- formulas of Performance and Project P.5 ------------------------------------------------------------
def key_bytes(typ):
    return 9 if typ in ("INTEGER", "REAL") else 2


def bucket_capacity(page_size, k):
    """Entries a bucket page must be able to hold: floor((P - 32) / (k + 16))."""
    return (page_size - HEADER_BUDGET) // (k + VALUE_BYTES + ENTRY_BUDGET)


def min_buckets(page_size, k, n):
    """No fewer than ceil(N (k + 8) / P): an entry takes at least its key and its 8-byte value."""
    return max(1, -(-n * (k + VALUE_BYTES) // page_size))


def max_buckets(page_size, k, n):
    """No more than twice the ideal packing: floor(2N / c) + 1."""
    return 2 * n // bucket_capacity(page_size, k) + 1


def min_depth(page_size, k, n):
    """2^g >= buckets >= N (k + 8) / P."""
    return max(0, math.ceil(math.log2(min_buckets(page_size, k, n)))) if n > 1 else 0


def max_depth(page_size, k, n):
    """ceil(log2(N / c)) + 3, and never above MAX_DEPTH."""
    return min(MAX_DEPTH, max(0, math.ceil(math.log2(max(1, n / bucket_capacity(page_size, k))))) + 3)


def lit(typ, v):
    return gen.meta_literal(v)


class Hash:
    """Sends the .hash commands for one hash table and checks the shape of every reply."""

    def __init__(self, db, name, typ):
        self.db, self.name, self.typ = db, name, typ

    def create(self):
        r = self.db.send(".hash create %s %s" % (self.name, self.typ))
        expect(r.status == "OK" and not r.rows, ".hash create %s %s should answer OK" % (self.name, self.typ),
               "OK", trunc(r.text()))
        return self

    def cmd_insert(self, k, v):
        return ".hash insert %s %s %d" % (self.name, lit(self.typ, k), v)

    def cmd_get(self, k):
        return ".hash get %s %s" % (self.name, lit(self.typ, k))

    def cmd_delete(self, k):
        return ".hash delete %s %s" % (self.name, lit(self.typ, k))

    def insert(self, k, v):
        return self.db.send(self.cmd_insert(k, v))

    def get(self, k):
        return self.parse_get(k, self.db.send(self.cmd_get(k)))

    def parse_get(self, k, r):
        expect(r.ok, ".hash get %s %s failed" % (self.name, trunc(k)), "OK 0 rows / OK 1 rows", trunc(r.text()))
        if r.status == "OK 0 rows":
            expect(not r.rows, "a miss has no row line", "OK 0 rows", trunc(r.text()))
            return None
        expect(r.status == "OK 1 rows" and len(r.rows) == 1 and r.rows[0].startswith("| ")
               and r.rows[0][2:].lstrip("-").isdigit(),
               ".hash get on a present key: one row line '| <value>', then OK 1 rows", "| <int>\nOK 1 rows",
               trunc(r.text()))
        return int(r.rows[0][2:])

    def delete(self, k):
        r = self.db.send(self.cmd_delete(k))
        return self.parse_delete(k, r)

    @staticmethod
    def parse_delete(k, r):
        expect(r.status in ("OK 0", "OK 1") and not r.rows,
               ".hash delete %s: one status line, OK 1 (removed) or OK 0 (absent)" % trunc(k),
               "OK 1 / OK 0", trunc(r.text()))
        return r.status == "OK 1"

    def stats(self):
        return parse_stats(self.db.send(".hash stats " + self.name), ".hash stats " + self.name)

    def check_stats(self, model, page_size, what, k=None, expect_overflow_free=False):
        """The invariants of P.2: entries, buckets = splits + 1, 2^g >= buckets, and the Performance bounds."""
        st = self.stats()
        k = k or key_bytes(self.typ)
        expect(st["entries"] == len(model), "%s: .hash stats entries" % what, len(model), st["entries"])
        expect(st["buckets"] == st["splits"] + 1, "%s: every split adds exactly one bucket (buckets = splits + 1)" % what,
               "buckets=%d" % (st["splits"] + 1), "buckets=%d" % st["buckets"])
        expect(st["buckets"] <= 2 ** st["global_depth"] <= 2 ** MAX_DEPTH,
               "%s: the directory has a slot for every bucket and at most 2^%d slots" % (what, MAX_DEPTH),
               "buckets <= 2^global_depth <= %d" % 2 ** MAX_DEPTH, st)
        if expect_overflow_free:
            expect(st["overflow_pages"] == 0, "%s: no overflow page is needed for spread-out keys" % what, 0,
                   st["overflow_pages"])
            n = len(model)
            expect(min_buckets(page_size, k, n) <= st["buckets"] <= max_buckets(page_size, k, n),
                   "%s: %d entries at page size %d (c = %d): buckets within [N (k + 8) / P, 2N/c + 1]"
                   % (what, n, page_size, bucket_capacity(page_size, k)),
                   "%d <= buckets <= %d" % (min_buckets(page_size, k, n), max_buckets(page_size, k, n)),
                   st["buckets"])
            expect(min_depth(page_size, k, n) <= st["global_depth"] <= max_depth(page_size, k, n),
                   "%s: global_depth for %d entries" % (what, n),
                   "%d <= global_depth <= %d" % (min_depth(page_size, k, n), max_depth(page_size, k, n)),
                   st["global_depth"])
        return st

    def cost(self, cmd):
        """Run a command after `.stats reset`; return (response, disk_reads, disk_writes)."""
        expect(self.db.send(".stats reset").status == "OK", ".stats reset")
        r = self.db.send(cmd)
        s = self.db.stats()
        return r, s["disk_reads"], s["disk_writes"]

    def warm(self):
        """The first .hash command after a start may load the registry; do a harmless one before measuring."""
        self.db.send(".hash stats " + self.name)

    # -- pipelined bulk helpers (answers are checked against the model) -------------------------------
    def bulk_insert(self, model, items, batch=400):
        for i in range(0, len(items), batch):
            chunk = items[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_insert(k, v) for k, v in chunk])
            for (k, v), r in zip(chunk, resps):
                if model.insert(k, v):
                    expect(r.status == "OK" and not r.rows, "insert of a new key %s should answer OK" % trunc(k),
                           "OK", trunc(r.text()))
                else:
                    expect(r.kind == "ERR" and r.category == "constraint",
                           "insert of the existing key %s should be ERR constraint" % trunc(k),
                           "ERR constraint", trunc(r.text()))

    def verify_gets(self, model, probes, what, batch=400):
        for i in range(0, len(probes), batch):
            chunk = probes[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_get(k) for k in chunk])
            for k, r in zip(chunk, resps):
                got, want = self.parse_get(k, r), model.get(k)
                if got != want:
                    raise TestFailure("%s: .hash get %s %s" % (what, self.name, trunc(lit(self.typ, k))),
                                      "(no row)" if want is None else want, "(no row)" if got is None else got)

    def bulk_delete(self, model, keys, batch=400):
        for i in range(0, len(keys), batch):
            chunk = keys[i:i + batch]
            resps = self.db.send_pipelined([self.cmd_delete(k) for k in chunk])
            for k, r in zip(chunk, resps):
                was = model.delete(k)
                got = self.parse_delete(k, r)
                expect(got == was, ".hash delete %s: OK %d expected" % (trunc(k), int(was)), "OK %d" % int(was),
                       trunc(r.text()))


def parse_stats(r, what):
    expect(r.ok and not r.detail and len(r.rows) == 5,
           "%s: five rows then OK" % what,
           "| global_depth=<n>\n| buckets=<n>\n| splits=<n>\n| entries=<n>\n| overflow_pages=<n>\nOK", trunc(r.text()))
    out = {}
    for want, row in zip(STATS_KEYS, r.rows):
        k, _, v = row[2:].partition("=")
        expect(k == want and v.isdigit(), "%s: row %d should be '| %s=<n>'" % (what, len(out) + 1, want),
               "| %s=<n>" % want, trunc(row))
        out[k] = int(v)
    return out


def new_model():
    return SortedMapModel()
