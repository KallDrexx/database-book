"""Chapter 26 (Performance; Project P.8, P.9): what versions cost. Without VACUUM an update-heavy table grows in proportion to the number
of updates, its scans read all the versions, and a point lookup reads one heap page per version of the key; VACUUM brings all three back,
and with VACUUM in the loop the file stops growing."""
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok

N = 240
FLAGS = ["--concurrency", "mvcc", "--page-size", "1024", "--pool-size", "16"]


def _load(db, n=N):
    ok(db, "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT)")
    for lo in range(0, n, 60):
        ok(db, "INSERT INTO t VALUES " + ", ".join("(%d, 0, 'padding-padding-%d')" % (i, i) for i in range(lo, min(n, lo + 60))), "OK*")


def _cold(db, sql):
    ok(db, ".pool clear", "OK*")
    ok(db, ".stats reset")
    r = ok(db, sql, "OK*")
    return r, db.stats()["disk_reads"]


def _page_count(db):
    return int(ok(db, ".page count", "OK*").status.split()[1])


def _stats_table(db, name):
    out = {}
    for c in ok(db, ".stats table %s" % name).cells():
        k, _, v = c[0].partition("=")
        out[k] = v
    return out


def _height(db):
    r = ok(db, ".index stats t_pk")
    return int(r.rows[0].split("=")[1])


def test_versions_accumulate_and_vacuum_removes_them(ctx):
    """Performance 1 and 2: R rounds of `UPDATE t SET v = v + 1` leave N live and R*N dead versions, the heap grows to about R + 1 times its
    size (a full scan reads that many pages), and the primary-key index holds R + 1 entries per row. VACUUM removes R*N versions and their
    index entries; the heap keeps its pages (a scan still reads them) but they are free for new versions."""
    db = ctx.new_db(FLAGS)
    _load(db)
    _r, base_reads = _cold(db, "SELECT COUNT(*) FROM t")
    R = 4
    for i in range(R):
        ok(db, "UPDATE t SET v = v + 1", "OK %d" % N)
    st = _stats_table(db, "t")
    expect(st["live_versions"] == str(N) and st["dead_versions"] == str(R * N), "N live and R*N dead versions", (N, R * N), st)
    r, reads = _cold(db, "SELECT COUNT(*) FROM t")
    expect(r.rows == ["| %d" % N], "the scan still counts N rows", N, r.rows)
    expect((R + 1) * base_reads * 0.85 <= reads <= (R + 1) * base_reads * 1.25,
           "a scan reads about (R+1) x as many pages as before (%d)" % base_reads, "%d..%d" % ((R + 1) * base_reads * 0.85, (R + 1) * base_reads * 1.25), reads)
    ix = {c[0].partition("=")[0]: int(c[0].partition("=")[2]) for c in ok(db, ".index stats t_pk").cells()}
    expect(ix["entries"] == (R + 1) * N, "the index has an entry per version", (R + 1) * N, ix)
    r = ok(db, "VACUUM", "OK*")
    expect(r.status == "OK %d" % (R * N), "VACUUM removes the dead versions", "OK %d" % (R * N), r.status)
    st = _stats_table(db, "t")
    expect(st["live_versions"] == str(N) and st["dead_versions"] == "0", "after VACUUM: N live, none dead", (N, 0), st)
    ix = {c[0].partition("=")[0]: int(c[0].partition("=")[2]) for c in ok(db, ".index stats t_pk").cells()}
    expect(ix["entries"] == N, "VACUUM removed the index entries too", N, ix)
    r, reads2 = _cold(db, "SELECT COUNT(*) FROM t")
    expect(reads2 <= reads, "VACUUM does not make a scan read more pages (it frees space inside pages, not pages)", "<= %d" % reads, reads2)
    pages = _page_count(db)
    ok(db, "UPDATE t SET v = v + 1", "OK %d" % N)
    expect(_page_count(db) <= pages + 2, "and the next update round fits in the freed space: the file does not grow", "<= %d" % (pages + 2), _page_count(db))
    r = ok(db, "SELECT v FROM t WHERE id = 7", "OK*")
    expect(r.rows == ["| %d" % (R + 1)], "the rows hold the last value", R + 1, r.rows)


