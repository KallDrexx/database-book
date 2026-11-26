"""Chapter 22 helpers: `.replication status` and `.replication stats`, waiting for a secondary to catch up, and comparisons of
a secondary with its primary.

What the book guarantees (Chapter 22, Project): a secondary that has applied the primary's LSN holds the same tables, the same
log records under the same LSNs, and the same page-LSNs. The helpers check exactly that, through the protocol: they read no file.
"""
import re
import time

from .assertions import TestFailure
from .heapmodel import expect, trunc
from .walmodel import Log

STATUS_KEYS = ["role", "connected", "primary_lsn", "received_lsn", "applied_lsn"]
STATS_KEYS = ["records_sent", "bytes_sent", "snapshots_sent", "snapshot_pages_sent", "records_applied", "snapshots_installed"]


def status(db):
    """`.replication status` as a dict: lsns as ints, `connected` as a bool. Checks the shape of the reply."""
    r = db.send(".replication status")
    expect(r.status == "OK", ".replication status answers a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=(\S+)", row)
        expect(m is not None, ".replication status rows are `key=value`", "| role=primary", trunc(row))
        out[m.group(1)] = m.group(2)
    expect(list(out)[:5] == STATUS_KEYS, ".replication status starts with these keys, in this order", STATUS_KEYS, list(out))
    expect(out["role"] in ("primary", "secondary"), "role is primary or secondary", "primary|secondary", out["role"])
    expect(out["connected"] in ("true", "false"), "connected is true or false", "true|false", out["connected"])
    for k in STATUS_KEYS[2:]:
        expect(re.fullmatch(r"[0-9]+", out[k]) is not None, "%s is a decimal LSN" % k, "a number", out[k])
        out[k] = int(out[k])
    out["connected"] = out["connected"] == "true"
    return out


def repl_stats(db):
    """`.replication stats` as a dict of ints."""
    r = db.send(".replication stats")
    expect(r.status == "OK", ".replication stats answers a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=([0-9]+)", row)
        expect(m is not None, ".replication stats rows are `key=value` with a decimal value", "| records_sent=0", trunc(row))
        out[m.group(1)] = int(m.group(2))
    expect(list(out)[:6] == STATS_KEYS, ".replication stats starts with these keys, in this order (later chapters add counters after them)",
           STATS_KEYS, list(out))
    return out


def check_invariants(st, who):
    expect(st["applied_lsn"] <= st["received_lsn"] <= st["primary_lsn"] or st["role"] == "primary",
           "%s: applied_lsn <= received_lsn <= primary_lsn" % who, "ordered", st)


def wait_for(pred, what, timeout=30.0, interval=0.05):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = pred()
        if last:
            return last
        time.sleep(interval)
    raise TestFailure("timed out waiting for %s" % what, what, last)


def sync(cl, names=None, primary="primary", timeout=30.0, acked=True):
    """Wait until every named secondary has applied the primary's last LSN, and (acked) the primary knows it. Returns that LSN."""
    p = cl.nodes[primary].db
    target = status(p)["primary_lsn"]
    names = names or [n for n in cl.nodes if n != primary]
    for n in names:
        db = cl.nodes[n].db

        def caught_up(db=db):
            st = status(db)
            check_invariants(st, n)
            return st["applied_lsn"] >= target

        wait_for(caught_up, "%s to apply LSN %d (it reports %s)" % (n, target, status(db)), timeout)
        st = status(db)
        expect(st["role"] == "secondary", "%s reports role=secondary" % n, "secondary", st["role"])
        expect(st["connected"], "%s is connected to its primary" % n, True, st)
        expect(st["primary_lsn"] >= target, "%s knows the primary's LSN" % n, ">= %d" % target, st)
    if acked:
        def known():
            st = status(p)
            return st["applied_lsn"] >= target and st["received_lsn"] >= target

        wait_for(known, "the primary to learn that its secondaries applied LSN %d (%s)" % (target, status(p)), timeout)
    return target


def table_rows(db, sql="SELECT id, v, s FROM t ORDER BY id"):
    r = db.send(sql, timeout=max(db.timeout, 60.0))
    expect(r.kind == "OK", "%s on %s" % (sql, db.data_dir), "OK", trunc(r.text()))
    return r.rows


def same_rows(a, b, what, sql="SELECT id, v, s FROM t ORDER BY id"):
    ra, rb = table_rows(a, sql), table_rows(b, sql)
    if ra != rb:
        ia, ib = {x.split("|")[0]: x for x in ra}, {x.split("|")[0]: x for x in rb}
        missing = sorted(set(ia) - set(ib))[:5]
        extra = sorted(set(ib) - set(ia))[:5]
        differ = [k for k in ia if k in ib and ia[k] != ib[k]][:5]
        raise TestFailure("%s: the secondary differs from the primary (%d rows there, %d here)" % (what, len(ra), len(rb)),
                          "missing %s, differing %s" % (missing, differ), "extra %s" % extra)


def same_log(a, b, what):
    """The two logs hold the same records under the same LSNs, from the first record that both retain."""
    la, lb = Log(a).dump(), Log(b).dump()
    if not la or not lb:
        return la, lb
    first = max(la[0][0], lb[0][0])
    ca = [r for r in la if r[0] >= first]
    cb = [r for r in lb if r[0] >= first]
    expect(ca == cb, "%s: the secondary's log is the primary's log (same LSN, type, page and size)" % what,
           trunc(ca[:3]), trunc(cb[:3]))
    return la, lb


def same_pages(a, b, what, limit=80):
    """The same page count, and the same page-LSN in every page but page 0 (the first `limit` pages)."""
    la, lb = Log(a), Log(b)
    ca, cb = la.page_count(), lb.page_count()
    expect(ca == cb, "%s: the same page count" % what, ca, cb)
    for pid in range(1, min(ca, limit)):
        x, y = la.page_lsn(pid), lb.page_lsn(pid)
        expect(x == y, "%s: page %d has the same page-LSN on both" % (what, pid), x, y)
