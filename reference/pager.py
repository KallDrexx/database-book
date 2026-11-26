"""Chapter 3: the disk manager (pager). Owns DATA_DIR/db.byo.

File layout: page 0 starts with the 20-byte header of Appendix C.2; page n lives at byte
offset n * page_size. Chapter 21: every page carries a 12-byte prefix (Appendix C.3): an 8-byte
page-LSN and a 4-byte CRC-32 of the whole page. For page 0 the prefix follows the file header (bytes
20..31); for every other page it is bytes 0..11. The bytes after the prefix are the page's payload,
which is all that the layers above the disk manager see (`usable` bytes). A free page stores the id
of the next free page in the first 4 payload bytes (0 ends the chain); the header holds the id of the
first free page.
"""
import os
import struct
import zlib

MAGIC = b"BYODB\x00\x00\x01"
HEADER = struct.Struct("<8sIII")   # magic, page size, page count, free-list head
DEFAULT_PAGE_SIZE = 4096
PREFIX = 12                        # chapter 21: page-LSN (8 bytes) + checksum (4 bytes)
FLOOR_OFF = 64                     # chapter 21: page 0, u64: the LSN the log had reached when it was last retired


def prefix_off(pid):
    return HEADER.size if pid == 0 else 0


def stamp(pid, img, lsn=None):
    """Set the page-LSN (if given) and recompute the checksum of a full page image, in place."""
    o = prefix_off(pid)
    if lsn is not None:
        struct.pack_into("<Q", img, o, lsn)
    struct.pack_into("<I", img, o + 8, 0)
    struct.pack_into("<I", img, o + 8, zlib.crc32(img))
    return img


def page_lsn_of(pid, img):
    return struct.unpack_from("<Q", img, prefix_off(pid))[0]


def intact(pid, img):
    """A page is intact if it is all zeros (never written) or its stored checksum matches."""
    o = prefix_off(pid)
    stored = struct.unpack_from("<I", img, o + 8)[0]
    if not any(img):
        return True
    tmp = bytearray(img)
    struct.pack_into("<I", tmp, o + 8, 0)
    return zlib.crc32(tmp) == stored


