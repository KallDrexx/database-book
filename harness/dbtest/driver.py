"""Spawn, drive, restart and kill a ByoDB process (AGENTS.md sections 4 and 5)."""
import os
import queue
import shlex
import signal
import subprocess
import tempfile
import threading
import time

from . import protocol

STARTUP_TIMEOUT = 15.0
WAIT_GRACE = 0.25  # seconds to look for [sN] lines after a command when sessions wait


class DBError(Exception):
    pass


class DBTimeout(DBError):
    pass


class DBExited(DBError):
    pass


class Response:
    def __init__(self):
        self.rows = []          # raw '| ...' lines for the issuing session
        self.status = ""        # raw status line
        self.async_lines = []   # (session, text) lines tagged [sN]

    @property
    def kind(self):
        return protocol.parse_status(self.status)[0]

    @property
    def category(self):
        return protocol.parse_status(self.status)[1]

    @property
    def detail(self):
        return protocol.parse_status(self.status)[2]

    @property
    def ok(self):
        return self.kind == "OK"

    @property
    def waiting(self):
        return self.kind == "WAIT"

    def cells(self):
        return [protocol.parse_row(r) for r in self.rows]

    def async_for(self, session):
        return [t for s, t in self.async_lines if s == session]

    def text(self):
        return "\n".join(self.rows + [self.status])


