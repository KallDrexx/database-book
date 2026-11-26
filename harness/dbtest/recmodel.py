"""Chapter 21 helpers: `.recovery stats`, the page prefix on disk, fault injection runs, and the "before or after" outcome check.

What the book guarantees (Chapter 21, Project): after a crash at any point, every statement answered OK is present, and the statement
that was running is either entirely absent or entirely present, never partly. The model below checks exactly that, through
the table and its secondary index. It reads the data file only for the byte-exact page prefix of Appendix C.3.
"""
import os
import re
import shutil
import struct
import zlib

from .assertions import TestFailure
from .driver import DBExited
from .heapmodel import expect, trunc
from .walmodel import Log

REC_KEYS = ["redo_records", "redo_skipped", "undo_records", "start_lsn", "torn_pages"]
HEADER = 20            # the file header of Appendix C.2; on page 0 the page prefix follows it
PREFIX = 12


# ---------------------------------------------------------------------------------------------------- .recovery stats
def recovery_stats(db):
    r = db.send(".recovery stats")
    expect(r.status == "OK", ".recovery stats should answer a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=([0-9]+)", row)
        expect(m is not None, ".recovery stats rows are `key=value` with a decimal value", "| redo_records=0", trunc(row))
        out[m.group(1)] = int(m.group(2))
    expect(list(out) == REC_KEYS, ".recovery stats prints exactly these keys, in this order", REC_KEYS, list(out))
    return out


# ------------------------------------------------------------------------------------------------ the data file's pages
def read_pages(data_dir):
    """(page size, [page bytes]) from db.byo, read directly."""
    path = os.path.join(getattr(data_dir, "data_dir", data_dir), "db.byo")
    with open(path, "rb") as f:
        raw = f.read()
    ps = struct.unpack_from("<I", raw, 8)[0]
    return ps, [raw[i:i + ps] for i in range(0, len(raw) - len(raw) % ps, ps)]


def prefix_at(pid):
    return HEADER if pid == 0 else 0


def stored_prefix(pid, img):
    o = prefix_at(pid)
    return struct.unpack_from("<QI", img, o)       # (page-LSN, checksum)


def page_intact(pid, img):
    """Appendix C.3: the checksum is the CRC-32 of the whole page with its own 4 bytes taken as zero; a page of zeros is valid."""
    if not any(img):
        return True
    o = prefix_at(pid)
    tmp = bytearray(img)
    tmp[o + 8:o + 12] = bytes(4)
    return zlib.crc32(bytes(tmp)) == struct.unpack_from("<I", img, o + 8)[0]


def bad_pages(data_dir):
    ps, pages = read_pages(data_dir)
    return [pid for pid, img in enumerate(pages) if not page_intact(pid, img)]


def corrupt_page(data_dir, pid, at, ps=None):
    """Flip one bit of a page in the data file (bit rot)."""
    path = os.path.join(getattr(data_dir, "data_dir", data_dir), "db.byo")
    with open(path, "r+b") as f:
        if ps is None:
            f.seek(8)
            ps = struct.unpack("<I", f.read(4))[0]
        f.seek(pid * ps + at)
        b = f.read(1)
        f.seek(pid * ps + at)
        f.write(bytes([b[0] ^ 0x10]))


# ------------------------------------------------------------------------------------------------------ crash running
class Death:
    """What happened while a workload ran against a database armed with a fault flag."""

    def __init__(self):
        self.died = False
        self.acked = 0
        self.before = None      # the model's rows before the statement that was running when it died
        self.after = None       # ... and after it


def run_until_death(db, model, rng, n, op=None, timeout=None):
    """Send up to n random statements one by one. Stops at the first sign that the process died (a closed pipe). `model` is a
    walmodel.Table; the statement running at death is the one whose reply never came."""
    d = Death()
    timeout = timeout or max(db.timeout, 30.0)
    for _ in range(n):
        before = dict(model.rows)
        sql, want = op() if op else model.op(rng)
        try:
            r = db.send(sql, timeout=timeout)
        except DBExited:
            d.died, d.before, d.after = True, before, dict(model.rows)
            return d
        expect(r.status.startswith(want), "reply to %s" % trunc(sql, 90), want, trunc(r.text()))
        d.acked += 1
    return d


def send_until_death(db, sql, timeout=None):
    """Send one statement; True if the process died instead of answering."""
    try:
        db.send(sql, timeout=timeout or max(db.timeout, 30.0))
        return False
    except DBExited:
        return True


def rows_of(rows):
    return [[str(i), str(v), s] for i, (v, s) in sorted(rows.items())]


def outcome(db, model, before, after, what, rng=None, allow=("before", "after")):
    """The table equals the model's rows `before` the statement that was running, or `after` it, and nothing else. Sets model.rows
    to the one that matched and checks the secondary index agrees with it. Returns "before" or "after"."""
    r = db.send("SELECT id, v, s FROM t ORDER BY id", timeout=max(db.timeout, 60.0))
    expect(r.kind == "OK", "%s: SELECT failed after recovery" % what, "OK", trunc(r.text()))
    got = r.cells()
    which = None
    if got == rows_of(before):
        which = "before"
    elif got == rows_of(after):
        which = "after"
    if which is None:
        ws, gs = {c[0]: c for c in rows_of(after)}, {c[0]: c for c in got}
        missing = sorted(set(ws) - set(gs), key=int)[:5]
        extra = sorted(set(gs) - set(ws), key=int)[:5]
        raise TestFailure("%s: the table is neither the state before the interrupted statement (%d rows) nor the state after it (%d rows); "
                          "it has %d rows" % (what, len(before), len(after), len(got)),
                          "ids missing from the 'after' state: %s" % missing, "ids not in the 'after' state: %s" % extra)
    expect(which in allow, "%s: the interrupted statement ended up %s" % (what, "present" if which == "after" else "absent"),
           "state %s" % "/".join(allow), which)
    model.rows = dict(before if which == "before" else after)
    model.check(db, what, rng)
    return which


def copy_dir(src, dst):
    shutil.copytree(src, dst)
    return dst


def dir_bytes(d):
    total = 0
    for name in os.listdir(d):
        try:
            total += os.path.getsize(os.path.join(d, name))
        except OSError:               # deleted by a checkpoint while we looked
            pass
    return total


def wal_dir_bytes(db_or_dir):
    """Total size of the files in wal/. An automatic checkpoint runs after a command's reply, so a running database is asked something
    first: its answer comes only after any checkpoint is complete."""
    if hasattr(db_or_dir, "send"):
        db_or_dir.send(".ping")
    return dir_bytes(os.path.join(getattr(db_or_dir, "data_dir", db_or_dir), "wal"))


def kinds(log_records):
    return [r[1] for r in log_records]


def last_of(log_records, typ):
    for r in reversed(log_records):
        if r[1] == typ:
            return r
    return None


__all__ = ["Log"]
