"""Seeded generators for values and workloads."""
import random

INT64_MIN, INT64_MAX = -2**63, 2**63 - 1
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789 _-'|\\é日本🙂"


def make_rng(seed):
    return random.Random(seed)


def rand_int(rng, edge=0.1):
    if rng.random() < edge:
        return rng.choice([INT64_MIN, INT64_MAX, 0, 1, -1, 127, 128, -128, 2**31, -2**31])
    return rng.randint(-10**6, 10**6)


def rand_text(rng, maxlen=20):
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, maxlen)))


def rand_real(rng):
    return rng.choice([0.0, -0.0, 1.5, -2.25, 1e300, 5e-324]) if rng.random() < .1 \
        else rng.uniform(-1e6, 1e6)


def sql_quote(s):
    return "'" + s.replace("'", "''") + "'"


def literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return sql_quote(v)
    return repr(v)


def rand_value(rng, typ, null_p=0.0):
    if null_p and rng.random() < null_p:
        return None
    return {"INTEGER": rand_int, "TEXT": rand_text, "REAL": rand_real,
            "BOOLEAN": lambda r: r.random() < .5}[typ](rng)


def rand_ops(rng, n, key_space, kinds=("insert", "update", "delete")):
    """Yield (kind, key) operations over a bounded key space."""
    for _ in range(n):
        yield rng.choice(kinds), rng.randrange(key_space)


def meta_literal(v):
    """Literal for a meta-command argument. TEXT that holds NUL, newline or CR uses x'hex'."""
    if isinstance(v, str) and any(c in v for c in "\x00\n\r"):
        return "x'" + v.encode("utf-8").hex() + "'"
    return literal(v)


def rand_unicode_text(rng, maxlen=20):
    """Text with multi-byte characters, quotes, pipes, backslashes and (sometimes) NUL/newline."""
    pool = list("abcXYZ 019'|\\") + ["é", "ß", "日", "本", "🙂", "\x00", "\n", " ", "\u0001"]
    return "".join(rng.choice(pool) for _ in range(rng.randint(0, maxlen)))
