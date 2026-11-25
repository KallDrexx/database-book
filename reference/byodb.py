#!/usr/bin/env python3
"""Private reference implementation of ByoDB. Python 3 stdlib only.

Chapter 1: process skeleton, flag parsing, line protocol, .ping/.echo/.exit.
Chapter 2: value, row and key codecs (.encode, .decode, .encode_row, .decode_row, .encode_key).
Chapter 3: disk manager over DATA_DIR/db.byo (.page ..., .stats, .stats reset).
Chapter 4: slotted pages (.slot init|insert|get|update|delete|free|compact).
Chapter 5: heap files, RIDs, free-space map, overflow chains (.heap insert|get|update|delete|scan).
Chapter 6: buffer pool (.pool pin|unpin|flush|clear, pool counters in .stats; --pool-size, --eviction).
Chapter 7: system catalog and typed tables (.table create|list|describe|drop, .insert, .scan).
Chapter 8: B+trees (.btree create|insert|get|stats|check).
Chapter 9: B+tree delete, range scans, bulk loading (.btree delete|range|bulkload).
"""
import argparse
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codec  # noqa: E402
import pager  # noqa: E402
import slotted  # noqa: E402
import heap  # noqa: E402
import pool as poolmod  # noqa: E402
import catalog as catmod  # noqa: E402
import btree as btmod  # noqa: E402

VALUE_FLAGS = ["--data-dir", "--page-size", "--pool-size", "--eviction", "--work-mem",
               "--fsync", "--group-commit-us", "--listen", "--replicate-from",
               "--concurrency", "--crash-after-page-writes", "--crash-after-wal-flushes",
               "--torn-write-at"]
SWITCH_FLAGS = ["--sync-commit"]


def parse_args(argv):
    ap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for f in VALUE_FLAGS:
        ap.add_argument(f, default=None)
    for f in SWITCH_FLAGS:
        ap.add_argument(f, action="store_true")
    ns, _extra = ap.parse_known_args(argv)  # unknown flags: accepted and ignored
    return ns


def escape(s):
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


