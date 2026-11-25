"""Chapter 2: value, row and key codecs, plus meta-command literal parsing. Stdlib only."""
import math
import re
import struct

INT64_MIN, INT64_MAX = -2**63, 2**63 - 1
TYPES = ("INTEGER", "REAL", "TEXT", "BOOLEAN")
_HEX = re.compile(r"^(?:[0-9a-f]{2})*$")
_INT = re.compile(r"^-?[0-9]+$")
_REAL = re.compile(r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")


class CodecError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def syntax(msg):
    return CodecError("syntax", msg)


def type_err(msg):
    return CodecError("type", msg)


# ---------------------------------------------------------------- literals

def tokenize(s):
    """Split on spaces/tabs; quoted ('..' with '' escapes) and x'..' tokens may contain spaces."""
    toks, i, n = [], 0, len(s)
    while i < n:
        if s[i] in " \t":
            i += 1
            continue
        j = i
        if s[i] == "'" or (s[i] == "x" and s[i + 1:i + 2] == "'"):
            j = i + (1 if s[i] == "'" else 2)
            while True:
                k = s.find("'", j)
                if k < 0:
                    raise syntax("unterminated string literal")
                if s[k + 1:k + 2] == "'":
                    j = k + 2
                    continue
                j = k + 1
                break
            if j < n and s[j] not in " \t":
                raise syntax("unexpected text after string literal")
        else:
            while j < n and s[j] not in " \t":
                if s[j] == "'":
                    raise syntax("stray quote")
                j += 1
        toks.append(s[i:j])
        i = j
    return toks


def parse_literal(tok):
    """Return (kind, value) with kind in null/int/real/text/bool. Raises syntax / type errors."""
    if tok == "NULL":
        return ("null", None)
    if tok == "true":
        return ("bool", True)
    if tok == "false":
        return ("bool", False)
    if tok.startswith("'"):
        return ("text", tok[1:-1].replace("''", "'"))
    if tok.startswith("x'"):
        h = tok[2:-1]
        if not _HEX.match(h):
            raise syntax("bad hex text literal")
        try:
            return ("text", bytes.fromhex(h).decode("utf-8"))
        except UnicodeDecodeError:
            raise type_err("hex text literal is not valid UTF-8")
    if _INT.match(tok):
        return ("int", int(tok))
    if _REAL.match(tok):
        return ("real", tok)
    raise syntax("not a literal: %s" % tok[:40])


def coerce(typ, lit, allow_null):
    kind, v = lit
    if kind == "null":
        if allow_null:
            return None
        raise type_err("NULL has no standalone encoding")
    if typ == "INTEGER":
        if kind != "int":
            raise type_err("expected an INTEGER literal")
        if not INT64_MIN <= v <= INT64_MAX:
            raise type_err("INTEGER out of range")
        return v
    if typ == "REAL":
        if kind not in ("int", "real"):
            raise type_err("expected a REAL literal")
        try:
            f = float(v)
        except OverflowError:
            raise type_err("REAL out of range")
        if math.isinf(f) or math.isnan(f):
            raise type_err("REAL out of range")
        return f
    if typ == "BOOLEAN":
        if kind != "bool":
            raise type_err("expected true or false")
        return v
    if typ == "TEXT":
        if kind != "text":
            raise type_err("expected a text literal")
        return v
    raise type_err("unknown type %s" % typ[:20])


def parse_types(s):
    ts = s.split(",")
    for t in ts:
        if t == "":
            raise type_err("empty type name")
        if t not in TYPES:
            raise type_err("unknown type %s" % t[:20])
    return ts


def parse_hex(tok):
    if not _HEX.match(tok):
        raise syntax("hex argument must be lowercase hex with an even number of digits")
    return bytes.fromhex(tok)


# ---------------------------------------------------------------- varint

def enc_uvarint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def dec_uvarint(buf, pos=0):
    """Return (value, new_pos). Rejects truncated, over-long and non-canonical varints."""
    val, shift, start = 0, 0, pos
    while True:
        if pos >= len(buf):
            raise type_err("truncated varint")
        b = buf[pos]
        pos += 1
        if pos - start > 10:
            raise type_err("varint longer than 10 bytes")
        if pos - start == 10 and b > 1:
            raise type_err("varint overflows 64 bits")
        val |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            if b == 0 and pos - start > 1:
                raise type_err("non-canonical varint")
            return val, pos


def zigzag(n):
    return ((n << 1) ^ (n >> 63)) & 0xFFFFFFFFFFFFFFFF


def unzigzag(z):
    return (z >> 1) ^ -(z & 1)


# ---------------------------------------------------------------- values

def enc_value(typ, v):
    if typ == "VARINT":
        return enc_uvarint(v)
    if typ == "INTEGER":
        return enc_uvarint(zigzag(v))
    if typ == "REAL":
        return struct.pack("<d", v)
    if typ == "BOOLEAN":
        return b"\x01" if v else b"\x00"
    b = v.encode("utf-8")
    return enc_uvarint(len(b)) + b


def dec_value(typ, buf, pos=0):
    if typ == "VARINT":
        return dec_uvarint(buf, pos)
    if typ == "INTEGER":
        z, pos = dec_uvarint(buf, pos)
        return unzigzag(z), pos
    if typ == "REAL":
        if pos + 8 > len(buf):
            raise type_err("truncated REAL")
        (f,) = struct.unpack("<d", buf[pos:pos + 8])
        if math.isnan(f) or math.isinf(f):
            raise type_err("REAL must be finite")
        return f, pos + 8
    if typ == "BOOLEAN":
        if pos >= len(buf) or buf[pos] > 1:
            raise type_err("bad BOOLEAN byte")
        return buf[pos] == 1, pos + 1
    n, pos = dec_uvarint(buf, pos)
    if pos + n > len(buf):
        raise type_err("truncated TEXT")
    try:
        return buf[pos:pos + n].decode("utf-8"), pos + n
    except UnicodeDecodeError:
        raise type_err("TEXT is not valid UTF-8")


def fmt_cell(typ, v):
    if v is None:
        return "\\N"
    if typ == "BOOLEAN":
        return "true" if v else "false"
    if typ == "REAL":
        return repr(v)
    if typ == "TEXT":
        return v.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")
    return str(v)


# ---------------------------------------------------------------- rows

def enc_row(types, vals):
    n = len(types)
    bitmap = bytearray((n + 7) // 8)
    body = bytearray()
    for i, (t, v) in enumerate(zip(types, vals)):
        if v is None:
            bitmap[i // 8] |= 1 << (i % 8)
        else:
            body += enc_value(t, v)
    return bytes(bitmap) + bytes(body)


def dec_row(types, buf):
    n = len(types)
    nb = (n + 7) // 8
    if len(buf) < nb:
        raise type_err("row shorter than its null bitmap")
    pos, out = nb, []
    for i, t in enumerate(types):
        if buf[i // 8] >> (i % 8) & 1:
            out.append(None)
        else:
            v, pos = dec_value(t, buf, pos)
            out.append(v)
    if n % 8 and buf[nb - 1] >> (n % 8):
        raise type_err("nonzero padding bits in null bitmap")
    if pos != len(buf):
        raise type_err("trailing bytes after row")
    return out


# ---------------------------------------------------------------- keys

def enc_key_part(typ, v):
    if v is None:
        return b"\x00"
    if typ == "INTEGER":
        return b"\x01" + struct.pack(">Q", (v + (1 << 63)) & 0xFFFFFFFFFFFFFFFF)
    if typ == "REAL":
        if v == 0.0:
            v = 0.0  # -0.0 and 0.0 are equal, so they must have equal keys
        (bits,) = struct.unpack(">Q", struct.pack(">d", v))
        bits = (~bits & 0xFFFFFFFFFFFFFFFF) if bits >> 63 else bits | (1 << 63)
        return b"\x01" + struct.pack(">Q", bits)
    if typ == "BOOLEAN":
        return b"\x01" + (b"\x01" if v else b"\x00")
    return b"\x01" + v.encode("utf-8").replace(b"\x00", b"\x00\xff") + b"\x00\x00"


def enc_key(types, vals):
    return b"".join(enc_key_part(t, v) for t, v in zip(types, vals))