class DB:
    def __init__(self, cmd, data_dir, flags=(), timeout=5.0):
        self.cmd = cmd if isinstance(cmd, list) else shlex.split(cmd)
        self.data_dir = data_dir
        self.flags = list(flags)
        self.timeout = timeout
        self.proc = None
        self.transcript = []     # (command, response text)
        self.session = 1
        self.waiting = set()
        self._q = None
        self._err = None         # one stderr capture file for every launch of this DB

    # -- lifecycle -------------------------------------------------------
    def start(self, flags=None, ping=True):
        if flags is not None:
            self.flags = list(flags)
        argv = self.cmd + ["--data-dir", self.data_dir] + self.flags
        if "--fsync" not in self.flags:
            # Chapter 20: SIGKILL cannot lose data that is already in the OS cache, so crash tests do not need real fsyncs
            # and thousands of autocommit statements would otherwise wait for the disk. Tests that want fsync say so.
            argv += ["--fsync", "off"]
        if self._err is None:
            self._err = tempfile.TemporaryFile(prefix="byodb-stderr-")
        else:
            self._err.seek(0, os.SEEK_END)
            self._err.write(b"--- relaunch: %s ---\n" % " ".join(argv).encode())
            self._err.flush()
        # own process group, so a crash kills wrapper scripts and their children too
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self._err, bufsize=0, start_new_session=True)
        self._q = queue.Queue()
        threading.Thread(target=self._pump, args=(self.proc.stdout, self._q), daemon=True).start()
        self.session, self.waiting = 1, set()
        if ping:
            r = self.send(".ping", timeout=max(self.timeout, STARTUP_TIMEOUT))
            if r.status != "OK pong":
                raise DBError("startup .ping answered %r, expected 'OK pong'" % r.status)
        return self

    @staticmethod
    def _pump(stream, q):
        buf = b""
        try:
            while True:
                chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(4096)
                if not chunk:
                    break
                parts = (buf + chunk).split(b"\n")
                buf = parts.pop()      # the unfinished last line (linear time per chunk)
                for line in parts:
                    q.put(line.decode("utf-8", "replace").rstrip("\r"))
        except Exception:
            pass
        q.put(None)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout=None):
        """Graceful shutdown: close stdin, expect exit code 0."""
        timeout = timeout or max(self.timeout, 10.0)
        if self.proc is None:
            return 0
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            raise DBTimeout("database did not exit after stdin closed")
        self._close_pipes()
        if code != 0:
            raise DBError("database exited with code %s after stdin EOF (expected 0)" % code)
        return code

    def restart(self, flags=None):
        self.stop()
        return self.start(flags)

    def wait_exit(self, timeout=None):
        """Wait for the process to exit on its own (e.g. after `.exit`); return the exit code."""
        try:
            code = self.proc.wait(timeout=timeout or max(self.timeout, 10.0))
        except subprocess.TimeoutExpired:
            self.kill()
            raise DBTimeout("database did not exit")
        self._close_pipes()
        return code

    def kill(self):
        """SIGKILL the database's whole process group (simulates a crash)."""
        if self.proc is None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            if self.proc.poll() is None:
                self.proc.send_signal(signal.SIGKILL)
        self.proc.wait()
        self._close_pipes()

    def _close_pipes(self):
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()
            except Exception:
                pass

    def crash(self, flags=None):
        self.kill()
        return self.start(flags)

    def close(self):
        try:
            self.kill()
        except Exception:
            pass
        if self._err is not None:
            self._err.close()
            self._err = None

    def stderr_text(self):
        if self._err is None:
            return ""
        try:
            self._err.flush()
            self._err.seek(0)
            data = self._err.read()
            self._err.seek(0, os.SEEK_END)
            return data.decode("utf-8", "replace")
        except Exception:
            return ""

    # -- I/O -------------------------------------------------------------
    def _readline(self, timeout):
        try:
            line = self._q.get(timeout=timeout)
        except queue.Empty:
            raise DBTimeout("no response within %.1fs" % timeout)
        if line is None:
            self._q.put(None)
            raise DBExited("database closed stdout (exit code %s)" % self.proc.poll())
        return line

    def send_raw(self, line):
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise DBExited("database closed its stdin")

    def send(self, line, timeout=None):
        """Send one command and read until its status line."""
        timeout = timeout or self.timeout
        resp = Response()
        self.send_raw(line)
        try:
            self._read_response(resp, timeout)
            if line.startswith(".session"):
                if resp.ok:
                    try:
                        self.session = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
            elif resp.waiting:
                self.waiting.add(self.session)
            if self.waiting:
                self._drain_async(resp)
        finally:
            self.transcript.append((line, resp.text() + "".join(
                "\n[s%d] %s" % a for a in resp.async_lines)))
        return resp

    def send_bytes(self, data, timeout=None):
        """Send raw bytes (not necessarily valid UTF-8) as one request line; read one response."""
        timeout = timeout or self.timeout
        resp = Response()
        try:
            self.proc.stdin.write(data + b"\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise DBExited("database closed its stdin")
        try:
            self._read_response(resp, timeout)
        finally:
            self.transcript.append((repr(data[:200]), resp.text()))
        return resp

    def send_pipelined(self, lines, timeout=None):
        """Write every command at once, then read one response per command, in order."""
        timeout = timeout or self.timeout
        try:
            self.proc.stdin.write("".join(l + "\n" for l in lines).encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise DBExited("database closed its stdin")
        out = []
        for line in lines:
            resp = Response()
            try:
                self._read_response(resp, timeout)
            finally:
                self.transcript.append((line, resp.text()))
            out.append(resp)
        return out

    def read_response(self, timeout=None):
        """Read one response without sending anything (for output that is not a reply)."""
        resp = Response()
        self._read_response(resp, timeout or self.timeout)
        return resp

    def _read_response(self, resp, timeout):
        deadline = time.monotonic() + timeout
        while True:
            line = self._readline(max(deadline - time.monotonic(), 0.001))
            sess, text = protocol.split_tag(line)
            if sess is not None:
                resp.async_lines.append((sess, text))
                if protocol.is_status(text):
                    self.waiting.discard(sess)
                continue
            if protocol.is_status(line):
                resp.status = line
                return
            if protocol.is_row(line):
                resp.rows.append(line)
            elif line.strip() == "":
                continue
            else:
                raise DBError("stdout carried non-protocol output: %r" % line)

    def _drain_async(self, resp):
        """Collect [sN] output that a command unblocked (printed after its own status)."""
        while self.waiting:
            try:
                line = self._readline(WAIT_GRACE)
            except DBTimeout:
                return
            sess, text = protocol.split_tag(line)
            if sess is None:
                raise DBError("unexpected untagged output after status: %r" % line)
            resp.async_lines.append((sess, text))
            if protocol.is_status(text):
                self.waiting.discard(sess)

    def stats(self):
        """Run .stats, return {key: int|str}."""
        r = self.send(".stats")
        if not r.ok:
            raise DBError(".stats failed: %s" % r.status)
        out = {}
        for cells in r.cells():
            k, _, v = cells[0].partition("=")
            try:
                out[k] = int(v)
            except ValueError:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
        return out

    def recent(self, n=30):
        return self.transcript[-n:]
