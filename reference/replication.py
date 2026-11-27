"""Chapter 22: log shipping.

A primary (--listen PORT) accepts secondaries and sends each of them the records its log makes durable, byte for byte, as
they are flushed. A secondary (--replicate-from HOST:PORT) appends those records to its own log under the same LSNs, and
applies a statement's records (redo, as in recovery) once the statement's COMMIT or ABORT has arrived. A secondary that
asks for a position the primary no longer keeps receives a base snapshot of the data file instead.

Wire format (private to this implementation; the book leaves it to the reader): messages are  u32 n | u8 type | n-1 bytes.
  HELLO     (1) secondary -> primary  u64 received_lsn | u32 page_size | u32 timeline of that record
  SNAP_BEGIN(2) primary -> secondary  u64 snapshot_lsn | u32 page_size | u32 page_count | the primary's timeline file (text)
  SNAP_DATA (3) primary -> secondary  raw bytes of the data file, in order
  SNAP_END  (4) primary -> secondary  (empty)
  WAL       (5) primary -> secondary  u64 primary_lsn | the record frames of the log, exactly as they are in the segment files
  ACK       (6) secondary -> primary  u64 received_lsn | u64 applied_lsn
  REFUSE    (7) primary -> secondary  text
  DIVERGED  (8) primary -> secondary  text   (chapter 23: the secondary's history is not a prefix of this primary's)
Everything runs in the server's single event loop, between client commands.
"""
import errno
import os
import select
import socket
import struct
import sys
import time

import pager
import recovery as R
import wal as W

HELLO, SNAP_BEGIN, SNAP_DATA, SNAP_END, WAL, ACK, REFUSE, DIVERGED = 1, 2, 3, 4, 5, 6, 7, 8
HEAD = struct.Struct("<IB")
CHUNK = 256 * 1024
OUT_CAP = 512 * 1024 * 1024
RETRY = 0.2


class ProtocolError(Exception):
    pass


class ReplError(Exception):
    """A refusal of a replication command (category `replication`)."""


class Quiet(ProtocolError):
    """A reason to drop the connection that needs no message on stderr (the primary went away, or said why it refused)."""


def message(typ, payload=b""):
    return HEAD.pack(len(payload) + 1, typ) + payload


def split_messages(buf):
    """Remove and return the complete messages at the front of the bytearray `buf`."""
    out = []
    pos = 0
    while len(buf) - pos >= HEAD.size:
        n, typ = HEAD.unpack_from(buf, pos)
        if n < 1 or n > (1 << 30):
            raise ProtocolError("bad message length")
        if len(buf) - pos - 4 < n:
            break
        out.append((typ, bytes(buf[pos + 5:pos + 4 + n])))
        pos += 4 + n
    del buf[:pos]
    return out


class Conn:
    """The primary's view of one secondary."""

    def __init__(self, sock):
        self.sock = sock
        self.inb, self.out = bytearray(), bytearray()
        self.streaming = False
        self.received = self.applied = 0
        self.dead = False
        self.hello = None                # chapter 24: a HELLO that waits for the open transaction to end


