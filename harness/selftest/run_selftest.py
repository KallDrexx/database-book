#!/usr/bin/env python3
"""Self-test for the harness: runs fixtures against fakedb.py. Exit 0 iff all good."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from dbtest import assertions as A, protocol, script  # noqa: E402
from dbtest.driver import DB  # noqa: E402

CMD = [sys.executable, str(HERE / "fakedb.py")]
RUN = str(HERE.parent / "run.py")
failures = []


def check(name, cond, detail=""):
    print("  %s %s" % ("ok  " if cond else "FAIL", name))
    if not cond:
        failures.append("%s %s" % (name, detail))


def unit():
    print("protocol/assertions")
    check("split cells", protocol.parse_row(r"| a\|b|\N|c\\d|x\ny") == ["a|b", None, "c\\d", "x\ny"])
    check("literal backslash-N text", protocol.parse_row("| \\\\N") == ["\\N"])
    check("tag split", protocol.split_tag("[s2] | 5|bob") == (2, "| 5|bob"))
    check("real tolerance", A.cells_equal("1.0", "1.000001") is False
          and A.cells_equal("1.0", "1.0000000001"))
    check("int not tolerant", not A.cells_equal("100000000000", "100000000001"))
    check("err category only", A.status_matches("ERR name", "ERR name: whatever")
          and not A.status_matches("ERR name", "ERR type: x"))
    check("rowsort", A.rows_equal([["a"], ["b"]], [["b"], ["a"]], rowsort=True)
          and not A.rows_equal([["a"], ["b"]], [["b"], ["a"]]))
    try:
        script.parse("> .ping\nOK pong\n@flags --pool-size 4\n")
        check("@flags after a command is rejected", False)
    except script.ScriptError:
        check("@flags after a command is rejected", True)
    check("@stats accepts a REAL bound",
          script.parse("> .ping\nOK pong\n@stats hit_ratio >= 0.5\n")[1][-1].args[2] == 0.5)
    check("@at records an error position",
          script.parse("> .tokens 'x\n@error syntax\n@at 1:8\n")[1][-1].at == "1:8")


def run_fixture(path):
    base = tempfile.mkdtemp(prefix="selftest-")
    dbs = []
    try:
        flags, steps = script.parse(path.read_text(), path.name)
        db = DB(CMD, base, flags, timeout=3.0)
        dbs.append(db)
        db.start()
        script.run_steps(steps, db, path.name)
        return None
    except (A.TestFailure, Exception) as e:  # noqa: BLE001
        return e
    finally:
        for d in dbs:
            d.close()
        shutil.rmtree(base, ignore_errors=True)


def fixtures():
    print("fixtures")
    for p in sorted((HERE / "fixtures").glob("*.dbt")):
        err = run_fixture(p)
        if p.name.startswith("pass_"):
            check(p.name, err is None, repr(err))
        else:
            check(p.name + " (must fail)", isinstance(err, A.TestFailure), repr(err))


def cli():
    print("run.py CLI")
    tmp = Path(tempfile.mkdtemp(prefix="selftest-ch-"))
    try:
        ch = tmp / "ch01"
        ch.mkdir()
        shutil.copy(HERE / "fixtures/pass_basic.dbt", ch)
        (ch / "test_py.py").write_text(
            "def test_roundtrip(ctx):\n"
            "    db = ctx.new_db()\n"
            "    assert db.send('.ping').status == 'OK pong'\n"
            "    db.send('.put a 1')\n"
            "    db.crash()\n"
            "    assert db.send('.rows').rows == ['| a|1']\n")
        base = [sys.executable, RUN, "--cmd", " ".join(CMD), "--chapters-dir", str(tmp), "--seed", "7"]
        r = subprocess.run(base + ["--chapter", "1"], capture_output=True, text=True)
        check("passing chapter exits 0", r.returncode == 0, r.stdout + r.stderr)
        r = subprocess.run(base + ["--chapter", "2"], capture_output=True, text=True)
        check("empty chapter says 'no tests', exit 0", r.returncode == 0 and "no tests" in r.stdout)
        r = subprocess.run(base + ["--chapter", "1", "--test", "pass_basic"], capture_output=True, text=True)
        check("--test filter", "1 passed" in r.stdout)
        shutil.copy(HERE / "fixtures/fail_rows.dbt", ch)
        r = subprocess.run(base + ["--through", "1"], capture_output=True, text=True)
        check("failing chapter exits 1 with report",
              r.returncode == 1 and "seed: 7" in r.stdout and "expected:" in r.stdout
              and "actual:" in r.stdout and "last" in r.stdout, r.stdout)
        r = subprocess.run([sys.executable, RUN, "--bench"], capture_output=True, text=True)
        check("--bench needs --cmd (usage error)", r.returncode == 2 and "--cmd is required" in r.stderr)
        # a database that exits immediately must fail cleanly, not hang
        r = subprocess.run([sys.executable, RUN, "--cmd", "false", "--chapters-dir", str(tmp),
                            "--chapter", "1"], capture_output=True, text=True, timeout=60)
        check("dead database fails cleanly", r.returncode == 1)
        # crash must kill the whole process group (wrapper script + child)
        wrapper = tmp / "wrap.sh"
        wrapper.write_text('#!/bin/sh\n"%s" "%s" "$@"\n' % (sys.executable, HERE / "fakedb.py"))
        wrapper.chmod(0o755)
        d = DB([str(wrapper)], str(tmp / "wrapdata"), timeout=3.0).start()
        d.send(".put a 1")
        d.crash()
        check("crash through a wrapper script", d.send(".rows").rows == ["| a|1"])
        d.send_raw(".exit")
        check(".exit then wait_exit gives code 0", d.wait_exit() == 0)
        d.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unit()
    fixtures()
    cli()
    print("\nselftest: %s" % ("PASS" if not failures else "FAIL (%d)" % len(failures)))
    for f in failures:
        print("  -", f[:600])
    sys.exit(1 if failures else 0)
