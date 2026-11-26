"""Chapter 26: multi-version concurrency control (--concurrency mvcc).

A row of a user table is a version: 16 bytes (xmin u64, xmax u64, 0 = none) followed by the chapter 2 row encoding. An UPDATE
inserts a new version and sets xmax on the old one; a DELETE sets xmax. Indexes get one entry per version (the entry already
carries the RID). A transaction id is the LSN of its BEGIN record, written just before the transaction's first row change.

A snapshot is (horizon, in_progress): a transaction x ended before the snapshot if x < horizon and x is not in in_progress. A
version is visible to a snapshot if its creator is the reader itself or ended before the snapshot, and it has no deleter, or
its deleter is not the reader and did not end before the snapshot. Rollback is logical: delete the versions the transaction
created and clear the xmax it set (every change is on its undo list), so a transaction that is not in progress has committed.
Nothing is locked.
"""
import struct

import codec
import heap as heapmod

HDR = struct.Struct("<QQ")
HSZ = HDR.size


class MvccError(codec.CodecError):
    pass


class Snapshot:
    __slots__ = ("horizon", "xip")

    def __init__(self, horizon, xip):
        self.horizon, self.xip = horizon, xip

    def sees(self, x):
        """Transaction x ended before this snapshot was taken."""
        return x < self.horizon and x not in self.xip


class VHeap:
    """The heap of a user table seen through the transaction rules. Everything not defined here is the plain heap's."""

    def __init__(self, raw, mv):
        self.raw, self.mv = raw, mv

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def visible(self, data):
        me, snap = self.mv.ctx()
        xmin, xmax = HDR.unpack_from(data)
        if xmin != me and not snap.sees(xmin):
            return False
        if xmax == 0:
            return True
        if xmax == me:
            return False
        return not snap.sees(xmax)

    def scan_iter(self):
        for rid, data in self.raw.scan_iter():
            if self.visible(data):
                yield rid, data[HSZ:]

    def scan(self):
        return [(rid, data[HSZ:]) for rid, data in self.raw.scan() if self.visible(data)]

    def try_get(self, rid):
        data = self.raw.get(rid)
        return data[HSZ:] if self.visible(data) else None

    def get(self, rid):
        d = self.try_get(rid)
        if d is None:
            raise heapmod.name_err("no record at %d:%d" % rid)
        return d

    def sees(self, rid):
        return self.visible(self.raw.get(rid))

    def live_scan(self):
        """Every version that no committed transaction has deleted (the rows a new index must cover)."""
        return [(rid, data[HSZ:]) for rid, data in self.raw.scan() if HDR.unpack_from(data)[1] == 0]

    def header(self, rid):
        return HDR.unpack_from(self.raw.get(rid))

    def insert_version(self, data, xid):
        return self.raw.insert(HDR.pack(xid, 0) + data)

    def set_xmax(self, rid, xmax):
        d = self.raw.get(rid)
        self.raw.update(rid, HDR.pack(HDR.unpack_from(d)[0], xmax) + d[HSZ:])

    def purge(self, rid):
        self.raw.delete(rid)


