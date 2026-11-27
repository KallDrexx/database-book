"""Chapter 1: process skeleton and line protocol (AGENTS.md section 3, chapter 1)."""
import time

from dbtest import protocol
from dbtest.assertions import TestFailure
from dbtest.driver import DBExited, DBTimeout
from dbtest.gen import make_rng

ALPHABET = list("abcXYZ019 _-.,;:'\"!?*#$%&()[]{}<>=+~`/^") + [
    "|", "\\", "\\\\", "\\N", "\\n", "|\\", "é", "ü", "ß", "日", "本", "語", "🙂", "😀", " ", "​",
    "\t", " ", "﻿"]


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def _expect_err(resp, category):
    _expect(resp.kind == "ERR" and resp.category == category,
            "expected ERR %s" % category, "ERR %s: ..." % category, resp.status)
    _expect(not resp.rows, "an ERR response must carry no row lines", "(no rows)", resp.rows)


def test_startup_is_silent_and_prompt(ctx):
    """Nothing is printed before the first request; the first .ping is answered quickly."""
    db = ctx.new_db(start=False)
    t0 = time.monotonic()
    db.start(ping=False)
    time.sleep(0.3)
    _expect(db._q.empty(), "database wrote to stdout before any request (no banners or prompts)")
    r = db.send(".ping", timeout=15)
    _expect(r.status == "OK pong" and not r.rows, "first .ping", "OK pong", r.text())
    _expect(time.monotonic() - t0 < 15, "startup exceeded the 15 s limit")


def test_echo_round_trip_random(ctx):
    """Seeded random strings (escape characters, UTF-8, edge whitespace) round-trip through .echo."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    for i in range(400):
        n = rng.choice([0, 1, 2, 5, 20, 80])
        s = "".join(rng.choice(ALPHABET) for _ in range(n))
        r = db.send(".echo " + s)
        want = "| " + protocol.escape_text(s)
        _expect(r.status == "OK" and r.rows == [want], "echo #%d of %r" % (i, s), want + "\nOK",
                r.text())
        _expect(protocol.parse_row(r.rows[0]) == [s], "row did not decode back to the input",
                [s], protocol.parse_row(r.rows[0]))


def test_echo_whitespace_is_preserved(ctx):
    """Only the single space after .echo is a separator; every later space belongs to the text."""
    db = ctx.new_db()
    for text in [" lead", "  two lead", "trail ", "trail  ", " ", "  ", "a  b", "\tx\t"]:
        r = db.send(".echo " + text)
        _expect(r.rows == ["| " + text] and r.status == "OK", "echo %r" % text,
                "| " + text, r.text())
    r = db.send(".echo")
    _expect(r.status == "OK" and protocol.parse_row(r.rows[0]) == [""] and len(r.rows) == 1,
            "bare .echo is one empty row", "| \nOK", r.text())


def test_blank_lines_are_ignored(ctx):
    """Empty and whitespace-only lines produce no output at all."""
    db = ctx.new_db()
    for blank in ["", "   ", "\t", " \t "]:
        db.send_raw(blank)
    r = db.send(".ping")  # a stray reply to a blank line would be read here instead
    _expect(r.status == "OK pong" and not r.rows, "first response after blank lines",
            "OK pong", r.text())
    try:
        extra = db.read_response(timeout=0.3)
        raise TestFailure("unexpected extra response after blank lines", "(nothing)", extra.text())
    except DBTimeout:
        pass


def test_garbage_does_not_stop_the_process(ctx):
    """Every unrecognized line is ERR syntax; the process stays up and keeps answering."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    junk = ["SELECT 1", "select from t", ".bogus", ".", "..", ". ping", ".ping2", ".Echo x",
            ".EXIT", "ping", "'unterminated", "((((", "\\", "|", "| row-like", "OK", "ERR x",
            "WAIT", "[s1] OK", ".ping x", ".exit y", ".ping ", ".exit ", "日本語", "🙂"]
    for _ in range(100):
        junk.append("".join(rng.choice("abc .|\\'\"();é日") for _ in range(rng.randint(1, 30))).strip()
                    or "x")
    for j in junk:
        r = db.send(j)
        _expect_err(r, "syntax")
        _expect(r.status.startswith("ERR syntax:"), "status must read 'ERR syntax: <message>'",
                "ERR syntax: ...", r.status)
        _expect("\n" not in r.status, "status line must be a single line")
    _expect(db.send(".ping").status == "OK pong", "database stopped answering after errors")


def test_invalid_utf8_is_a_syntax_error(ctx):
    db = ctx.new_db()
    for raw in [b"\xff\xfe", b".echo \xc3(", b".echo \xed\xa0\x80", b"\x80"]:
        _expect_err(db.send_bytes(raw), "syntax")
    r = db.send(".echo still alive")
    _expect(r.rows == ["| still alive"] and r.status == "OK", "after invalid UTF-8", "| still alive", r.text())


