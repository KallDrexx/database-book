"""Chapter 18 helpers: parse the output of EXPLAIN into a tree, and query it.

An EXPLAIN reply is one row line per operator: two spaces of indentation per level, then `Name(detail)`, then optionally a
space and annotations that this harness ignores (chapter 19 adds `rows=<n>`). The harness reads only the operator names, the
tree shape, and, for scans and index joins, the detail `<table>` or `<table>.<index>`; the detail of every other operator is
free text.
"""
import re

from .assertions import TestFailure

NAME = re.compile(r"[A-Za-z]+\Z")
SCANS = ("SeqScan", "IndexScan")
JOINS = ("NestedLoopJoin", "BlockNestedLoopJoin", "IndexNestedLoopJoin", "HashJoin")
KNOWN = SCANS + JOINS + ("Filter", "Project", "Limit", "Sort", "TopN", "HashDistinct", "HashAggregate", "SortAggregate", "Empty")


class Node:
    def __init__(self, name, detail, note, depth):
        self.name, self.detail, self.note, self.depth = name, detail, note, depth
        self.kids, self.parent = [], None

    def walk(self):
        yield self
        for k in self.kids:
            yield from k.walk()

    def find(self, *names):
        return [n for n in self.walk() if n.name in names]

    def ancestors(self):
        p = self.parent
        while p is not None:
            yield p
            p = p.parent

    def has_ancestor(self, *names):
        return any(a.name in names for a in self.ancestors())

    def text(self, indent=0):
        return "\n".join(["  " * indent + "%s(%s)" % (self.name, self.detail)] + [k.text(indent + 1) for k in self.kids])

    def __repr__(self):
        return "%s(%s)" % (self.name, self.detail)


def _split(line):
    """(name, detail, note) of `Name(detail) note`: the detail ends at the parenthesis that closes the first one."""
    i = line.find("(")
    if i <= 0 or not NAME.match(line[:i]):
        raise TestFailure("EXPLAIN line is not `Name(detail)`", "Name(detail)", line)
    depth, quoted = 0, False
    for j in range(i, len(line)):
        c = line[j]
        if c == "'":
            quoted = not quoted
        elif not quoted:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    rest = line[j + 1:]
                    if rest and not rest.startswith(" "):
                        raise TestFailure("EXPLAIN annotations must be separated by a space", "Name(detail) note", line)
                    return line[:i], line[i + 1:j], rest.strip()
    raise TestFailure("EXPLAIN line has an unclosed parenthesis", "Name(detail)", line)


def parse(resp):
    """The plan tree of an EXPLAIN reply (a driver Response). Raises TestFailure if the reply is malformed."""
    if not resp.ok:
        raise TestFailure("EXPLAIN failed", "OK", resp.text())
    if resp.status != "OK":
        raise TestFailure("EXPLAIN ends with a plain OK", "OK", resp.status)
    if not resp.rows:
        raise TestFailure("EXPLAIN printed no operator", "at least one row line", "")
    root, stack = None, []
    for raw in resp.rows:
        body = raw[2:]
        cell = _unescape(body)
        stripped = cell.lstrip(" ")
        lead = len(cell) - len(stripped)
        if lead % 2:
            raise TestFailure("indentation must be two spaces per level", "even number of spaces", repr(cell))
        name, detail, note = _split(stripped)
        node = Node(name, detail, note, lead // 2)
        if node.depth == 0:
            if root is not None:
                raise TestFailure("EXPLAIN printed two roots", "one tree", resp.text())
            root = node
            stack = [node]
            continue
        if root is None or node.depth > len(stack):
            raise TestFailure("indentation jumps by more than one level", "depth <= %d" % len(stack), repr(cell))
        del stack[node.depth:]
        node.parent = stack[-1]
        stack[-1].kids.append(node)
        stack.append(node)
    return root


def _unescape(body):
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            out.append({"\\": "\\", "|": "|", "n": "\n"}.get(body[i + 1], body[i:i + 2]))
            i += 2
        elif c == "|":
            raise TestFailure("an EXPLAIN line is one column: an unescaped | in", "escaped |", body)
        else:
            out.append(c)
            i += 1
    return "".join(out)


def explain(db, sql):
    """Run `EXPLAIN <sql>` and return its tree."""
    return parse(db.send("EXPLAIN " + sql))


def scan_of(tree, table):
    """The one scan line of `table` (SeqScan(table) or IndexScan(table.index)); None if there is none or several."""
    hits = [n for n in tree.find(*SCANS) if n.detail.split(".")[0] == table]
    return hits[0] if len(hits) == 1 else None


def source(tree):
    """The part of a plan that reads and joins the tables: its topmost join, scan or Empty line."""
    for n in tree.walk():
        if n.name in SCANS + JOINS + ("Empty",):
            return n
    return None