class Mvcc:
    def __init__(self, srv):
        self.srv = srv

    # -- snapshots ------------------------------------------------------------------------------------------------
    def snapshot(self):
        srv = self.srv
        r = srv.repl
        if r is not None and r.source:                       # a secondary: what its log has applied
            return Snapshot(r.applied + 1, frozenset(r.remote_active))
        return Snapshot(srv.wal.lsn + 1, frozenset(s.xid for s in srv.sessions.values() if s.active and s.xid))

    def ctx(self):
        t = self.srv.txn
        if t.snap is None:
            t.snap = self.snapshot()
        return t.xid, t.snap

    def wrap(self, raw):
        return VHeap(raw, self)

    def active_others(self):
        me = self.srv.txn
        return {s.xid for s in self.srv.sessions.values() if s.active and s.xid and s is not me}

    # -- statements ---------------------------------------------------------------------------------------------
    def gate(self, kind):
        """Schema changes and maintenance run on their own, outside a transaction (`kind`: 'ddl' or 'maint')."""
        srv = self.srv
        if srv.txn.active:
            raise MvccError("txn", "schema changes and maintenance run outside a transaction with --concurrency mvcc")
        if kind == "ddl":
            for s in srv.sessions.values():
                if s is not srv.txn and s.active:
                    raise MvccError("conflict", "session %d has an open transaction" % s.num)

    def blocking(self, t, rid, others):
        """For a unique check: what a stored version at `rid` with the key in question means to the writer, if anything."""
        xmin, xmax = t.heap.header(rid)
        me = self.srv.txn.xid
        if xmax and xmax == me:
            return None
        if xmax:
            if xmax in others:
                return "conflict"
            return "conflict" if t.heap.sees(rid) else None      # the deleter ended: the key is free unless my snapshot still shows the row
        if xmin == me:
            return "constraint"
        return "conflict" if xmin in others else "constraint"

    def check_rows(self, t, rids):
        """First updater wins: a row the statement found may carry the xmax of any other transaction, in progress or ended."""
        for rid in rids:
            if t.heap.header(rid)[1]:
                raise MvccError("conflict", "row %d:%d of %s was changed by another transaction" % (rid[0], rid[1], t.name))

    # -- changes (each one is on the transaction's undo list) -----------------------------------------------------
    def insert_row(self, t, vals):
        txn, ims = self.srv.txn, self.srv.indexes
        xid = txn.ensure_xid()
        rid = t.heap.insert_version(codec.enc_row(t.types, vals), xid)
        txn.undo.append(("ins", t.name, rid, vals))
        ims.add_row(t, vals, rid)
        return rid

    def delete_row(self, t, rid):
        txn = self.srv.txn
        xid = txn.ensure_xid()
        t.heap.set_xmax(rid, xid)
        txn.undo.append(("del", t.name, rid, None))

    def update_row(self, t, rid, new):
        nrid = self.insert_row(t, new)
        self.delete_row(t, rid)
        return nrid

    def undo_all(self, undo, xid):
        """Rollback: the inverse of every change, newest first, as new logged changes."""
        cat, ims = self.srv.catalog, self.srv.indexes
        for kind, tname, rid, vals in reversed(undo):
            t = cat.get(tname)
            if kind == "ins":
                ims.remove_row(t, vals, rid)
                t.heap.purge(rid)
            else:
                t.heap.set_xmax(rid, 0)

    # -- VACUUM ---------------------------------------------------------------------------------------------------
    def counts(self, t):
        """(live, dead): a version is dead once the transaction that deleted it has ended."""
        others = {s.xid for s in self.srv.sessions.values() if s.active and s.xid}
        live = dead = 0
        for _rid, data in t.heap.raw.scan():
            xmax = HDR.unpack_from(data)[1]
            if xmax and xmax not in others:
                dead += 1
            else:
                live += 1
        return live, dead

    def vacuum(self, tables):
        srv = self.srv
        sessions = srv.sessions.values()
        snaps = [s.snap for s in sessions if s.active and s.snap is not None] + [srv.txn.snap or self.snapshot()]
        busy = {s.xid for s in sessions if s.active and s.xid}
        ims, n = srv.indexes, 0
        for t in tables:
            victims = []
            for rid, data in t.heap.raw.scan():
                xmax = HDR.unpack_from(data)[1]
                if xmax and xmax not in busy and all(sn.sees(xmax) for sn in snaps):
                    victims.append((rid, data[HSZ:]))
            for rid, row in victims:
                ims.remove_row(t, codec.dec_row(t.types, row), rid)
                t.heap.purge(rid)
                n += 1
        return n

    # -- crash and promotion: transactions that were in progress ----------------------------------------------------
    def abort_open(self, xids):
        """Logical undo, by scanning, of transactions that were in progress when the process stopped: remove the versions they
        created, clear the xmax they set, then log an ABORT for each."""
        srv = self.srv
        xs = set(xids)
        if not xs:
            return
        cat, ims, w = srv.catalog, srv.indexes, srv.wal
        for name in cat.names():
            t = cat.get(name)
            for rid, data in t.heap.raw.scan():
                xmin, xmax = HDR.unpack_from(data)
                if xmin in xs:
                    ims.remove_row(t, codec.dec_row(t.types, data[HSZ:]), rid)
                    t.heap.purge(rid)
                elif xmax in xs:
                    t.heap.set_xmax(rid, 0)
        for x in sorted(xs):
            w.log_abort(x)
        w.flush()
