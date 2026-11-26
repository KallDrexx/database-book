"""Chapter 28, Project P.2 to P.6: the workloads and the measurements, run through dbtest.bench with small sizes.

Every workload must run to the end on the database with no error answer and leave data equal to its model (P.3). The numbers of a
run must follow from each other (P.5), a run must be repeatable from its seed (P.2), every named configuration must start and run
(P.4), and the counters a report reads must respond to the configuration the way chapter 28's Performance section says."""
import random

from dbtest import bench
from dbtest.heapmodel import expect
from dbtest.lockmodel import ok

SMALL = {"ycsb-a": (300, 80, 20), "ycsb-b": (300, 80, 20), "ycsb-c": (300, 80, 20), "ycsb-e": (300, 40, 10),
         "oltp": (150, 40, 10), "report": (1500, 3, 1)}


def run(ctx, name, flags=(), cname="t", rows=None, ops=None, warm=None, dist="zipf", seed=None, pipeline=1, base=None):
    wl = bench.WORKLOADS[name]
    r0, o0, w0 = SMALL[name]
    tdbs = []
    try:
        res = bench.run_one(ctx.cmd, wl, rows or r0, ops or o0, w0 if warm is None else warm, dist,
                            ctx.seed if seed is None else seed, cname, list(flags), ctx.timeout,
                            base or ctx.tmpdir(), pipeline=pipeline, tdbs=tdbs)
    finally:
        for d in tdbs:
            d.close()
    return res


def good(res):
    expect(res["status"] == "ok", "run of %s under %s" % (res["workload"], res["config"]), "status ok",
           "%s: %s" % (res["status"], res["message"]))
    expect(res["errors"] == 0, "error answers during %s" % res["workload"], 0, res["errors"])
    return res


def test_every_workload_runs_and_matches_its_model(ctx):
    for name in bench.DEFAULT_WORKLOADS:
        good(run(ctx, name))


def test_the_numbers_of_a_run_follow_from_each_other(ctx):
    res = good(run(ctx, "ycsb-a", ops=100))
    expect(res["ops"] == 100, "operations measured", 100, res["ops"])
    expect(sum(res["kinds"].values()) == 100, "operation kinds add up", 100, res["kinds"])
    expect(0 <= res["p50"] <= res["p95"] <= res["p99"] <= res["max"], "percentiles ascend",
           "p50 <= p95 <= p99 <= max", (res["p50"], res["p95"], res["p99"], res["max"]))
    expect(abs(res["throughput"] * res["seconds"] - 100) < 1e-6 * 100, "throughput x seconds", 100, res["throughput"] * res["seconds"])
    c, p = res["counters"], res["per_op"]
    for k in ("disk_reads", "disk_writes", "flushes"):
        expect(c[k] is not None, "counter %s present in .stats" % k, "an integer", None)
        expect(abs(p[k] - c[k] / 100) < 1e-9, "%s per operation" % k, c[k] / 100, p[k])
    expect(abs(p["hit_ratio"] - c["pool_hits"] / (c["pool_hits"] + c["pool_misses"])) < 1e-9, "hit ratio", "hits / (hits + misses)", p["hit_ratio"])
    expect(0 < res["pages"], "pages reported", "> 0", res["pages"])


def test_percentiles_are_nearest_rank(ctx):
    xs = list(range(1, 101))
    for p, want in ((50, 50), (95, 95), (99, 99), (100, 100), (1, 1)):
        expect(bench.percentile(xs, p) == want, "p%d of 1..100" % p, want, bench.percentile(xs, p))
    expect(bench.percentile([7], 99) == 7, "p99 of one value", 7, bench.percentile([7], 99))
    expect(bench.percentile([1, 2, 3, 4], 50) == 2, "p50 of four values", 2, bench.percentile([1, 2, 3, 4], 50))
    expect(bench.percentile([1, 2, 3, 4], 51) == 3, "p51 of four values", 3, bench.percentile([1, 2, 3, 4], 51))


