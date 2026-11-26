# Appendix C: File Format (Byte-Exact Pieces)

The harness checks only the pieces in this appendix at the byte level (AGENTS.md section 2.2).
Everything else about the on-disk format is yours to design. All multi-byte integers in this
appendix are **little-endian** unless stated otherwise. (The order-preserving *key* encoding of
chapter 2 is big-endian by construction; that is a different encoding and is checked only
through comparisons.)

## C.1 Varint

An unsigned **LEB128** variable-length integer.

- Split the value into 7-bit groups, least significant group first.
- Emit each group as one byte. Set the high bit (`0x80`) on every byte except the last.
- The encoding is **canonical**: no redundant trailing zero groups (so `0` is `00`, never `80 00`).
- Maximum for a 64-bit value: 10 bytes.

| Value | Bytes (hex) |
|---|---|
| 0 | `00` |
| 1 | `01` |
| 127 | `7f` |
| 128 | `80 01` |
| 300 | `ac 02` |
| 16383 | `ff 7f` |
| 16384 | `80 80 01` |
| 2^32 - 1 | `ff ff ff ff 0f` |
| 2^63 | `80 80 80 80 80 80 80 80 80 01` |
| 2^64 - 1 | `ff ff ff ff ff ff ff ff ff 01` |

**Signed integers** (where chapter 2 uses a varint for an INTEGER) use **zigzag** first:
`z = (n << 1) XOR (n >> 63)` using an arithmetic shift, then encode `z` as an unsigned varint.
So `0 -> 0`, `-1 -> 1`, `1 -> 2`, `-2 -> 3`, `INT64_MIN -> 2^64 - 1`.

A decoder must reject a varint longer than 10 bytes, a truncated varint, a non-canonical varint
(a last byte of `00` in a varint longer than one byte, such as `80 00`), and (for 64-bit targets) a
10th byte greater than `01`.

## C.2 File header (page 0)

Page 0 of `DATA_DIR/db.byo` begins with a fixed header. Bytes after the header, up to the end
of page 0, are yours (the catalog root pointer, for example, may go there).

| Offset | Size | Field | Encoding |
|---|---|---|---|
| 0 | 8 | magic | the bytes `42 59 4f 44 42 00 00 01` (`BYODB`, `\0`, `\0`, `\1`) |
| 8 | 4 | page size | unsigned 32-bit LE; a power of two from 1024 to 65536 |
| 12 | 4 | page count | unsigned 32-bit LE; total pages in the file, **including** page 0 |
| 16 | 4 | free-list head | unsigned 32-bit LE page ID of the first free page, or `0` if none |

Notes:

- The header is 20 bytes. The harness compares magic, page size, and page count exactly.
  The free-list head has a fixed offset so tools can find it, but the harness checks the free
  list only through behavior: a freed page is reused before the file grows.
- Page 0 is never on the free list, so `0` is an unambiguous "none".
- File size must equal `page count x page size` after any graceful shutdown.
- Page IDs are unsigned 32-bit integers; page `n` lives at byte offset `n x page size`.
- A newly created database is exactly one page: the header followed by zeros (page count 1,
  free-list head 0). A page returned by the allocator is always all zeros.
- A file whose magic is wrong, whose page size field is invalid, whose page count is 0, or that
  is shorter than `page count x page size` must be refused. A longer file may be truncated to
  `page count x page size`.
- How free pages link to each other (for example, the next-free page ID in the first 4 bytes of
  each free page) is your choice.

## C.3 Page prefix (from chapter 21, provisional)

From chapter 21, every data page starts with a 12-byte prefix. Chapter 21 finalizes this
layout:

| Offset | Size | Field | Encoding |
|---|---|---|---|
| 0 | 8 | page-LSN | unsigned 64-bit LE; LSN of the last log record applied to the page |
| 8 | 4 | checksum | unsigned 32-bit LE; CRC-32 (IEEE 802.3, as in zlib) of the whole page with these 4 bytes treated as zero |

Chapter 20 does not use the prefix: it keeps page-LSNs in memory (C.11). Chapter 21 settles the open points: whether page 0 carries the prefix after its 20-byte header,
the checksum of an all-zero never-written page, and the exact torn-write detection rules.

## C.4 Value and key encodings (chapter 2)

Only two chapter 2 encodings are byte-exact: the unsigned varint (C.1) and the standalone `INTEGER`
encoding, which is the varint of the zigzag value (C.1). The harness checks the other value
encodings (`REAL`, `BOOLEAN`, `TEXT`, rows) by round trips and size budgets, and the key encoding
only by order and equality. The layouts recommended in chapter 2 meet all of those checks, but you
may choose others.

## C.5 Slotted pages (chapter 4)

