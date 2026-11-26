"""Multi-process primary/secondary orchestration for replication tests (ch 22-23)."""
import os
import shutil
import socket
import tempfile
import time

from .driver import DB


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Node:
    def __init__(self, name, db, port=None):
        self.name, self.db, self.port = name, db, port


class Cluster:
    def __init__(self, cmd, timeout=5.0, base_dir=None, common_flags=()):
        self.cmd, self.timeout = cmd, timeout
        self.base = base_dir or tempfile.mkdtemp(prefix="byodb-cluster-")
        self._own_base = base_dir is None
        self.common = list(common_flags)
        self.nodes = {}

    def _dir(self, name):
        d = os.path.join(self.base, name)
        os.makedirs(d, exist_ok=True)
        return d

    def start_primary(self, name="primary", flags=(), port=None, start=True):
        port = port or free_port()
        db = DB(self.cmd, self._dir(name), self.common + ["--listen", str(port)] + list(flags), self.timeout)
        if start:
            db.start()
        self.nodes[name] = Node(name, db, port)
        return self.nodes[name]

    def start_secondary(self, name, primary="primary", flags=(), source=None, start=True):
        """`source`: a HOST:PORT string to replicate from instead of the named primary (a primary that is not up yet, say)."""
        src = source or "127.0.0.1:%d" % self.nodes[primary].port
        port = free_port()
        db = DB(self.cmd, self._dir(name),
                self.common + ["--listen", str(port), "--replicate-from", src] + list(flags), self.timeout)
        if start:
            db.start()
        self.nodes[name] = Node(name, db, port)
        return self.nodes[name]

    def reconfigure(self, name, follow=None, source=None, flags=(), start=True):
        """Change the role of a node that is not running (stopped or killed), keeping its data directory and its listen port:
        a secondary of the node `follow` (or of the HOST:PORT `source`), or, with neither, a primary. Chapter 23."""
        n = self.nodes[name]
        argv = self.common + ["--listen", str(n.port)]
        src = source or ("127.0.0.1:%d" % self.nodes[follow].port if follow else None)
        if src:
            argv += ["--replicate-from", src]
        n.db.flags = argv + list(flags)
        if start:
            n.db.start()
        return n

    def db(self, name):
        return self.nodes[name].db

    def kill(self, name):
        """SIGKILL one node (it stays in the cluster; `start` brings it back on the same data directory and flags)."""
        self.nodes[name].db.kill()

    def start(self, name, flags=None):
        self.nodes[name].db.start(flags)

    def restart(self, name, crash=False):
        n = self.nodes[name]
        n.db.crash() if crash else n.db.restart()

    def replication_status(self, name):
        r = self.nodes[name].db.send(".replication status")
        out = {}
        for c in r.cells():
            k, _, v = c[0].partition("=")
            out[k] = v
        return out

    def wait_until(self, pred, timeout=15.0, interval=0.05, what="condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(interval)
        raise TimeoutError("timed out waiting for %s" % what)

    def wait_applied(self, replica, primary="primary", timeout=15.0):
        """Wait until replica applied_lsn >= primary's current lsn."""
        st = self.replication_status(primary)
        target = int(st.get("primary_lsn", st.get("applied_lsn", 0)))
        self.wait_until(lambda: int(self.replication_status(replica).get("applied_lsn", -1)) >= target,
                        timeout, what="%s to apply lsn %d" % (replica, target))

    def close(self):
        for n in self.nodes.values():
            n.db.close()
        if self._own_base:
            shutil.rmtree(self.base, ignore_errors=True)
