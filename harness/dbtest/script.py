""".dbt script parser and runner (AGENTS.md section 5.4)."""
import re
import shlex

from . import assertions as A
from . import astmodel
from . import protocol


_COMMENT = re.compile(r"\s+#.*$")


class ScriptError(Exception):
    pass


class Step:
    def __init__(self, kind, lineno, **kw):
        self.kind, self.lineno = kind, lineno
        self.cmd = kw.get("cmd")
        self.args = kw.get("args", [])
        self.rows = []            # expected '| ' rows (parsed cells)
        self.status = None        # expected status line text
        self.rowsort = kw.get("rowsort", False)
        self.sexp = kw.get("sexp", False)   # compare rows as S-expressions, ignoring white space (chapter 13)
        self.at = None            # expected "line:col" at the end of an ERR message (chapter 12)
        self.async_rows = {}      # session -> expected rows
        self.async_status = {}    # session -> expected status


def parse(text, name="<script>"):
    flags, steps, cur, rowsort, sexp = [], [], None, False, False
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r")
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        where = "%s:%d" % (name, no)
        if line.startswith(">"):
            cur = Step("cmd", no, cmd=line[1:].lstrip(), rowsort=rowsort, sexp=sexp)
            rowsort = sexp = False
            steps.append(cur)
        elif line.startswith("@"):
            s = _COMMENT.sub("", s)   # directives may end with '  # comment'
            word, _, rest = s.partition(" ")
            rest = rest.strip()
            if word == "@flags":
                if steps:
                    raise ScriptError("%s: @flags must come before the first command" % where)
                flags += shlex.split(rest)
            elif word == "@rowsort":
                rowsort = True
            elif word == "@sexp":
                sexp = True
            elif word in ("@restart", "@crash"):
                steps.append(Step(word[1:], no, args=shlex.split(rest) if rest else None))
                cur = None
            elif word == "@session":
                steps.append(Step("session", no, cmd=".session " + rest))
                cur = None
            elif word == "@error":
                _need(cur, where, word)
                cur.status = "ERR " + rest
            elif word == "@at":
                _need(cur, where, word)
                if not re.fullmatch(r"[0-9]+:[0-9]+", rest):
                    raise ScriptError("%s: @at needs '<line>:<col>'" % where)
                cur.at = rest
            elif word == "@expect-wait":
                _need(cur, where, word)
                cur.status = "WAIT"
            elif word == "@stats":
                parts = rest.split()
                if len(parts) != 3:
                    raise ScriptError("%s: @stats needs '<key> <op> <n>'" % where)
                try:
                    bound = int(parts[2])
                except ValueError:
                    try:
                        bound = float(parts[2])
                    except ValueError:
                        raise ScriptError("%s: @stats bound must be a number" % where)
                st = Step("stats", no, args=[parts[0], parts[1], bound])
                steps.append(st)
                cur = None
            else:
                raise ScriptError("%s: unknown directive %s" % (where, word))
        elif line.startswith("["):
            _need(cur, where, "async line")
            sess, text_ = protocol.split_tag(line)
            if sess is None:
                raise ScriptError("%s: bad [sN] line" % where)
            if protocol.is_status(text_):
                cur.async_status[sess] = text_
            else:
                cur.async_rows.setdefault(sess, []).append(protocol.parse_row(text_))
        elif line.startswith("|"):
            _need(cur, where, "row line")
            cur.rows.append(protocol.parse_row(line))
        elif protocol.is_status(s):
            _need(cur, where, "status line")
            cur.status = s
        else:
            raise ScriptError("%s: cannot parse line: %r" % (where, line))
    return flags, steps


def _need(cur, where, what):
    if cur is None:
        raise ScriptError("%s: %s must follow a '>' command" % (where, what))


def _fail(step, name, msg, expected=None, actual=None):
    return A.TestFailure("%s:%d: %s" % (name, step.lineno, msg), expected, actual)


def run_steps(steps, db, name="<script>"):
    base = list(db.flags)   # the script's @flags; @restart/@crash flags are added per launch
    for st in steps:
        if st.kind == "restart":
            db.restart(base + (st.args or []))
        elif st.kind == "crash":
            db.crash(base + (st.args or []))
        elif st.kind == "session":
            r = db.send(st.cmd)
            if not r.ok:
                raise _fail(st, name, "session switch failed", "OK", r.status)
        elif st.kind == "stats":
            A.check_stat(db.stats(), *st.args)
        else:
            _run_cmd(st, db, name)


def _run_cmd(st, db, name):
    r = db.send(st.cmd)
    if st.status is None:
        if r.kind != "OK":
            raise _fail(st, name, "command did not succeed", "OK", r.status)
    elif not A.status_matches(st.status, r.status):
        raise _fail(st, name, "status mismatch", st.status, r.status)
    if st.at is not None:
        m = re.search(r" at ([0-9]+:[0-9]+)$", r.status)
        if r.kind != "ERR" or not m or m.group(1) != st.at:
            raise _fail(st, name, "error position differs", "... at " + st.at, r.status)
    if r.kind == "OK":
        act = r.cells()
        exp = st.rows
        if st.sexp:
            norm = lambda rows: [[None if c is None else astmodel.norm(c) for c in row] for row in rows]
            exp, act = norm(exp), norm(act)
        if not A.rows_equal(exp, act, st.rowsort):
            raise _fail(st, name, "rows differ%s" % (" (rowsort)" if st.rowsort else ""),
                        A.fmt_rows(st.rows), A.fmt_rows(act))
    elif st.rows:
        raise _fail(st, name, "rows expected but command returned %s" % r.kind,
                    A.fmt_rows(st.rows), r.status)
    # Every [sN] line the database printed must be listed in the script, and vice versa.
    sessions = set(st.async_rows) | set(st.async_status) | {s for s, _ in r.async_lines}
    for sess in sorted(sessions):
        lines = r.async_for(sess)
        rows = [protocol.parse_row(t) for t in lines if protocol.is_row(t)]
        stat = [t for t in lines if protocol.is_status(t)]
        exp_rows = st.async_rows.get(sess, [])
        if not A.rows_equal(exp_rows, rows, st.rowsort):
            raise _fail(st, name, "[s%d] deferred rows differ" % sess,
                        A.fmt_rows(exp_rows), A.fmt_rows(rows))
        exp_stat = st.async_status.get(sess)
        if exp_stat is None:
            if stat:
                raise _fail(st, name, "[s%d] unexpected deferred status" % sess,
                            "(none)", stat[0])
        elif len(stat) != 1 or not A.status_matches(exp_stat, stat[0]):
            raise _fail(st, name, "[s%d] deferred status mismatch" % sess,
                        exp_stat, ", ".join(stat) or "(none)")


def run_file(path, db_factory):
    """db_factory(flags) -> started DB. Raises TestFailure on mismatch."""
    name = path.name if hasattr(path, "name") else str(path)
    text = open(path, encoding="utf-8").read()
    flags, steps = parse(text, name)
    db = db_factory(flags)
    run_steps(steps, db, name)
    return db
