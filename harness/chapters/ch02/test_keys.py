"""Chapter 2: order-preserving key encoding (Project P.5): a < b  iff  hex(key a) < hex(key b)."""
from dbtest import models, protocol
from dbtest.assertions import TestFailure
from dbtest.gen import INT64_MAX, INT64_MIN, make_rng, meta_literal, rand_unicode_text

BATCH = 400


def _expect(cond, msg, expected=None, actual=None):
    if not cond:
        raise TestFailure(msg, expected, actual)


def _keys(db, ctx, types, tuples):
    """Encode every tuple as a key; return the hex strings."""
    cmds = [".encode_key %s %s" % (",".join(types), " ".join(meta_literal(v) for v in t)) for t in tuples]
    out = []
    for i in range(0, len(cmds), BATCH):
        for cmd, r in zip(cmds[i:i + BATCH], db.send_pipelined(cmds[i:i + BATCH], timeout=max(ctx.timeout, 20))):
            _expect(r.ok and len(r.rows) == 1, cmd[:120], "| <hex>\nOK", r.text()[:200])
            h = protocol.parse_row(r.rows[0])[0]
            _expect(h is not None and len(h) % 2 == 0 and h == h.lower(), "key must be lowercase hex", "hex", h)
            out.append(h)
    return out


def _check_pairs(db, ctx, types, tuples, pairs):
    keys = _keys(db, ctx, types, tuples)
    order = [models.key_order(types, t) for t in tuples]
    for i, j in pairs:
        a, b = tuples[i], tuples[j]
        ka, kb = keys[i], keys[j]
        _expect((order[i] < order[j]) == (ka < kb) and (order[i] == order[j]) == (ka == kb),
                "key order for types %s" % ",".join(types),
                "%r %s %r" % (a, "<" if order[i] < order[j] else "==" if order[i] == order[j] else ">", b),
                "hex %s vs %s" % (ka[:60], kb[:60]))
    return keys


def _pairs(rng, n, count):
    return [(rng.randrange(n), rng.randrange(n)) for _ in range(count)] + [(i, i) for i in range(min(n, 20))]


INTS = [INT64_MIN, INT64_MIN + 1, -2**40, -2**32, -65536, -257, -256, -255, -128, -127, -2, -1,
        0, 1, 2, 127, 128, 255, 256, 257, 65536, 2**32, 2**40, INT64_MAX - 1, INT64_MAX]
REALS = [-1.7976931348623157e308, -1e300, -1e10, -1000.5, -2.0, -1.5, -1.0, -1e-10, -2.2250738585072014e-308,
         -5e-324, 0.0, 5e-324, 2.2250738585072014e-308, 1e-10, 0.5, 1.0, 1.5, 2.0, 1000.5, 1e10, 1e300,
         1.7976931348623157e308]
TEXTS = ["", "\x00", "\x00\x00", "\x00a", "\x01", "A", "a", "a\x00", "a\x00\x00", "a\x00b", "a\x01", "aa", "ab",
         "ab\x00", "abc", "abc\x00", "abd", "b", "z", "é", "日", "日本", "🙂"]


def test_integer_keys_are_ordered(ctx):
    """Across the whole signed range, including the boundaries where the sign flips."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    tuples = [(v,) for v in INTS] + [(rng.randint(-2**63, 2**63 - 1),) for _ in range(1500)] \
        + [(rng.randint(-1000, 1000),) for _ in range(1500)]
    _check_pairs(db, ctx, ["INTEGER"], tuples, _pairs(rng, len(tuples), 4000))
    keys = _keys(db, ctx, ["INTEGER"], [(v,) for v in INTS])
    _expect(keys == sorted(set(keys)), "sorted integers must give strictly increasing keys", "increasing", keys[:5])


def test_real_keys_are_ordered(ctx):
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    tuples = [(v,) for v in REALS] + [(rng.uniform(-10, 10),) for _ in range(800)] \
        + [(rng.uniform(-1, 1) * 10 ** rng.randint(-300, 300),) for _ in range(800)] \
        + [(float(rng.randint(-50, 50)),) for _ in range(400)]
    _check_pairs(db, ctx, ["REAL"], tuples, _pairs(rng, len(tuples), 4000))
    keys = _keys(db, ctx, ["REAL"], [(v,) for v in REALS])
    _expect(keys == sorted(set(keys)), "sorted reals must give strictly increasing keys", "increasing", keys[:5])


def test_negative_zero_equals_zero(ctx):
    """-0.0 == 0.0 as values, so their keys must be identical bytes."""
    db = ctx.new_db()
    a, b = _keys(db, ctx, ["REAL"], [(0.0,), (-0.0,)])
    _expect(a == b, "keys of 0.0 and -0.0", a, b)


def test_boolean_keys(ctx):
    db = ctx.new_db()
    f, t = _keys(db, ctx, ["BOOLEAN"], [(False,), (True,)])
    _expect(f < t, "false must sort before true", f, t)


def test_text_keys_are_ordered(ctx):
    """Byte-wise (UTF-8) order, including strings that are prefixes of each other and embedded NULs."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    tuples = [(s,) for s in TEXTS] + [(rand_unicode_text(rng, 8),) for _ in range(1500)]
    pool = "ab\x00é"
    tuples += [("".join(rng.choice(pool) for _ in range(rng.randint(0, 5))),) for _ in range(1500)]
    _check_pairs(db, ctx, ["TEXT"], tuples, _pairs(rng, len(tuples), 4000))
    keys = _keys(db, ctx, ["TEXT"], [(s,) for s in TEXTS])
    _expect(keys == sorted(set(keys)), "listed strings must give strictly increasing keys", "increasing", "?")


