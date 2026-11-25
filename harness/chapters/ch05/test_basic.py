"""Chapter 5: the basic life of a record (Project P.2 to P.4)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes, trunc


def test_insert_get_update_delete_scan(ctx):
    rng = ctx.rng
    db = ctx.new_db()
    h, m = Heap(db), HeapModel()
    for n in (1, 2, 3, 8, 9, 20, 100, 500, 1000):
        data = rand_bytes(rng, n)
        rid = h.insert(data)
        expect(rid not in m.recs, "an insert returned the RID %s of a live record" % rid, "a fresh RID", rid)
        m.recs[rid] = data
    m.check_all(h, "after inserts")
    # update to a shorter, an equal and a longer record: the RID never changes
    for rid in sorted(m.recs):
        for n in (1, len(m.recs[rid]), len(m.recs[rid]) + 40):
            data = rand_bytes(rng, n)
            r = h.update(rid, data)
            expect(r.status == "OK" and not r.rows, ".heap update %s" % rid, "OK", r.text())
            m.recs[rid] = data
            expect(h.read(rid) == data, ".heap get %s after update to %d bytes" % (rid, n), trunc(data.hex()), "other")
    m.check_all(h, "after updates")
    # delete: the record is gone for get, update and delete; everything else is untouched
    victims = sorted(m.recs)[::2]
    for rid in victims:
        r = h.delete(rid)
        expect(r.status == "OK" and not r.rows, ".heap delete %s" % rid, "OK", r.text())
        del m.recs[rid]
    for rid in victims:
        for r, what in ((h.get(rid), "get"), (h.update(rid, b"\x01"), "update"), (h.delete(rid), "delete")):
            expect(r.kind == "ERR" and r.category == "name" and not r.rows,
                   ".heap %s of the deleted record %s" % (what, rid), "ERR name", r.status)
    m.check_all(h, "after deletes")
    for rid in victims:                       # nothing was resurrected by the failed commands
        expect(h.get(rid).kind == "ERR", "a failed command must not create the record %s" % rid)
    # deleting everything leaves an empty scan, and the heap is usable again
    for rid in sorted(m.recs):
        expect(h.delete(rid).ok, "delete %s" % rid)
    m.recs.clear()
    m.check_scan(h, "after deleting every record")
    rid = h.insert(b"\x00\xff")
    m.recs[rid] = b"\x00\xff"
    m.check_all(h, "after reuse")


def test_every_byte_value_round_trips(ctx):
    db = ctx.new_db()
    h = Heap(db)
    every = bytes(range(256))
    for data in (every, every[::-1], b"\x00", b"\x00" * 100, b"|\\\n" * 10, bytes([255]) * 33):
        rid = h.insert(data)
        expect(h.read(rid) == data, "bytes must be opaque", trunc(data.hex()), "other")
        expect(h.scan()[rid] == data, "scan must return the same bytes", trunc(data.hex()), "other")


def test_rids_of_live_records_are_distinct(ctx):
    """500 inserts with interleaved deletes: no insert ever returns the RID of a live record."""
    rng = ctx.rng
    db = ctx.new_db()
    h, live = Heap(db), {}
    for i in range(500):
        data = rand_bytes(rng, rng.randint(1, 120))
        rid = h.insert(data)
        expect(rid not in live, "insert %d returned the live RID %s" % (i, rid), "a RID not in use", rid)
        live[rid] = data
        if live and rng.random() < 0.3:
            victim = rng.choice(sorted(live))
            expect(h.delete(victim).ok, "delete %s" % victim)
            del live[victim]
    m = HeapModel()
    m.recs = live
    m.check_all(h, "after 500 inserts with deletes")


def test_records_survive_restarts(ctx):
    rng = ctx.rng
    db = ctx.new_db()
    h, m = Heap(db), HeapModel()
    for _ in range(300):
        data = rand_bytes(rng, rng.choice([1, 5, 30, 120, 700, 1500]))
        m.recs[h.insert(data)] = data
    for rid in rng.sample(sorted(m.recs), 100):
        expect(h.delete(rid).ok, "delete")
        del m.recs[rid]
    for rid in rng.sample(sorted(m.recs), 100):
        data = rand_bytes(rng, rng.choice([1, 400, 2500]))
        expect(h.update(rid, data).ok, "update")
        m.recs[rid] = data
    for round_ in range(3):
        db.restart()
        m.check_all(h, "after restart %d" % (round_ + 1))
    # the heap keeps working after a restart: new records never collide with old ones
    for _ in range(100):
        data = rand_bytes(rng, rng.randint(1, 200))
        rid = h.insert(data)
        expect(rid not in m.recs, "after a restart an insert returned the live RID %s" % rid, "a fresh RID", rid)
        m.recs[rid] = data
    db.restart()
    m.check_all(h, "after more inserts and a restart")


def test_works_at_other_page_sizes(ctx):
    for ps in (1024, 16384, 65536):
        rng = ctx.rng
        db = ctx.new_db(["--page-size", str(ps)], data_dir=ctx.tmpdir())
        h, m = Heap(db), HeapModel()
        for n in (1, 7, 50, ps // 8, ps // 4, ps // 4 + 1, ps - 100, ps, 3 * ps + 5):
            data = rand_bytes(rng, n)
            m.recs[h.insert(data)] = data
        for rid in sorted(m.recs)[::3]:
            data = rand_bytes(rng, rng.choice([2, ps // 5, 2 * ps]))
            expect(h.update(rid, data).ok, "page size %d: update %s" % (ps, rid))
            m.recs[rid] = data
        for rid in sorted(m.recs)[1::4]:
            expect(h.delete(rid).ok, "page size %d: delete %s" % (ps, rid))
            del m.recs[rid]
        m.check_all(h, "page size %d" % ps)
        db.restart(["--page-size", str(ps)])
        m.check_all(h, "page size %d after restart" % ps)
        db.stop()
