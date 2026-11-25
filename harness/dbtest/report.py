"""Pass/fail summaries and failure transcripts."""
import traceback

from .assertions import TestFailure


def failure_report(name, exc, dbs, seed, verbose=False, data_dir=None, keep=False):
    out = ["", "FAIL %s" % name, "  seed: %s" % seed]
    if isinstance(exc, TestFailure):
        out.append("  " + str(exc))
        if exc.expected is not None:
            out += _block("expected", exc.expected)
        if exc.actual is not None:
            out += _block("actual", exc.actual)
    else:
        out.append("  %s: %s" % (type(exc).__name__, exc))
        if verbose or not isinstance(exc, (OSError,)):
            out += ["  " + l for l in traceback.format_exception(
                type(exc), exc, exc.__traceback__)[-3:] for l in l.rstrip().splitlines()]
    for db in dbs:
        n = None if verbose else 30
        hist = db.transcript if n is None else db.transcript[-n:]
        out.append("  last %s commands/responses:" % ("all" if n is None else len(hist)))
        for cmd, resp in hist:
            out.append("    > " + cmd[:300])
            out += ["      " + l[:300] for l in resp.splitlines()]
        err = db.stderr_text().strip()
        if err:
            tail = err.splitlines()[-25:]
            out.append("  database stderr (last %d lines):" % len(tail))
            out += ["    " + l for l in tail]
    if keep and data_dir:
        out.append("  data dir kept: %s" % data_dir)
    return "\n".join(out)


def _block(label, text):
    lines = str(text).splitlines() or [""]
    return ["  %s:" % label] + ["    " + l for l in lines]


def summary(results, seed):
    p = sum(1 for r in results if r[1] == "pass")
    f = sum(1 for r in results if r[1] == "fail")
    s = sum(1 for r in results if r[1] == "skip")
    return "%d passed, %d failed%s (seed %s)" % (p, f, ", %d skipped" % s if s else "", seed)
