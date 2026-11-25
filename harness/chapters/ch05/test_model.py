"""Chapter 5: seeded random workloads against a dictionary model (AGENTS.md section 3, chapter 5)."""
from dbtest.heapmodel import Heap, HeapModel, expect, rand_bytes, trunc


def _size(rng, ps):
    roll = rng.random()
    if roll < 0.80:
        return rng.choice([1, 2, 5, 9, 20, 40, 80, 150, 300])
    if roll < 0.95:
        return rng.randint(1, ps // 4)
    if roll < 0.99:
        return rng.randint(ps // 4 + 1, 2 * ps)
    return rng.randint(2 * ps, 6 * ps)


def _run(ctx, ps, ops, restart_every):
    rng = ctx.rng
    flags = ["--page-size", str(ps)]
    db = ctx.new_db(flags)
    h, m = Heap(db), HeapModel()
    for step in range(1, ops + 1):
        roll = rng.random()
        where = "step %d" % step
        if roll < 0.40 or not m.recs:
            data = rand_bytes(rng, _size(rng, ps))
            rid = h.insert(data)
            expect(rid not in m.recs, where + ": insert returned the live RID " + rid, "a fresh RID", rid)
            m.recs[rid] = data
        elif roll < 0.60:
            rid = m.pick(rng)
            data = rand_bytes(rng, _size(rng, ps))
            r = h.update(rid, data)
            expect(r.status == "OK", where + ": update %s to %d bytes" % (rid, len(data)), "OK", r.text())
            m.recs[rid] = data
        elif roll < 0.78:
            rid = m.pick(rng)
            expect(h.delete(rid).status == "OK", where + ": delete " + rid)
            del m.recs[rid]
            if rng.random() < 0.3:
                r = h.get(rid)
                expect(r.kind == "ERR" and r.category == "name", where + ": get of a deleted record", "ERR name", r.status)
        else:
            rid = m.pick(rng)
            got = h.read(rid)
            expect(got == m.recs[rid], where + ": get " + rid, trunc(m.recs[rid].hex()), trunc(got.hex()))
        if step % restart_every == 0:
            m.check_scan(h, where + " (before a restart)")
            db.restart(flags)
        elif step % 500 == 0:
            m.check_scan(h, where)
    m.check_all(h, "end of workload")
    db.restart(flags)
    m.check_all(h, "after the final restart")


def test_random_workload_4096(ctx):
    _run(ctx, 4096, 10000, 2500)


def test_random_workload_1024(ctx):
    _run(ctx, 1024, 3000, 1000)
