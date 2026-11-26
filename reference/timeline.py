"""Chapter 23: timelines.

A timeline is one unbroken history of the log. A database starts on timeline 1. A promotion starts the next one: the new primary
appends a TIMELINE record (payload u32 id) as the first record of the new history, so LSNs of the new timeline are greater than
the fork point (the LSN before that record) and every record up to the fork belongs to the old timeline.

DATA_DIR/timeline is a small text file, one line per timeline after the first: "<id> <lsn of its TIMELINE record>". It is the
memory that outlives the log (segments are deleted at checkpoints). It is replaced atomically. The log is written first and the
file second; at start every TIMELINE record the log still holds is added to the file, so a crash between the two heals itself.
"""
import os


class Timelines:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "timeline")
        self.entries = [(1, 0)]          # (id, first LSN of the timeline); timeline 1 starts "at LSN 0"
        try:
            with open(self.path, "r", encoding="ascii") as fh:
                self.merge(fh.read())
        except FileNotFoundError:
            pass

    def merge(self, text, save=False):
        changed = False
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                changed |= self._add(int(parts[0]), int(parts[1]))
        if changed and save:
            self._save()

    def _add(self, tl, start):
        if any(e[0] == tl for e in self.entries):
            return False
        self.entries.append((tl, start))
        self.entries.sort(key=lambda e: e[1])
        return True

    def add(self, tl, start):
        if self._add(tl, start):
            self._save()

    def text(self):
        return "".join("%d %d\n" % e for e in self.entries[1:])

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(self.text())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        try:
            fd = os.open(os.path.dirname(self.path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def of(self, lsn):
        """The timeline that the record with this LSN belongs to (LSN 0, before every record, is timeline 1)."""
        tl = 1
        for i, start in self.entries:
            if start <= lsn:
                tl = i
        return tl

    def next_id(self):
        return max(i for i, _ in self.entries) + 1

    def reconcile(self, records, T_TIMELINE):
        """Start: add the timeline records that the retained log holds and the file does not."""
        import struct
        for lsn, typ, payload, _size in records:
            if typ == T_TIMELINE:
                self.add(struct.unpack_from("<I", payload, 0)[0], lsn)
