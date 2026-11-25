"""Chapter 2: value and row codecs (AGENTS.md section 3, chapter 2; Project P.3 to P.6)."""
import struct

from dbtest import models, protocol
from dbtest.assertions import TestFailure
from dbtest.gen import (INT64_MAX, INT64_MIN, make_rng, meta_literal, rand_int, rand_real,
                        rand_unicode_text)

BATCH = 400


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def _hex(resp, what):
    _expect(resp.ok and len(resp.rows) == 1, "%s: expected one row and OK" % what, "| <hex>\nOK",
            resp.text())
    cells = protocol.parse_row(resp.rows[0])
    _expect(len(cells) == 1 and cells[0] is not None, "%s: one hex cell" % what, "| <hex>", resp.rows)
    h = cells[0]
    _expect(len(h) % 2 == 0 and all(c in "0123456789abcdef" for c in h),
            "%s: output must be lowercase hex with an even digit count" % what, "lowercase hex", h)
    return h


def _cells(resp, what):
    _expect(resp.ok and len(resp.rows) == 1, "%s: expected one row and OK" % what, "| ...\nOK",
            resp.text())
    return protocol.parse_row(resp.rows[0])


def _batched(db, cmds, ctx):
    out = []
    for i in range(0, len(cmds), BATCH):
        out += db.send_pipelined(cmds[i:i + BATCH], timeout=max(ctx.timeout, 20))
    return out


def _convert(typ, cell):
    if cell is None:
        return None
    return {"INTEGER": int, "REAL": float, "TEXT": str, "BOOLEAN": lambda c: c == "true"}[typ](cell)


def _same(typ, a, b):
    """Equality of decoded values; REAL must also keep the sign of zero."""
    if typ == "REAL" and a is not None and b is not None:
        return a == b and struct.pack(">d", a) == struct.pack(">d", b)
    return a == b


def _rand_val(rng, typ, null_p=0.0):
    if null_p and rng.random() < null_p:
        return None
    if typ == "INTEGER":
        return rand_int(rng, 0.3)
    if typ == "REAL":
        return rand_real(rng)
    if typ == "BOOLEAN":
        return rng.random() < 0.5
    return rand_unicode_text(rng, 30)


# --------------------------------------------------------------------------- varints and integers

def test_varint_matches_appendix_c_random(ctx):
    """Random unsigned values of every bit length encode to the Appendix C bytes and decode back."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    vals = [0, 1, 127, 128, 255, 256, 16383, 16384, 2**32 - 1, 2**32, 2**63, 2**64 - 1]
    vals += [rng.getrandbits(rng.randint(1, 64)) for _ in range(600)]
    resps = _batched(db, [".encode VARINT %d" % v for v in vals], ctx)
    for v, r in zip(vals, resps):
        _expect(_hex(r, "VARINT %d" % v) == models.uvarint(v).hex(), "VARINT %d bytes" % v,
                models.uvarint(v).hex(), r.text())
    resps = _batched(db, [".decode VARINT %s" % models.uvarint(v).hex() for v in vals], ctx)
    for v, r in zip(vals, resps):
        _expect(_cells(r, "decode VARINT") == [str(v)], "decode VARINT %d" % v, [str(v)], r.text())


def test_integer_is_zigzag_varint_random(ctx):
    """Every INTEGER, signed, is the zigzag varint of Appendix C.1 and decodes back."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    vals = [0, 1, -1, 2, -2, 63, -64, 64, -65, INT64_MAX, INT64_MIN, INT64_MAX - 1, INT64_MIN + 1]
    vals += [rng.randint(-(1 << rng.randint(1, 63)), 1 << rng.randint(1, 63)) for _ in range(600)]
    vals = [max(INT64_MIN, min(INT64_MAX, v)) for v in vals]
    resps = _batched(db, [".encode INTEGER %d" % v for v in vals], ctx)
    for v, r in zip(vals, resps):
        want = models.int_encoding(v).hex()
        _expect(_hex(r, "INTEGER %d" % v) == want, "INTEGER %d bytes" % v, want, r.text())
    resps = _batched(db, [".decode INTEGER %s" % models.int_encoding(v).hex() for v in vals], ctx)
    for v, r in zip(vals, resps):
        _expect(_cells(r, "decode INTEGER") == [str(v)], "decode INTEGER %d" % v, [str(v)], r.text())


# --------------------------------------------------------------------------- scalar round trips

def _round_trip(db, typ, values, ctx):
    encs = _batched(db, [".encode %s %s" % (typ, meta_literal(v)) for v in values], ctx)
    hexes = [_hex(r, ".encode %s %r" % (typ, v)) for r, v in zip(encs, values)]
    decs = _batched(db, [".decode %s %s" % (typ, h) for h in hexes], ctx)
    for v, h, r in zip(values, hexes, decs):
        got = _convert(typ, _cells(r, ".decode %s %s" % (typ, h))[0])
        _expect(_same(typ, got, v), ".decode(.encode(%r)) for %s" % (v, typ), repr(v), repr(got))
    return hexes


