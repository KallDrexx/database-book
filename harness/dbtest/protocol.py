"""Parsing of the line protocol (AGENTS.md section 4.2 and 4.5)."""
import re

NULL = None
_TAG = re.compile(r"^\[s(\d+)\] ?(.*)$", re.S)
ERR_CATEGORIES = ("syntax", "name", "type", "constraint", "capacity", "io",
                  "readonly", "txn", "deadlock", "conflict", "replication")


def is_status(line):
    return (line == "OK" or line.startswith("OK ") or line == "WAIT"
            or line.startswith("ERR ") or line == "ERR")


def is_row(line):
    return line.startswith("| ") or line == "|"


def split_tag(line):
    """Return (session, text) for a '[sN] ' prefixed line, else (None, line)."""
    m = _TAG.match(line)
    if m:
        return int(m.group(1)), m.group(2)
    return None, line


def split_columns(body):
    """Split a row body on unescaped '|' and unescape each cell. NULL -> None."""
    cells, cur, i, raw_cur = [], [], 0, []
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            n = body[i + 1]
            raw_cur.append(c + n)
            cur.append({"\\": "\\", "|": "|", "n": "\n", "N": "\x00NULL"}.get(n, c + n))
            i += 2
            continue
        if c == "|":
            cells.append(_finish(cur, raw_cur))
            cur, raw_cur = [], []
        else:
            cur.append(c)
            raw_cur.append(c)
        i += 1
    cells.append(_finish(cur, raw_cur))
    return cells


def _finish(cur, raw):
    if "".join(raw) == "\\N":
        return NULL
    return "".join(cur).replace("\x00NULL", "\\N")


def parse_row(line):
    """'| a|b' -> ['a', 'b']  (None for \\N)."""
    if not is_row(line):
        raise ValueError("not a row line: %r" % line)
    return split_columns(line[2:])


def escape_text(s):
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


def format_cell(v):
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return repr(v)
    return escape_text(str(v))


def format_row(values):
    return "| " + "|".join(format_cell(v) for v in values)


def parse_status(line):
    """Return (kind, category, detail): kind in OK/ERR/WAIT."""
    if line == "WAIT":
        return "WAIT", None, ""
    if line.startswith("OK"):
        return "OK", None, line[2:].strip()
    if line.startswith("ERR"):
        rest = line[3:].strip()
        cat, _, msg = rest.partition(":")
        return "ERR", cat.strip(), msg.strip()
    raise ValueError("not a status line: %r" % line)