def test_point_lookup_pays_for_dead_versions(ctx):
    """Performance 3: a lookup by key reads the index entries of every version of the key and fetches each version's heap page: at most
    height + d + 1 page reads for a key with d dead versions on a cold pool; after VACUUM, at most height + 1."""
    db = ctx.new_db(FLAGS)
    _load(db)
    d = 12
    for _ in range(d):
        ok(db, "UPDATE t SET v = v + 1 WHERE id = 5", "OK 1")
    h = _height(db)
    r, reads = _cold(db, "SELECT v FROM t WHERE id = 5")
    expect(r.rows == ["| %d" % d], "the visible version holds the last value", d, r.rows)
    expect(reads <= h + d + 1, "cold lookup of a key with %d dead versions: <= height + d + 1 = %d" % (d, h + d + 1), "<= %d" % (h + d + 1), reads)
    r, clean = _cold(db, "SELECT v FROM t WHERE id = 6")
    expect(clean <= h + 1, "cold lookup of a key with no dead version: <= height + 1 = %d" % (h + 1), "<= %d" % (h + 1), clean)
    ok(db, "VACUUM", "OK %d" % d)
    r, reads = _cold(db, "SELECT v FROM t WHERE id = 5")
    expect(reads <= h + 1, "after VACUUM: <= height + 1 = %d" % (h + 1), "<= %d" % (h + 1), reads)


def test_the_file_stops_growing_with_vacuum(ctx):
    """Performance 2: ten rounds of update-everything. Without VACUUM the page count grows with every round; with VACUUM after each round
    it reaches a plateau (the freed space is reused by the next round's versions)."""
    growth = {}
    for name, vac in (("without", False), ("with", True)):
        db = ctx.new_db(FLAGS)
        _load(db)
        counts = []
        for i in range(10):
            ok(db, "UPDATE t SET v = v + 1", "OK %d" % N)
            if vac:
                ok(db, "VACUUM", "OK*")
            counts.append(_page_count(db))
        growth[name] = counts
    c0, c1 = growth["without"], growth["with"]
    expect(c0[-1] >= 4 * c0[0] and all(b >= a for a, b in zip(c0, c0[1:])), "without VACUUM the file grows with every round", "x4 at least", c0)
    expect(c1[-1] <= c1[2] + max(3, c1[2] // 5), "with VACUUM the page count after round 10 is within 20% of round 3", "plateau", c1)
    expect(c1[-1] * 2 <= c0[-1], "and is less than half of the file without VACUUM", "<= %d" % (c0[-1] // 2), (c1[-1], c0[-1]))


def test_an_old_snapshot_holds_back_vacuum(ctx):
    """P.8: a transaction that is still open keeps every version it can see: while it is open VACUUM removes nothing the snapshot can
    see, and the file grows; when it ends the next VACUUM removes everything."""
    db = ctx.new_db(FLAGS)
    _load(db, 60)
    ok(db, ".session 2")
    ok(db, "BEGIN")
    r = ok(db, "SELECT SUM(v) FROM t", "OK*")
    expect(r.rows == ["| 0"], "the old snapshot", 0, r.rows)
    ok(db, ".session 1")
    for i in range(3):
        ok(db, "UPDATE t SET v = v + 1", "OK 60")
        r = ok(db, "VACUUM", "OK*")
        expect(r.status == "OK 0", "round %d: nothing the old snapshot can see is removed" % i, "OK 0", r.status)
    st = _stats_table(db, "t")
    expect(st["dead_versions"] == "180", "the dead versions are still there", 180, st)
    ok(db, ".session 2")
    r = ok(db, "SELECT SUM(v) FROM t", "OK*")
    expect(r.rows == ["| 0"], "and the old snapshot still reads its values", 0, r.rows)
    ok(db, "COMMIT")
    ok(db, ".session 1")
    r = ok(db, "VACUUM", "OK*")
    expect(r.status == "OK 180", "after the old transaction ended VACUUM removes all of them", "OK 180", r.status)
    r = ok(db, "SELECT SUM(v) FROM t", "OK*")
    expect(r.rows == ["| %d" % (3 * 60)], "the current values", 180, r.rows)


def test_a_snapshot_that_begins_later_does_not_hold_back_older_versions(ctx):
    """P.8: only a snapshot that can still see a version keeps it: a transaction that began after the update has no use for the old version."""
    db = ctx.new_db(FLAGS)
    _load(db, 20)
    ok(db, "UPDATE t SET v = 1", "OK 20")
    ok(db, ".session 2")
    ok(db, "BEGIN")
    ok(db, "SELECT COUNT(*) FROM t", "OK*")
    ok(db, ".session 1")
    r = ok(db, "VACUUM", "OK*")
    expect(r.status == "OK 20", "the snapshot taken after the update does not hold back the versions it replaced", "OK 20", r.status)