Nothing about the layout of a slotted page is byte-exact. The harness checks it only through
behavior and an **overhead budget**: at most **64 bytes per page** and **8 bytes per slot-directory
entry** (so a page of `P` bytes holds at least `floor((P - 64) / (n + 8))` records of `n` bytes).
Chapter 4 recommends a 16-byte header and 4-byte slot entries, and chapter 21 adds the 12-byte prefix
of C.3, so leave room for it inside the 64 bytes.

## C.6 Heap files (chapter 5)

Nothing about heap pages, directory pages or overflow chunks is byte-exact. The harness checks the heap through
behavior and page-count bounds (chapter 5, P.4). Chapter 5 recommends storing the heap's root (the first directory
page) as a 4-byte little-endian value at offset 32 of page 0, in the space after the 20-byte header that C.2 leaves
to you. A large-record chunk page may spend at most 64 bytes on overhead.

## C.7 The catalog (chapter 7)

Nothing about the catalog is byte-exact. Chapter 7 recommends two more 4-byte little-endian page IDs in page 0, at
offsets 36 (directory page of the `sys_tables` heap) and 40 (the `sys_columns` heap), each 0 until the first table is
created. The harness checks the catalog through behavior only: persistence, `.page count` and `.stats`.

## C.8 B+tree nodes and the registry (chapter 8)

Nothing about B+tree nodes is byte-exact; the harness never reads a node. Chapter 8 recommends a layout of one page per
node (8-byte header: kind, key count, next-leaf page ID; then a sorted array of entries) and a registry of named trees
in a third catalog heap whose directory page is a 4-byte little-endian page ID at offset 44 of page 0 (0 until the first
tree is created). The only numbers the harness relies on are the capacity budget of chapter 8, P.3.4: a leaf holds at
least `floor((P - 32) / (k + 16))` entries and an internal node at least `floor((P - 32) / (k + 12))` separators for
encoded keys of `k` bytes.

## C.9 Indexes (chapter 10)

Nothing about index pages is byte-exact; the harness never reads an index. Chapter 10 recommends an index catalog in a
fourth heap whose directory page is a 4-byte little-endian page ID at offset 48 of page 0 (0 until the first index is
created), one row per index: name, table ID, the column names, a flags word (unique, primary key) and the root page.
An entry's key is the chapter 2 key encoding of the indexed columns followed by the RID as a 4-byte big-endian page and
a 2-byte big-endian slot. The numbers the harness relies on are the budget of chapter 10, Performance 1: with `k_c` the
encoded bytes of the indexed columns, `k = k_c + 8`, a leaf holds at least `floor((P - 32) / (k + 16))` entries and an
internal node at least `floor((P - 32) / (k + 12))` separators.

## C.10 Statistics (chapter 19)

Nothing about the statistics store is byte-exact; the harness reads statistics only through `.stats table`. Chapter 19 recommends one more catalog heap whose directory page is a 4-byte
little-endian page ID at offset 56 of page 0 (0 until the first `ANALYZE`), with one row per analyzed table: the table ID and the statistics (counts, extremes, most common values,
histogram bounds) encoded however you like. The store is read once and cached; a table's row is removed when the table is dropped.

## C.11 The write-ahead log (chapter 20)

The log is in `DATA_DIR/wal/`. Almost nothing about it is byte-exact; the harness inspects the directory but never parses a record.
What the harness relies on:

- Segment files are named `wal-<first LSN as 16 decimal digits>.log`, so sorting the names sorts the log. A segment is at most 1,048,576 bytes. The files hold nothing but
  records, so the sizes of the files add up to the `bytes` of `.wal stats`.
- LSNs are sequence numbers: 1 for the first record ever, then +1. They survive a graceful shutdown, which retires the log and leaves one empty segment named after the next LSN.
- The newest non-empty segment may be cut or have bytes appended after a crash; recovery must treat that as the end of the log, and remove it.

Recommended record layout (all little endian; Figure 20.3). The CRC-32 is IEEE 802.3, as in zlib.

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | body length `n` |
| 4 | 4 | CRC-32 of the `n` bytes of the body |
| 8 | 8 | LSN (first 8 bytes of the body) |
| 16 | 1 | type: 1 `PAGE`, 2 `ALLOC`, 3 `FREE`, 4 `COMMIT` |
| 17 | `n - 9` | payload |

Payloads: `PAGE`: `u32 page`, `u16 run count`, then per run `u32 offset`, `u32 n_after`, `u32 n_before`, the after bytes, the before bytes (`n_before` is 0 when the old bytes are unknown).
`ALLOC`: `u32 page`, `u32 page count after`, `u32 free-list head after`. `FREE`: `u32 page`, `u32 previous free-list head`. `COMMIT`: empty (a record of 17 bytes).
Page-LSNs are kept in memory in chapter 20 (a map from page id to the LSN of the newest record naming it) and rebuilt by recovery; chapter 21 moves them into the page prefix of C.3.