class Fault:
    """Chapter 21 fault injection: die (as if by SIGKILL) at an exact point. Counts from process start, recovery included."""

    def __init__(self, crash_page_writes=0, crash_wal_flushes=0, torn_at=0):
        self.crash_pw, self.crash_wf, self.torn_at = crash_page_writes, crash_wal_flushes, torn_at
        self.page_writes = self.wal_flushes = 0

    @staticmethod
    def die():
        import signal
        os.kill(os.getpid(), signal.SIGKILL)
        os._exit(137)

    def page_write(self):
        """Called before a page image is written; returns True if this write is to be torn (half of it written, then death)."""
        self.page_writes += 1
        return self.torn_at and self.page_writes == self.torn_at

    def page_written(self):
        if self.crash_pw and self.page_writes == self.crash_pw:
            self.die()

    def wal_flushed(self):
        self.wal_flushes += 1
        if self.crash_wf and self.wal_flushes == self.crash_wf:
            self.die()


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
    def __init__(self, data_dir, page_size=None, fault=None):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "db.byo")
        self.reads = self.writes = 0
        self.wal = None          # chapter 20: set once recovery has run
        self.fsync = True
        self.fault = fault or Fault()
        if page_size is not None and not valid_page_size(page_size):
            raise StartupError("--page-size must be a power of two from 1024 to 65536")
        existed = os.path.exists(self.path) and os.path.getsize(self.path) > 0
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        if existed:
            self._open_existing(page_size)
        else:
            self.page_size = page_size or DEFAULT_PAGE_SIZE
            self.count, self.free_head = 1, 0
            img = bytearray(self.page_size)
            img[:HEADER.size] = HEADER.pack(MAGIC, self.page_size, self.count, self.free_head)
            os.pwrite(self.fd, bytes(stamp(0, img)), 0)
            os.fsync(self.fd)
            self._fsync_dir(data_dir)
        self.usable = self.page_size - PREFIX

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

    def reopen(self):
        """Chapter 22: db.byo was replaced (a base snapshot was installed); open the new file."""
        os.close(self.fd)
        self.fd = os.open(self.path, os.O_RDWR)
        self._open_existing(self.page_size)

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

    # -- primitives ---------------------------------------------------------
    def _pread(self, pid, off, n):
        """A counted read of n bytes at a physical offset of the page."""
        self.reads += 1
        data = os.pread(self.fd, n, pid * self.page_size + off)
        if len(data) != n:
            raise io_err("short read")
        return data

    def peek(self, pid):
        """An uncounted read of a whole page image (the log's before-images, the page-LSN table, checksums)."""
        data = os.pread(self.fd, self.page_size, pid * self.page_size)
        if len(data) < self.page_size:
            data += bytes(self.page_size - len(data))
        return bytearray(data)

    def read_page(self, pid):
        """A counted read of one whole page, verified against its checksum."""
        img = bytearray(self._pread(pid, 0, self.page_size))
        if not intact(pid, img):
            raise io_err("page %d fails its checksum" % pid)
        return img

    def write_image(self, pid, img, lsn=None, counted=True):
        """Stamp and write one whole page image: the only way bytes reach db.byo after start-up. Fault injection hooks in here."""
        stamp(pid, img, lsn)
        data = bytes(img)
        if counted:
            self.writes += 1
        torn = self.fault.page_write()
        if torn:
            os.pwrite(self.fd, data[:self.page_size // 2], pid * self.page_size)
            Fault.die()
        if os.pwrite(self.fd, data, pid * self.page_size) != len(data):
            raise io_err("short write")
        self.fault.page_written()

    def _header_image(self):
        img = self.peek(0)
        img[:HEADER.size] = HEADER.pack(MAGIC, self.page_size, self.count, self.free_head)
        return img

    def _write_header(self):
        self.write_image(0, self._header_image())

    def _log_fpi(self, pid, img):
        """Before the first change to a page since the last checkpoint, log its whole image (torn-page repair)."""
        if self.wal is not None:
            self.wal.fpi_before(pid, img)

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

    def write(self, pid, off, data, base=None):
        """The raw `.page write` (physical offsets). The page prefix belongs to the system. `base` is the cached frame's image, if any."""
        if pid == 0:
            raise io_err("page 0 is the file header and cannot be written")
        self._check_range(pid, off, len(data))
        if off < PREFIX:
            raise io_err("bytes 0..%d of a page are its prefix and cannot be written" % (PREFIX - 1))
        img = base if base is not None else self.peek(pid)
        if self.wal is not None:
            from wal import diff_runs
            runs = diff_runs(img[off:off + len(data)], data, off)
            if runs:
                self._log_fpi(pid, img)
                lsn = self.wal.log_page(pid, runs)
                self.wal.flush()
            else:
                lsn = None
        else:
            lsn = None
        img[off:off + len(data)] = data
        self.write_image(pid, img, lsn if lsn is not None else page_lsn_of(pid, img))

    def write_root(self, off, data):
        """Write bytes of page 0 beyond the 20-byte header and its prefix (the heap's root pointer, chapter 5)."""
        if off < HEADER.size + PREFIX:
            raise io_err("the file header is not writable")
        img = self.peek(0)
        lsn = page_lsn_of(0, img)
        if self.wal is not None:
            from wal import diff_runs
            runs = diff_runs(img[off:off + len(data)], data, off)
            if runs:
                self._log_fpi(0, img)
                lsn = self.wal.log_page(0, runs)
                self.wal.flush()
        img[off:off + len(data)] = data
        self.write_image(0, img, lsn)

    def alloc(self):
        reused = 1 if self.free_head else 0
        if reused:
            pid = self.free_head
            nxt = struct.unpack("<I", self._pread(pid, PREFIX, 4))[0]
            count, head = self.count, nxt
        else:
            pid, count, head = self.count, self.count + 1, self.free_head
        lsn = 0
        if self.wal is not None:                              # write ahead: log, flush, then touch the file
            self._log_fpi(0, self.peek(0))                    # page 0 changes too (the header)
            lsn = self.wal.log_alloc(pid, count, head, reused)
            self.wal.flush()
        img = bytearray(self.page_size)                       # a new page is all zeros (extends the file)
        self.write_image(pid, img, lsn)
        self.count, self.free_head = count, head
        self._write_header()
        return pid

    def free(self, pid, base=None):
        """`base`: the cached frame's image, if the page is in the pool (it may be newer than the page on disk)."""
        if pid == 0 or pid >= self.count:
            raise io_err("page %d cannot be freed" % pid)
        img = bytearray(base) if base is not None else self.peek(pid)
        lsn = page_lsn_of(pid, img)
        if self.wal is not None:
            self._log_fpi(0, self.peek(0))
            lsn = self.wal.log_free(pid, self.free_head, bytes(img[PREFIX:]))   # the old payload: undo needs it
            self.wal.flush()
        img[PREFIX:] = struct.pack("<I", self.free_head) + bytes(self.usable - 4)   # a free page: pointer, then zeros
        self.write_image(pid, img, lsn)
        self.free_head = pid
        self._write_header()

    # -- chapter 24: run-time undo (the same inverses recovery makes, through the disk manager) ---------------
    def undo_page0(self, runs, undo_next):
        """Revert a change of page 0 (a root pointer): `runs` = [(physical offset, before bytes)]."""
        img = self.peek(0)
        self._log_fpi(0, img)
        lsn = self.wal.log_clr_page(0, undo_next, runs)
        self.wal.flush()
        for off, before in runs:
            img[off:off + len(before)] = before
        self.write_image(0, img, lsn)

    def undo_alloc(self, pid, count_after, head_after, reused, undo_next):
        """Take an allocation back: a page popped from the free list goes back to its head; a page that grew the file leaves it."""
        if reused:
            count, head, ptr = self.count, pid, struct.pack("<I", head_after)
        else:
            count, head, ptr = count_after - 1, head_after, b""
        self._log_fpi(0, self.peek(0))
        lsn = self.wal.log_clr_hdr(pid, undo_next, count, head, ptr)
        self.wal.flush()
        if reused:
            img = bytearray(self.page_size)
            img[PREFIX:PREFIX + 4] = ptr
            self.write_image(pid, img, lsn)
            self.free_head = head
            self._write_header()
        else:
            self.count, self.free_head = count, head
            self._write_header()
            os.ftruncate(self.fd, count * self.page_size)

    def undo_free(self, pid, prev_head, old_payload, undo_next):
        """Take a free back: the page gets its old payload and leaves the free list."""
        self._log_fpi(0, self.peek(0))
        lsn = self.wal.log_clr_hdr(pid, undo_next, self.count, prev_head, old_payload)
        self.wal.flush()
        img = self.peek(pid)
        img[PREFIX:] = old_payload + bytes(self.usable - len(old_payload))
        self.write_image(pid, img, lsn)
        self.free_head = prev_head
        self._write_header()

    def lsn_floor(self):
        return struct.unpack_from("<Q", self.peek(0), FLOOR_OFF)[0]

    def set_lsn_floor(self, lsn):
        """Remember how far the log has numbered, so that LSNs never go back even if the retired log is gone (shutdown)."""
        img = self.peek(0)
        struct.pack_into("<Q", img, FLOOR_OFF, lsn)
        self.write_image(0, img, counted=False)

    def stats_reset(self):
        self.reads = self.writes = 0

    def sync(self):
        if self.fsync:
            os.fsync(self.fd)

    def close(self):
        self.sync()
        os.close(self.fd)
