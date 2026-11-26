"""Chapter 28: benchmark mode (`run.py --bench`). Workloads, configurations, measurement and the report.

A benchmark never fails on performance. It reports. It fails (exit code 2) only when a run cannot be completed: the database
dies, times out, answers an unexpected error, or ends with data that differs from the workload's model. Everything a run reads
from the database is the line protocol: SQL statements, and `.stats`; nothing here knows the reader's language.
"""
import bisect
import itertools
import json
import math
import os
import random
import shutil
import tempfile
import time

from .driver import DB, DBError

LOAD_TIMEOUT = 300.0
OP_TIMEOUT_FLOOR = 30.0

# The counters a report reads from `.stats` (Appendix D). A key the database does not print is reported as "-".
COUNTER_KEYS = ("disk_reads", "disk_writes", "pool_hits", "pool_misses", "evictions", "dirty_writes",
                "temp_pages_written", "flushes", "lock_waits", "deadlocks")

# Named configurations: extra launch flags on top of the defaults. `--bench-config NAME=FLAGS` defines one on the spot.
CONFIGS = {
    "baseline": [],
    "pool-small": ["--pool-size", "32"],
    "pool-large": ["--pool-size", "2048"],
    "clock": ["--eviction", "clock"],
    "lru": ["--eviction", "lru"],
    "page-small": ["--page-size", "2048"],
    "page-large": ["--page-size", "8192"],
    "work-mem-small": ["--work-mem", "8"],
    "work-mem-large": ["--work-mem", "256"],
    "fsync-on": ["--fsync", "on"],
    "group-commit": ["--fsync", "on", "--group-commit-us", "2000"],
    "mvcc": ["--concurrency", "mvcc"],
}
DEFAULT_CONFIGS = ["baseline", "pool-small", "pool-large", "lru", "page-large"]


# ---------------------------------------------------------------- key distributions

class KeyChooser:
    """Picks keys 0..n-1. `zipf`: weight of rank r is 1/(r+1)**0.99, ranks scattered over the key space by a fixed
    multiplier, so the hot keys are not neighbours. `uniform`: every key equally likely."""

    def __init__(self, n, dist, rng):
        self.n, self.rng, self.dist = n, rng, dist
        self.cdf = None
        if dist == "zipf":
            acc = list(itertools.accumulate(1.0 / (r + 1) ** 0.99 for r in range(n)))
            self.cdf = [a / acc[-1] for a in acc]
            step = 7919
            while math.gcd(step, n) != 1:
                step += 2
            self.step = step

    def pick(self):
        if self.cdf is None:
            return self.rng.randrange(self.n)
        rank = min(bisect.bisect_left(self.cdf, self.rng.random()), self.n - 1)
        return (rank * self.step) % self.n


# ---------------------------------------------------------------- operations

class Op:
    """One benchmark operation: statements sent in order, from one session. `txn` wraps them in BEGIN ... COMMIT.
    `apply` updates the workload's model after the operation ran."""

    def __init__(self, kind, stmts, txn=False):
        self.kind, self.stmts, self.txn = kind, stmts, txn

    def lines(self):
        return (["BEGIN"] + self.stmts + ["COMMIT"]) if self.txn else list(self.stmts)


