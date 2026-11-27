"""Chapter 22: the flags `--listen` and `--replicate-from` (Project P.2), and what a process that has no primary yet, or the wrong one, does."""
import socket
import time

from dbtest.cluster import free_port
from dbtest.heapmodel import expect, trunc
from dbtest.replmodel import STATS_KEYS, repl_stats, status, sync, wait_for
from dbtest.walmodel import Log, Table, run_batch


def _refused(ctx, flags, what):
    db = ctx.new_db([], data_dir=ctx.tmpdir(), start=False)
    db.start(flags, ping=False)
    code = db.wait_exit(timeout=10)
    expect(code not in (0, None), "%s is refused at start" % what, "a non-zero exit", code)
    expect(db._q.empty() or db._q.get_nowait() is None, "%s: a refused start prints no protocol output" % what, "nothing on stdout", "output")


def test_bad_flag_values_are_refused_at_start(ctx):
    """P.2: a port is a decimal number from 0 to 65535 (for --listen) or 1 to 65535 (for --replicate-from); HOST:PORT has both parts."""
    for bad in ("x", "-1", "65536", "1.5", ""):
        _refused(ctx, ["--listen", bad], "--listen %r" % bad)
    for bad in ("nohost", ":8000", "127.0.0.1:", "127.0.0.1:x", "127.0.0.1:0", "127.0.0.1:70000"):
        _refused(ctx, ["--replicate-from", bad], "--replicate-from %r" % bad)


def test_a_port_that_is_taken_is_refused_at_start(ctx):
    """P.2: a primary that cannot listen on its port does not start (message on stderr, non-zero exit, nothing on stdout)."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        _refused(ctx, ["--listen", str(s.getsockname()[1])], "--listen on a port that is in use")
    finally:
        s.close()


def test_a_database_with_neither_flag_reports_itself(ctx):
    """P.6, P.7: neither flag: role=primary, connected=false, LSNs 0 on an empty database and its own LSN after writes,
    counters 0 throughout. Rows after the first five and counters after the first six (chapter 23's) are accepted."""
    db = ctx.new_db([], data_dir=ctx.tmpdir())
    for empty, when in ((True, "on an empty database"), (False, "after writes")):
        st = status(db)
        lsn = Log(db).stats()["lsn"]
        expect(st["role"] == "primary" and not st["connected"], "%s: role=primary, connected=false" % when, "primary, false", st)
        expect(st["primary_lsn"] == st["received_lsn"] == st["applied_lsn"] == lsn and (lsn == 0) == empty,
               "%s: the three LSNs are the process's own LSN (0 on an empty database)" % when, lsn, st)
        counters = repl_stats(db)
        expect(all(counters[k] == 0 for k in STATS_KEYS), "%s: the six counters are 0" % when, 0, counters)
        if empty:
            db.send("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            db.send("INSERT INTO t VALUES (1)")
    db.stop()


def test_a_database_that_listens_is_an_ordinary_primary(ctx):
    """P.2, P.6: with --listen and no secondary, everything of chapters 1 to 21 works and the status says role=primary, connected=false."""
    port = free_port()
    db = ctx.new_db(["--listen", str(port), "--page-size", "1024"], data_dir=ctx.tmpdir())
    t = Table()
    t.create(db)
    run_batch(db, t, ctx.rng, 25)
    t.check(db, "a listening primary", ctx.rng)
    st = status(db)
    expect(st["role"] == "primary" and not st["connected"], "role=primary, connected=false", "primary, false", st)
    lsn = Log(db).stats()["lsn"]
    expect(lsn > 0 and st["primary_lsn"] == lsn == st["received_lsn"] == st["applied_lsn"],
           "a primary with no secondary reports its own LSN three times", lsn, st)
    db.restart()
    t.check(db, "after a restart", ctx.rng)
    db.stop()


def test_a_secondary_without_a_primary_waits_and_serves(ctx):
    """P.2, P.4.1: a secondary whose primary is not there starts, answers, reports connected=false, writes nothing, and has an empty database."""
    port = free_port()
    db = ctx.new_db(["--replicate-from", "127.0.0.1:%d" % port], data_dir=ctx.tmpdir())
    for _ in range(3):
        st = status(db)
        expect(st["role"] == "secondary" and not st["connected"], "role=secondary, connected=false", "secondary, false", st)
        expect(st["primary_lsn"] == st["received_lsn"] == st["applied_lsn"] == 0, "all LSNs are 0", 0, st)
        r = db.send("SELECT * FROM nope")
        expect(r.category == "name", "reads work: an unknown table is ERR name", "ERR name", trunc(r.text()))
        expect(db.send(".table list").status == "OK 0 rows", "the catalog is empty", "OK 0 rows", "?")
        expect(Log(db).stats()["lsn"] == 0, "a secondary with no primary writes no log record", 0, "?")
        time.sleep(0.3)
    db.stop()


def test_the_secondary_may_start_before_the_primary(ctx):
    """P.2, P.4.1: a secondary keeps trying; once a primary listens on that address, it connects and catches up."""
    cl = ctx.cluster(["--page-size", "1024"])
    port = free_port()
    s = cl.start_secondary("s1", source="127.0.0.1:%d" % port)
    wait_for(lambda: not status(s.db)["connected"], "the secondary to report that it is not connected", 5)
    p = cl.start_primary(port=port)
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, ctx.rng, 30)
    wait_for(lambda: status(s.db)["connected"], "the secondary to connect to the primary that came up later", 20)
    sync(cl)
    t.check(s.db, "a secondary that started first", ctx.rng)


def test_a_page_size_that_differs_is_refused(ctx):
    """P.4.2: pages are copied byte for byte, so the page sizes must be equal; a secondary of a different page size never connects
    (and the primary does not count it)."""
    cl = ctx.cluster()
    p = cl.start_primary(flags=["--page-size", "4096"])
    t = Table()
    t.create(p.db)
    run_batch(p.db, t, ctx.rng, 10)
    s = cl.start_secondary("s1", flags=["--page-size", "1024"])
    for _ in range(6):
        time.sleep(0.25)
        expect(not status(s.db)["connected"], "a secondary with another page size is not connected", False, status(s.db))
        expect(not status(p.db)["connected"], "the primary has no secondary", False, status(p.db))
    expect(status(s.db)["applied_lsn"] == 0, "nothing was applied", 0, status(s.db))


def test_a_stranger_on_the_port_does_not_disturb_the_primary(ctx):
    """P.4.7: a connection that sends nonsense, and one that connects and says nothing, do not affect the primary's clients, do not count as a
    connected secondary, and do not stop a real secondary from following."""
    cl = ctx.cluster(["--page-size", "1024"])
    p = cl.start_primary()
    t = Table()
    t.create(p.db)
    idle = socket.create_connection(("127.0.0.1", p.port), timeout=5)
    try:
        for junk in (b"GET / HTTP/1.0\r\n\r\n", bytes(ctx.rng.randrange(256) for _ in range(4096))):
            bad = socket.create_connection(("127.0.0.1", p.port), timeout=5)
            try:
                bad.sendall(junk)
            except OSError:
                pass
            bad.close()
        run_batch(p.db, t, ctx.rng, 20)
        t.check(p.db, "the primary after strangers connected", ctx.rng)
        expect(not status(p.db)["connected"], "a connection that never completed a handshake is not a connected secondary", False, status(p.db))
        cl.start_secondary("s1")
        run_batch(p.db, t, ctx.rng, 10)
        sync(cl)
        t.check(cl.db("s1"), "a real secondary next to an idle stranger", ctx.rng)
    finally:
        idle.close()
