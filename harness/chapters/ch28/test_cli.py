"""Chapter 28, Project P.1 and P.7 to P.9: `run.py --bench` as a command line: the report, the exit codes, the JSON file and the
regression that runs first. The benchmark never fails on performance; it fails only when it cannot run."""
import json
import os
import subprocess
import sys

from dbtest.heapmodel import expect

RUN = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "run.py")
SMALL = ["--bench-rows", "250", "--bench-ops", "40", "--bench-warmup", "10", "--no-regression"]


def bench(ctx, args, cmd=None, timeout=240):
    p = subprocess.run([sys.executable, RUN, "--cmd", cmd or ctx.cmd, "--seed", "5"] + args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def test_a_report_names_every_workload_and_configuration(ctx):
    path = os.path.join(ctx.tmpdir(), "r.json")
    code, out = bench(ctx, ["--bench", "ycsb-c,oltp", "--bench-config", "baseline", "--bench-config", "tiny=--pool-size 16 --page-size 1024",
                            "--bench-json", path] + SMALL)
    expect(code == 0, "exit code of a benchmark that completed (even with a very small pool)", 0, "%d\n%s" % (code, out))
    for want in ("== ycsb-c:", "== oltp:", "baseline", "tiny", "ops/s", "p99", "reads/op", "best throughput:", "bench: 4 runs, 0 incomplete (seed 5)"):
        expect(want in out, "the report contains %r" % want, want, out)
    expect("== report" not in out and "== ycsb-a" not in out, "only the named workloads run", "no report, no ycsb-a", out)
    data = json.load(open(path))
    expect(data["seed"] == 5 and len(data["runs"]) == 4, "JSON file", "seed 5 and 4 runs", (data["seed"], len(data["runs"])))
    for r in data["runs"]:
        for k in ("workload", "config", "flags", "rows", "ops", "seconds", "throughput", "p50", "p95", "p99", "max", "errors",
                  "counters", "per_op", "status"):
            expect(k in r, "a run in the JSON file has %r" % k, k, sorted(r))
        expect(r["status"] == "ok" and r["ops"] == 40 and r["rows"] == 250, "a run's parameters", "ok, 40 ops, 250 rows", r)
    tiny = [r for r in data["runs"] if r["config"] == "tiny"][0]
    expect(tiny["flags"] == ["--pool-size", "16", "--page-size", "1024"], "flags of a NAME=FLAGS configuration", "split on spaces", tiny["flags"])


def test_the_bare_option_runs_every_workload(ctx):
    code, out = bench(ctx, ["--bench", "--bench-config", "baseline", "--bench-rows", "200", "--bench-ops", "20", "--bench-warmup", "5",
                            "--no-regression"])
    expect(code == 0, "exit code of `--bench` alone", 0, "%d\n%s" % (code, out))
    for w in ("ycsb-a", "ycsb-b", "ycsb-c", "ycsb-e", "oltp", "report"):
        expect("== %s:" % w in out, "workload %s is in the report" % w, w, out)


def test_bad_options_are_refused_before_anything_runs(ctx):
    for args in (["--bench", "nosuch"], ["--bench", "ycsb-a", "--bench-config", "nosuch"], ["--bench", "ycsb-a", "--bench-config", "a=",
                 "--bench-config", "a="], ["--bench", "ycsb-a", "--bench-ops", "0"], ["--bench", "ycsb-a", "--bench-pipeline", "0"]):
        code, out = bench(ctx, args + ["--no-regression"])
        expect(code == 2 and "== ycsb" not in out, "exit code and output for %s" % " ".join(args), "2 and no report", "%d\n%s" % (code, out))


def test_a_run_that_cannot_complete_is_reported_and_exits_2(ctx):
    code, out = bench(ctx, ["--bench", "ycsb-c", "--bench-config", "baseline"] + SMALL, cmd="%s -c 'import sys; sys.exit(3)'" % sys.executable)
    expect(code == 2, "exit code when the database cannot start", 2, "%d\n%s" % (code, out))
    expect("FAILED" in out and "1 incomplete" in out, "the report says which run failed", "FAILED ... 1 incomplete", out)


def test_the_regression_runs_first_and_gates_the_benchmark(ctx):
    code, out = bench(ctx, ["--bench", "ycsb-c", "--bench-config", "baseline"], cmd="%s -c 'import sys; sys.exit(3)'" % sys.executable)
    expect(code == 1, "exit code when the regression fails", 1, "%d\n%s" % (code, out))
    expect("regression" in out and "no benchmark was run" in out and "== ycsb-c" not in out, "no benchmark after a failed regression",
           "a message and no report", out)
