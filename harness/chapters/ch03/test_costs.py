"""Chapter 3: I/O counters. Bounds come from the Performance section's cost table."""
from dbtest.assertions import TestFailure


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def _cost(db, cmd):
    """Run one command from a zeroed counter; return (response, reads, writes)."""
    _expect(db.send(".stats reset").status == "OK", ".stats reset")
    r = db.send(cmd)
    s = db.stats()
    return r, s["disk_reads"], s["disk_writes"]


def test_stats_output_format(ctx):
    db = ctx.new_db()
    r = db.send(".stats")
    _expect(r.status == "OK", ".stats status", "OK", r.status)
    kv = {}
    for cells in r.cells():
        _expect(len(cells) == 1 and "=" in cells[0], "each .stats row is one key=value cell", "key=value", cells)
        k, _, v = cells[0].partition("=")
        _expect(v.isdigit(), "%s must be a non-negative integer" % k, "digits", v)
        kv[k] = int(v)
    _expect("disk_reads" in kv and "disk_writes" in kv, ".stats lists disk_reads and disk_writes",
            "disk_reads, disk_writes", sorted(kv))
    for _ in range(3):
        db.send(".page alloc")
    r = db.send(".stats reset")
    _expect(r.status == "OK" and not r.rows, ".stats reset prints no rows", "OK", r.text())
    s = db.stats()
    _expect(s["disk_reads"] == 0 and s["disk_writes"] == 0, "counters are zero after reset", 0, s)


def test_read_and_write_cost_one_io_each(ctx):
    """One .page read = one disk_read; one .page write = one disk_write; nothing else."""
    rng = ctx.rng
    db = ctx.new_db()
    ids = [int(db.send(".page alloc").detail) for _ in range(30)]
    for i in range(120):
        pid = rng.choice(ids)
        n = rng.choice([1, 2, 100, 4084])      # from chapter 21 the first 12 bytes of a page are its prefix
        off = rng.randint(12, 4096 - n)
        if rng.random() < 0.5:
            r, rd, wr = _cost(db, ".page read %d %d %d" % (pid, off, n))
            want = (1, 0)
        else:
            r, rd, wr = _cost(db, ".page write %d %d %s" % (pid, off, "ab" * n))
            want = (0, 1)
        _expect(r.ok and (rd, wr) == want, "op %d: (disk_reads, disk_writes)" % i, want, (rd, wr))


def test_there_is_no_cache_yet(ctx):
    """Reading the same page again costs a disk_read again; a read after a write reads the disk."""
    db = ctx.new_db()
    db.send(".page alloc")
    db.send(".page write 1 16 abcd")
    db.send(".stats reset")
    for _ in range(10):
        db.send(".page read 1 16 2")
    s = db.stats()
    _expect(s["disk_reads"] == 10 and s["disk_writes"] == 0, "10 reads of one page",
            "reads=10 writes=0", s)
    db.send(".page write 1 16 ef")
    r = db.send(".page read 1 16 2")
    s = db.stats()
    _expect(r.cells() == [["efcd"]], "read after write sees the write", "efcd", r.text())
    _expect(s["disk_reads"] == 11 and s["disk_writes"] == 1, "write then read",
            "reads=11 writes=1", s)


def test_commands_without_page_access_cost_nothing(ctx):
    db = ctx.new_db()
    for _ in range(3):
        db.send(".page alloc")
    db.send(".stats reset")
    cmds = [".page count", ".stats", ".ping", ".echo hi", ".page read 99 0 1", ".page read 1 4096 1",
            ".page write 1 4095 aabb", ".page write 0 0 aa", ".page write 99 0 aa", ".page free 0",
            ".page free 99", ".page read 1 0 0", ".page frob", ".page write 1 0 abc"]
    for c in cmds:
        db.send(c)
    s = db.stats()
    _expect(s["disk_reads"] == 0 and s["disk_writes"] == 0,
            "no command in %s may touch the file" % cmds, "reads=0 writes=0", s)


def test_alloc_and_free_cost_a_constant_number_of_ios(ctx):
    """Allocation and freeing are O(1) page I/Os (at most 4 each) however big the file is."""
    rng = ctx.rng
    db = ctx.new_db(["--page-size", "1024"])
    ids = []
    for i in range(3000):
        measure = i % 100 == 0 or i > 2990
        if measure:
            r, rd, wr = _cost(db, ".page alloc")
            _expect(rd + wr <= 4, "alloc #%d (file of %d pages) cost %d reads + %d writes; limit is 4"
                    % (i, i + 1, rd, wr), "<= 4 I/Os", (rd, wr))
        else:
            r = db.send(".page alloc")
        _expect(r.ok, "alloc #%d" % i, "OK <id>", r.status)
        ids.append(int(r.detail))
    _expect(sorted(ids) == list(range(1, 3001)), "ids are 1..3000", "1..3000", sorted(ids)[:5])
    victims = rng.sample(ids, 1500)
    for i, pid in enumerate(victims):
        if i % 50 == 0 or i > 1490:
            r, rd, wr = _cost(db, ".page free %d" % pid)
            _expect(rd + wr <= 4, "free #%d cost %d reads + %d writes; limit is 4" % (i, rd, wr),
                    "<= 4 I/Os", (rd, wr))
        else:
            r = db.send(".page free %d" % pid)
        _expect(r.ok, "free %d" % pid, "OK", r.status)
    # Reusing from a long free list costs the same as extending an empty one.
    got = []
    for i in range(1500):
        if i % 50 == 0 or i > 1490:
            r, rd, wr = _cost(db, ".page alloc")
            _expect(rd + wr <= 4, "reusing alloc #%d cost %d reads + %d writes; limit is 4" % (i, rd, wr),
                    "<= 4 I/Os", (rd, wr))
        else:
            r = db.send(".page alloc")
        got.append(int(r.detail))
    _expect(sorted(got) == sorted(victims), "1500 allocations return exactly the 1500 freed pages",
            sorted(victims)[:5], sorted(got)[:5])
    _expect(db.send(".page count").status == "OK 3001", "page count after the cycle")
