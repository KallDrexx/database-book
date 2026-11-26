#!/usr/bin/env python3
"""ByoDB test harness entry point.

  python3 harness/run.py --cmd "<launch command>" --chapter N
  python3 harness/run.py --cmd "<launch command>" --through N
  python3 harness/run.py --cmd "<launch command>" --bench [WORKLOAD[,WORKLOAD...]]    (chapter 28)
"""
import argparse
import importlib.util
import inspect
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from dbtest import bench, report, script  # noqa: E402
from dbtest.assertions import TestFailure  # noqa: E402
from dbtest.cluster import Cluster  # noqa: E402
from dbtest.driver import DB  # noqa: E402
from dbtest import gen  # noqa: E402


class Context:
    """Handed to Python tests as their only argument."""

    def __init__(self, cmd, seed, timeout, base):
        self.cmd, self.seed, self.timeout = cmd, seed, timeout
        self.rng = random.Random(seed)
        self.base = base
        self.dbs, self.clusters, self._n = [], [], 0

    def tmpdir(self, name=None):
        self._n += 1
        d = os.path.join(self.base, name or "dir%d" % self._n)
        os.makedirs(d, exist_ok=True)
        return d

    @property
    def data_dir(self):
        """A fresh, empty data directory for every database a test starts (with a log, a killed database's files are not lost)."""
        self._n += 1
        return self.tmpdir("data%d" % self._n)

    def new_db(self, flags=(), data_dir=None, start=True):
        db = DB(self.cmd, data_dir or self.data_dir, flags, self.timeout)
        self.dbs.append(db)
        if start:
            db.start()
        return db

    def cluster(self, common_flags=()):
        c = Cluster(self.cmd, self.timeout, self.tmpdir("cluster"), common_flags)
        self.clusters.append(c)
        return c

    def all_dbs(self):
        out = list(self.dbs)
        for c in self.clusters:
            out += [n.db for n in c.nodes.values()]
        return out

    def close(self):
        for d in self.all_dbs():
            d.close()
        for c in self.clusters:
            c.close()


def discover(chapter_dir):
    """Return [(name, callable(ctx))]: one per .dbt file and per test_* function."""
    tests = []
    if not chapter_dir.is_dir():
        return tests
    for p in sorted(chapter_dir.glob("*.dbt")):
        tests.append((p.stem, _dbt_test(p)))
    for p in sorted(chapter_dir.glob("test_*.py")):
        spec = importlib.util.spec_from_file_location("%s_%s" % (chapter_dir.name, p.stem), p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for fname, fn in inspect.getmembers(mod, inspect.isfunction):
            if fname.startswith("test_") and fn.__module__ == mod.__name__:
                tests.append(("%s.%s" % (p.stem, fname), fn))
    return tests


def _dbt_test(path):
    def run(ctx):
        flags, steps = script.parse(path.read_text(encoding="utf-8"), path.name)
        db = ctx.new_db(flags)
        script.run_steps(steps, db, path.name)
    return run


def run_chapter(n, args, chapters_dir):
    d = chapters_dir / ("ch%02d" % n)
    tests = discover(d)
    if args.test:
        tests = [t for t in tests if t[0] == args.test or t[0].split(".")[-1] == args.test
                 or t[0].startswith(args.test + ".")]
    if not tests:
        print("chapter %d: no tests" % n)
        return []
    print("== chapter %d (%d tests) ==" % (n, len(tests)))
    results = []
    for name, fn in tests:
        base = tempfile.mkdtemp(prefix="byodb-test-")
        ctx = Context(args.cmd, args.seed, args.timeout, base)
        t0, ok, exc = time.monotonic(), True, None
        try:
            fn(ctx)
        except BaseException as e:  # noqa: BLE001 - report everything
            if isinstance(e, KeyboardInterrupt):
                ctx.close()
                raise
            ok, exc = False, e
        dt = time.monotonic() - t0
        if ok:
            print("  PASS %-40s %.2fs" % (name, dt))
            results.append((name, "pass"))
        else:
            print("  FAIL %-40s %.2fs" % (name, dt))
            print(report.failure_report("ch%02d/%s" % (n, name), exc, ctx.all_dbs(), args.seed,
                                        args.verbose, base, args.keep_data))
            results.append((name, "fail"))
        if args.verbose and ok:
            for db in ctx.all_dbs():
                for c, r in db.transcript:
                    print("    > %s\n%s" % (c, "\n".join("      " + l for l in r.splitlines())))
        ctx.close()
        if not (args.keep_data and not ok):
            shutil.rmtree(base, ignore_errors=True)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--cmd", help="launch command for your database")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--chapter", type=int)
    g.add_argument("--through", type=int)
    g.add_argument("--bench", nargs="?", const="default", metavar="WORKLOAD")
    ap.add_argument("--test", help="run one test by name")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=5.0, help="per-command timeout (s)")
    ap.add_argument("--keep-data", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    bn = ap.add_argument_group("benchmark options (chapter 28; used with --bench)")
    bn.add_argument("--bench-config", action="append", metavar="NAME|NAME=FLAGS",
                    help="a configuration to measure; repeatable (default: %s)" % ",".join(bench.DEFAULT_CONFIGS))
    bn.add_argument("--bench-rows", type=int, help="rows to load (default depends on the workload)")
    bn.add_argument("--bench-ops", type=int, help="measured operations (default depends on the workload)")
    bn.add_argument("--bench-warmup", type=int, help="operations run and not measured before the measured ones")
    bn.add_argument("--bench-dist", choices=("zipf", "uniform"), default="zipf", help="key distribution (default zipf)")
    bn.add_argument("--bench-pipeline", type=int, default=1, metavar="N",
                    help="send N autocommit key-value operations at once (YCSB workloads only; default 1)")
    bn.add_argument("--bench-json", metavar="FILE", help="also write every result as JSON")
    bn.add_argument("--no-regression", action="store_true", help="skip the --through 27 run that --bench starts with")
    bn.add_argument("--no-verify", action="store_true", help="skip the check of the data after each run")
    ap.add_argument("--chapters-dir", default=str(HERE / "chapters"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.bench is not None:
        if not args.cmd:
            ap.error("--cmd is required")
        if args.seed is None:
            args.seed = random.SystemRandom().randrange(1, 2**31)
        for opt in ("bench_rows", "bench_ops"):
            if getattr(args, opt) is not None and getattr(args, opt) < 1:
                ap.error("--%s must be at least 1" % opt.replace("_", "-"))
        if args.bench_warmup is not None and args.bench_warmup < 0 or args.bench_pipeline < 1:
            ap.error("--bench-warmup must be 0 or more and --bench-pipeline at least 1")

        def regression():
            for n in range(1, 28):
                if any(r[1] != "pass" for r in run_chapter(n, args, Path(args.chapters_dir))):
                    return False
            return True
        return bench.run(args, regression)
    if not args.cmd or (args.chapter is None and args.through is None):
        ap.error("--cmd and one of --chapter/--through are required")
    if args.seed is None:
        args.seed = random.SystemRandom().randrange(1, 2**31)
    chapters = [args.chapter] if args.chapter is not None else list(range(1, args.through + 1))
    results = []
    for n in chapters:
        results += run_chapter(n, args, Path(args.chapters_dir))
    if not results:
        print("no tests found")
        return 0
    print("\n" + report.summary(results, args.seed))
    return 0 if all(r[1] == "pass" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
