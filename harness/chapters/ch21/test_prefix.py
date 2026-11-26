"""Chapter 21: the page prefix of Appendix C.3 (page-LSN and checksum), and what a failed checksum means (Project P.2)."""
import struct

from dbtest.heapmodel import expect, trunc
from dbtest.recmodel import (bad_pages, corrupt_page, page_intact, read_pages, recovery_stats, stored_prefix)
from dbtest.walmodel import Log, Table, run_batch


def _populated(ctx, flags):
    db = ctx.new_db(flags, data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 60, text_max=120)
    return db, t


def test_every_page_has_a_valid_prefix_after_a_clean_shutdown(ctx):
    """P.2: bytes 0..11 of a page (bytes 20..31 of page 0) are the page-LSN and the CRC-32 of the page; a page of zeros is valid."""
    for ps in (1024, 4096):
        flags = ["--page-size", str(ps), "--pool-size", "8"]
        db, t = _populated(ctx, flags)
        db.send(".page alloc")
        db.send(".page alloc")
        db.stop()
        size, pages = read_pages(db)
        expect(size == ps and len(pages) > 8, "the file has pages", ps, (size, len(pages)))
        bad = [pid for pid, img in enumerate(pages) if not page_intact(pid, img)]
        expect(not bad, "page size %d: every page's checksum is the CRC-32 of the page with those 4 bytes zeroed" % ps, "no bad page", bad)
        written = [pid for pid, img in enumerate(pages) if any(img) and stored_prefix(pid, img)[0] > 0]
        expect(len(written) >= 5, "pages that were changed carry a page-LSN", ">= 5 pages", written)


def test_the_page_lsn_on_disk_is_the_one_dot_page_lsn_reports(ctx):
    """P.2: after a graceful restart the log is gone, and `.page lsn` still answers, from the page itself."""
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _populated(ctx, flags)
    before = Log(db).stats()
    db.restart(flags)
    log = Log(db)
    size, pages = read_pages(db)
    seen = 0
    for pid in range(1, log.page_count()):
        lsn = stored_prefix(pid, pages[pid])[0]
        expect(log.page_lsn(pid) == lsn, "page %d: .page lsn equals the 8 bytes in the file" % pid, lsn, log.page_lsn(pid))
        expect(lsn <= before["lsn"], "page %d: a page-LSN is the LSN of a record that exists" % pid, "<= %d" % before["lsn"], lsn)
        seen += lsn > 0
    expect(seen >= 5, "several pages have a non-zero page-LSN", ">= 5", seen)
    db.stop()


def test_raw_reads_and_writes_see_a_consistent_prefix(ctx):
    """P.2: `.page read` returns the prefix (the page-LSN, and a checksum that matches the page as read); `.page write` may not touch
    bytes 0..11 and keeps the checksum valid for the rest."""
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _populated(ctx, flags)
    log = Log(db)
    r = db.send(".page alloc")
    pid = int(r.detail)
    for off, data in ((12, "cafe"), (500, "00112233"), (1020, "deadbeef")):
        expect(db.send(".page write %d %d %s" % (pid, off, data)).status == "OK", ".page write at %d" % off)
    for off in (0, 4, 11):
        r = db.send(".page write %d %d aa" % (pid, off))
        expect(r.kind == "ERR" and r.category == "io", "a write that touches the first 12 bytes is refused (offset %d)" % off,
               "ERR io", trunc(r.text()))
    r = db.send(".page write %d 8 aabbccddeeff" % pid)
    expect(r.kind == "ERR" and r.category == "io", "a write that starts inside the prefix and ends outside is refused", "ERR io", trunc(r.text()))
    r = db.send(".page read %d 0 1024" % pid)
    img = bytes.fromhex(r.cells()[0][0])
    lsn, crc = struct.unpack_from("<QI", img, 0)
    expect(lsn == log.page_lsn(pid) and lsn > 0, "the first 8 bytes of a read are the page-LSN", log.page_lsn(pid), lsn)
    expect(page_intact(pid, img), "the checksum a read returns matches the page it returns", "valid", "invalid")
    expect(img[12:14] == b"\xca\xfe" and img[1020:] == b"\xde\xad\xbe\xef", "the bytes written are there", "cafe..deadbeef", img[12:14].hex())
    db.send(".pool flush")
    db.stop()
    size, pages = read_pages(db)
    expect(page_intact(pid, pages[pid]) and stored_prefix(pid, pages[pid])[0] == lsn,
           "on disk too, the page is intact and carries the same page-LSN", lsn, stored_prefix(pid, pages[pid]))


def test_a_corrupt_page_is_reported_not_misread(ctx):
    """P.2: a page that fails its checksum when it is read into the buffer pool is `ERR io`, never wrong data; the process keeps running."""
    flags = ["--page-size", "1024", "--pool-size", "8"]
    db, t = _populated(ctx, flags)
    db.stop()
    size, pages = read_pages(db)
    victims = [pid for pid in range(1, len(pages)) if any(pages[pid])]
    expect(len(victims) >= 5, "there are pages to corrupt", ">= 5", len(victims))
    for pid in victims:
        corrupt_page(db, pid, 600, size)       # one bit of the payload; the stored checksum no longer matches
    expect(sorted(bad_pages(db)) == sorted(victims), "the harness damaged exactly those pages", victims, bad_pages(db))
    db.start(flags)
    r = db.send("SELECT id, v, s FROM t ORDER BY id")
    expect(r.kind == "ERR" and r.category == "io", "reading a corrupt page is ERR io", "ERR io", trunc(r.text()))
    expect(db.send(".ping").status == "OK pong", "the process keeps running after the error", "OK pong", "other")
    r = db.send(".page read %d 12 4" % victims[0])
    expect(r.kind == "OK", "the raw .page read does not check checksums: it shows the bytes that are there", "OK", trunc(r.text()))
    db.kill()
    db.close()
