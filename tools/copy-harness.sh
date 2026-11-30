#!/usr/bin/env bash
# Copy the ByoDB test harness into your own repository.
# Usage: tools/copy-harness.sh /path/to/your/repo
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 <destination-directory>" >&2
  exit 2
fi

src="$(cd "$(dirname "${BASH_SOURCE[0]}")/../harness" && pwd)"
dest="$1"
mkdir -p "$dest"
dest="$(cd "$dest" && pwd)"

if [ -e "$dest/harness" ]; then
  echo "error: $dest/harness already exists; remove it first to update" >&2
  exit 1
fi

mkdir -p "$dest/harness"
# The harness is self-contained; skip bytecode caches and the book's own self-tests.
tar -C "$src" --exclude='__pycache__' --exclude='selftest' -cf - . | tar -C "$dest/harness" -xf -

echo "Copied the harness to $dest/harness"
echo "Run it with:"
echo "  cd $dest"
echo "  python3 harness/run.py --cmd \"<your launch command>\" --chapter 1"