def test_text_prefix_cases(ctx):
    """AGENTS.md: "ab" < "ab\\0" < "abc"; and the same must hold with a column after the text."""
    db = ctx.new_db()
    k = _keys(db, ctx, ["TEXT"], [("ab",), ("ab\x00",), ("abc",)])
    _expect(k[0] < k[1] < k[2], 'order of "ab", "ab\\0", "abc"', "increasing", k)
    # In a composite key, the text column must not bleed into the next column.
    seq = [("a", 5), ("a", 9), ("a\x00", -9), ("a\x00", 0), ("aa", INT64_MIN), ("ab", 0), ("b", INT64_MIN)]
    k = _keys(db, ctx, ["TEXT", "INTEGER"], seq)
    _expect(k == sorted(set(k)) and list(k) == sorted(k), "composite (TEXT, INTEGER) order", "increasing", k)
    seq = [("", 7), ("\x00", -1), ("\x00\x00", -1), ("a", -100), ("a", 100)]
    k = _keys(db, ctx, ["TEXT", "INTEGER"], seq)
    _expect(list(k) == sorted(set(k)), "composite order with NUL in the text", "increasing", k)


def test_null_sorts_before_every_value(ctx):
    db = ctx.new_db()
    for typ, vals in [("INTEGER", [INT64_MIN, 0]), ("REAL", [-1e308, 0.0]), ("TEXT", ["", "a"]),
                      ("BOOLEAN", [False, True])]:
        keys = _keys(db, ctx, [typ], [(None,)] + [(v,) for v in vals])
        _expect(keys[0] < min(keys[1:]), "NULL must sort first for %s" % typ, "NULL < values", keys)
    a, b = _keys(db, ctx, ["INTEGER", "INTEGER"], [(None, 5), (None, 5)])
    _expect(a == b, "equal keys for equal NULL-containing tuples", a, b)


def test_composite_keys_random(ctx):
    """Random type lists of 1 to 4 columns, values from small pools so prefixes often tie."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    pools = {"INTEGER": [None, INT64_MIN, -1, 0, 1, 255, 256, INT64_MAX],
             "REAL": [None, -1e300, -0.0, 0.0, 0.5, 1e-300, 1e300],
             "TEXT": [None, "", "a", "a\x00", "ab", "abc", "b", "é"],
             "BOOLEAN": [None, False, True]}
    for _ in range(12):
        types = [rng.choice(list(pools)) for _ in range(rng.randint(1, 4))]
        tuples = [tuple(rng.choice(pools[t]) if rng.random() < 0.85 else
                        (rng.randint(-5, 5) if t == "INTEGER" else rng.uniform(-3, 3) if t == "REAL" else
                         rand_unicode_text(rng, 4) if t == "TEXT" else rng.random() < .5)
                        for t in types) for _ in range(150)]
        _check_pairs(db, ctx, types, tuples, _pairs(rng, len(tuples), 600))


def test_composite_leftmost_prefix_property(ctx):
    """Equal first columns put keys next to each other: sorting by key equals sorting by tuple."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    types = ["INTEGER", "TEXT", "INTEGER"]
    tuples = [(rng.randint(-2, 2), rng.choice(["", "a", "a\x00", "ab", "b"]), rng.randint(-3, 3))
              for _ in range(600)]
    keys = _keys(db, ctx, types, tuples)
    by_key = [t for _, t in sorted(zip(keys, tuples), key=lambda p: p[0])]
    by_tuple = sorted(tuples, key=lambda t: models.key_order(types, t))
    _expect(by_key == by_tuple, "sorting by key hex must equal sorting by tuple", by_tuple[:5], by_key[:5])


def test_key_size_budget(ctx):
    """Each column costs a tag byte plus 8 (INTEGER, REAL), 1 (BOOLEAN) or at most 2*len+2 (TEXT)."""
    rng = make_rng(ctx.seed)
    db = ctx.new_db()
    for _ in range(100):
        types = [rng.choice(["INTEGER", "REAL", "TEXT", "BOOLEAN"]) for _ in range(rng.randint(1, 5))]
        vals = tuple(None if rng.random() < .2 else
                     rng.randint(-10**9, 10**9) if t == "INTEGER" else rng.uniform(-9, 9) if t == "REAL" else
                     rand_unicode_text(rng, 12) if t == "TEXT" else rng.random() < .5 for t in types)
        (h,) = _keys(db, ctx, types, [vals])
        _expect(len(h) // 2 <= models.key_budget(types, vals), "key size for %s" % ",".join(types),
                "<= %d bytes" % models.key_budget(types, vals), len(h) // 2)


def test_key_errors(ctx):
    db = ctx.new_db()
    for cmd, cat in [(".encode_key INTEGER 1.5", "type"), (".encode_key INTEGER,TEXT 1", "type"),
                     (".encode_key INTEGER 1 2", "type"), (".encode_key TEXT 7", "type"),
                     (".encode_key INTEGER,NOPE 1 2", "type"), (".encode_key INTEGER", "syntax"),
                     (".encode_key INTEGER 'x", "syntax"), (".encode_key REAL nan", "syntax")]:
        r = db.send(cmd)
        _expect(r.kind == "ERR" and r.category == cat and not r.rows, cmd, "ERR " + cat, r.text())
    _expect(db.send(".ping").status == "OK pong", "database died")
