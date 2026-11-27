# Chapter 4. Slotted Pages

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch04-architecture.svg)

*Figure 4.1. The ByoDB architecture. This chapter starts the access-methods layer with its lowest piece: the format of a page that holds variable-length records.*

Chapter 3 gave you pages: fixed-size blocks of a file that you can allocate, free, read and write, and whose I/O you can count. A page is still just bytes, and the disk manager has no idea what is in it. This chapter decides what goes inside. The answer is the **slotted page**, a layout that stores records of different sizes in one page and gives each a stable address.

Almost everything above this chapter depends on it. A heap file (chapter 5) is a collection of slotted pages. A table row (chapter 7) is a record in one. An index entry points to a row by its **RID**, `page_id:slot`, and the slot number only means something if a slotted page keeps its promise: a slot number names the same record until that record is deleted. Even B+tree nodes (chapter 8) are slotted pages whose slots are kept in key order. This is a small module, but a lot rests on it.

Everything here happens inside one page. Finding a page with room, tables that span many pages, and records too big for any page are chapter 5. Caching pages in memory is chapter 6. In this chapter a command reads one page from the disk manager, changes it in memory, and writes it back.

## Goals

By the end of this chapter you will be able to:

- explain why a page of variable-length records needs a slot directory, and why a RID names a slot, not a byte offset;
- lay out a slotted page: header, slot directory growing from the front, record data growing from the back;
- insert, read, update and delete records, with deleted slots left as tombstones so that slot numbers never change;
- compact a page to turn scattered holes into usable free space, and know when to do it;
- compute the space overhead of the layout and the number of records a page holds;
- implement the `.slot` commands and pass the chapter 4 tests.

## Concepts

### 1. The problem: records of different sizes

A table row, once encoded with the chapter 2 codec, is a byte string whose length depends on its values. A row with a short name is 20 bytes; the same row with a long name is 200. A page of 4096 bytes must hold many such rows, accept new ones, let some be deleted, and let some change size, all without the layer above noticing that anything moved.

Consider the simple designs first.

- **Fixed-size slots.** Cut the page into equal cells, one record per cell, and name a record by its cell number. Lookup is trivial, but every record occupies the size of the largest one. For records between 20 and 200 bytes it wastes close to half the page (more if most records are short), and a record bigger than the cell does not fit at all. It works only when records really are the same size, as in the fixed-width columns of some analytic systems.
- **Packed back to back.** Write each record right after the previous one and name it by its byte offset. There is no waste, but deleting a record leaves a hole, and closing the hole moves every later record, so every stored address becomes wrong. Any layer holding a reference, such as an index entry, would have to be told.

Fixed-size cells give stable names but waste space; packing saves space but makes names unstable. The slotted page gets both by adding one level of indirection: a small table, inside the page, that maps a stable number to a movable location.

### 2. Indirection and the RID

The **slot directory** is that small table. Each record is reached through a **slot**, a fixed-size entry that stores where the record starts and how long it is. The outside world names a record by `(page ID, slot number)`, the **RID**. To read it, you read the page, find entry number `slot` at a computed offset, and follow it to the bytes. The record can sit anywhere in the page, and the page can move it around freely, as long as it updates the one slot entry that points at it.

![Address by byte offset breaks when a record moves; address by slot number survives](figures/ch04-indirection.svg)

*Figure 4.2. Two ways to address a record. By byte offset (left), compaction invalidates every reference. By slot number (right), compaction rewrites one slot entry and every reference stays valid.*

The cost is one slot entry per record, and one extra lookup per access. The gain is that **the page owns its internal arrangement**. It can slide records together to close holes (compaction), place a larger version of a record elsewhere (update), and reuse space, while every RID in every index stays correct. The rule that makes this work is the central invariant of the chapter:

> A slot number refers to the same record from the moment the record is inserted until the moment it is deleted. Nothing the page does internally may change that.

After a delete the slot number may be reused by a later insert, so a stale RID held by another layer would then name a different record. The layers above avoid this by removing every reference to a record when they delete it (chapter 10 does so for index entries). At this level we promise only the invariant above, and we reuse the lowest free slot number so that the directory stays small.

### 3. Anatomy of a slotted page

A slotted page has four regions, shown in Figure 4.3.

![A 4096-byte page: header, slot directory, free space, records, with a zoom on the header fields](figures/ch04-page-layout.svg)

