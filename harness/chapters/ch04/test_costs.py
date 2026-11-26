"""Chapter 4: page I/O per slotted-page command (Performance, section 3; Project P.6)."""
from dbtest.slotpage import Slots, expect


def _cost(db, cmd):
    expect(db.send(".stats reset").status == "OK", ".stats reset")
    r = db.send(cmd)
    s = db.stats()
    return r, s["disk_reads"], s["disk_writes"]


def _setup(ctx, ps, nrec):
    old = getattr(ctx, "_slot_db", None)
    if old is not None:
        old.close()
    db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
    ctx._slot_db = db
    pid = int(db.send(".page alloc").detail)
    sl = Slots(db, pid)
    sl.init()
    for i in range(nrec):
        expect(sl.insert(bytes([i % 251]) * 7).ok, "set-up insert")
    return db, sl, pid


def test_each_command_touches_one_page_at_most_once(ctx):
    """Reads: get and free <= 1 read and 0 writes; mutators <= 1 read and <= 1 write; init <= 1 write."""
    for ps, nrec in ((4096, 3), (4096, 300), (1024, 80)):
        db, sl, pid = _setup(ctx, ps, nrec)
        pre = "P=%d, %d records: " % (ps, nrec)
        r, rd, wr = _cost(db, ".slot get %d 1" % pid)
        expect(r.ok and rd <= 1 and wr == 0, pre + ".slot get costs", "reads <= 1, writes 0", (rd, wr))
        r, rd, wr = _cost(db, ".slot free %d" % pid)
        expect(r.ok and rd <= 1 and wr == 0, pre + ".slot free costs", "reads <= 1, writes 0", (rd, wr))
        r, rd, wr = _cost(db, ".slot insert %d aabbcc" % pid)
        expect(r.ok and rd <= 1 and wr <= 1, pre + ".slot insert costs", "reads <= 1, writes <= 1", (rd, wr))
        r, rd, wr = _cost(db, ".slot update %d 0 %s" % (pid, "cd" * 30))
        expect(r.ok and rd <= 1 and wr <= 1, pre + ".slot update costs", "reads <= 1, writes <= 1", (rd, wr))
        r, rd, wr = _cost(db, ".slot delete %d 1" % pid)
        expect(r.ok and rd <= 1 and wr <= 1, pre + ".slot delete costs", "reads <= 1, writes <= 1", (rd, wr))
        r, rd, wr = _cost(db, ".slot compact %d" % pid)
        expect(r.ok and rd <= 1 and wr <= 1, pre + ".slot compact costs", "reads <= 1, writes <= 1", (rd, wr))
        r, rd, wr = _cost(db, ".slot init %d" % pid)
        expect(r.ok and wr <= 1 and rd <= 1, pre + ".slot init costs", "reads <= 1, writes <= 1", (rd, wr))


def test_failed_commands_write_nothing(ctx):
    db, sl, pid = _setup(ctx, 1024, 20)
    cases = [(".slot get %d 500" % pid, "name"), (".slot delete %d 500" % pid, "name"),
             (".slot update %d 500 aa" % pid, "name"), (".slot insert %d %s" % (pid, "ab" * 2000), "capacity"),
             (".slot update %d 0 %s" % (pid, "ab" * 2000), "capacity"), (".slot get 99 0", "io"),
             (".slot insert %d zz" % pid, "syntax")]
    for cmd, cat in cases:
        r, rd, wr = _cost(db, cmd)
        expect(r.kind == "ERR" and r.category == cat, "%s: category" % cmd, "ERR " + cat, r.status)
        expect(wr == 0, "%s: a failed command writes nothing" % cmd, "disk_writes 0", wr)
        expect(rd <= 1, "%s: a failed command reads at most one page" % cmd, "disk_reads <= 1", rd)


def test_cost_does_not_depend_on_the_number_of_records(ctx):
    """The page is the unit of I/O: a 5-record page and a 300-record page cost the same."""
    costs = []
    for nrec in (5, 300):
        db, sl, pid = _setup(ctx, 4096, nrec)
        r, rd, wr = _cost(db, ".slot insert %d 0102" % pid)
        costs.append((rd, wr))
        expect(r.ok, "insert into a page with %d records" % nrec)
    expect(costs[1][0] <= 1 and costs[1][1] <= 1, "300-record page: insert I/O", "<= (1, 1)", costs[1])
    expect(costs[0][0] <= 1 and costs[0][1] <= 1, "5-record page: insert I/O", "<= (1, 1)", costs[0])


def test_slot_commands_only_touch_their_own_page(ctx):
    """Other pages keep their exact bytes; page 0 stays a valid header."""
    db = ctx.new_db()
    ids = [int(db.send(".page alloc").detail) for _ in range(3)]
    pat = {pid: bytes((pid * 31 + i) % 256 for i in range(4084)) for pid in (ids[0], ids[2])}    # the payload; bytes 0..11 are the prefix
    for pid, data in pat.items():
        expect(db.send(".page write %d 12 %s" % (pid, data.hex())).ok, "write pattern")
    hdr = db.send(".page read 0 0 20").cells()
    sl = Slots(db, ids[1])
    sl.init()
    for i in range(40):
        expect(sl.insert(bytes([i]) * 50).ok, "insert")
    sl.delete(3)
    sl.compact()
    for pid, data in pat.items():
        r = db.send(".page read %d 12 4084" % pid)
        expect(r.cells() == [[data.hex()]], "page %d changed although only page %d was used" % (pid, ids[1]))
    expect(db.send(".page read 0 0 20").cells() == hdr, "page 0 changed")
    expect(db.send(".page count").status == "OK 4", "slot commands never allocate pages")