def test_boolean_round_trip(ctx):
    db = ctx.new_db()
    hexes = _round_trip(db, "BOOLEAN", [True, False], ctx)
    _expect(hexes[0] != hexes[1], "true and false must encode differently", "different", hexes)
    _expect(all(len(h) // 2 <= 1 for h in hexes), "BOOLEAN needs at most 1 byte", "<= 1 byte", hexes)


def test_real_round_trip(ctx):
    """Edge values and random doubles round-trip exactly, including the sign of zero."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    vals = [0.0, -0.0, 1.0, -1.0, 0.1, 1.5, -2.25, 5e-324, -5e-324, 2.2250738585072014e-308,
            1.7976931348623157e308, -1.7976931348623157e308, 1e15, 123456789.123456789,
            3.141592653589793, 1e-300]
    vals += [rand_real(rng) for _ in range(300)]
    vals += [struct.unpack(">d", struct.pack(">Q", rng.getrandbits(64)))[0] for _ in range(300)]
    vals = [v for v in vals if v == v and abs(v) != float("inf")]
    hexes = _round_trip(db, "REAL", vals, ctx)
    _expect(all(len(h) // 2 <= 8 for h in hexes), "REAL needs at most 8 bytes", "<= 8 bytes",
            max(len(h) // 2 for h in hexes))
    r = db.send(".decode REAL " + hexes[1])
    _expect(_cells(r, "-0.0")[0].startswith("-"), "-0.0 must come back with its sign",
            "-0.0", r.text())


def test_real_accepts_integer_and_odd_literal_forms(ctx):
    """REAL literals: integers, 1., .5 and exponents all name the same doubles as Python reads."""
    db = ctx.new_db()
    for lit, v in [("3", 3.0), ("-7", -7.0), ("1.", 1.0), (".5", 0.5), ("-.5", -0.5), ("1e3", 1000.0),
                   ("1E-3", 0.001), ("2.5e+2", 250.0), ("-0", 0.0), ("-0.0", -0.0)]:
        r = db.send(".encode REAL " + lit)
        h = _hex(r, "REAL " + lit)
        got = _cells(db.send(".decode REAL " + h), "decode")[0]
        _expect(float(got) == v, "REAL literal %s" % lit, v, got)


def test_text_round_trip(ctx):
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    vals = ["", "a", "abc", "it's", "''", "a|b", "back\\slash", "\\N", "\\n", "tab\there",
            "é", "日本語", "🙂", "a\x00b", "\x00", "line\nbreak", " ", "\u0001",
            "é", "𝄞", "x" * 300, "é" * 200]
    vals += [rand_unicode_text(rng, 40) for _ in range(500)]
    hexes = _round_trip(db, "TEXT", vals, ctx)
    for v, h in zip(vals, hexes):
        _expect(len(h) // 2 <= models.value_budget("TEXT", v), "TEXT size budget for %r" % v[:20],
                "<= %d bytes" % models.value_budget("TEXT", v), len(h) // 2)
    _expect(len(set(hexes)) == len(set(vals)), "distinct strings need distinct encodings",
            len(set(vals)), len(set(hexes)))


def test_text_literal_forms(ctx):
    """'' escapes a quote; x'hex' spells arbitrary UTF-8 bytes (NUL, newline) in a literal."""
    db = ctx.new_db()
    a = _hex(db.send(".encode TEXT 'it''s'"), "quote")
    b = _hex(db.send(".encode TEXT x'" + "it's".encode().hex() + "'"), "hex")
    _expect(a == b, "'it''s' and x'69742773' are the same text", a, b)
    r = db.send(".decode TEXT " + a)
    _expect(_cells(r, "decode")[0] == "it's", "decoded text", "it's", r.text())
    e = _hex(db.send(".encode TEXT ''"), "empty")
    _expect(_cells(db.send(".decode TEXT " + e), "decode")[0] == "", "empty text", "", e)
    _expect(_hex(db.send(".encode TEXT x''"), "x''") == e, "x'' is the empty text", e, "?")
    n = _hex(db.send(".encode TEXT x'6100" + "62'"), "nul")
    r = db.send(".decode TEXT " + n)
    _expect(r.ok and r.rows == ["| a\x00b"], "NUL is a legal character in TEXT", "| a\\x00b", r.rows)
    nl = _hex(db.send(".encode TEXT x'610a62'"), "newline")
    r = db.send(".decode TEXT " + nl)
    _expect(r.ok and r.rows == ["| a\\nb"], "newline is written \\n in a row", "| a\\nb", r.rows)
    sp = _hex(db.send(".encode TEXT 'two  spaces '"), "spaces")
    _expect(_cells(db.send(".decode TEXT " + sp), "d")[0] == "two  spaces ",
            "spaces inside a quoted literal are kept", "two  spaces ", "?")
    # Arguments may be separated by several spaces or tabs (Project P.2).
    r = db.send(".encode_row INTEGER,TEXT  \t 7\t  'a b'")
    w = _hex(db.send(".encode_row INTEGER,TEXT 7 'a b'"), "row")
    _expect(_hex(r, "spaces and tabs") == w, "spaces and tabs separate arguments", w, r.text())


def test_standalone_size_budgets(ctx):
    """Small integers take one byte, wider ones more (Project P.6); empty TEXT is at most 1 byte."""
    db = ctx.new_db()
    for v in [0, -1, 63, -64]:
        _expect(len(_hex(db.send(".encode INTEGER %d" % v), "int")) == 2, "INTEGER %d is 1 byte" % v)
    for v in [64, -65, 8191, -8192]:
        _expect(len(_hex(db.send(".encode INTEGER %d" % v), "int")) == 4, "INTEGER %d is 2 bytes" % v)
    _expect(len(_hex(db.send(".encode INTEGER %d" % INT64_MIN), "min")) == 20, "INT64_MIN is 10 bytes")
    _expect(len(_hex(db.send(".encode TEXT ''"), "empty text")) // 2 <= 1, "empty TEXT is at most 1 byte")


def test_nan_and_infinity_are_rejected(ctx):
    """REAL holds finite doubles only: NaN and infinity have no literal, and overflow is an error."""
    db = ctx.new_db()
    for lit in ["nan", "NaN", "NAN", "-nan", "inf", "-inf", "Infinity", "-Infinity"]:
        r = db.send(".encode REAL " + lit)
        _expect(r.kind == "ERR" and r.category == "syntax", "REAL " + lit, "ERR syntax", r.status)
    for lit in ["1e999", "-1e999", "1" + "0" * 400]:
        r = db.send(".encode REAL " + lit)
        _expect(r.kind == "ERR" and r.category == "type", "REAL " + lit[:12], "ERR type", r.status)
    _expect(db.send(".ping").status == "OK pong", "database died")


def test_scalar_decoders_reject_damage(ctx):
    """Truncated and over-long INTEGER bytes are ERR type; non-hex arguments are ERR syntax."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    for _ in range(100):
        v = rand_int(rng, 0.2)
        h = models.int_encoding(v).hex()
        if len(h) > 2:
            r = db.send(".decode INTEGER " + h[:-2])
            _expect(r.kind == "ERR" and r.category == "type", "truncated INTEGER %d" % v, "ERR type",
                    r.status)
        r = db.send(".decode INTEGER " + h + "00")
        _expect(r.kind == "ERR" and r.category == "type", "trailing byte after INTEGER %d" % v,
                "ERR type", r.status)
    for bad in ["0g", "ABCD", "abc", "0x01", "-1"]:
        r = db.send(".decode INTEGER " + bad)
        _expect(r.kind == "ERR" and r.category == "syntax", "hex %r" % bad, "ERR syntax", r.status)


# --------------------------------------------------------------------------- rows

def _rand_schema(rng, max_cols):
    return [rng.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"]) for _ in range(rng.randint(1, max_cols))]


def test_row_round_trip_random(ctx):
    """Rows of mixed types with NULLs decode to what was encoded and stay within the size budget."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    cases = []
    for _ in range(500):
        types = _rand_schema(rng, 20)
        cases.append((types, [_rand_val(rng, t, 0.3) for t in types]))
    for n in (8, 9, 16, 17, 63, 64, 65):  # bitmap byte boundaries
        types = [rng.choice(["INTEGER", "TEXT"]) for _ in range(n)]
        cases.append((types, [_rand_val(rng, t, 0.5) for t in types]))
    encs = _batched(db, [".encode_row %s %s" % (",".join(t), " ".join(meta_literal(v) for v in vals))
                         for t, vals in cases], ctx)
    hexes = []
    for (t, vals), r in zip(cases, encs):
        hexes.append(_hex(r, ".encode_row %s" % ",".join(t)))
        size = len(hexes[-1]) // 2
        _expect(size <= models.row_budget(t, vals), "row size budget for %s" % ",".join(t),
                "<= %d bytes" % models.row_budget(t, vals), size)
    decs = _batched(db, [".decode_row %s %s" % (",".join(t), h) for (t, _), h in zip(cases, hexes)], ctx)
    for (t, vals), r in zip(cases, decs):
        _expect(r.ok and len(r.rows) == 1, "decode_row must give exactly one row", "| ...\nOK", r.text())
        cells = protocol.parse_row(r.rows[0])
        _expect(len(cells) == len(t), "column count", len(t), len(cells))
        got = [_convert(ty, c) for ty, c in zip(t, cells)]
        _expect(all(_same(ty, g, v) for ty, g, v in zip(t, got, vals)),
                "row round trip for types %s" % ",".join(t), repr(vals), repr(got))
        if "REAL" not in t:  # exact text form of the row line
            want = protocol.format_row(vals)
            _expect(r.rows[0] == want, "row line format", want, r.rows[0])


def test_all_null_rows_are_header_only(ctx):
    """An all-NULL row of n columns is at most ceil(n/8) bytes, whatever the column types."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    for n in list(range(1, 25)) + [31, 32, 33, 64, 65, 100, 255]:
        types = [rng.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"]) for _ in range(n)]
        r = db.send(".encode_row %s %s" % (",".join(types), " ".join(["NULL"] * n)))
        h = _hex(r, "all-NULL row of %d" % n)
        _expect(len(h) // 2 <= (n + 7) // 8, "all-NULL row of %d columns" % n,
                "<= %d bytes" % ((n + 7) // 8), len(h) // 2)
        d = db.send(".decode_row %s %s" % (",".join(types), h))
        _expect(d.ok and d.rows == ["| " + "|".join(["\\N"] * n)], "all-NULL row decodes", "all \\N",
                d.text())


def test_rows_of_small_integers_are_compact(ctx):
    """Varints pay off: 40 integers in -64..63 fit in ceil(40/8) + 40 bytes; wide ones may take 10 each."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    n = 40
    small = [rng.randint(-64, 63) for _ in range(n)]
    r = db.send(".encode_row %s %s" % (",".join(["INTEGER"] * n), " ".join(map(str, small))))
    _expect(len(_hex(r, "small ints")) // 2 <= (n + 7) // 8 + n, "small-integer row size",
            "<= %d" % ((n + 7) // 8 + n), len(_hex(r, "x")) // 2)
    wide = [rng.choice([INT64_MIN, INT64_MAX]) for _ in range(n)]
    r2 = db.send(".encode_row %s %s" % (",".join(["INTEGER"] * n), " ".join(map(str, wide))))
    _expect(len(_hex(r2, "wide ints")) // 2 <= (n + 7) // 8 + 10 * n, "wide-integer row size", "<= max", "?")
    d = db.send(".decode_row %s %s" % (",".join(["INTEGER"] * n), _hex(r2, "w")))
    _expect(d.rows == [protocol.format_row(wide)], "wide row round trip", protocol.format_row(wide), d.rows)


def test_row_errors(ctx):
    """Arity and type mismatches are ERR type; damaged row bytes are ERR type; nothing crashes."""
    db = ctx.new_db()
    for cmd in [".encode_row INTEGER,TEXT 1", ".encode_row INTEGER 1 'x'", ".encode_row INTEGER,TEXT 'a' 1",
                ".encode_row INTEGER,BOOLEAN 1 1", ".encode_row REAL,TEXT 1.5 NULL 3"]:
        r = db.send(cmd)
        _expect(r.kind == "ERR" and r.category == "type" and not r.rows, cmd, "ERR type", r.text())
    h = _hex(db.send(".encode_row INTEGER,REAL 300 1.5"), "row")
    for bad, why in [(h + "00", "trailing byte"), (h[:-2], "truncated")]:
        r = db.send(".decode_row INTEGER,REAL " + bad)
        _expect(r.kind == "ERR" and r.category == "type", "decode_row with %s" % why, "ERR type", r.status)
    for types, why in [("INTEGER,REAL,REAL", "a schema with one column too many"),
                       ("INTEGER", "a schema with one column too few")]:
        r = db.send(".decode_row %s %s" % (types, h))
        _expect(r.kind == "ERR" and r.category == "type", "decode_row with " + why, "ERR type", r.status)
    _expect(db.send(".ping").status == "OK pong", "database died")


def test_large_text_value(ctx):
    """A 200 KiB TEXT round-trips through a value and a row (linear-time encode and decode)."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    s = "".join(rng.choice("abcdé日🙂 '|\\") for _ in range(200_000))
    big = max(ctx.timeout, 20)
    h = _hex(db.send(".encode TEXT " + meta_literal(s), timeout=big), "big text")
    r = db.send(".decode TEXT " + h, timeout=big)
    _expect(r.ok and protocol.parse_row(r.rows[0]) == [s], "big TEXT round trip")
    h = _hex(db.send(".encode_row INTEGER,TEXT,BOOLEAN NULL %s true" % meta_literal(s), timeout=big), "row")
    r = db.send(".decode_row INTEGER,TEXT,BOOLEAN " + h, timeout=big)
    _expect(r.ok and protocol.parse_row(r.rows[0]) == [None, s, "true"], "big TEXT in a row")
