"""Direct inspection of the data file (the byte-exact pieces of Appendix C)."""
import os
import struct

MAGIC = b"BYODB\x00\x00\x01"
HEADER_SIZE = 20


def db_path(db_or_dir):
    d = getattr(db_or_dir, "data_dir", db_or_dir)
    return os.path.join(d, "db.byo")


def read_header(db_or_dir):
    """Return (magic, page_size, page_count, free_head, file_size) from page 0 of db.byo."""
    path = db_path(db_or_dir)
    with open(path, "rb") as f:
        raw = f.read(HEADER_SIZE)
    if len(raw) < HEADER_SIZE:
        return None
    magic, ps, count, head = struct.unpack("<8sIII", raw)
    return magic, ps, count, head, os.path.getsize(path)


def patch_file(db_or_dir, offset, data):
    with open(db_path(db_or_dir), "r+b") as f:
        f.seek(offset)
        f.write(data)
