"""Chapter 3: the byte-exact file header, file size, and refusing to open a bad file."""
import os
import struct

from dbtest import files
from dbtest.assertions import TestFailure
from dbtest.driver import DBError


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def _check_header(db, page_size, count, what):
    h = files.read_header(db)
    _expect(h is not None, "%s: db.byo is shorter than the 20-byte header" % what)
    magic, ps, cnt, _head, size = h
    _expect(magic == files.MAGIC, "%s: magic" % what, files.MAGIC.hex(), magic.hex())
    _expect(ps == page_size, "%s: page size field" % what, page_size, ps)
    _expect(cnt == count, "%s: page count field" % what, count, cnt)
    _expect(size == count * page_size, "%s: file size must be page_count x page_size" % what,
            count * page_size, size)


def _refuses_to_start(db, flags, what):
    """Launch with these flags; the process must exit with a non-zero code and never answer."""
    db.start(flags, ping=False)
    code = db.wait_exit(timeout=10)
    _expect(code != 0, "%s: expected a non-zero exit code" % what, "non-zero", code)
    _expect(db._q.empty() or db._q.get_nowait() is None,
            "%s: the process wrote protocol output instead of refusing" % what)


def test_fresh_header_for_every_page_size(ctx):
    """A new database is one page: header page 0 with magic, page size, page count 1."""
    for ps in (1024, 2048, 4096, 16384, 65536):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir("ps%d" % ps))
        # The file exists as soon as the first .ping has been answered.
        _check_header(db, ps, 1, "page size %d while running" % ps)
        db.stop()
        _check_header(db, ps, 1, "page size %d after shutdown" % ps)


def test_default_page_size_is_4096(ctx):
    db = ctx.new_db()
    db.stop()
    _check_header(db, 4096, 1, "default page size")


def test_header_and_file_size_track_growth(ctx):
    """After a graceful stop, count and file size match the allocations, with or without frees."""
    rng = ctx.rng
    for ps in (1024, 4096):
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir("grow%d" % ps))
        n = rng.randint(20, 60)
        ids = [int(db.send(".page alloc").detail) for _ in range(n)]
        _expect(ids == list(range(1, n + 1)), "a growing file hands out ids 1, 2, 3, ...",
                list(range(1, n + 1)), ids)
        for pid in rng.sample(ids, n // 3):
            _expect(db.send(".page free %d" % pid).ok, "free %d" % pid)
        db.stop()
        _check_header(db, ps, n + 1, "after %d allocations and %d frees" % (n, n // 3))
        db.start()
        r = db.send(".page count")
        _expect(r.status == "OK %d" % (n + 1), "page count after restart", "OK %d" % (n + 1), r.status)
        db.send(".exit")
        _expect(db.wait_exit() == 0, ".exit must exit with code 0")
        _check_header(db, ps, n + 1, "after .exit")


def test_header_page_is_readable(ctx):
    """.page read on page 0 returns the header bytes the file holds."""
    db = ctx.new_db(["--page-size", "2048"])
    for _ in range(5):
        db.send(".page alloc")
    r = db.send(".page read 0 0 16")
    want = files.MAGIC + struct.pack("<II", 2048, 6)
    _expect(r.status == "OK" and r.cells() == [[want.hex()]], "header bytes via .page read",
            want.hex(), r.text())


def test_existing_file_keeps_its_page_size(ctx):
    """Reopening without --page-size uses the page size recorded in the file."""
    db = ctx.new_db(["--page-size", "1024"])
    db.send(".page alloc")
    db.send(".page write 1 1022 abcd")
    db.stop()
    db.start([])
    r = db.send(".page read 1 1022 2")
    _expect(r.status == "OK" and r.cells() == [["abcd"]], "read with page size from the header",
            "| abcd", r.text())
    _expect(db.send(".page read 1 1023 2").category == "io", "page is still 1024 bytes long")
    db.stop()
    db.start(["--page-size", "1024"])
    _expect(db.send(".page count").status == "OK 2", "same flag as at creation")


def test_page_size_mismatch_is_refused(ctx):
    """--page-size that disagrees with the file: exit non-zero; the file is not modified."""
    db = ctx.new_db()
    db.send(".page alloc")
    db.send(".page write 1 16 abcd")
    db.stop()
    before = open(files.db_path(db), "rb").read()
    _refuses_to_start(db, ["--page-size", "2048"], "page-size mismatch")
    _expect(open(files.db_path(db), "rb").read() == before, "a refused start must not modify db.byo")
    db.start([])
    r = db.send(".page read 1 16 2")
    _expect(r.cells() == [["abcd"]], "data intact after a refused start", "| abcd", r.text())


def test_invalid_page_sizes_are_refused(ctx):
    """Only powers of two from 1024 to 65536 are page sizes."""
    for bad in ("1000", "512", "2000", "3072", "0", "131072", "-4096", "abc"):
        db = ctx.new_db(start=False, data_dir=ctx.tmpdir("bad" + bad))
        _refuses_to_start(db, ["--page-size", bad], "--page-size %s" % bad)


def _refuses_unchanged(db, what):
    before = open(files.db_path(db), "rb").read()
    _refuses_to_start(db, [], what)
    _expect(open(files.db_path(db), "rb").read() == before,
            "%s: a refused start must not modify db.byo" % what)


def test_missing_data_dir_and_empty_file_are_created(ctx):
    """A data directory that does not exist yet, or an empty db.byo, gives a new database."""
    d = os.path.join(ctx.tmpdir("parent"), "not", "yet")
    db = ctx.new_db(data_dir=d)
    _check_header(db, 4096, 1, "new data directory")
    db.stop()
    d2 = ctx.tmpdir("emptyfile")
    open(os.path.join(d2, "db.byo"), "wb").close()
    db2 = ctx.new_db(["--page-size", "1024"], data_dir=d2)
    _check_header(db2, 1024, 1, "empty db.byo")
    r = db2.send(".page read 0 20 8")
    _expect(r.cells() == [["00" * 8]], "the rest of a new page 0 is zero", "00" * 8, r.text())


def test_bad_magic_is_refused(ctx):
    """A file that does not start with the magic bytes is not a ByoDB file."""
    db = ctx.new_db()
    db.send(".page alloc")
    db.stop()
    files.patch_file(db, 0, b"X")
    _refuses_unchanged(db, "wrong magic")
    files.patch_file(db, 0, b"B")
    db.start([])
    _expect(db.send(".page count").status == "OK 2", "restored header opens again")


def test_header_page_count_beyond_file_is_refused(ctx):
    """A header that claims more pages than the file holds is corrupt."""
    db = ctx.new_db()
    db.stop()
    files.patch_file(db, 12, struct.pack("<I", 50))
    _refuses_unchanged(db, "page count larger than the file")


def test_corrupt_header_fields_are_refused(ctx):
    """A page count of 0, or a page size field that is not a valid page size, is refused."""
    for what, off, value in (("page count 0", 12, 0), ("page size field 3000", 8, 3000),
                             ("page size field 512", 8, 512), ("page size field 0", 8, 0)):
        db = ctx.new_db(data_dir=ctx.tmpdir("corrupt%d_%d" % (off, value)))
        db.send(".page alloc")
        db.stop()
        files.patch_file(db, off, struct.pack("<I", value))
        _refuses_unchanged(db, what)