*Figure 4.3. A slotted page holding three records. The directory grows from the front and the record data from the back; the free space is the gap in the middle. The figure is schematic, not to scale.*

1. **The header**, at the start: a few fixed fields describing the page.
2. **The slot directory**, right after the header, growing toward the end of the page. Entry `i` is at `header_size + entry_size × i`.
3. **The free space**, the gap in the middle.
4. **The record data**, packed at the end of the page and growing toward the front.

Putting the two growing regions at opposite ends means they do not need to agree in advance how much space each gets. Whichever grows, it consumes the shared gap, and the page is full only when the gap is gone. A page of a few big records and a page of many tiny ones use the same layout.

You choose the byte layout; the harness cannot see it. This one is recommended, and the rest of the chapter uses it for its numbers. All integers are little-endian.

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 1 | kind | a page-type tag; 1 for a slotted page, so a stray page can be recognized |
| 1 | 1 | reserved | zero |
| 2 | 2 | slot_count | number of directory entries, live or tombstone |
| 4 | 2 | live_count | number of entries that hold a record |
| 6 | 2 | reserved | zero |
| 8 | 4 | data_start | offset of the lowest byte used by record data; the page size when there are no records |
| 12 | 4 | reserved | zero; chapter 5 uses space like this for chain pointers |

That is a header of 16 bytes. A **slot entry** is 4 bytes:

| Offset in entry | Size | Field | Meaning |
|---|---|---|---|
| 0 | 2 | offset | where the record starts; **0 means the slot is a tombstone** |
| 2 | 2 | length | record length in bytes |

Two details of this layout are worth explaining, because they recur in every implementation. First, a record never starts at offset 0, since the header lives there, so 0 can serve as the tombstone marker without costing a flag byte. Second, `data_start` is 4 bytes because the empty page's value is the page size, and 65536 does not fit in 16 bits, whereas offsets and lengths of actual records are always below 65536 and fit in the 2-byte slot fields even on the largest page. Different choices are fine: entries can be 8 bytes, and the header may hold a checksum. Do not pad records to 4- or 8-byte units, though: the update rule in the Project (rule 3) is exact in both directions, so `.slot free` must be byte-exact. What matters is that your overhead stays within the budget in Performance section 1 and in the Project (64 bytes per page, 8 per slot), because later chapters add to the header: chapter 21 puts a 12-byte page-LSN and checksum prefix on every page.

The **free space** is derived from two numbers in the header:

```
free = data_start - (header_size + entry_size × slot_count)
```

For the page in Figure 4.3 (three records of 100, 60 and 200 bytes) this is `3736 - (16 + 12) = 3708`. That figure counts only the contiguous gap, the space an insert can use without moving anything. Space freed by deleted records but not yet reclaimed is not in it. We come to that next.

### 4. Inserting a record

To insert `n` bytes, the page must choose a slot, find room for the bytes, write them, and fill in the slot entry.

**Choosing the slot.** Take the lowest slot number that is not live: the lowest tombstone if there is one, otherwise a new entry at the end of the directory. Reusing tombstones keeps the directory from growing forever in a page that sees many inserts and deletes. A new entry costs 4 bytes of the gap; a reused one costs nothing.

**Finding room.** The record needs `n` bytes of gap, plus 4 if the slot is new. If the gap is large enough, the record is written just below `data_start`, `data_start` moves down by `n`, and the slot entry points at the new bytes. If the gap is too small, the page may still have enough space scattered in holes. In that case it **compacts** (section 6) and tries again. Only if the record does not fit even then does the insert fail with `ERR capacity`.

```
insert(page, data):
    slot ← lowest tombstone in page.directory, or page.slot_count if none
    need ← length(data) + (entry_size if slot = page.slot_count else 0)
    if need > free(page):
        compact(page)
        if need > free(page):
            fail capacity                  // nothing has been written
    page.data_start ← page.data_start - length(data)
    copy data to page[page.data_start ...]
    set entry[slot] ← (page.data_start, length(data))
    update slot_count (if the slot was new) and live_count
    return slot
```

![Insert: pick a slot, check the gap, compact once if needed, otherwise fail](figures/ch04-insert-flow.svg)

*Figure 4.4. The insert decision. The page compacts at most once, and a failed insert changes nothing on disk.*

An insert that fails must leave the page as it was. The simplest way to guarantee it is to work on the in-memory copy of the page and write it back only if the operation succeeded. A failed insert that compacted the copy first simply throws the copy away.

