#!/usr/bin/env python3
"""Make a copy of the master architecture SVG with chosen layers highlighted."""
import re
import sys
from pathlib import Path

MASTER = Path(__file__).resolve().parent.parent / "book/part01-foundations/figures/ch01-architecture.svg"
NAMES = {"frontdoor": "REPL and line protocol", "sql": "SQL front end", "planner": "Planner and optimizer",
         "executor": "Executor", "txn": "Transaction manager", "access": "Access methods",
         "buffer": "Buffer pool", "wal": "WAL and recovery", "disk": "Disk manager",
         "replication": "Replication"}


def main(argv):
    if argv and argv[0] == "--list":
        print("\n".join(NAMES))
        return 0
    if len(argv) != 2:
        print("usage: arch_variant.py LAYER[,LAYER...] OUT.svg | --list", file=sys.stderr)
        return 2
    layers = argv[0].split(",")
    bad = [l for l in layers if l not in NAMES]
    if bad:
        print("unknown layer(s): %s (try --list)" % ", ".join(bad), file=sys.stderr)
        return 2
    svg = MASTER.read_text(encoding="utf-8")
    for l in layers:
        svg, n = re.subn(r'<g class="layer" id="layer-%s"' % l, '<g class="layer hl" id="layer-%s"' % l, svg)
        if n != 1:
            print("layer %s not found in master" % l, file=sys.stderr)
            return 1
    names = ", ".join(NAMES[l] for l in layers)
    svg = re.sub(r'(<title id="t">)[^<]*', r"\g<1>ByoDB architecture: %s highlighted" % names, svg, count=1)
    svg, n = re.subn(r'(<desc id="d">)([^<]*)', r"\g<1>\g<2> The %s layer%s %s highlighted in yellow."
                     % (names, "s" if len(layers) > 1 else "", "are" if len(layers) > 1 else "is"), svg, count=1)
    if n != 1:
        print("desc not found in master", file=sys.stderr)
        return 1
    Path(argv[1]).parent.mkdir(parents=True, exist_ok=True)
    Path(argv[1]).write_text(svg, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
