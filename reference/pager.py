"""Chapter 3: the disk manager (pager). Owns DATA_DIR/db.byo.

File layout: page 0 starts with the 20-byte header of Appendix C.2; page n lives at byte
offset n * page_size. A free page stores the id of the next free page in its first 4 bytes
(0 ends the chain); the header holds the id of the first free page.
"""
import os
import struct

MAGIC = b"BYODB\x00\x00\x01"
HEADER = struct.Struct("<8sIII")   # magic, page size, page count, free-list head
DEFAULT_PAGE_SIZE = 4096


class PagerError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def io_err(msg):
    return PagerError("io", msg)


class StartupError(Exception):
    """The database cannot be opened (bad flag, bad header). The process exits non-zero."""


def valid_page_size(n):
    return 1024 <= n <= 65536 and n & (n - 1) == 0


class DiskManager:
    def __init__(self, data_dir, page_size=None):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "db.byo")
        self.reads = self.writes = 0
        self.wal = None          # chapter 20: set once recovery has run
        self.fsync = True
        if page_size is not None and not valid_page_size(page_size):
            raise StartupError("--page-size must be a power of two from 1024 to 65536")
        existed = os.path.exists(self.path) and os.path.getsize(self.path) > 0
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        if existed:
            self._open_existing(page_size)
        else:
            self.page_size = page_size or DEFAULT_PAGE_SIZE
            self.count, self.free_head = 1, 0
            os.pwrite(self.fd, bytes(self.page_size), 0)
            self._write_header()
            os.fsync(self.fd)
            self._fsync_dir(data_dir)

    def _open_existing(self, flag):
        raw = os.pread(self.fd, HEADER.size, 0)
        if len(raw) < HEADER.size:
            raise StartupError("db.byo is shorter than its header")
        magic, ps, count, head = HEADER.unpack(raw)
        if magic != MAGIC:
            raise StartupError("db.byo has the wrong magic number")
        if not valid_page_size(ps) or count < 1 or head >= count:
            raise StartupError("db.byo has a corrupt header")
        if flag is not None and flag != ps:
            raise StartupError("--page-size %d does not match the file's page size %d" % (flag, ps))
        size = os.fstat(self.fd).st_size
        if size < count * ps:
            raise StartupError("db.byo is shorter than its header says")
        if size > count * ps:               # a crash between extending the file and the header
            os.ftruncate(self.fd, count * ps)
        self.page_size, self.count, self.free_head = ps, count, head

    @staticmethod
    def _fsync_dir(d):
        try:
            fd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    # -- counted primitives ---------------------------------------------
    def _pread(self, pid, off, n):
        self.reads += 1
        data = os.pread(self.fd, n, pid * self.page_size + off)
        if len(data) != n:
            raise io_err("short read")
        return data

    def _pwrite(self, pid, off, data):
        self.writes += 1
        if os.pwrite(self.fd, data, pid * self.page_size + off) != len(data):
            raise io_err("short write")

    def _write_header(self):
        self._pwrite(0, 0, HEADER.pack(MAGIC, self.page_size, self.count, self.free_head))

    # -- checks ---------------------------------------------------------
    def _check_range(self, pid, off, n):
        if pid >= self.count:
            raise io_err("page %d is out of range (page count %d)" % (pid, self.count))
        if off + n > self.page_size:
            raise io_err("bytes %d..%d are outside a %d-byte page" % (off, off + n, self.page_size))

    # -- operations -----------------------------------------------------
    def read(self, pid, off, n):
        self._check_range(pid, off, n)
        return self._pread(pid, off, n)

    def write(self, pid, off, data):
        if pid == 0:
            raise io_err("page 0 is the file header and cannot be written")
        self._check_range(pid, off, len(data))
        self._pwrite(pid, off, data)

    def write_root(self, off, data):
        """Write bytes of page 0 beyond the 20-byte header (the heap's root pointer, chapter 5)."""
        if off < HEADER.size:
            raise io_err("the file header is not writable")
        if self.wal is not None:
            self.wal.log_page(0, [(off, bytes(data), b"")])
            self.wal.flush()
        self._pwrite(0, off, data)

    def alloc(self):
        if self.free_head:
            pid = self.free_head
            nxt = struct.unpack("<I", self._pread(pid, 0, 4))[0]
            count, head = self.count, nxt
        else:
            pid, count, head = self.count, self.count + 1, self.free_head
        if self.wal is not None:                              # write ahead: log, flush, then touch the file
            self.wal.log_alloc(pid, count, head)
            self.wal.flush()
        self._pwrite(pid, 0, bytes(self.page_size))           # a new page is all zeros (extends the file)
        self.count, self.free_head = count, head
        self._write_header()
        return pid

    def free(self, pid):
        if pid == 0 or pid >= self.count:
            raise io_err("page %d cannot be freed" % pid)
        if self.wal is not None:
            self.wal.log_free(pid, self.free_head)
            self.wal.flush()
        self._pwrite(pid, 0, struct.pack("<I", self.free_head))
        self.free_head = pid
        self._write_header()

    def stats_reset(self):
        self.reads = self.writes = 0

    def sync(self):
        if self.fsync:
            os.fsync(self.fd)

    def close(self):
        self.sync()
        os.close(self.fd)