### 5. Reading, deleting, updating

**Reading** is the cheap operation. Check that the slot number is below `slot_count` and that its entry is not a tombstone, read `offset` and `length` from the entry, and return that slice of the page. Nothing is scanned: the cost is the same on a page with 3 records or 300.

**Deleting** sets the slot's entry to the tombstone value (offset 0) and decrements `live_count`. That is all. The record's bytes stay where they are, now unreachable, and become a **hole**: space that counts neither as a record nor as part of the contiguous gap. Two points follow.

First, the entry is *not* removed from the directory. Removing entry 1 would shift entries 2 and 3 down to 1 and 2 and change every RID, breaking the central invariant. The tombstone keeps the numbering stable, at a price of 4 bytes until a later insert reuses it.

Second, the freed bytes are not made available at once. Leaving them as a hole is cheap, since delete writes only the slot entry. A real engine may do slightly better and, when the deleted record happened to be the one at `data_start`, move `data_start` up past it for free. The tests do not require this. They require only that the space comes back after compaction.

![Delete leaves a hole; compaction slides records to the end and merges the free space](figures/ch04-delete-compact.svg)

*Figure 4.5. Four records of 100 bytes. Deleting slot 1 leaves a tombstone and a hole. Compaction moves C and D toward the end, rewrites the offsets of slots 2 and 3, and merges the hole into the gap. Slot numbers do not change.*

**Updating** replaces the bytes of an existing record and keeps its slot number. There are three cases (the third either succeeds or fails), shown as panels (a) to (d) of Figure 4.6.

![Four update outcomes: shrink in place, grow into the gap, grow after compaction, fail](figures/ch04-update-cases.svg)

*Figure 4.6. Updating a record. A smaller value overwrites in place. A larger one moves to the gap, or after compaction, or fails.*

