"""Result comparison helpers: exact, rowsort, REAL tolerance, error category."""
import operator
import re

from . import protocol

REAL_TOL = 1e-9
_NUM = re.compile(r"^[+-]?(\d+\.?\d*([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?)$")


class TestFailure(AssertionError):
    __test__ = False

    def __init__(self, message, expected=None, actual=None):
        super().__init__(message)
        self.message, self.expected, self.actual = message, expected, actual


_RID_CELL = re.compile(r"^[0-9]+:[0-9]+$")


def cells_equal(exp, act, tol=REAL_TOL):
    if exp == act:
        return True
    if exp == "<rid>":      # a script cell standing for a RID the database chose (chapter 10)
        return act is not None and _RID_CELL.match(act) is not None
    if exp is None or act is None:
        return False
    if _NUM.match(exp) and _NUM.match(act) and not (exp.lstrip('+-').isdigit() and act.lstrip('+-').isdigit()):
        a, b = float(exp), float(act)
        return abs(a - b) <= tol * max(abs(a), abs(b), 1e-300) or a == b
    return False


def rows_equal(exp, act, rowsort=False, tol=REAL_TOL):
    exp, act = list(exp), list(act)
    if rowsort:
        key = lambda r: [("\x00" if c is None else "\x01" + c) for c in r]
        exp.sort(key=key)
        act.sort(key=key)
    if len(exp) != len(act):
        return False
    for e, a in zip(exp, act):
        if len(e) != len(a) or not all(cells_equal(x, y, tol) for x, y in zip(e, a)):
            return False
    return True


def status_matches(expected, actual):
    """Exact for OK/WAIT; category-only for ERR."""
    ek, ec, _ = protocol.parse_status(expected)
    ak, ac, _ = protocol.parse_status(actual)
    if ek == "ERR":
        return ak == "ERR" and (ec == "" or ec == ac)
    if expected.strip() == "OK <rid>":      # a RID the database chose: OK <page>:<slot>
        return re.fullmatch(r"OK [0-9]+:[0-9]+", actual.strip()) is not None
    return expected.strip() == actual.strip()


_OPS = {"<=": operator.le, ">=": operator.ge, "==": operator.eq, "=": operator.eq,
        "<": operator.lt, ">": operator.gt, "!=": operator.ne}


def check_stat(stats, key, op, value):
    if key not in stats:
        raise TestFailure("stat %r missing from .stats output" % key,
                          "%s %s %s" % (key, op, value), sorted(stats))
    if op not in _OPS:
        raise TestFailure("unknown stats operator %r" % op)
    if not _OPS[op](stats[key], value):
        raise TestFailure("stat check failed: %s %s %s" % (key, op, value),
                          "%s %s %s" % (key, op, value), "%s=%s" % (key, stats[key]))


def fmt_rows(rows):
    return "\n".join(protocol.format_row(r) for r in rows) or "(no rows)"