class Server:
    def __init__(self, args, out):
        self.args, self.out = args, out
        self.done = False
        self.disk = None   # opened by main() (chapter 3)

    def emit(self, *lines):
        self.out.write("".join(l + "\n" for l in lines))
        self.out.flush()

    def syntax(self, msg):
        self.emit("ERR syntax: " + msg)

    def handle(self, line):
        """Dispatch one non-blank request line (no line terminator)."""
        if not line.startswith("."):
            return self.syntax("not a meta-command: %s" % line[:60].replace("\n", " "))
        name, sep, rest = line.partition(" ")
        if name == ".ping":
            if sep:
                return self.syntax(".ping takes no arguments")
            return self.emit("OK pong")
        if name == ".echo":
            return self.emit("| " + escape(rest), "OK")
        if name == ".exit":
            if sep:
                return self.syntax(".exit takes no arguments")
            self.done = True
            return self.emit("OK")
        if name in (".page", ".stats"):
            try:
                rows, status = (self.cmd_page if name == ".page" else self.cmd_stats)(rest if sep else "")
            except (pager.PagerError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".pool":
            try:
                rows, status = self.cmd_pool(rest if sep else "")
            except (pager.PagerError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".slot":
            try:
                rows, status = self.cmd_slot(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".heap":
            try:
                rows, status = self.cmd_heap(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name in (".table", ".insert", ".scan"):
            try:
                rows, status = getattr(self, "cmd_" + name[1:])(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name == ".btree":
            try:
                rows, status = self.cmd_btree(rest if sep else "")
            except (pager.PagerError, slotted.SlotError, heap.HeapError, codec.CodecError) as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, status)
        if name in self.CODEC_COMMANDS:
            try:
                rows = getattr(self, self.CODEC_COMMANDS[name])(rest if sep else "")
            except codec.CodecError as e:
                return self.emit("ERR %s: %s" % (e.category, e.message))
            return self.emit(*rows, "OK")
        return self.syntax("unknown command: %s" % name[:60])

    CODEC_COMMANDS = {".encode": "cmd_encode", ".decode": "cmd_decode",
                      ".encode_row": "cmd_encode_row", ".decode_row": "cmd_decode_row",
                      ".encode_key": "cmd_encode_key"}

    @staticmethod
    def _args(rest, n):
        toks = codec.tokenize(rest)
        if len(toks) != n:
            raise codec.syntax("expected %d arguments, got %d" % (n, len(toks)))
        return toks

    def cmd_encode(self, rest):
        t, lit = self._args(rest, 2)
        lit = codec.parse_literal(lit)
        if t == "VARINT":
            if lit[0] != "int" or not 0 <= lit[1] < 2**64:
                raise codec.type_err("VARINT needs an integer in 0 .. 2^64-1")
            return ["| " + codec.enc_value(t, lit[1]).hex()]
        if "," in t:
            raise codec.type_err("one type expected")
        codec.parse_types(t)
        return ["| " + codec.enc_value(t, codec.coerce(t, lit, False)).hex()]

    def cmd_decode(self, rest):
        t, h = self._args(rest, 2)
        if t != "VARINT":
            if "," in t:
                raise codec.type_err("one type expected")
            codec.parse_types(t)
        buf = codec.parse_hex(h)
        v, pos = codec.dec_value(t, buf)
        if pos != len(buf):
            raise codec.type_err("trailing bytes after value")
        return ["| " + codec.fmt_cell("INTEGER" if t == "VARINT" else t, v)]

    def _typed_literals(self, rest, allow_null):
        toks = codec.tokenize(rest)
        if len(toks) < 2:
            raise codec.syntax("expected <types> <literals...>")
        types = codec.parse_types(toks[0])
        lits = [codec.parse_literal(x) for x in toks[1:]]
        if len(lits) != len(types):
            raise codec.type_err("%d types but %d literals" % (len(types), len(lits)))
        return types, [codec.coerce(t, l, allow_null) for t, l in zip(types, lits)]

    def cmd_encode_row(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_row(types, vals).hex()]

    def cmd_decode_row(self, rest):
        t, h = self._args(rest, 2)
        types = codec.parse_types(t)
        vals = codec.dec_row(types, codec.parse_hex(h))
        return ["| " + "|".join(codec.fmt_cell(a, b) for a, b in zip(types, vals))]

    def cmd_encode_key(self, rest):
        types, vals = self._typed_literals(rest, True)
        return ["| " + codec.enc_key(types, vals).hex()]

    # -- chapter 3 -------------------------------------------------------
    @staticmethod
    def _num(tok, what):
        if not re.fullmatch(r"[0-9]+", tok):
            raise codec.syntax("%s must be a non-negative decimal number" % what)
        return int(tok)

    def cmd_stats(self, rest):
        toks = rest.split()
        if toks == ["reset"]:
            self.disk.stats_reset()
            self.pool.stats_reset()
            return [], "OK"
        if toks:
            raise codec.syntax("usage: .stats [reset]")
        p = self.pool
        return (["| disk_reads=%d" % self.disk.reads, "| disk_writes=%d" % self.disk.writes,
                 "| pool_hits=%d" % p.hits, "| pool_misses=%d" % p.misses,
                 "| evictions=%d" % p.evictions, "| dirty_writes=%d" % p.dirty_writes], "OK")

    def cmd_page(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .page alloc|free|write|read|count")
        sub, args, d = toks[0], toks[1:], self.disk

        def arity(n):
            if len(args) != n:
                raise codec.syntax(".page %s takes %d argument(s)" % (sub, n))

        if sub == "alloc":
            arity(0)
            return [], "OK %d" % d.alloc()
        if sub == "count":
            arity(0)
            return [], "OK %d" % d.count
        if sub == "free":
            arity(1)
            self.pool.free(self._num(args[0], "page id"))
            return [], "OK"
        if sub == "write":
            arity(3)
            pid, off = self._num(args[0], "page id"), self._num(args[1], "offset")
            data = codec.parse_hex(args[2])
            if not data:
                raise codec.syntax("nothing to write")
            self.pool.raw_write(pid, off, data)
            return [], "OK"
        if sub == "read":
            arity(3)
            pid, off, n = (self._num(args[0], "page id"), self._num(args[1], "offset"),
                           self._num(args[2], "length"))
            if n == 0:
                raise codec.syntax("length must be at least 1")
            return ["| " + self.pool.raw_read(pid, off, n).hex()], "OK"
        raise codec.syntax("unknown .page subcommand: %s" % sub[:40])

    # -- chapter 4 -------------------------------------------------------
    def _slot_page(self, pid):
        """Read page pid (one disk read) into a bytearray, after range checks."""
        d = self.disk
        if pid == 0:
            raise pager.io_err("page 0 is the file header, not a slotted page")
        if pid >= d.count:
            raise pager.io_err("page %d is out of range (page count %d)" % (pid, d.count))
        return bytearray(self.pool.read(pid, 0, d.page_size))

    def cmd_slot(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .slot init|insert|get|update|delete|free|compact")
        sub, args = toks[0], toks[1:]
        arities = {"init": 1, "insert": 2, "get": 2, "update": 3, "delete": 2, "free": 1, "compact": 1}
        if sub not in arities:
            raise codec.syntax("unknown .slot subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".slot %s takes %d argument(s)" % (sub, arities[sub]))
        pid = self._num(args[0], "page id")
        slot = self._num(args[1], "slot number") if sub in ("get", "update", "delete") else None
        data = None
        if sub in ("insert", "update"):
            data = codec.parse_hex(args[-1])
            if not data:
                raise codec.syntax("a record needs at least one byte")
        d = self.disk
        if sub == "init":
            if pid == 0 or pid >= d.count:
                self._slot_page(pid)             # raises the io error
            self.pool.write(pid, 0, bytes(slotted.init_page(d.page_size)))
            return [], "OK"
        page = self._slot_page(pid)
        if sub == "get":
            return ["| " + slotted.get(page, slot).hex()], "OK"
        if sub == "free":
            return [], "OK %d" % slotted.free_bytes(page)
        if sub == "insert":
            s = slotted.insert(page, data)
        elif sub == "update":
            slotted.update(page, slot, data)
        elif sub == "delete":
            slotted.delete(page, slot)
        else:
            slotted._check(page)
            slotted.compact(page)
        self.pool.write(pid, 0, bytes(page))     # whole page into the pool, only after success
        return [], ("OK %d" % s) if sub == "insert" else "OK"

    # -- chapter 5 -------------------------------------------------------
    @staticmethod
    def _rid(tok):
        m = re.fullmatch(r"([0-9]+):([0-9]+)", tok)
        if not m:
            raise codec.syntax("a RID is <page>:<slot>, two decimal numbers")
        return int(m.group(1)), int(m.group(2))

    def cmd_heap(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .heap insert|get|update|delete|scan")
        sub, args = toks[0], toks[1:]
        arities = {"insert": 1, "get": 1, "update": 2, "delete": 1, "scan": 0}
        if sub not in arities:
            raise codec.syntax("unknown .heap subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".heap %s takes %d argument(s)" % (sub, arities[sub]))
        rid = self._rid(args[0]) if sub in ("get", "update", "delete") else None
        data = None
        if sub in ("insert", "update"):
            data = codec.parse_hex(args[-1])
            if not data:
                raise codec.syntax("a record needs at least one byte")
        h = self.heap
        if sub == "insert":
            return [], "OK %d:%d" % h.insert(data)
        if sub == "get":
            return ["| " + h.get(rid).hex()], "OK"
        if sub == "update":
            h.update(rid, data)
            return [], "OK"
        if sub == "delete":
            h.delete(rid)
            return [], "OK"
        recs = h.scan()
        return ["| %d:%d|%s" % (p, s, d.hex()) for (p, s), d in recs], "OK %d rows" % len(recs)

    # -- chapter 6 -------------------------------------------------------
    def cmd_pool(self, rest):
        toks = re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else []
        if not toks:
            raise codec.syntax("usage: .pool pin|unpin|flush|clear")
        sub, args = toks[0], toks[1:]
        ok = {"pin": (1, 1), "unpin": (1, 2), "flush": (0, 0), "clear": (0, 0)}
        if sub not in ok:
            raise codec.syntax("unknown .pool subcommand: %s" % sub[:40])
        if not ok[sub][0] <= len(args) <= ok[sub][1]:
            raise codec.syntax(".pool %s takes %s argument(s)" % (sub, "1 or 2" if sub == "unpin" else ok[sub][0]))
        p = self.pool
        if sub in ("pin", "unpin"):
            pid = self._num(args[0], "page id")
            if sub == "unpin" and len(args) == 2 and args[1] != "dirty":
                raise codec.syntax("the optional second argument is the word dirty")
            if sub == "pin":
                p.pin(pid)
            else:
                p.unpin(pid, len(args) == 2)
            return [], "OK"
        if sub == "flush":
            n = p.flush()
            os.fsync(self.disk.fd)
            return [], "OK %d" % n
        n, dropped = p.clear()
        os.fsync(self.disk.fd)
        return [], "OK %d" % dropped

    # -- chapter 7 -------------------------------------------------------
    def cmd_table(self, rest):
        toks = rest.split()
        if not toks:
            raise codec.syntax("usage: .table create|list|describe|drop")
        sub, args = toks[0], toks[1:]
        cat = self.catalog
        if sub == "list":
            if args:
                raise codec.syntax(".table list takes no arguments")
            names = cat.names()
            return ["| " + n for n in names], "OK %d rows" % len(names)
        if sub in ("describe", "drop"):
            if len(args) != 1:
                raise codec.syntax(".table %s takes 1 argument" % sub)
            if sub == "drop":
                cat.drop(args[0])
                return [], "OK"
            t = cat.get(args[0])
            return ["| %s|%s" % (n, ty) for n, ty in t.cols], "OK %d rows" % len(t.cols)
        if sub == "create":
            if len(args) < 2:
                raise codec.syntax(".table create needs a name and at least one column")
            cat.check_ident(args[0], "a table name")
            cols = []
            for a in args[1:]:
                parts = a.split(":")
                if len(parts) != 2 or not parts[1]:
                    raise codec.syntax("a column is <name>:<TYPE>, got %s" % a[:40])
                cat.check_ident(parts[0], "a column name")
                cols.append((parts[0], parts[1]))
            cols = [(n, t.upper()) for n, t in cols]
            for _n, t in cols:
                codec.parse_types(t)
            cat.create(args[0], cols)
            return [], "OK"
        raise codec.syntax("unknown .table subcommand: %s" % sub[:40])

    def cmd_insert(self, rest):
        toks = codec.tokenize(rest)
        if not toks:
            raise codec.syntax("usage: .insert <table> <values...>")
        lits, bad = [], None
        for x in toks[1:]:
            try:
                lits.append(codec.parse_literal(x))
            except codec.CodecError as e:   # x'..' that is not UTF-8: a type error, reported after the name
                if e.category != "type":
                    raise
                bad = bad or e
        t = self.catalog.get(toks[0])
        if bad:
            raise bad
        return [], "OK %d:%d" % self.catalog.insert(t, lits)

    def cmd_scan(self, rest):
        toks = rest.split()
        if len(toks) != 1:
            raise codec.syntax("usage: .scan <table>")
        rows = self.catalog.scan(self.catalog.get(toks[0]))
        return ["| " + "|".join(r) for r in rows], "OK %d rows" % len(rows)

    # -- chapter 8 -------------------------------------------------------
    def cmd_btree(self, rest):
        toks = codec.tokenize(rest)
        if not toks:
            raise codec.syntax("usage: .btree create|insert|get|delete|range|bulkload|stats|check")
        sub, args = toks[0], toks[1:]
        arities = {"create": 2, "insert": 3, "get": 2, "stats": 1, "check": 1, "delete": 2, "range": 3, "bulkload": 3}
        if sub not in arities:
            raise codec.syntax("unknown .btree subcommand: %s" % sub[:40])
        if len(args) != arities[sub]:
            raise codec.syntax(".btree %s takes %d argument(s)" % (sub, arities[sub]))
        reg = self.btrees
        if sub == "create":
            self.catalog.check_ident(args[0], "a btree name")
            typ = args[1].upper()
            codec.parse_types(typ)
            if "," in typ:
                raise codec.type_err("one type expected")
            reg.create(args[0], typ)
            return [], "OK"
        lits, bad = [], None
        for x in args[1:]:
            if sub == "range" and x == "*":
                lits.append(None)
                continue
            try:
                lits.append(codec.parse_literal(x))
            except codec.CodecError as e:
                if e.category != "type":
                    raise
                bad = bad or e
        t = reg.get(args[0])
        if bad:
            raise bad
        if sub in ("stats", "check"):
            if sub == "check":
                t.check()
                return [], "OK"
            h, n, l, k = t.stats()
            return ["| height=%d" % h, "| nodes=%d" % n, "| leaves=%d" % l, "| keys=%d" % k], "OK"
        if sub == "bulkload":
            (k1, start), (k2, count) = lits
            if t.typ != "INTEGER":
                raise codec.type_err("bulkload needs an INTEGER tree")
            if k1 != "int" or k2 != "int" or count < 0 or not codec.INT64_MIN <= start <= codec.INT64_MAX \
                    or (count and start + count - 1 > codec.INT64_MAX):
                raise codec.type_err("bulkload takes an INTEGER start and a count with start + count - 1 in 64 bits")
            if not t.is_empty():
                raise codec.CodecError("constraint", "bulkload needs an empty tree")
            if count:
                t.bulkload(start, count)
            return [], "OK %d" % count
        if sub == "range":
            bounds = [None if l is None else codec.enc_key([t.typ], [codec.coerce(t.typ, l, False)]) for l in lits]
            rows = btmod.dec_key, t.range(*bounds)
            out = ["| %s|%d" % (codec.fmt_cell(t.typ, btmod.dec_key(t.typ, k)), v) for k, v in rows[1]]
            return out, "OK %d rows" % len(out)
        key = codec.enc_key([t.typ], [codec.coerce(t.typ, lits[0], False)])
        if sub == "delete":
            return [], "OK %d" % (1 if t.delete(key) else 0)
        if sub == "get":
            v = t.get(key)
            return (["| %d" % v], "OK 1 rows") if v is not None else ([], "OK 0 rows")
        kind, val = lits[1]
        if kind != "int" or not codec.INT64_MIN <= val <= codec.INT64_MAX:
            raise codec.type_err("a value is an INTEGER literal")
        t.insert(key, val)
        return [], "OK"

    def run(self, stdin):
        for raw in stdin:
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.syntax("request is not valid UTF-8")
                continue
            if not line.strip(" \t"):
                continue
            self.handle(line)
            if self.done:
                break


def main():
    args = parse_args(sys.argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    tmp = None
    data_dir = args.data_dir
    if not data_dir:
        tmp = tempfile.TemporaryDirectory(prefix="byodb-")
        data_dir = tmp.name
    try:
        pool_size = int(args.pool_size) if args.pool_size is not None else 256
        if pool_size < 1:
            raise ValueError("--pool-size must be a positive integer")
        eviction = args.eviction or "clock"
        if eviction not in ("clock", "lru"):
            raise ValueError("--eviction must be clock or lru")
        page_size = int(args.page_size) if args.page_size else None
        disk = pager.DiskManager(data_dir, page_size)
    except (pager.StartupError, ValueError, OSError) as e:
        print("byodb: cannot open database: %s" % e, file=sys.stderr)
        return 1
    srv = Server(args, sys.stdout)
    srv.disk = disk
    srv.pool = pool = poolmod.BufferPool(disk, pool_size, eviction)
    srv.heap = heap.Heap(pool)
    srv.catalog = catmod.Catalog(pool)
    srv.btrees = btmod.Registry(pool)
    try:
        srv.run(sys.stdin.buffer)
    finally:
        try:
            pool.flush()
        finally:
            disk.close()
        if tmp:
            tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