def test_a_seed_repeats_a_run_and_another_seed_changes_it(ctx):
    for name in ("ycsb-a", "ycsb-e", "oltp"):
        wl = bench.WORKLOADS[name]
        rows, n, _ = SMALL[name]
        a = [o.lines() for o in wl.ops(random.Random(5), n, rows, "zipf")]
        b = [o.lines() for o in wl.ops(random.Random(5), n, rows, "zipf")]
        c = [o.lines() for o in wl.ops(random.Random(6), n, rows, "zipf")]
        expect(a == b, "%s: the same seed gives the same operations" % name, "equal", "different")
        expect(a != c, "%s: another seed gives other operations" % name, "different", "equal")
    # the database ends in the same state twice (the model check inside run_one would catch a difference from the model)
    dumps = []
    for _ in range(2):
        db = ctx.new_db()
        ok(db, "CREATE TABLE usertable (ycsb_key INTEGER PRIMARY KEY, field0 TEXT, field1 TEXT, counter INTEGER)")
        wl = bench.WORKLOADS["ycsb-a"]
        for stmt in wl.load(100)[1:]:
            ok(db, stmt, "OK*")
        for op in wl.ops(random.Random(ctx.seed), 60, 100, "uniform"):
            ok(db, op.stmts[0], "OK*")
        dumps.append(ok(db, "SELECT ycsb_key, field0, counter FROM usertable ORDER BY ycsb_key", "OK 100 rows").rows)
    expect(dumps[0] == dumps[1], "final data of two runs from one seed", "equal", "different")