1. **The new value is no longer than the old one.** Overwrite the bytes in place and set the entry's length to the new length. The few bytes left over are a small hole. This case needs no free space at all, so it cannot fail.
2. **The new value is longer, and the gap holds it.** Write the new bytes below `data_start`, point the entry at them, and let the old bytes become a hole. The slot number is unchanged.
3. **The new value is longer, and the gap is too small.** The old bytes are about to become garbage anyway, so count them as free. If the new length is at most the total space that compaction would produce (including the old record's own bytes), compact and then write it as in case 2. Otherwise fail with `ERR capacity` and leave the old record untouched.

Put together, the rule for case 3 is simple: after a compaction, an update succeeds exactly when `new length - old length ≤ free`. The tests check that rule at its boundary: growing by exactly the free bytes succeeds, and growing by one byte more fails.

This is as far as a page can go. If the record can never fit in this page, the layer above has to move it to another page, and still keep its RID. That is the forwarding pointer of chapter 5, and it is why the page can answer `ERR capacity` to an update and leave the next step to the caller.

### 6. Compaction

Compaction squeezes out the holes. It slides all live records to the end of the page so that they are contiguous and the free space is one block. The requirement is that **slot numbers, live status and record contents do not change**; only the `offset` field of the entries and `data_start` do.

Order matters, because the records overlap their own destinations. The safe procedure takes the live records in order of **decreasing offset**, that is, starting from the record nearest the end of the page. Each is moved to the highest free position still available. Because every record moves toward the end, or stays put, and records further toward the end have already been placed, a move never overwrites a record that has not been moved yet. (If you go in increasing order, you can overwrite a live record before copying it, and your page silently loses data. The harness checks for this with random workloads.)

```
compact(page):
    live ← every slot whose entry is not a tombstone
    sort live by entry.offset, largest first
    end ← page_size
    for slot in live:
        end ← end - entry[slot].length
        if end ≠ entry[slot].offset:
            move entry[slot].length bytes from entry[slot].offset to end   // may overlap: use a move, not a copy
            entry[slot].offset ← end
    page.data_start ← end
```

In the example of Figure 4.5, deleting B (slot 1) and compacting processes A at 3996, which stays; C at 3796, which moves to 3896; and D at 3696, which moves to 3796. The new `data_start` is 3796, and the free space is `3796 - 32 = 3764` (the directory now has four entries: 16 + 16 bytes), exactly 100 bytes more than before, which is B's length.

Compaction is cheap in the context of a page. It moves at most one page of bytes in memory, in time proportional to the live bytes plus sorting the slot entries by offset, and needs no I/O of its own because the page is already in memory and will be written once at the end of the command anyway. It is also idempotent: compacting a compacted page changes nothing.

When should a page compact? There are three common policies, which trade a little CPU against simplicity.

| Policy | Compacts | Trade-off |
|---|---|---|
| Eager | on every delete or shrinking update | the gap is always the whole free space; most work, repeated for no benefit if the page is not reused soon |
| **Lazy (ours)** | when an insert or update does not fit the gap | no wasted work; free space is "contiguous gap plus holes" |
| Threshold | when scattered holes exceed some size | middle ground; needs a counter of fragmented bytes |

The lazy policy needs exactly one extra rule to be correct: an operation fails for lack of space only after it has compacted. That is the sense in which "a page accepts records until it is full". The explicit `.slot compact` command exists so that you can see the effect on `.slot free`, and so that a test can read the **total** free space, which is the gap right after compaction.

### 7. Invariants worth checking

A slotted page has few moving parts but several ways to go quietly wrong. While you develop it, write a checker that you call in a debug build after every operation. The invariants are:

- the end of the directory, `header_size + entry_size × slot_count`, is at most `data_start`, and `data_start` is at most the page size;
- every live entry satisfies `data_start ≤ offset` and `offset + length ≤ page_size`;
- no two live records overlap;
- no live entry has offset 0, and every tombstone has offset 0;
- `live_count` equals the number of live entries.

A checker that finds a broken page right after the operation that broke it is far easier to use than a corrupt record found a thousand commands later.

### 8. Edge cases

- **Zero-length records.** The commands in this chapter require at least one byte, because an empty hex argument is a syntax error (chapter 3). A real engine would allow empty records; the tombstone marker would then have to live somewhere other than the offset.
- **Records larger than the page.** They fail with `ERR capacity`. Storing them across pages is chapter 5's overflow chain.
- **A fresh page.** `.page alloc` returns zeros. A zero page is not a valid slotted page in the recommended layout, which is why there is an explicit `.slot init`. What a `.slot` command does to an uninitialized page is not specified and not tested. Answering `ERR io` is a sensible choice.
- **Initialization is destructive.** `.slot init` formats a page whatever it held before, so initializing twice is the same as initializing once and discards the records.
- **Page size.** The layout must work for every page size from 1024 to 65536. The largest page is where 16-bit offsets are closest to their limit.

## Performance

### 1. Space overhead

A slotted page pays two kinds of overhead: a fixed amount per page (the header) and a fixed amount per record (the slot entry). In the recommended layout they are 16 and 4 bytes. The number of records of `n` bytes that fit in a page of size `P` is

```
records per page = floor((P - 16) / (n + 4))
```

and the book fixes a looser bound, the **overhead budget**, so that other reasonable layouts pass the tests too: a page spends at most 64 bytes on overhead plus 8 per slot, so it must hold at least

```
floor((P - 64) / (n + 8))
```

records of `n` bytes. For `P = 4096` and `n = 100`, the layout above holds 39 and the budget demands 37. Figure 4.7 shows where the page goes for five record sizes.

![Share of a 4096-byte page spent on header, slot entries, records and leftover space, for five record sizes](figures/ch04-capacity.svg)

*Figure 4.7. Space use by record size. Small records pay dearly in slot entries (a third of the page for 8-byte records); large records lose space to the leftover gap that cannot fit one more record.*

The two ends teach different lessons. For tiny records the 4-byte slot entry is a tax of up to 50 percent: a 4-byte record costs 8 bytes. This is why real engines keep the entry narrow (4 bytes in PostgreSQL, 2 in SQLite), and why some avoid slot entries entirely for fixed-size records. For records of about a quarter of the page or more, the slot entries are negligible, but a page holds only a few, and the leftover space after the last one is wasted. A 2048-byte record in a 4096-byte page leaves nearly half the page unused after the first: one record fits, and the second does not. This is why chapter 5 adds overflow chains for records bigger than a quarter of a page.

### 2. Fragmentation and compaction

There are two kinds of free space in a page. The **gap** is contiguous, between the directory and the data. **Holes** are the bytes of deleted or shrunk records, scattered among live data. Only the gap can be used without moving records. A workload of inserts, deletes and updates keeps creating holes, and the useful question is how often it needs to pay for compaction.

Compaction moves up to a page of bytes: roughly 4 KiB of memory traffic, which takes on the order of a microsecond on a modern CPU. Compare it with the I/O the same command is about to do: a page read from SSD costs tens of microseconds, from a hard disk milliseconds. Compaction is thus rarely worth avoiding at the cost of complexity. The lazy policy compacts only when a command would otherwise fail, which is the least work that is still correct.

Updates deserve a closer look. A record that grows moves to the gap, leaving a hole behind. In a page where records keep growing (a counter stored as text, an append-heavy value), the holes pile up and compaction becomes frequent. The page then ends up full of live data with no room left to grow, and the record must leave the page: the update returns `ERR capacity`, and the heap layer forwards it. A page that reserves some free space for growth, at the cost of lower initial density, does this less often. PostgreSQL's table-level `fillfactor` parameter does exactly that.

### 3. What each command costs

Without a buffer pool (chapter 6), a slotted-page command reads the page, changes it in memory, and writes it back. The cost is per page, whatever the number of records in it.

| Command | `disk_reads` | `disk_writes` | Notes |
|---|---|---|---|
| `.slot init` | 0 | 1 | writes a freshly formatted page |
| `.slot get`, `.slot free` | 1 | 0 | read-only |
| `.slot insert`, `.slot update`, `.slot delete`, `.slot compact` | 1 | 1 | one read, one write of the whole page |
| any command that returns an error | at most 1 | 0 | the page is not written back |

The harness checks these as bounds (at most one read and one write per command, and no write for a read-only or failing command), on pages with 3, 80 and 300 records, because the cost must not depend on the number of records. A design that scanned every record for an insert, or wrote one range per changed field, would show up here.

Two lessons follow. First, **an insert costs two page I/Os whatever its size.** Inserting a 100-byte record rewrites 4096 bytes, a write amplification of about 40. The next chapters reduce it in two ways. The buffer pool (chapter 6) holds the page in memory, so thirty inserts into one page cost one read and one write when it is evicted, not thirty of each. The write-ahead log (chapter 20) lets the page itself be written lazily, and records only the small change durably. Second, **the slot directory makes the update cost independent of the record's position**: the cost is the same whether the record is first or last in the page.

### 4. Slot lookup and sorted slots

A lookup by slot number is `O(1)`: compute the entry's address, read two small integers. There is no search. This is the property a heap file wants: given a RID, a table fetch costs one page read.

It is worth knowing what else the structure can do, because chapter 8 builds on it. The slot directory is a small array of entries pointing to records in arbitrary physical order. Nothing requires the entries to be in the order the records were inserted. A B+tree node stores its keys as slotted-page records, and **orders the slots by key** while leaving the records where they fell. Searching the node is then a **binary search over the slot directory**: each probe follows an entry to its key, and a node of `k` keys needs about `log2(k)` probes. Inserting a key in the middle shifts slot entries (4 bytes each), not records, so it moves at most `4k` bytes. That is the reason for this layout in a B+tree. There is no conflict with the stable-slot rule: nothing outside a B+tree node holds a RID that points *into* the node, so its slots may be renumbered freely.

### 5. What real systems do

- **PostgreSQL** pages (8 KiB by default) have a 24-byte header, then an array of 4-byte *line pointers* growing forward, with tuples growing backward. A line pointer packs an offset, a length, and flags into 32 bits. Deleting a tuple does not free its pointer at once: the pointer becomes *dead* until a vacuum removes it, because index entries may still reference it. Pages are "pruned", compacting tuples while keeping pointer numbers, when a page is touched and looks full. The pointer number is the second half of PostgreSQL's TID, the same idea as our RID.
- **SQLite** B-tree pages keep a 2-byte *cell pointer* array growing forward and the cells growing backward. Free space inside the content area is tracked as a linked list of *freeblocks*, plus a small count of unusable fragment bytes; when that count grows, the page is defragmented, which is our compaction.
- **InnoDB** (16 KiB pages) chains records in key order with next-record offsets inside the page and keeps a sparse *page directory* of every fourth to eighth record for binary search. Deleted records go onto a free list inside the page and are reused for new records that fit.

They all differ in detail, and they share the two-ended layout, a number or pointer as indirection, and lazy reuse of the space inside a page. Ours is simplest of the four: a dense array, one tombstone convention, one compaction routine.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **slotted-page module** and the meta-commands `.slot init`, `.slot insert`, `.slot get`, `.slot update`, `.slot delete`, `.slot free` and `.slot compact`. A slotted page is an ordinary page of the data file (chapter 3); these commands use the disk manager to read it, change it in memory, and write it back. Write the module with a clean interface, because chapter 5 builds heap files on it, and chapter 6 will put a buffer pool between it and the disk.

There are no new flags. The page size is the one the database was created with (`--page-size`, default 4096), and the layout must work for every size from 1024 to 65536.

### P.2 Pages

- A slotted page is made by running **`.slot init <page>`** on a page you got from `.page alloc`. That command formats the page as an empty slotted page, replacing whatever the page held, and writes it. A page freed with `.page free` and allocated again is a zero page again and needs another `.slot init`.
- Every `.slot` command names its page by ID. The ID must be a page that exists (`1 ≤ id < page count`). **Page 0 is the file header and can never be a slotted page.**
- A `.slot` command changes only the page it names. It never allocates or frees pages, and it never touches page 0.
- The result of a `.slot insert`, `get`, `update`, `delete`, `free` or `compact` on a page that was never initialized is not specified and not tested.
- A slotted page is stored in the data file, so it survives a graceful restart, as chapter 3 pages do. The harness checks that every record, tombstone and slot number is as it was after one or several restarts.

### P.3 Slots and records

- A **record** is a non-empty byte string, given as bare lowercase hex (as in chapter 2, P.2). Its bytes are opaque: any byte value, in any order, must round-trip.
- A **slot number** is a non-negative integer. After `.slot init` the page has no live slots. A slot is **live** from the moment it is returned by an insert until it is deleted.
- **`.slot insert` returns the lowest slot number that is not live.** In a new page the results are 0, 1, 2, ...; after slot 1 is deleted the next insert returns 1; and so on. This is exact, and the harness checks it.
- A live slot's number and contents never change except through `.slot update` and `.slot delete`, whatever else happens in the page, including compaction and restarts.
- A deleted slot is not live: `get`, `update` and `delete` on it return `ERR name`, just as for a number the page never handed out.

### P.4 Space

`.slot free <page>` answers `OK <n>`: `n` is the number of **contiguous free bytes** in the page, the space between the slot directory and the record data. It is the largest record, in bytes, that fits without moving any other record. The rules below tie it to everything else. Throughout, `P` is the page size, and **`F`** is the value of `.slot free` read immediately after `.slot compact` on the same page.

1. **Overhead budget.** Your layout may spend at most 64 bytes per page and 8 bytes per slot-directory entry. So `F ≥ P - 64 - L - 8 × E`, where `L` is the total length of the live records and `E` is one more than the highest slot number the page has handed out since `.slot init`. Also `F ≤ P - L`. On an empty page, `P - 64 ≤ F ≤ P`.
2. **Insert.** An insert of `n` bytes **must succeed** if `n + 8 ≤ F`, and **must fail** with `ERR capacity` if `n > F`. In between it may do either. So a page of `P` bytes takes at least `floor((P - 64) / (n + 8))` records of `n` bytes before the first `ERR capacity`.
3. **Update.** An update of a record from `l` to `n` bytes **must succeed** if `n - l ≤ F`, and must fail with `ERR capacity` if `n - l > F`. An update to a shorter or equal record always succeeds.
4. **Space comes back.** After deleting records totaling `D` bytes, or shrinking records by `D` bytes in all, and then running `.slot compact`, `.slot free` is at least its value before them plus `D`. Compacting never decreases `.slot free`, and compacting twice gives the same value as compacting once. A page whose records have all been deleted holds at least as many records of a given size as it did the first time it was filled with them.
5. **Fragmented space is usable.** Insert and update compact the page themselves when the gap is too small, so the rules above hold without a prior `.slot compact`. The command exists so that `F` can be read.
6. **Failure changes nothing.** A command that returns an error leaves the page exactly as it was, with every record and `.slot free` unchanged, and writes nothing to the disk.

### P.5 Meta-commands

Arguments are separated by one or more spaces or tabs. A *number* is one or more decimal digits and nothing else, of any length. A *hex* argument is lowercase hex with an even number of digits and at least one byte.

| Request | Response |
|---|---|
| `.slot init <page>` | `OK` |
| `.slot insert <page> <hex>` | `OK <slot>` (no row lines) |
| `.slot get <page> <slot>` | `\| <hex>` then `OK` |
| `.slot update <page> <slot> <hex>` | `OK` |
| `.slot delete <page> <slot>` | `OK` |
| `.slot free <page>` | `OK <n>` |
| `.slot compact <page>` | `OK` |

### P.6 I/O counters

The `.stats` counters of chapter 3 count the page I/Os of `.slot` commands as they count any others, and there is still no cache. Each command touches its page at most once:

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.slot get`, `.slot free` | at most 1 | 0 |
| `.slot insert`, `.slot update`, `.slot delete`, `.slot compact` | at most 1 | at most 1 |
| `.slot init` | at most 1 | at most 1 |
| any command that returns an error | at most 1 | 0 |

So read the whole page once, change it in memory, and write it once. Do not write separate byte ranges for the header, the entry and the record. The harness checks these bounds on pages holding 3, 80 and 300 records.

### P.7 Errors

Check in this order. An error response has no row lines, the process keeps running, and nothing changes (rule 6 above).

1. **`ERR syntax`.** A missing or unknown subcommand (names are lower case); the wrong number of arguments (`init`, `free`, `compact` take one, `insert`, `get`, `delete` two, `update` three); a page or slot number that is not a number (`-1`, `1.5`, `x`, `+3`); a hex argument that is invalid, upper case, `0x`-prefixed, of odd length, or empty.
2. **`ERR io`.** A well-formed request naming a page that does not exist (at or beyond the page count, including values too large for 32 bits) or page 0.
3. **`ERR name`.** `get`, `update` or `delete` on a slot that is not live: deleted, never handed out, or beyond any number the page could have (including very large numbers).
4. **`ERR capacity`.** An `insert` or `update` whose record does not fit (rules 2 and 3 of P.4), including a record larger than the page.

Syntax is checked before range, and the page before the slot: `.slot get 99 x` is a syntax error, and `.slot get 99 5` is an I/O error.

### P.8 Example session

The page is the default 4096 bytes; hex values are short for readability.

```
> .page alloc
OK 1
> .slot init 1
OK
> .slot insert 1 68656c6c6f
OK 0
> .slot insert 1 776f726c64
OK 1
> .slot get 1 1
| 776f726c64
OK
> .slot delete 1 0
OK
> .slot get 1 0
ERR name: slot 0 is deleted
> .slot insert 1 ff
OK 0
> .slot update 1 1 776f726c6421
OK
> .slot get 1 1
| 776f726c6421
OK
> .slot free 1
OK 4055
> .slot compact 1
OK
> .slot free 1
OK 4065
> .slot insert 1 00
OK 2
> .slot get 1 7
ERR name: slot 7 does not exist
> .slot insert 1 zz
ERR syntax: hex argument must be lowercase hex with an even number of digits
> .slot insert 9 00
ERR io: page 9 is out of range (page count 2)
> .slot insert 1 000000...(5,000 bytes)
ERR capacity: a 5000-byte record does not fit (4060 bytes free)
```

The `.slot free` values depend on your layout (the example uses the recommended one). The first is ten bytes smaller than the second: five bytes of the deleted record and five of the one the update replaced are holes until the compaction reclaims them. The harness never compares `.slot free` with a fixed number, only with the relations of P.4.

### P.9 What you must keep working

Chapters 1 to 3 keep their behavior. `.slot` commands share the data file with `.page` commands: the harness writes bytes to some pages with `.page write` and checks that `.slot` commands on another page leave them alone.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 4
```

Use `--through 4` to include chapters 1 to 3. The tests are in `harness/chapters/ch04/`: seven `.dbt` scripts and three Python files with 15 more tests in all, 22 tests in total.

| Test | What it checks |
|---|---|
| `basic` | Init, insert, get, update to shorter, same and longer values, delete; the lowest-free-slot rule; all 256 byte values; re-initializing a recycled page and a page that holds records. |
| `errors` | The classification of P.7: about sixty requests, the order of checks, and unchanged state afterwards. |
| `compact` | Contents and slot numbers across compaction, tombstone reuse, and deleting every record. |
| `restart` | Records, tombstones and slot numbers across several graceful restarts. |
| `pagesize_1024`, `pagesize_16384` | The same behavior at other page sizes, with records that fit in one and not in the other. |
| `costs` | Read and write counts of each command (P.6). |
| `test_capacity.test_empty_page_free_space`, `test_records_per_page_meet_the_overhead_budget` | The 64-byte page budget, and that at least `floor((P - 64) / (n + 8))` records of `n` bytes fit, for 18 combinations of page and record size. |
| `test_capacity.test_full_page_is_not_corrupted` | After `ERR capacity`, every record reads back and `.slot free` is unchanged; the largest record that fits an empty page. |
| `test_capacity.test_insert_fits_exactly_when_the_free_bytes_say_so` | Rule 2 of P.4 on 300 random inserts and deletes, both directions. |
| `test_capacity.test_delete_and_compact_reclaim_space` | Rule 4: space freed by deletes comes back, contents and slot numbers stay, compaction is idempotent. |
| `test_capacity.test_insert_compacts_when_it_has_to` | A record as big as all the scattered holes plus the gap, less 8, fits without calling `.slot compact`. |
| `test_capacity.test_update_growth_bounds` | Rule 3: growth by exactly `F` fits, by `F + 1` does not, and a refused update keeps the old record; rule 4 for a shrinking update. |
| `test_capacity.test_churn_does_not_leak_space` | Rule 4 over five rounds of fill and delete-all: the page never holds fewer records than in the first round. |
| `test_model.test_random_workload_page_{1024,4096,16384}` | Seeded random inserts, updates, deletes, compactions, reads and restarts on three pages each, against a dictionary model, with the budget and fit rules checked along the way. |
| `test_costs.*` | One read and one write at most per command, none for failures, independence from the number of records, and that other pages and page 0 stay byte-identical. |

The performance checks are the table in Performance section 3: bounds of at most one read and one write per command. Nothing is timed.

### Debugging tips

- **Build the invariant checker of section 7 first** and call it after every operation while debugging. Most failures of the random tests are an invariant broken a few operations earlier.
- **Records change after compaction.** You are moving records in increasing offset order, or copying with a routine that does not handle overlap. Compact from the end of the page and use a move.
- **A slot number changes after a delete.** You removed the directory entry. Tombstone it.
- **`insert` returns the wrong slot.** The rule is the lowest slot that is not live, not the most recently freed and not the end of the directory.
- **Capacity tests fail with a full page far below the budget.** Check the overhead: an entry larger than 8 bytes, a header larger than 64, or a record stored with a length prefix of its own on top of the slot entry.
- **`ERR capacity` although `.slot free` says there is room.** You compare against the contiguous gap only; compact, then compare. The reverse, a successful insert of a record longer than the free bytes, means your `.slot free` is too small or your accounting double-counts.
- **A refused command changes `.slot free` or costs a write.** You compacted the real page before deciding to fail. Work on a copy and write it back only on success.
- **Cost tests show two reads.** You read the header, then the entry, then the record. Read the whole page once.
- As before, `--verbose`, `--seed N` and `--keep-data` help, and every randomized failure prints its seed.

When all 22 tests of chapter 4 pass (and the 76 of chapters 1 to 3 still do), you are done.

## Going further

These are optional and untested.

- **Free-space reuse without compaction.** Keep a list of holes inside the page and place a new record into a hole that fits, as SQLite and InnoDB do. When is it faster than the lazy policy? When is it slower?
- **Eager compaction.** Compact on every delete and compare the number of bytes moved with the lazy policy over a random workload.
- **Trailing tombstones.** When the last entries of the directory are tombstones, shrink the directory so that the 4 bytes come back. Does it change which slot numbers an insert returns? (It should not.)
- **Narrow entries.** Pack offset and length into 3 or 2 bytes by counting in units of 4, and measure the capacity gain for small records and the loss from alignment padding.
- **Sorted slots.** Add an operation that inserts a record at a given position in the slot order, shifting entries, and use it to build a sorted page with binary search. You will need it in chapter 8.
- **A fill factor.** Make `.slot init` take an optional reserve and refuse inserts that would eat into it, leaving room for updates to grow.
- **Reading.** The PostgreSQL documentation chapter "Database Page Layout" describes a page with line pointers, in detail and with a diagram. The SQLite file-format document, section "B-tree pages", describes cell pointers, freeblocks and fragmentation. Graefe, *Modern B-Tree Techniques* (2011), covers node formats and record layout inside B-tree pages. Hellerstein, Stonebraker and Hamilton, *Architecture of a Database System* (2007), places the page layout in the context of the storage manager.
