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
of page 0, are yours (the catalog root pointer, for example, may go there), except that from chapter 21
bytes 20 to 31 hold the page prefix (C.3).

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
  free-list head 0; from chapter 21 the prefix at bytes 20 to 31 is not zero). A page returned by the allocator is all zeros (from chapter 21, apart from its prefix, C.3).
- A file whose magic is wrong, whose page size field is invalid, whose page count is 0, or that
  is shorter than `page count x page size` must be refused. A longer file may be truncated to
  `page count x page size`.
- How free pages link to each other (for example, the next-free page ID in the first 4 bytes of
  each free page) is your choice.

## C.3 Page prefix (chapter 21)

From chapter 21, every page carries a 12-byte prefix. For a page other than page 0 it is the first 12 bytes:

| Offset | Size | Field | Encoding |
|---|---|---|---|
| 0 | 8 | page-LSN | unsigned 64-bit LE; LSN of the last log record that changed the page (0 if none) |
| 8 | 4 | checksum | unsigned 32-bit LE; CRC-32 (IEEE 802.3, as in zlib) of the whole page, these 4 bytes taken as zero |

**Page 0** keeps its 20-byte file header (C.2) first, and carries the same two fields right after it: page-LSN at bytes 20 to 27, checksum at bytes 28 to 31 (computed over the whole of page 0, the checksum bytes taken as zero). The root pointers recommended in C.6 to C.10 stay at offsets 32 and up.

- A page whose bytes are **all zero** is valid and has no checksum to verify (a page the file grew by, never written).
- Any other page is valid exactly when its stored checksum equals the computed one. The harness checks every page of `db.byo` after a graceful shutdown, and reads it directly after a crash to find pages that fail.
- A page read into the buffer pool that fails its checksum is `ERR io`. The raw `.page read` does not check.
- The bytes after the prefix are the page's **payload**; the layers above the buffer pool see only that (`P - 12` bytes). Bytes 0 to 11 of a page cannot be written with `.page write`.
- A free page (C.2) keeps its next-free pointer in the first 4 bytes of its payload and zeros after it; an allocated page is zeros after its prefix.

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
of C.3 (which the buffer pool hides from the layers), so leave room for it inside the 64 bytes.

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

### Chapter 21 additions

Segments and LSNs are as above. New record types (all little endian; offsets of `PAGE` and `CLR` runs are physical offsets in the page; `P` is the page size):

| Type | Name | Payload |
|---|---|---|
| 1 | `PAGE` | as above; every run has its before-bytes (`n_before = n_after`) |
| 2 | `ALLOC` | `u32 page`, `u32 page count after`, `u32 free-list head after`, `u8 reused` (1: the page was popped from the free list; the pointer it held is the head after) |
| 3 | `FREE` | `u32 page`, `u32 previous free-list head`, the page's `P - 12` payload bytes before the free |
| 4 | `COMMIT` | empty |
| 5 | `FPI` | `u32 page`, the `P` bytes of the page before its first change since the checkpoint (a record of `P + 21` bytes) |
| 6 | `CLR` | `u32 page`, `u64 undo_next`, `u8 inner` (1: `PAGE` runs with no before-bytes; 10: header set), the inner payload (header set: `u32 page count`, `u32 free-list head`, `u32 n`, `n` bytes that become the page's payload, zero padded) |
| 7 | `ABORT` | empty |
| 8 | `CKPT_BEGIN` | empty |
| 9 | `CKPT_END` | `u64` LSN of the matching `CKPT_BEGIN` |
| 11 | `TIMELINE` | (chapter 23) `u32` number of the timeline that starts with this record |
| 12 | `BEGIN` | (chapter 24) `u64` transaction id; written just before the first other record of an explicit transaction, and never for one that logs nothing |
| 13 | `STMT` | (chapter 26, `--concurrency mvcc`) empty; ends a statement of an open transaction that changed pages, so that recovery knows where the unfinished statement starts |

In mvcc mode (chapter 26) a transaction's id is the LSN of its `BEGIN` record, written just before its first row change, and `COMMIT` and `ABORT` of such a transaction carry that id as a `u64` payload; a `COMMIT` or `ABORT` with an empty payload ends a unit that is not a transaction. Row versions in user tables carry a 16-byte header, `u64 xmin` and `u64 xmax` (0 = none), before the chapter 2 row encoding; this layout is suggested, not checked.

The harness reads only the `.wal dump` view of these (type name, page, size) and, for `FPI`, that the size is at least `P`. Page 0 may also hold, at byte 64, a `u64` remembering how far the log had numbered when it was retired at a graceful shutdown, so that LSNs continue even if `wal/` is deleted (chapter 21, P.4.6); it is suggested, not checked.
