"""Chapter 23 helpers: the ten rows of `.replication status`, the seven counters of `.replication stats`, a command that must not
be answered yet (synchronous commit with no secondary), and signals that pause a process.

What the book guarantees (Chapter 23, Project): a secondary refuses writes (`ERR readonly`); with `--sync-commit` a reply waits until a
secondary has applied the command's log; `.promote` makes a secondary a primary on the next timeline; a process whose history is not a
prefix of its primary's is refused (`ERR replication: diverged`). The helpers check the shape of those replies, nothing else.
"""
import os
import re
import signal
import time

from .assertions import TestFailure
from .driver import DBTimeout
from .heapmodel import expect, trunc
from .replmodel import STATS_KEYS, STATUS_KEYS, wait_for

STATUS23_KEYS = STATUS_KEYS + ["timeline", "lag", "secondaries", "sync_commit", "diverged"]
STATS23_KEYS = STATS_KEYS + ["sync_waits"]
PROBE = 1.5          # seconds a reply must stay absent for the harness to say "it waits" (Chapter 23, P.3)


def status(db):
    """`.replication status` with all ten rows, as a dict: numbers as ints, `connected` and `diverged` as bools."""
    r = db.send(".replication status")
    expect(r.status == "OK", ".replication status answers a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=(\S+)", row)
        expect(m is not None, ".replication status rows are `key=value`", "| role=primary", trunc(row))
        out[m.group(1)] = m.group(2)
    expect(list(out) == STATUS23_KEYS, ".replication status prints exactly these keys, in this order", STATUS23_KEYS, list(out))
    expect(out["role"] in ("primary", "secondary"), "role is primary or secondary", "primary|secondary", out["role"])
    expect(out["sync_commit"] in ("on", "off"), "sync_commit is on or off", "on|off", out["sync_commit"])
    for k in ("connected", "diverged"):
        expect(out[k] in ("true", "false"), "%s is true or false" % k, "true|false", out[k])
        out[k] = out[k] == "true"
    for k in STATUS23_KEYS:
        if k in ("role", "connected", "sync_commit", "diverged"):
            continue
        expect(re.fullmatch(r"[0-9]+", out[k]) is not None, "%s is a decimal number" % k, "a number", out[k])
        out[k] = int(out[k])
    expect(out["timeline"] >= 1, "timeline numbers start at 1", ">= 1", out["timeline"])
    expect(out["lag"] == out["primary_lsn"] - out["applied_lsn"], "lag is primary_lsn - applied_lsn",
           out["primary_lsn"] - out["applied_lsn"], out["lag"])
    return out


def stats(db):
    """`.replication stats` with its seven counters, as a dict of ints."""
    r = db.send(".replication stats")
    expect(r.status == "OK", ".replication stats answers a bare OK", "OK", trunc(r.text()))
    out = {}
    for row in r.rows:
        m = re.fullmatch(r"\| ([a-z_]+)=([0-9]+)", row)
        expect(m is not None, ".replication stats rows are `key=value` with a decimal value", "| sync_waits=0", trunc(row))
        out[m.group(1)] = int(m.group(2))
    expect(list(out) == STATS23_KEYS, ".replication stats prints exactly these keys, in this order", STATS23_KEYS, list(out))
    return out


def wait_follows(cl, name, primary, timeout=30.0):
    """Wait until secondary `name` is connected to `primary` and has applied the primary's last LSN."""
    p, s = cl.db(primary), cl.db(name)

    def done():
        target = status(p)["primary_lsn"]
        st = status(s)
        return st["connected"] and st["applied_lsn"] >= target and st["role"] == "secondary"

    wait_for(done, "%s to follow %s (it reports %s)" % (name, primary, status(s)), timeout)


def start_command(db, sql):
    """Send a command and do not wait for the reply."""
    db.send_raw(sql)


def expect_no_reply(db, sql, window=PROBE):
    """The harness's probe (P.3): `sql` has been sent; no reply may arrive within `window` seconds."""
    try:
        r = db.read_response(window)
    except DBTimeout:
        return
    db.transcript.append((sql, r.text()))
    raise TestFailure("the reply to %s came within %.1fs, but it must wait for a secondary" % (trunc(sql, 80), window),
                      "no reply yet", trunc(r.text()))


def finish_command(db, sql, timeout=30.0):
    """Read the reply of a command sent earlier with `start_command`."""
    r = db.read_response(timeout)
    db.transcript.append((sql, r.text()))
    return r


def pause(db):
    """SIGSTOP the process (its sockets stay open, so its peer does not see a disconnection)."""
    os.killpg(db.proc.pid, signal.SIGSTOP)


def resume(db):
    os.killpg(db.proc.pid, signal.SIGCONT)


def lsn_of(db):
    r = db.send(".wal stats")
    for row in r.rows:
        if row.startswith("| lsn="):
            return int(row[6:])
    raise TestFailure(".wal stats has an lsn row", "| lsn=<n>", trunc(r.text()))