def test_distributions(ctx):
    rows = 500
    for dist in ("zipf", "uniform"):
        kc = bench.KeyChooser(rows, dist, random.Random(ctx.seed))
        picks = [kc.pick() for _ in range(5000)]
        expect(all(0 <= k < rows for k in picks), "%s keys inside 0..rows-1" % dist, "all", "some outside")
        top = max(picks.count(k) for k in set(picks))
        if dist == "zipf":
            expect(top >= 5000 * 0.05, "the hottest zipfian key gets a large share", ">= 5%", "%.1f%%" % (100.0 * top / 5000))
            hot = [k for k in set(picks) if picks.count(k) >= 5000 * 0.01]
            expect(max(hot) - min(hot) > rows // 4, "hot keys are scattered", "spread over the key space", sorted(hot))
        else:
            expect(top <= 5000 * 0.03, "no uniform key is hot", "<= 3%", "%.1f%%" % (100.0 * top / 5000))


def test_every_named_configuration_runs(ctx):
    for cname, flags in bench.CONFIGS.items():
        good(run(ctx, "ycsb-a", flags, cname, rows=200, ops=40, warm=10))
    good(run(ctx, "oltp", bench.CONFIGS["mvcc"], "mvcc"))
    good(run(ctx, "report", bench.CONFIGS["work-mem-small"], "work-mem-small"))


def test_a_pipelined_run_is_correct_and_group_commit_saves_flushes(ctx):
    plain = good(run(ctx, "ycsb-a", ["--fsync", "on"], "plain", ops=96, warm=0, pipeline=16))
    grp = good(run(ctx, "ycsb-a", ["--fsync", "on", "--group-commit-us", "2000"], "group", ops=96, warm=0, pipeline=16))
    w = plain["kinds"]["update"]
    expect(plain["counters"]["flushes"] >= w, "without group commit every autocommit write flushes", ">= %d" % w, plain["counters"]["flushes"])
    expect(grp["counters"]["flushes"] < grp["kinds"]["update"], "group commit: fewer flushes than commits",
           "< %d" % grp["kinds"]["update"], grp["counters"]["flushes"])


def test_flushes_follow_the_writes(ctx):
    res = good(run(ctx, "ycsb-a", ops=100, warm=0))
    w = res["kinds"]["update"]
    expect(res["counters"]["flushes"] >= w, "one-at-a-time autocommit writes", ">= %d flushes" % w, res["counters"]["flushes"])
    res = good(run(ctx, "ycsb-c", ops=100, warm=0))
    expect(res["counters"]["flushes"] == 0 and res["counters"]["disk_writes"] == 0, "a read-only workload flushes and writes nothing",
           "0 and 0", (res["counters"]["flushes"], res["counters"]["disk_writes"]))
    res = good(run(ctx, "oltp", ops=60, warm=0))
    writers = res["kinds"].get("new-order", 0) + res["kinds"].get("payment", 0)
    expect(res["counters"]["flushes"] >= writers, "every writing transaction flushes the log at COMMIT", ">= %d" % writers, res["counters"]["flushes"])


def test_the_pool_decides_the_reads(ctx):
    """Performance 3: a pool larger than the file reads each page at most once ever; a pool far smaller than the working set misses."""
    big = good(run(ctx, "ycsb-c", ["--pool-size", "2048"], "big", rows=1500, ops=200, warm=100, dist="uniform"))
    small = good(run(ctx, "ycsb-c", ["--pool-size", "16"], "small", rows=1500, ops=200, warm=100, dist="uniform"))
    expect(big["counters"]["disk_reads"] <= big["pages"], "reads with a pool larger than the file", "<= %d (pages)" % big["pages"], big["counters"]["disk_reads"])
    expect(small["counters"]["disk_reads"] > big["counters"]["disk_reads"] + 20, "reads with 16 frames", "far above the large pool's",
           (small["counters"]["disk_reads"], big["counters"]["disk_reads"]))
    expect(small["per_op"]["hit_ratio"] < big["per_op"]["hit_ratio"], "hit ratio with 16 frames", "below the large pool's",
           (small["per_op"]["hit_ratio"], big["per_op"]["hit_ratio"]))
    expect(small["counters"]["evictions"] > 0 and big["counters"]["evictions"] == 0, "evictions", "only with the small pool",
           (small["counters"]["evictions"], big["counters"]["evictions"]))


def test_sorting_spills_under_a_small_work_mem(ctx):
    """Performance 4: the report workload's sort writes temp pages only when it does not fit in work-mem."""
    small = good(run(ctx, "report", ["--work-mem", "4"], "wm4", rows=6000, ops=3, warm=0))
    large = good(run(ctx, "report", ["--work-mem", "256"], "wm256", rows=6000, ops=3, warm=0))
    expect(small["counters"]["temp_pages_written"] > 0, "temp pages with --work-mem 4", "> 0", small["counters"]["temp_pages_written"])
    expect(large["counters"]["temp_pages_written"] == 0, "temp pages with --work-mem 256", 0, large["counters"]["temp_pages_written"])


def test_verification_catches_data_that_differs_from_the_model(ctx):
    """P.4 step 8: the end-of-run check compares the data with the model, so a lost or doubled write is reported."""
    wl = bench.WORKLOADS["ycsb-a"]
    db = ctx.new_db()
    for stmt in wl.load(50):
        ok(db, stmt, "OK*")
    model = wl.model(50)
    expect(wl.verify(db, model) is None, "verification of untouched data", "no difference", wl.verify(db, model))
    model[7][2] = 1
    expect(wl.verify(db, model) is not None, "verification when the model has one more update", "a difference", None)
    del model[7]
    expect(wl.verify(db, model) is not None, "verification when the database has a row the model lacks", "a difference", None)


def test_the_report_marks_missing_counters_and_incomplete_runs(ctx):
    """P.5: a counter the database does not print is `-`; a run with wrong data is marked; the summary line needs two runs."""
    def fake(cname, status, reads, tput):
        per = {"disk_reads": reads, "disk_writes": None, "flushes": None, "temp_pages_written": None, "hit_ratio": None}
        return {"workload": "ycsb-c", "config": cname, "rows": 10, "ops": 10, "warmup": 0, "dist": "zipf", "pipeline": 1, "seed": 1,
                "status": status, "message": "row 3 differs" if status != "ok" else "", "throughput": tput, "p50": 1.0,
                "p95": 2.0, "p99": 3.0, "max": 4.0, "errors": 0, "per_op": per}
    text = bench.format_table("ycsb-c", [fake("a", "ok", 0.5, 100.0), fake("b", "ok", None, 300.0), fake("c", "wrong", 0.1, 900.0)])
    lines = {l.split()[0]: l for l in text.splitlines() if l.split() and l.split()[0] in ("a", "b", "c")}
    expect(lines["b"].split("|")[1].split()[0] == "-", "reads/op of a run whose database printed no disk_reads", "-", lines["b"])
    expect("<- WRONG" in lines["c"], "a run with wrong data is marked", "<- WRONG", lines["c"])
    expect("best throughput: b (3.00x a); fewest reads per op: a" in text, "the summary line uses completed runs only",
           "best throughput: b (3.00x a); fewest reads per op: a", text)
    one = bench.format_table("ycsb-c", [fake("a", "ok", 0.5, 100.0)])
    expect("best throughput" not in one, "no summary line with one configuration", "absent", one)
