"""Chapter 4: slotted pages. Pure functions over a page held as a bytearray.

Layout (all little-endian), recommended in the book and used here:
  header, 16 bytes: kind u8 (=1) | reserved u8 | slot_count u16 | live_count u16 | reserved u16
                    | data_start u32 | reserved u32
  slot directory: from byte 16 upward, 4 bytes per slot: offset u16 | length u16
                  (offset 0 = tombstone: no record)
  record data: grows downward from the end of the page; data_start is the lowest used byte.
"""
import struct

HEADER = 16
ENTRY = 4
KIND = 1


class SlotError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def init_page(size):
    page = bytearray(size)
    page[0] = KIND
    struct.pack_into("<I", page, 8, size)
    return page


def _check(page):
    if page[0] != KIND:
        raise SlotError("io", "page is not a slotted page (run .slot init first)")


def slot_count(page):
    return struct.unpack_from("<H", page, 2)[0]


def data_start(page):
    return struct.unpack_from("<I", page, 8)[0]


def _entry(page, s):
    return struct.unpack_from("<HH", page, HEADER + ENTRY * s)


def _set_entry(page, s, off, ln):
    struct.pack_into("<HH", page, HEADER + ENTRY * s, off, ln)


def _set_counts(page, count, live, start):
    struct.pack_into("<HH", page, 2, count, live)
    struct.pack_into("<I", page, 8, start)


def live_count(page):
    return struct.unpack_from("<H", page, 4)[0]


def free_bytes(page):
    """Contiguous free bytes between the slot directory and the record area."""
    _check(page)
    return data_start(page) - (HEADER + ENTRY * slot_count(page))


def compact(page):
    """Slide every live record to the end of the page; slot numbers do not change."""
    count = slot_count(page)
    live = [(o, l, s) for s in range(count) for (o, l) in [_entry(page, s)] if o]
    live.sort(reverse=True)                      # highest offset first
    end = len(page)
    for off, ln, s in live:
        end -= ln
        if end != off:
            page[end:end + ln] = page[off:off + ln]   # source and target may overlap: slice copy is safe
            _set_entry(page, s, end, ln)
    struct.pack_into("<I", page, 8, end)


def _live_slot(page, s):
    _check(page)
    if s >= slot_count(page):
        raise SlotError("name", "slot %d does not exist" % s)
    off, ln = _entry(page, s)
    if off == 0:
        raise SlotError("name", "slot %d is deleted" % s)
    return off, ln


def get(page, s):
    off, ln = _live_slot(page, s)
    return bytes(page[off:off + ln])


def insert(page, data):
    _check(page)
    count = slot_count(page)
    s = next((i for i in range(count) if _entry(page, i)[0] == 0), count)
    need = len(data) + (ENTRY if s == count else 0)
    if need > free_bytes(page):
        compact(page)
        if need > free_bytes(page):
            raise SlotError("capacity", "a %d-byte record does not fit (%d bytes free)"
                            % (len(data), free_bytes(page)))
    start = data_start(page) - len(data)
    page[start:start + len(data)] = data
    new_count = max(count, s + 1)
    _set_entry(page, s, start, len(data))
    _set_counts(page, new_count, live_count(page) + 1, start)
    return s


def delete(page, s):
    _live_slot(page, s)
    _set_entry(page, s, 0, 0)
    struct.pack_into("<H", page, 4, live_count(page) - 1)


def update(page, s, data):
    off, ln = _live_slot(page, s)
    if len(data) <= ln:                           # shrink or same size: in place
        page[off:off + len(data)] = data
        _set_entry(page, s, off, len(data))
        return
    # grow: the old bytes are dead once the new copy exists, so reclaim them first
    _set_entry(page, s, 0, 0)
    if len(data) > free_bytes(page):
        compact(page)
    if len(data) > free_bytes(page):
        raise SlotError("capacity", "a %d-byte record does not fit" % len(data))
    start = data_start(page) - len(data)
    page[start:start + len(data)] = data
    _set_entry(page, s, start, len(data))
    struct.pack_into("<I", page, 8, start)