class Replication:
    def __init__(self, srv, listen_port=None, source=None, sync_commit=False):
        self.srv = srv
        self.hist = srv.timelines
        self.sync_flag = bool(sync_commit)
        self.sync_requested = bool(sync_commit and listen_port and not source)   # chapter 23: only a process that accepts secondaries can wait for one
        self.sync_mark = 0                                        # the last LSN a reply waited for
        self.sync_waits = 0
        self.diverged = False
        self.listen_port_cfg = listen_port or None              # chapter 22, P.2: --listen 0 means "do not listen"
        self.role = "secondary" if source else "primary"
        self.source = source
        self.listen_port = None if source else self.listen_port_cfg
        # counters (.replication stats)
        self.records_sent = self.bytes_sent = self.snapshots_sent = self.snapshot_pages_sent = 0
        self.records_applied = self.snapshots_installed = 0
        # primary
        self.lsock = None
        self.conns = []
        # secondary
        self.sock = None
        self.state = "down"            # down | connecting | handshaking | up
        self.inb, self.out = bytearray(), bytearray()
        self.next_try = 0.0
        self.hellos = False
        self.pending = []              # records of the statement in progress: received, in the log, not applied
        self.remote_active = set()     # chapter 26 (mvcc): transactions of the primary that have begun and not ended
        self.applied = 0
        self.primary_lsn = 0
        self.snap = None               # [file, path, lsn, page_size, page_count, bytes_left]
        self.last_refusal = None
        self.snap_history = ""

    # -- setup ---------------------------------------------------------------------------------------
    def start(self):
        if self.listen_port is not None:
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", self.listen_port))
            except OSError as e:
                s.close()
                raise pager.StartupError("cannot listen on port %d: %s" % (self.listen_port, e.strerror))
            s.listen(16)
            s.setblocking(False)
            self.lsock = s
            self.srv.wal.on_flush = self.on_flush
        if self.source:
            self.applied = self.srv.wal.lsn
            self.primary_lsn = self.applied

    def active(self):
        return self.lsock is not None or self.source is not None

    # -- the event loop's interface ------------------------------------------------------------------
    def rlist(self):
        r = []
        if self.lsock is not None:
            r.append(self.lsock)
            r += [c.sock for c in self.conns]
        if self.sock is not None and self.state != "connecting":
            r.append(self.sock)
        return r

    def wlist(self):
        w = [c.sock for c in self.conns if c.out]
        if self.sock is not None and (self.state == "connecting" or self.out):
            w.append(self.sock)
        return w

    def timer(self):
        if self.source and self.sock is None and not self.diverged:
            return max(0.0, self.next_try - time.monotonic())
        return None

    def service(self, rready, wready):
        if self.lsock is not None:
            self._serve_primary(rready, wready)
        if self.source:
            self._serve_secondary(rready, wready)

    # -- primary -------------------------------------------------------------------------------------
    def _serve_primary(self, rready, wready):
        if self.lsock in rready:
            while True:
                try:
                    s, _ = self.lsock.accept()
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    break
                s.setblocking(False)
                self.conns.append(Conn(s))
        for c in list(self.conns):
            try:
                if c.sock in rready:
                    chunk = c.sock.recv(65536)
                    if not chunk:
                        raise Quiet("closed")
                    c.inb += chunk
                    for typ, payload in split_messages(c.inb):
                        self._primary_message(c, typ, payload)
                if c.sock in wready or c.out:
                    self._flush_out(c)
            except (ProtocolError, OSError, struct.error):
                c.dead = True
            if c.dead:
                self._drop(c)

    def _drop(self, c):
        try:
            c.sock.close()
        except OSError:
            pass
        if c in self.conns:
            self.conns.remove(c)

    def _flush_out(self, c):
        while c.out:
            try:
                n = c.sock.send(c.out[:1 << 20])
            except (BlockingIOError, InterruptedError):
                return
            if n <= 0:
                return
            del c.out[:n]

    def _queue(self, c, typ, payload=b""):
        c.out += message(typ, payload)
        if len(c.out) > OUT_CAP:
            c.dead = True

    def _primary_message(self, c, typ, payload):
        if typ == HELLO and not c.streaming:
            if self.srv.open_changes():
                c.hello = payload            # chapter 24: no snapshot of a data file that holds an open transaction's pages
                self.hellos = True
                return
            have, page_size, tl = struct.unpack("<QII", payload)
            self._handshake(c, have, page_size, tl)
        elif typ == ACK:
            c.received, c.applied = struct.unpack("<QQ", payload)
        else:
            raise ProtocolError("unexpected message %d" % typ)

    def release_hellos(self):
        """The transaction ended: serve the secondaries that connected meanwhile."""
        self.hellos = False
        for c in list(self.conns):
            if c.hello is not None and not c.dead:
                payload, c.hello = c.hello, None
                try:
                    have, page_size, tl = struct.unpack("<QII", payload)
                    self._handshake(c, have, page_size, tl)
                    self._flush_out(c)
                except (ProtocolError, OSError, struct.error):
                    c.dead = True
            if c.dead:
                self._drop(c)

    def _handshake(self, c, have, page_size, tl):
        srv = self.srv
        w = srv.wal
        if page_size != srv.disk.page_size:
            self._queue(c, REFUSE, ("page size %d here, %d there" % (srv.disk.page_size, page_size)).encode())
            self._flush_out(c)
            c.dead = True
            return
        w.flush()                                    # everything the log holds is durable and, below, sent
        top = w.lsn
        if (have > top and tl != self.hist.of(top)) or (have <= top and tl != self.hist.of(have)):
            # chapter 23: the secondary's last record belongs to a history this primary does not have
            self._queue(c, DIVERGED, ("your log ends at LSN %d on timeline %d; this primary's history differs from there"
                                      % (have, tl)).encode())
            self._flush_out(c)
            c.dead = True
            return
        if have > top or have + 1 < w.oldest_lsn() and have < top:
            self._snapshot(c)
        else:
            self._queue(c, WAL, struct.pack("<Q", top))
            if have < top:
                self._send_records(c, w.read_from(have + 1), top)
        c.streaming = True
        c.received = c.applied = 0

    def _send_records(self, c, frames, top):
        batch, size = [], 0
        for _lsn, frame in frames:
            batch.append(frame)
            size += len(frame)
            self.records_sent += 1
            self.bytes_sent += len(frame)
            if size >= CHUNK:
                self._queue(c, WAL, struct.pack("<Q", top) + b"".join(batch))
                batch, size = [], 0
        if batch:
            self._queue(c, WAL, struct.pack("<Q", top) + b"".join(batch))

    def _snapshot(self, c):
        """A copy of the data file as of the last LSN of the log: every dirty frame is written first."""
        srv = self.srv
        srv.pool.flush()
        srv.disk.sync()
        count, ps, lsn = srv.disk.count, srv.disk.page_size, srv.wal.lsn
        image = os.pread(srv.disk.fd, count * ps, 0)
        self._queue(c, SNAP_BEGIN, struct.pack("<QII", lsn, ps, count) + self.hist.text().encode("ascii"))
        for i in range(0, len(image), CHUNK):
            self._queue(c, SNAP_DATA, image[i:i + CHUNK])
        self._queue(c, SNAP_END)
        self._queue(c, WAL, struct.pack("<Q", lsn))
        self.snapshots_sent += 1
        self.snapshot_pages_sent += count

    def on_flush(self, data, lsn):
        """The log's flush hook: every streaming secondary gets the records the flush made durable."""
        live = [c for c in self.conns if c.streaming and not c.dead]
        if not live:
            return
        n = sum(1 for _ in W.Wal.parse(data))
        msg = message(WAL, struct.pack("<Q", lsn) + data)
        for c in live:
            c.out += msg
            self.records_sent += n
            self.bytes_sent += len(data)
            if len(c.out) > OUT_CAP:
                c.dead = True
                continue
            try:
                self._flush_out(c)                  # best effort now: a long statement streams while it runs
            except OSError:
                c.dead = True

    def drain(self, seconds=2.0):
        """Shutdown: give the secondaries the bytes still queued for them."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            todo = [c for c in self.conns if c.out and not c.dead]
            if not todo:
                return
            _r, w, _ = select.select([], [c.sock for c in todo], [], 0.1)
            for c in todo:
                if c.sock in w:
                    try:
                        self._flush_out(c)
                    except OSError:
                        c.dead = True

    def close(self):
        for c in list(self.conns):
            self._drop(c)
        if self.lsock is not None:
            self.lsock.close()
            self.lsock = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.snap is not None:
            try:
                self.snap[0].close()
                os.unlink(self.snap[1])
            except OSError:
                pass
            self.snap = None

    # -- status --------------------------------------------------------------------------------------
    def status(self):
        w = self.srv.wal
        tl = self.hist.of(w.lsn)
        if self.source:
            top = max(self.primary_lsn, w.lsn)
            return [("role", "secondary"), ("connected", "true" if self.state == "up" else "false"),
                    ("primary_lsn", top), ("received_lsn", w.lsn), ("applied_lsn", self.applied),
                    ("timeline", tl), ("lag", top - self.applied), ("secondaries", 0), ("sync_commit", "off"),
                    ("diverged", "true" if self.diverged else "false")]
        live = [c for c in self.conns if c.streaming]
        rec = min([c.received for c in live], default=w.lsn)
        app = min([c.applied for c in live], default=w.lsn)
        return [("role", "primary"), ("connected", "true" if live else "false"), ("primary_lsn", w.lsn),
                ("received_lsn", rec), ("applied_lsn", app), ("timeline", tl), ("lag", w.lsn - app),
                ("secondaries", len(live)), ("sync_commit", "on" if self.sync_requested else "off"), ("diverged", "false")]

    def stats(self):
        return [("records_sent", self.records_sent), ("bytes_sent", self.bytes_sent),
                ("snapshots_sent", self.snapshots_sent), ("snapshot_pages_sent", self.snapshot_pages_sent),
                ("records_applied", self.records_applied), ("snapshots_installed", self.snapshots_installed),
                ("sync_waits", self.sync_waits)]

    # -- secondary -----------------------------------------------------------------------------------
    def _serve_secondary(self, rready, wready):
        now = time.monotonic()
        if self.diverged:
            return
        if self.sock is None:
            if now >= self.next_try:
                self._connect()
            return
        try:
            if self.state == "connecting":
                if self.sock in wready:
                    err = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err:
                        raise OSError(err, os.strerror(err))
                    self.state = "handshaking"
                    self.out += message(HELLO, struct.pack("<QII", self.srv.wal.lsn, self.srv.disk.page_size,
                                                           self.hist.of(self.srv.wal.lsn)))
            if self.sock in wready or self.out:
                self._send_out()
            if self.sock in rready:
                chunk = self.sock.recv(1 << 20)
                if not chunk:
                    raise Quiet("the primary closed the connection")
                self.inb += chunk
                for typ, payload in split_messages(self.inb):
                    self._secondary_message(typ, payload)
        except (OSError, ProtocolError, struct.error) as e:
            refused = isinstance(e, ConnectionRefusedError)
            if not isinstance(e, Quiet) and not refused and str(e) != self.last_refusal:
                print("byodb: replication: %s" % e, file=sys.stderr)
                self.last_refusal = str(e)
            self._disconnect()

    def _connect(self):
        host, port = self.source
        s = socket.socket()
        s.setblocking(False)
        try:
            err = s.connect_ex((host, port))
        except OSError:
            err = errno.ECONNREFUSED
        if err not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
            s.close()
            self.next_try = time.monotonic() + RETRY
            return
        self.sock, self.state = s, "connecting"
        self.inb.clear()
        self.out.clear()

    def _send_out(self):
        while self.out:
            try:
                n = self.sock.send(self.out[:1 << 20])
            except (BlockingIOError, InterruptedError):
                return
            del self.out[:n]

    def _disconnect(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.state = None, "down"
        self.inb.clear()
        self.out.clear()
        if self.snap is not None:               # an unfinished snapshot is thrown away
            try:
                self.snap[0].close()
                os.unlink(self.snap[1])
            except OSError:
                pass
            self.snap = None
        self.next_try = time.monotonic() + RETRY

    def _secondary_message(self, typ, payload):
        if typ == REFUSE:
            msg = payload.decode("utf-8", "replace")
            if self.last_refusal != "the primary refused: %s" % msg:
                print("byodb: replication: the primary refused: %s" % msg, file=sys.stderr)
            self.last_refusal = "the primary refused: %s" % msg
            raise Quiet("refused")
        if typ == DIVERGED:
            msg = payload.decode("utf-8", "replace")
            print("byodb: replication: diverged: %s" % msg, file=sys.stderr)
            self.diverged = True
            raise Quiet("diverged")
        self.state = "up"
        self.last_refusal = None
        if typ == WAL:
            self._on_wal(payload)
        elif typ == SNAP_BEGIN:
            lsn, ps, count = struct.unpack_from("<QII", payload)
            self.snap_history = payload[16:].decode("ascii", "replace")
            if ps != self.srv.disk.page_size:
                raise ProtocolError("snapshot page size differs")
            path = os.path.join(self.srv.disk.path + ".snapshot")
            self.snap = [open(path, "wb"), path, lsn, ps, count, ps * count]
        elif typ == SNAP_DATA:
            if self.snap is None or len(payload) > self.snap[5]:
                raise ProtocolError("unexpected snapshot data")
            self.snap[0].write(payload)
            self.snap[5] -= len(payload)
        elif typ == SNAP_END:
            if self.snap is None or self.snap[5] != 0:
                raise ProtocolError("snapshot incomplete")
            self._install_snapshot()
        else:
            raise ProtocolError("unexpected message %d" % typ)

    def _on_wal(self, payload):
        srv, w = self.srv, self.srv.wal
        self.primary_lsn = max(self.primary_lsn, struct.unpack_from("<Q", payload, 0)[0])
        data = payload[8:]
        ready = []
        total = 0
        for lsn, typ, body, size in W.Wal.parse(data):
            total += size
            if lsn <= w.lsn:
                continue                                  # already have it
            if lsn != w.lsn + 1:
                raise ProtocolError("a gap in the log: expected %d, got %d" % (w.lsn + 1, lsn))
            w.append_received(lsn, typ, body)
            self.pending.append((lsn, typ, body))
            if typ == W.T_TIMELINE:
                self.hist.add(struct.unpack_from("<I", body, 0)[0], lsn)
            if typ in W.BATCH_END:
                ready += self.pending
                self.pending = []
        if total != len(data):
            raise ProtocolError("damaged log records")
        w.flush()                                         # received = in our own log, on disk
        if ready:
            self._apply(ready)
        self.out += message(ACK, struct.pack("<QQ", w.lsn, self.applied))

    def _apply(self, ready):
        """Redo the records of finished statements on the data file, then forget what the buffer pool and the layers cached."""
        srv = self.srv
        rec = R.Recovery(srv.disk, srv.wal)
        pids = set()
        ckpt_begin = None
        for lsn, typ, body in ready:
            if typ == W.T_BEGIN:
                self.remote_active.add(struct.unpack_from("<Q", body, 0)[0])
            elif typ in (W.T_COMMIT, W.T_ABORT) and len(body) == 8:
                self.remote_active.discard(struct.unpack_from("<Q", body, 0)[0])
            if typ in (W.T_PAGE, W.T_FPI, W.T_ALLOC, W.T_FREE, W.T_CLR):
                pids.add(struct.unpack_from("<I", body, 0)[0])
                rec.redo(lsn, typ, body)
            elif typ == W.T_CKPT_END:
                ckpt_begin = struct.unpack_from("<Q", body, 0)[0]
        rec._flush_all()
        srv.pool.invalidate(pids)
        srv.rebuild_layers()
        self.applied = ready[-1][0]
        self.records_applied += len(ready)
        if ckpt_begin is not None:                        # a restartpoint: everything before the primary's checkpoint is in the file
            srv.wal.truncate_before(ckpt_begin)

    def _install_snapshot(self):
        srv = self.srv
        f, path, lsn, ps, count, _ = self.snap
        f.flush()
        os.fsync(f.fileno())
        f.close()
        self.snap = None
        with open(path, "r+b") as fh:                    # the numbering floor: LSNs go on from the snapshot's
            img = bytearray(fh.read(ps))
            struct.pack_into("<Q", img, pager.FLOOR_OFF, lsn)
            pager.stamp(0, img)
            fh.seek(0)
            fh.write(img)
            fh.flush()
            os.fsync(fh.fileno())
        self.hist.merge(self.snap_history, save=True)    # the primary's timelines (extra entries are harmless: `of` looks at LSNs)
        srv.wal.reset_to(lsn)                            # a crash from here on finds the old data file and no log
        os.replace(path, srv.disk.path)
        pager.DiskManager._fsync_dir(os.path.dirname(srv.disk.path))
        srv.wal.start_segment_after(lsn)
        srv.disk.reopen()
        srv.pool.reset()
        srv.rebuild_layers()
        self.pending = []
        self.remote_active = set()
        self.applied = lsn
        self.primary_lsn = max(self.primary_lsn, lsn)
        self.snapshots_installed += 1

    # -- chapter 23 ------------------------------------------------------------------------------------
    def wait_applied(self, lsn):
        """Synchronous commit: serve the replication sockets (and nothing else) until a connected secondary has applied `lsn`."""
        counted = False
        while True:
            if any(c.streaming and not c.dead and c.applied >= lsn for c in self.conns):
                return
            if not counted:
                self.sync_waits += 1
                counted = True
            rr, ww, _ = select.select(self.rlist(), self.wlist(), [], 0.25)
            self.service(rr, ww)

    def promote(self):
        """`.promote`: stop following, drop the statement in progress, start the next timeline and accept secondaries."""
        if not self.source:
            raise ReplError("this process is not a secondary")
        if self.diverged:
            raise ReplError("diverged: this secondary's history is not the primary's; start it again on an empty data directory")
        srv, w = self.srv, self.srv.wal
        lsock = None
        if self.listen_port_cfg is not None:                 # bind first: if the port is taken, nothing has changed
            lsock = socket.socket()
            lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                lsock.bind(("127.0.0.1", self.listen_port_cfg))
            except OSError as e:
                lsock.close()
                raise ReplError("cannot listen on port %d: %s" % (self.listen_port_cfg, e.strerror))
            lsock.listen(16)
            lsock.setblocking(False)
        self._disconnect()
        w.flush()
        if w.lsn > self.applied:                             # the statement that never finished was never applied
            w.cut_after(self.applied)
        self.pending = []
        with open(os.path.join(os.path.dirname(srv.disk.path), "role"), "w") as fh:
            fh.write("primary\n")                           # from now on a restart as a secondary needs full recovery
        tl = self.hist.next_id()
        lsn = w.log_timeline(tl)
        w.flush()
        self.hist.add(tl, lsn)
        self.source = None
        self.role = "primary"
        self.applied = lsn
        if lsock is not None:
            self.lsock = lsock
            w.on_flush = self.on_flush
            self.sync_requested = bool(self.sync_flag and self.listen_port_cfg)
        self.sync_mark = w.lsn

    def shutdown(self):
        """Graceful exit of a secondary: statements that never finished were never applied; they leave the log."""
        w = self.srv.wal
        if self.source:
            w.flush()
            if w.lsn > self.applied:
                w.cut_after(self.applied)
            self.pending = []
        elif self.lsock is not None:
            self.drain()