def _text(seed, width=40):
    """A deterministic TEXT value of exactly `width` characters, a function of the integer `seed`."""
    s = ("%x" % (seed * 2654435761 % 2**40)).rjust(10, "0")
    return (s * (width // len(s) + 1))[:width]


def _batches(rows, size):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


def _insert_stmt(table, tuples):
    return "INSERT INTO %s VALUES %s" % (table, ", ".join(tuples))


# ---------------------------------------------------------------- YCSB-style key-value workloads

class Ycsb:
    family = "ycsb"
    TABLE = "usertable"
    DDL = ["CREATE TABLE usertable (ycsb_key INTEGER PRIMARY KEY, field0 TEXT, field1 TEXT, counter INTEGER)"]
    mixes = {"ycsb-a": (50, 50, 0, 0), "ycsb-b": (95, 5, 0, 0), "ycsb-c": (100, 0, 0, 0), "ycsb-e": (0, 0, 95, 5)}
    defaults = {"rows": 5000, "ops": 1000, "warmup": 200}
    scan_defaults = {"rows": 5000, "ops": 200, "warmup": 40}
    description = {"ycsb-a": "50% point reads, 50% point updates",
                   "ycsb-b": "95% point reads, 5% point updates",
                   "ycsb-c": "100% point reads",
                   "ycsb-e": "95% short range scans (1 to 20 rows), 5% inserts"}

    def __init__(self, name):
        self.name = name
        if name == "ycsb-e":
            self.defaults = self.scan_defaults

    def load(self, rows):
        out = list(self.DDL)
        tuples = ["(%d, '%s', '%s', 0)" % (k, _text(k), _text(k + 7)) for k in range(rows)]
        out += [_insert_stmt(self.TABLE, b) for b in _batches(tuples, 500)]
        return out

    def ops(self, rng, n, rows, dist):
        read_p, upd_p, scan_p, ins_p = self.mixes[self.name]
        keys = KeyChooser(rows, dist, rng)
        out, nxt = [], rows
        for i in range(n):
            x = rng.random() * 100
            if x < read_p:
                k = keys.pick()
                out.append(Op("read", ["SELECT ycsb_key, field0, field1, counter FROM usertable WHERE ycsb_key = %d" % k]))
                out[-1].key = k
            elif x < read_p + upd_p:
                k = keys.pick()
                v = _text(i + 1000003)
                out.append(Op("update", ["UPDATE usertable SET field0 = '%s', counter = counter + 1 WHERE ycsb_key = %d" % (v, k)]))
                out[-1].key, out[-1].value = k, v
            elif x < read_p + upd_p + scan_p:
                k, m = keys.pick(), rng.randint(1, 20)
                out.append(Op("scan", ["SELECT ycsb_key, counter FROM usertable WHERE ycsb_key >= %d ORDER BY ycsb_key LIMIT %d" % (k, m)]))
                out[-1].key, out[-1].limit = k, m
            else:
                k = nxt
                nxt += 1
                out.append(Op("insert", ["INSERT INTO usertable VALUES (%d, '%s', '%s', 0)" % (k, _text(k), _text(k + 7))]))
                out[-1].key = k
        return out

    def model(self, rows):
        return {k: [_text(k), _text(k + 7), 0] for k in range(rows)}

    def apply(self, model, op):
        if op.kind == "update":
            m = model[op.key]
            m[0], m[2] = op.value, m[2] + 1
        elif op.kind == "insert":
            model[op.key] = [_text(op.key), _text(op.key + 7), 0]

    def verify(self, db, model):
        r = db.send("SELECT ycsb_key, field0, field1, counter FROM usertable ORDER BY ycsb_key", timeout=LOAD_TIMEOUT)
        if not r.ok:
            return "final SELECT answered %s" % r.status
        got = [tuple(c) for c in r.cells()]
        want = [(str(k), v[0], v[1], str(v[2])) for k, v in sorted(model.items())]
        if got != want:
            for i, (g, w) in enumerate(zip(got, want)):
                if g != w:
                    return "row %d: database has %r, the model has %r" % (i, g, w)
            return "database has %d rows, the model has %d" % (len(got), len(want))
        return None


# ---------------------------------------------------------------- TPC-C-lite

class Oltp:
    name = family = "oltp"
    DISTRICTS = 10
    defaults = {"rows": 2000, "ops": 300, "warmup": 60}
    description = {"oltp": "TPC-C-lite: 45% new-order, 43% payment, 12% order-status, in transactions"}
    DDL = [
        "CREATE TABLE district (d_id INTEGER PRIMARY KEY, next_o_id INTEGER NOT NULL, ytd INTEGER NOT NULL)",
        "CREATE TABLE customer (c_id INTEGER PRIMARY KEY, c_d_id INTEGER NOT NULL, name TEXT, balance INTEGER NOT NULL)",
        "CREATE TABLE orders (o_id INTEGER PRIMARY KEY, o_d_id INTEGER NOT NULL, o_c_id INTEGER NOT NULL, lines INTEGER NOT NULL)",
        "CREATE INDEX orders_by_customer ON orders (o_c_id)",
        "CREATE TABLE order_line (ol_id INTEGER PRIMARY KEY, ol_o_id INTEGER NOT NULL, item INTEGER NOT NULL, qty INTEGER NOT NULL, amount INTEGER NOT NULL)",
        "CREATE INDEX order_line_by_order ON order_line (ol_o_id)",
        "CREATE TABLE history (h_id INTEGER PRIMARY KEY, h_c_id INTEGER NOT NULL, amount INTEGER NOT NULL)",
    ]
    INIT_LINES = 3

    def __init__(self, name="oltp"):
        pass

    def load(self, rows):
        out = list(self.DDL)
        out.append(_insert_stmt("district", ["(%d, %d, 0)" % (d, rows) for d in range(self.DISTRICTS)]))
        cust = ["(%d, %d, '%s', 1000)" % (c, c % self.DISTRICTS, _text(c, 16)) for c in range(rows)]
        out += [_insert_stmt("customer", b) for b in _batches(cust, 500)]
        orders = ["(%d, %d, %d, %d)" % (o, o % self.DISTRICTS, o, self.INIT_LINES) for o in range(rows)]
        out += [_insert_stmt("orders", b) for b in _batches(orders, 500)]
        lines = ["(%d, %d, %d, 1, 10)" % (o * self.INIT_LINES + j, o, (o + j) % 100) for o in range(rows) for j in range(self.INIT_LINES)]
        out += [_insert_stmt("order_line", b) for b in _batches(lines, 500)]
        return out

    def ops(self, rng, n, rows, dist):
        cust = KeyChooser(rows, dist, rng)
        out = []
        next_o, next_ol, next_h = rows, rows * self.INIT_LINES, 0
        for _ in range(n):
            x = rng.random() * 100
            c = cust.pick()
            d = c % self.DISTRICTS
            if x < 45:
                m = rng.randint(3, 8)
                items = [(rng.randrange(100), rng.randint(1, 5), rng.randint(1, 50)) for _ in range(m)]
                stmts = ["SELECT next_o_id FROM district WHERE d_id = %d" % d,
                         "UPDATE district SET next_o_id = next_o_id + 1 WHERE d_id = %d" % d,
                         "INSERT INTO orders VALUES (%d, %d, %d, %d)" % (next_o, d, c, m),
                         _insert_stmt("order_line", ["(%d, %d, %d, %d, %d)" % (next_ol + j, next_o, it, q, a)
                                                     for j, (it, q, a) in enumerate(items)])]
                op = Op("new-order", stmts, txn=True)
                op.d, op.c, op.o, op.items, op.ol = d, c, next_o, items, next_ol
                next_o, next_ol = next_o + 1, next_ol + m
            elif x < 88:
                a = rng.randint(1, 100)
                stmts = ["UPDATE customer SET balance = balance - %d WHERE c_id = %d" % (a, c),
                         "UPDATE district SET ytd = ytd + %d WHERE d_id = %d" % (a, d),
                         "INSERT INTO history VALUES (%d, %d, %d)" % (next_h, c, a)]
                op = Op("payment", stmts, txn=True)
                op.d, op.c, op.amount = d, c, a
                next_h += 1
            else:
                stmts = ["SELECT balance FROM customer WHERE c_id = %d" % c,
                         "SELECT o.o_id, l.item, l.qty FROM orders o JOIN order_line l ON l.ol_o_id = o.o_id WHERE o.o_c_id = %d" % c]
                op = Op("order-status", stmts, txn=True)
                op.c = c
            out.append(op)
        return out

    def model(self, rows):
        return {"rows": rows, "orders": rows, "lines": rows * self.INIT_LINES, "history": 0, "paid": 0,
                "next": [rows] * self.DISTRICTS, "ytd": 0}

    def apply(self, m, op):
        if op.kind == "new-order":
            m["orders"] += 1
            m["lines"] += len(op.items)
            m["next"][op.d] += 1
        elif op.kind == "payment":
            m["history"] += 1
            m["paid"] += op.amount

    def verify(self, db, m):
        def one(sql):
            r = db.send(sql, timeout=LOAD_TIMEOUT)
            if not r.ok or not r.rows:
                return None
            return r.cells()[0][0]
        checks = [("SELECT COUNT(*) FROM orders", m["orders"]), ("SELECT COUNT(*) FROM order_line", m["lines"]),
                  ("SELECT COUNT(*) FROM history", m["history"]), ("SELECT SUM(next_o_id) FROM district", sum(m["next"])),
                  ("SELECT SUM(ytd) FROM district", m["paid"]),
                  ("SELECT SUM(balance) FROM customer", m["rows"] * 1000 - m["paid"])]
        for sql, want in checks:
            got = one(sql)
            if got is None or int(got) != want:
                return "%s answered %s, expected %d" % (sql, got, want)
        return None


# ---------------------------------------------------------------- reporting queries

class Report:
    name = family = "report"
    DIMS = 100
    REGIONS = 8
    defaults = {"rows": 20000, "ops": 12, "warmup": 2}
    description = {"report": "analytic queries: join + GROUP BY, GROUP BY + ORDER BY + LIMIT, a sort of a range"}
    DDL = [
        "CREATE TABLE dim (dim_id INTEGER PRIMARY KEY, region INTEGER NOT NULL, label TEXT)",
        "CREATE TABLE facts (id INTEGER PRIMARY KEY, dim_id INTEGER NOT NULL, amount INTEGER NOT NULL, note TEXT)",
    ]
    QUERIES = [
        "SELECT d.region, COUNT(*), SUM(f.amount) FROM facts f JOIN dim d ON f.dim_id = d.dim_id GROUP BY d.region ORDER BY d.region",
        "SELECT dim_id, AVG(amount) FROM facts GROUP BY dim_id ORDER BY dim_id LIMIT 10",
        "SELECT id, amount FROM facts WHERE id < 3000 ORDER BY amount, id",
    ]

    def __init__(self, name="report"):
        pass

    def amount(self, i):
        return (i * 7919) % 1000

    def load(self, rows):
        out = list(self.DDL)
        out.append(_insert_stmt("dim", ["(%d, %d, '%s')" % (d, d % self.REGIONS, _text(d, 12)) for d in range(self.DIMS)]))
        facts = ["(%d, %d, %d, '%s')" % (i, i % self.DIMS, self.amount(i), _text(i, 24)) for i in range(rows)]
        out += [_insert_stmt("facts", b) for b in _batches(facts, 500)]
        return out

    def ops(self, rng, n, rows, dist):
        return [Op("query%d" % (i % 3 + 1), [self.QUERIES[i % 3]]) for i in range(n)]

    def model(self, rows):
        return {"rows": rows}

    def apply(self, model, op):
        pass

    def verify(self, db, model):
        r = db.send("SELECT COUNT(*), SUM(amount) FROM facts", timeout=LOAD_TIMEOUT)
        want = [str(model["rows"]), str(sum(self.amount(i) for i in range(model["rows"])))]
        if not r.ok or r.cells()[0] != want:
            return "COUNT(*), SUM(amount) answered %s, expected %s" % (r.text(), want)
        return None


WORKLOADS = {n: Ycsb(n) for n in Ycsb.mixes}
WORKLOADS["oltp"] = Oltp()
WORKLOADS["report"] = Report()
DEFAULT_WORKLOADS = ["ycsb-a", "ycsb-b", "ycsb-c", "ycsb-e", "oltp", "report"]


def describe(name):
    w = WORKLOADS[name]
    return w.description[name]


# ---------------------------------------------------------------- parsing of options

def parse_workloads(text):
    if text in ("default", "all"):
        return list(DEFAULT_WORKLOADS)
    names = [t for t in text.split(",") if t]
    bad = [n for n in names if n not in WORKLOADS]
    if bad or not names:
        raise ValueError("unknown workload %s (known: %s, all)" % (", ".join(bad) or repr(text), ", ".join(DEFAULT_WORKLOADS)))
    return names


def parse_configs(items):
    """items: names or NAME=FLAGS strings. Returns [(name, flags)]."""
    import shlex
    out = []
    for it in items or DEFAULT_CONFIGS:
        name, eq, rest = it.partition("=")
        if eq:
            if not name:
                raise ValueError("a configuration needs a name before '=': %r" % it)
            out.append((name, shlex.split(rest)))
        elif name in CONFIGS:
            out.append((name, list(CONFIGS[name])))
        else:
            raise ValueError("unknown configuration %r (known: %s; or NAME=FLAGS)" % (name, ", ".join(CONFIGS)))
    names = [n for n, _ in out]
    if len(set(names)) != len(names):
        raise ValueError("configuration names must be distinct")
    return out


# ---------------------------------------------------------------- measuring

def percentile(sorted_values, p):
    """Nearest rank: the smallest value with at least p percent of the values at or below it."""
    if not sorted_values:
        return 0.0
    k = max(1, math.ceil(p / 100.0 * len(sorted_values)))
    return sorted_values[k - 1]


def flag_value(flags, name, default):
    return flags[flags.index(name) + 1] if name in flags else default


_TEMPLATES = {}


def _template(cmd, wl, rows, flags, timeout, base, loader_db):
    """The loaded database for (workload, rows, page size, concurrency), built once and copied for every run."""
    key = (base, wl.family, rows, flag_value(flags, "--page-size", "4096"), flag_value(flags, "--concurrency", "locking"))
    if key not in _TEMPLATES:
        d = os.path.join(base, "template%d" % len(_TEMPLATES))
        os.makedirs(d)
        fl = [f for f in ("--page-size", flag_value(flags, "--page-size", "4096"), "--concurrency",
                          flag_value(flags, "--concurrency", "locking"))]
        db = DB(cmd, d, fl, timeout)
        loader_db.append(db)
        db.start()
        for stmt in wl.load(rows):
            r = db.send(stmt, timeout=LOAD_TIMEOUT)
            if not r.ok:
                raise DBError("load statement failed: %s -> %s" % (stmt[:80], r.status))
        db.send(".pool flush", timeout=LOAD_TIMEOUT)
        db.stop()
        _TEMPLATES[key] = d
    return _TEMPLATES[key]


def _run_op(db, op, timeout):
    errs = 0
    if op.txn:
        for line in op.lines():
            r = db.send(line, timeout=timeout)
            if not r.ok:
                errs += 1
                db.send("ROLLBACK", timeout=timeout)
                break
    else:
        r = db.send(op.stmts[0], timeout=timeout)
        errs += 0 if r.ok else 1
    return errs


def run_one(cmd, wl, rows, nops, warmup, dist, seed, cname, flags, timeout, base, pipeline=1, verify=True, tdbs=None):
    """Run one workload under one configuration. Returns a result dict (never raises for database failures)."""
    res = {"workload": wl.name, "config": cname, "flags": list(flags), "rows": rows, "ops": nops, "warmup": warmup,
           "dist": dist, "seed": seed, "pipeline": pipeline, "status": "ok", "message": "", "seconds": None,
           "throughput": None, "p50": None, "p95": None, "p99": None, "max": None, "mean": None, "errors": 0,
           "counters": {}, "per_op": {}, "kinds": {}, "pages": None}
    op_timeout = max(timeout, OP_TIMEOUT_FLOOR)
    db = None
    try:
        tdir = _template(cmd, wl, rows, flags, timeout, base, tdbs if tdbs is not None else [])
        data = tempfile.mkdtemp(prefix="run", dir=base)
        shutil.rmtree(data)
        shutil.copytree(tdir, data)
        db = DB(cmd, data, flags, timeout)
        db.start()
        rng = random.Random("%s/%s/%d" % (wl.name, dist, seed))
        ops = wl.ops(rng, warmup + nops, rows, dist)
        model = wl.model(rows)

        def execute(batch):
            errs = 0
            t0 = time.perf_counter()
            if len(batch) > 1 and not batch[0].txn:
                rs = db.send_pipelined([o.stmts[0] for o in batch], timeout=op_timeout)
                errs += sum(0 if r.ok else 1 for r in rs)
                dt = time.perf_counter() - t0
                lats = [dt] * len(batch)
            else:
                lats = []
                for o in batch:
                    t1 = time.perf_counter()
                    errs += _run_op(db, o, op_timeout)
                    lats.append(time.perf_counter() - t1)
            return errs, lats

        def drive(span):
            errs, lats = 0, []
            i = 0
            while i < len(span):
                batch = span[i:i + (pipeline if not span[i].txn else 1)]
                e, l = execute(batch)
                errs += e
                lats += l
                for o in batch:
                    wl.apply(model, o)
                i += len(batch)
            return errs, lats

        drive(ops[:warmup])
        db.send(".stats reset", timeout=op_timeout)
        t0 = time.perf_counter()
        errs, lats = drive(ops[warmup:])
        wall = time.perf_counter() - t0
        stats = db.stats()
        pc = db.send(".page count", timeout=op_timeout)
        res["pages"] = int(pc.detail) if pc.ok and pc.detail.isdigit() else None
        counters = {k: stats.get(k) for k in COUNTER_KEYS}
        res.update(seconds=wall, throughput=(nops / wall if wall > 0 else float("inf")), errors=errs, counters=counters)
        ms = sorted(x * 1000.0 for x in lats)
        res.update(p50=percentile(ms, 50), p95=percentile(ms, 95), p99=percentile(ms, 99), max=ms[-1] if ms else 0.0,
                   mean=(sum(ms) / len(ms) if ms else 0.0))
        per = {}
        for k in ("disk_reads", "disk_writes", "flushes", "temp_pages_written"):
            per[k] = (counters[k] / nops) if isinstance(counters.get(k), (int, float)) and nops else None
        h, m = counters.get("pool_hits"), counters.get("pool_misses")
        per["hit_ratio"] = (h / (h + m)) if isinstance(h, (int, float)) and isinstance(m, (int, float)) and h + m else None
        res["per_op"] = per
        kinds = {}
        for o in ops[warmup:]:
            kinds[o.kind] = kinds.get(o.kind, 0) + 1
        res["kinds"] = kinds
        if errs:
            res["status"], res["message"] = "errors", "%d operations answered an error" % errs
        if verify:
            bad = wl.verify(db, model)
            if bad:
                res["status"], res["message"] = "wrong", bad
        db.stop()
    except Exception as e:  # noqa: BLE001 - the run failed, the benchmark goes on
        res["status"], res["message"] = "failed", "%s: %s" % (type(e).__name__, e)
        if db is not None:
            err = db.stderr_text().strip().splitlines()[-3:]
            if err:
                res["message"] += " (stderr: %s)" % " / ".join(err)
    finally:
        if db is not None:
            db.close()
    return res


# ---------------------------------------------------------------- the report

def _f(v, spec):
    return "-" if v is None else format(v, spec)


def format_table(wl, results):
    first = results[0]
    out = ["== %s: %s ==" % (wl, describe(wl)),
           "   rows=%d ops=%d warmup=%d dist=%s pipeline=%d seed=%d" % (first["rows"], first["ops"], first["warmup"],
                                                                       first["dist"], first["pipeline"], first["seed"]),
           "%-16s %10s %8s %8s %8s %9s | %9s %9s %6s %8s %6s" % ("config", "ops/s", "p50 ms", "p95 ms", "p99 ms", "max ms",
                                                                  "reads/op", "writes/op", "hit%", "flush/op", "errors")]
    for r in results:
        if r["status"] in ("failed",):
            out.append("%-16s FAILED %s" % (r["config"], r["message"]))
            continue
        p = r["per_op"]
        out.append("%-16s %10.1f %8.3f %8.3f %8.3f %9.3f | %9s %9s %6s %8s %6d%s" % (
            r["config"], r["throughput"], r["p50"], r["p95"], r["p99"], r["max"],
            _f(p["disk_reads"], ".2f"), _f(p["disk_writes"], ".2f"),
            _f(None if p["hit_ratio"] is None else p["hit_ratio"] * 100, ".1f"), _f(p["flushes"], ".3f"), r["errors"],
            "" if r["status"] == "ok" else "  <- %s: %s" % (r["status"].upper(), r["message"])))
    good = [r for r in results if r["status"] == "ok"]
    if len(good) >= 2:
        base = good[0]
        best = max(good, key=lambda r: r["throughput"])
        least = min(good, key=lambda r: r["per_op"]["disk_reads"] if r["per_op"]["disk_reads"] is not None else float("inf"))
        out.append("best throughput: %s (%.2fx %s); fewest reads per op: %s" % (
            best["config"], best["throughput"] / base["throughput"] if base["throughput"] else float("nan"), base["config"], least["config"]))
    return "\n".join(out)


def run(args, regression):
    """Entry point from run.py. `regression()` runs chapters 1 to 27 and returns True when everything passed."""
    try:
        workloads = parse_workloads(args.bench)
        configs = parse_configs(args.bench_config)
    except ValueError as e:
        print("error: %s" % e)
        return 2
    if not args.no_regression:
        print("== regression: chapters 1 to 27 ==")
        if not regression():
            print("\nbench: the regression failed, so no benchmark was run (a benchmark of a database that is wrong measures nothing)")
            return 1
        print("\nregression passed\n")
    seed = args.seed
    base = tempfile.mkdtemp(prefix="byodb-bench-")
    tdbs, all_results, failed = [], [], 0
    try:
        for name in workloads:
            wl = WORKLOADS[name]
            rows = args.bench_rows or wl.defaults["rows"]
            nops = args.bench_ops or wl.defaults["ops"]
            warm = wl.defaults["warmup"] if args.bench_warmup is None else args.bench_warmup
            results = []
            pipeline = args.bench_pipeline if isinstance(wl, Ycsb) else 1
            for cname, flags in configs:
                results.append(run_one(args.cmd, wl, rows, nops, warm, args.bench_dist, seed, cname, flags,
                                       args.timeout, base, pipeline=pipeline, verify=not args.no_verify, tdbs=tdbs))
            print(format_table(name, results) + "\n")
            all_results += results
        failed = sum(1 for r in all_results if r["status"] in ("failed", "wrong", "errors"))
    finally:
        for d in tdbs:
            d.close()
        shutil.rmtree(base, ignore_errors=True)
    if args.bench_json:
        with open(args.bench_json, "w", encoding="utf-8") as f:
            json.dump({"seed": seed, "runs": all_results}, f, indent=1)
    print("bench: %d runs, %d incomplete (seed %d)" % (len(all_results), failed, seed))
    return 0 if not failed else 2