def test_crlf_line_endings(ctx):
    """A trailing carriage return belongs to the line terminator, not to the command."""
    db = ctx.new_db()
    r = db.send_bytes(b".ping\r")
    _expect(r.status == "OK pong", ".ping with CRLF", "OK pong", r.text())
    r = db.send_bytes(".echo héllo\r".encode())
    _expect(r.rows == ["| héllo"] and r.status == "OK", ".echo with CRLF", "| héllo", r.text())


def test_long_lines(ctx):
    """Requests of 1 MiB are accepted, and the whole text is echoed back."""
    db = ctx.new_db()
    size = 1 << 20
    s = ("x|y\\z" * (size // 5 + 1))[:size]
    r = db.send(".echo " + s, timeout=max(ctx.timeout, 20))
    _expect(r.status == "OK" and len(r.rows) == 1, "long echo status/rows", "OK + 1 row", r.status)
    _expect(protocol.parse_row(r.rows[0]) == [s], "long echo text differs")
    _expect(db.send(".ping").status == "OK pong", "database unusable after a long line")


def test_pipelined_requests(ctx):
    """Many requests written before any response is read are answered in order, one frame each."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    cmds, want = [], []
    for i in range(1500):
        k = rng.randrange(4)
        if k == 0:
            cmds.append(".ping"), want.append(([], "OK pong"))
        elif k == 1:
            s = "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 12)))
            if " " in s or "﻿" in s:
                s = s.replace(" ", "").replace("﻿", "")
            cmds.append(".echo " + s), want.append((["| " + protocol.escape_text(s)], "OK"))
        elif k == 2:
            cmds.append("nonsense %d" % i), want.append((None, "ERR syntax"))
        else:
            cmds.append(".nope"), want.append((None, "ERR syntax"))
    resps = db.send_pipelined(cmds, timeout=max(ctx.timeout, 20))
    for i, (c, r, (rows, st)) in enumerate(zip(cmds, resps, want)):
        if st.startswith("ERR"):
            _expect(r.kind == "ERR" and r.category == "syntax" and not r.rows,
                    "pipelined #%d %r" % (i, c), st, r.text())
        else:
            _expect(r.rows == rows and r.status == st, "pipelined #%d %r" % (i, c),
                    "\n".join(rows + [st]), r.text())


def test_exit_command(ctx):
    """.exit answers OK, then the process exits with code 0 and prints nothing else."""
    db = ctx.new_db()
    db.send(".echo before")
    r = db.send(".exit")
    _expect(r.status == "OK" and not r.rows, ".exit response", "OK", r.text())
    _expect(db.wait_exit(timeout=10) == 0, ".exit must terminate with exit code 0")
    try:
        db.read_response(timeout=1)
        raise TestFailure("output after .exit")
    except DBExited:
        pass


def test_eof_exits_cleanly(ctx):
    """Closing stdin terminates the process with exit code 0, with or without prior work."""
    db = ctx.new_db()
    _expect(db.stop() == 0, "exit code after EOF", 0, db.proc.returncode)
    db2 = ctx.new_db()
    db2.send(".ping")
    db2.send("garbage")
    _expect(db2.stop() == 0, "exit code after EOF following an error", 0, db2.proc.returncode)


def test_eof_without_trailing_newline(ctx):
    """A final request that lacks its newline is still executed before the process exits."""
    db = ctx.new_db()
    db.proc.stdin.write(b".echo last")
    db.proc.stdin.flush()
    db.proc.stdin.close()
    r = db.read_response(timeout=10)
    _expect(r.rows == ["| last"] and r.status == "OK", "unterminated final request", "| last\nOK", r.text())
    _expect(db.wait_exit(timeout=10) == 0, "exit code")


def test_all_standard_flags_are_accepted(ctx):
    """Every flag of P.2 (except --replicate-from) is accepted at launch; none changes behavior yet."""
    flags = ["--page-size", "1024", "--pool-size", "4", "--eviction", "lru", "--work-mem", "8",
             "--fsync", "off", "--group-commit-us", "2000", "--listen", "0",
             "--sync-commit", "--concurrency", "mvcc", "--crash-after-page-writes", "1000000",
             "--crash-after-wal-flushes", "1000000", "--torn-write-at", "1000000",
             "--checkpoint-bytes", "0", "--lock-escalation", "1000"]
    db = ctx.new_db(flags)
    _expect(db.send(".ping").status == "OK pong", ".ping with every flag")
    db.stop()
    # --replicate-from is left out: from chapter 22 it needs a reachable primary (tested there).
    # A different data directory: from chapter 3 a database keeps the page size it was created with.
    db2 = ctx.new_db(["--page-size", "65536", "--eviction", "clock",
                      "--fsync", "on", "--concurrency", "locking"], data_dir=ctx.tmpdir("second"))
    _expect(db2.send(".echo ok").status == "OK", "second flag set")


def test_data_dir_may_be_empty_or_reused(ctx):
    """A fresh directory and a reused one both start; the data directory need not be used yet."""
    d = ctx.tmpdir("reuse")
    db = ctx.new_db(data_dir=d)
    db.send(".ping")
    db.stop()
    db.start()
    _expect(db.send(".ping").status == "OK pong", "restart on the same data dir")
