# Chapter 5. Heap Files and Record IDs

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch05-architecture.svg)

*Figure 5.1. The ByoDB architecture. This chapter continues the access-methods layer: from one slotted page to a whole file of them.*

Chapter 4 gave you a page that holds variable-length records and names each one by a slot number. A single page is not a table. A table has thousands or millions of rows, spread over many pages, and the layer above wants to say "insert this row" without choosing a page, "give me row `7:2`" without knowing where page 7 is, and "update this row" without caring whether it still fits. This chapter builds that layer: the **heap file**, an unordered collection of slotted pages, with **record IDs** that stay valid as records grow, shrink and move.

Two problems from chapter 4 are waiting here. A record can be larger than a page, and a record can grow beyond the free space of its page. Both are solved with one idea: the RID is an address that the heap resolves, not a location that the heap promises. Chapter 6 will then put a cache under all of this, and chapter 7 will turn the heap into tables.

## Goals

By the end of this chapter you will be able to:

- explain what a heap file is, and why a RID, not a byte offset, is the stable name of a record;
- keep a **free-space map** so that an insert finds a page with room in constant time;
- keep a RID valid when an update outgrows its page, using a forwarding stub;
- store records larger than a page in chains of overflow pages;
- scan a heap and return every live record exactly once;
- predict the page I/O of each operation, and implement `.heap insert`, `.heap get`, `.heap update`, `.heap delete` and `.heap scan`.

## Concepts

### 1. A heap file

A **heap file** stores records with no order. An insert puts the record wherever there is room; a scan returns them in whatever order the pages are visited. "Heap" here means a pile, not the memory heap. It is the simplest way to organise a table, and the default in PostgreSQL. Ordered structures (B+trees, chapter 8) are built on top of it as indexes that point at heap records.

A heap is a set of **heap pages**, each a slotted page from chapter 4, plus **bookkeeping** to find them. All pages live in the one data file; the disk manager of chapter 3 allocates and frees them (the operations behind `.page alloc` and `.page free`). The heap needs three things the disk manager does not provide:

1. a way to find all of its pages again after a restart;
2. a way to find a page with enough free space for an insert;
3. a way to hold a record that does not fit in any page.

Figure 5.2 shows the design this chapter builds. A pointer in page 0 leads to a **directory**, a list of heap pages that also stores a **free-space map** (section 3). Heap pages hold records. Records too big for a page are stored in separate **overflow pages**, which are chained together and reached from a small stub in a heap page.

![A heap file: a root pointer in page 0, a directory with free-space classes, heap pages, and overflow pages](figures/ch05-heap-structure.svg)

*Figure 5.2. One heap file inside `db.byo`. Page 0 points to the directory; the directory lists the heap pages with a free-space class each; heap pages hold records; overflow chunks are separate pages. The RID `7:2` is resolved by reading page 7 and taking slot 2.*

Until chapter 7 there is **one heap per database**, and the `.heap` commands operate on it. In chapter 7 the catalog will create one heap per table, and the code you write now becomes a module that takes a heap's root as a parameter. Write it that way from the start.

### 2. RIDs and why they must not change

The RID is `page:slot`: the page ID in the data file and the slot number inside that page. Chapter 4 made the slot number stable inside its page. The heap extends the promise:

> A RID names the same record from the moment `.heap insert` returns it until the record is deleted. Updates never change it, whatever they do to the record's size or position.

The reason is the same as in chapter 4, one level up. Secondary indexes (chapter 10) store RIDs. An index on a million-row table holds a million RIDs, and an update that moved a row would have to find and fix every index entry that mentions it. If a row's RID changes only on delete and insert, the cost of an update stays independent of the number of indexes. PostgreSQL pays this price: an update there writes a new row version at a new address and so must touch every index, unless the new version lands on the same page (a "heap-only tuple"). A stable RID avoids that, at the price of an extra hop for records that have moved (section 6).

After a delete, the heap may give the same RID to a later insert. As in chapter 4, the layers above must remove every reference to a record when they delete it. The one thing the heap guarantees is that **an insert never returns the RID of a record that is still live**.

### 3. Finding room: the free-space map

An insert of `n` bytes needs a page with at least `n` plus one slot entry of free space. Three ways to find one:

- **Append only.** Always insert into the last page; when it is full, allocate another. It is `O(1)` and perfect for a table that is only appended to. After deletes it never reuses the holes in earlier pages, and a table with churn grows forever.
- **Scan for room.** Look at pages until one fits. It reuses space but costs up to one page read per page in the table, so insert time grows with table size. That is `O(pages)`.
- **A free-space map (FSM).** Keep a small table that says, for each heap page, roughly how much space it has. An insert consults the map, goes directly to a suitable page, and fixes the map afterwards. It reuses space and costs `O(1)` page I/O.

The FSM is the standard answer. PostgreSQL keeps one byte per page, as a separate file per table. You will keep one entry per heap page in the **directory** of Figure 5.2: the page ID and a **class**.

**Classes.** The class of a page is its free space quantized in steps of `P/32` bytes (128 bytes at `P = 4096`):

```
class(page) = floor(free_bytes(page) / step)       step = P / 32,  0 <= class <= 31
```

The free bytes are the total reclaimable space of the page: what `.slot free` would report right after a `.slot compact`. The class is a **lower bound**: a page of class `c` has at least `c × step` free bytes. That one property makes inserts simple. A record of stored size `s` needs `s + (slot entry)` bytes, so it surely fits in any page whose class is at least

```
want = ceil((s + slot_entry) / step)
```

Pick the page with the smallest class that is at least `want` (**best fit**), which packs pages tightly and leaves roomy pages for big records. If no page qualifies, allocate a new page. Figure 5.3 shows an example.

![Six heap pages with free-space classes; an insert needing class 2 picks the page of class 3, then the five steps of the insert](figures/ch05-fsm-insert.svg)

*Figure 5.3. Choosing a page for an insert. The in-memory map selects page 7 without any I/O; the insert reads and writes that page, and rewrites the directory entry only if the class changed.*

Why classes and not exact byte counts? Because every change to a page would then change its map entry, and each of those is a write. With classes of 128 bytes, a small change (a 20-byte insert, an update that grows a record by a few bytes) usually leaves the class alone; only changes that cross a 128-byte boundary cost a directory write. The lower bound costs a little density: a page whose free space is 110 bytes has class 0 and is treated as full though a 100-byte record would fit. The loss is under one step per page, about 3 percent of a 4 KiB page. That is small when a page holds many records, but when only a few fit, it can cost a whole record per page (five records where six would fit), which is why the packing bound in P.4 is looser for large records. The 9-byte minimum stored size of section 4 likewise makes records of 1 to 7 bytes cost more than their share, so P.4 starts at 8 bytes.

**Where the map lives.** Two choices:

- *In memory only,* rebuilt at startup by reading every heap page. Simple, but the first command after a restart costs `O(pages)`.
- *Persisted in the directory,* a short list of `(page ID, class)` entries in pages of their own, read once at startup. Changing an entry is a small ranged write (5 bytes), no read needed. This is what the recommended layout does.

The directory is a chain of pages, each with a next-page pointer and a list of 5-byte entries; an entry with page ID 0 ends the list. At startup (or at the first heap command) you read the chain and build the in-memory map. The root of the chain needs a home: the recommended place is a 4-byte field at **offset 32 of page 0**, past the 20-byte file header of Appendix C. The disk manager needs one internal method to write bytes of page 0 beyond the header; `.page write` keeps refusing page 0.

**A sloppy map is safe, a wrong one is not.** If the directory says class 5 and the page really has class 7, the heap wastes a little space. If it says 7 and the page has 5, an insert fails after reading the page. Because every change to a page updates its entry in the same command, the persisted value never exceeds the truth when the process is stopped gracefully. Chapter 21 will add crash recovery that keeps this true after a crash; until then, the safe habit is the one PostgreSQL uses: **treat the map as a hint and verify against the page**. If the insert into the chosen page fails, correct the entry and look again.

### 4. What a heap page stores in a slot

The slotted page stores opaque bytes. The heap needs to tell apart four things a slot can hold, so every stored record starts with a **kind byte**:

| Kind | Body | Meaning |
|---|---|---|
| **normal** | the record's bytes, then padding | a record stored in place |
| **forward** | target page, target slot | a stub at the home slot; the record lives elsewhere |
| **moved** | home page, home slot, the record's bytes | the relocated record; remembers its home RID |
| **overflow** | total length, first chunk page | a stub; the record is in a chain of overflow pages |

![The byte layout of the four stored forms: normal, forward, moved, and overflow](figures/ch05-record-forms.svg)

*Figure 5.4. The four stored forms. Integers are little-endian. These layouts are a recommendation; the harness checks only behavior.*

Notice that two of the forms are **stubs** that are 9 bytes: a kind byte and two 4-byte integers. This is deliberate, and it fixes a subtle problem. Suppose the page is full and a 5-byte record grows. The heap wants to replace it by a 9-byte forward stub. If the stub is *larger* than the record, the replacement is itself a growth that might not fit, and the heap would be stuck. The remedy is a **minimum stored size**: every record, in any form, occupies at least as many bytes as the larger stub. Pad small normal records up to that size (the recommended layout puts the pad count in the low bits of the kind byte, so the padding is not mistaken for data). Then replacing any stored record by a stub can only shrink the slot, and shrinking always succeeds (chapter 4, rule 3).

The relocated record carries its home RID so that a **scan** can report it under the RID the world knows, without visiting the stub first (section 5).

### 5. Insert, get, delete, scan

**Insert.** Build the stored form (a normal record, or an overflow stub after writing the chain, section 7). Work out `want`, ask the map for a page, read the page, call the slotted-page insert, write the page, and update the map entry if the class changed. The RID is `page:slot`, with the slot chosen by the slotted page (the lowest free slot number, as in chapter 4). If no page has room, `.page alloc` a new one, format it with the slotted-page initializer, and register it in the directory first. Counting I/O: one page read and one page write, plus at most one small directory write. A new page adds an allocation and a directory entry.

**Get.** Check that the page is one of the heap's pages (the in-memory map knows), read it, and look at the slot. A deleted or unknown slot is `ERR name`. A normal record: done. A forward stub: read the target page and return the moved record. An overflow stub: walk the chain. The common case costs one read.

The slot of a moved record, like the slot of any overflow or forward target, was never handed out as a RID, so `.heap get`, `.update` and `.delete` on it are `ERR name` (P.5): only the home slot is live.

**Delete.** Find the home record. If it is a forward stub, delete the moved record too (otherwise it becomes a ghost that a scan reports). If it is an overflow stub, free the chain. Then delete the home slot and update the map. The page's holes are reclaimed by the next insert or update that needs room, as in chapter 4.

**Scan.** Visit every heap page once, in any order the directory gives. In each page, look at each live slot and emit:

- a *normal* record, under `page:slot`;
- a *moved* record, under the home RID stored in its body;
- an *overflow* record, after reading its chain, under `page:slot`;
- nothing for a *forward* stub, because the moved record reports itself.

Every live record then appears exactly once, with its stable RID, and a scan reads each heap page once, plus the overflow chains. The alternative, following each stub to its target, doubles the reads for moved records and is the reason the moved form carries a back-pointer.

### 6. Updates that grow: forwarding

An update replaces the record's bytes, and the RID must survive. There are four cases, in order of preference.

1. **It fits at home.** If the home page can hold the new bytes (after compaction if needed), use the slotted-page update. Nothing else changes.
2. **It does not fit at home.** Store the new bytes elsewhere as a *moved* record, using the free-space map to find a page, and replace the home slot's content by a forward stub pointing at it. The stub is no larger than anything it replaces (section 4), so this step cannot fail.
3. **It is already forwarded.** Try to rewrite the moved record in place at its target. If it does not fit there, insert a new moved record elsewhere, point the stub at it, and delete the old one. The stub always points straight at the record, so a lookup never follows more than **one hop**.
4. **It becomes large.** If the new record is bigger than a quarter page, store it as an overflow record (section 7); the home slot becomes an overflow stub, and anything it owned (a moved record or an old chain) is freed.

![Before and after an update that does not fit: the home slot holds a forward stub pointing to a moved record in another page](figures/ch05-forwarding.svg)

*Figure 5.5. Forwarding. A full page cannot hold the grown record, so the record moves to page 12 and slot 2 of page 7 becomes a 9-byte stub. The RID `7:2` is unchanged and `.heap get 7:2` costs two page reads.*

The whole update, as pseudocode:

```
update(rid, new_bytes):
    home, old = read the home record at rid            # ERR name if not live
    if len(new_bytes) > LARGE_LIMIT:                    # case 4
        stub = overflow_stub(write_chain(new_bytes))
        release(old)                                    # frees a moved record or a chain
        replace_in_place(home, rid.slot, stub)          # never grows
    elif old is a forward stub:                         # case 3
        moved = moved_record(rid, new_bytes)
        if not try_replace(target_page, target_slot, moved):
            t2 = insert_anywhere(moved)
            replace_in_place(home, rid.slot, forward_stub(t2))
            delete_slot(target_page, target_slot)
    else:                                               # cases 1 and 2
        release(old)                                    # an old chain, if any
        if not try_replace(home, rid.slot, normal(new_bytes)):
            t = insert_anywhere(moved_record(rid, new_bytes))
            replace_in_place(home, rid.slot, forward_stub(t))
    write every page that changed, update free-space map entries
```

`try_replace` is the slotted-page update with one addition: if the update is refused, the page must be left exactly as it was. Chapter 4 allows an update to rearrange the page while trying; a refused heap update that has left a half-compacted page with a zeroed slot is a bug waiting for the random test.

A record that has been forwarded stays forwarded even if it later shrinks. Bringing it home again is an optimization (see Going further): the harness does not require it.

### 7. Records larger than a page: overflow chains

A slotted page cannot hold a record bigger than itself, and a record of more than about half a page wastes up to half of the page: after one such record the second does not fit. A record larger than a quarter of a page is therefore moved out of the heap page entirely. The heap page keeps a 9-byte overflow stub with the total length and the first chunk page; the bytes go into a chain of **chunk pages**, each holding an 8-byte header (the next page, 0 at the end, and the chunk length) and up to `P - 8` bytes of the record.

![An overflow stub in a heap page pointing to a chain of chunk pages](figures/ch05-overflow-chain.svg)

*Figure 5.6. An overflow chain for a 1 MiB record at `P = 4096`: one stub, 257 chunk pages linked by their headers.*

The rules:

- **Insert.** Allocate the chunk pages, write them with their links, then insert the stub like any other record. A 1 MiB record costs 257 page allocations and writes; this is unavoidable and, by design, rare.
- **Get.** Read the stub, then follow the chain. Cost: `1 + ceil(n / (P - 8))` reads.
- **Delete or shrink.** Walk the chain and return each chunk page with `.page free`. Those pages are the first ones `.page alloc` will hand out again.
- **Update.** Write the new chain before freeing the old one, so a failure part way never leaves a stub pointing at nothing. The file may grow by one chain for a moment; repeated updates must not keep growing it, and the harness checks exactly that.
- **Large means more than `P/4`.** That figure is the book's fixed design choice and comes from the packing argument above. The harness does not check the threshold itself. It checks that records of every size round-trip, and that many large records use close to the minimum number of pages.

Chunk pages are not slotted pages and are not part of the directory, so a scan does not visit them directly; it reaches them through their stub.

### 8. Invariants worth checking

Write a checker and run it while debugging, as in chapter 4. It should confirm that:

1. every live slot of every heap page has a valid kind, and every forward stub points to a *moved* record whose home RID points back to the stub;
2. every moved record is pointed to by exactly one stub (no ghosts);
3. every overflow chain is as long as its stub says and ends with next page 0;
4. no page is in two places: not a heap page and a chunk page, not in two chains, not on the disk manager's free list while the heap still uses it;
5. every directory entry's class is at most the page's true class.

Most of the random-test failures you will see are one of these broken a few operations before the visible symptom.

## Performance

### 1. The cost of each operation

Without a buffer pool (chapter 6), each command reads the pages it needs and writes the pages it changes, once each. Let `P` be the page size, `n` a record's length and `c(n) = ceil(n / (P - 8))` the number of chunk pages of a large record.

| Operation | Page reads | Page writes |
|---|---|---|
| `get`, normal record | 1 | 0 |
| `get`, forwarded record | 2 | 0 |
| `get`, overflow record | `1 + c(n)` | 0 |
| `insert`, normal record | 1 | 1, plus a directory entry write when the class changed |
| `insert`, new heap page needed | 1 | a few (allocation, directory entry), amortized over a page of records |
| `update` in place | 1 | 1 (and a directory write if the class changed) |
| `update` that moves a record | 2 | 2 to 3 |
| `delete`, normal | 1 | 1 (and the directory write) |
| `delete`, forwarded | 2 | 2 (and directory writes) |
| `scan` | every heap page once, plus chains | 0 |
| any failing command | at most 1 | 0 |

The bounds in the Project section (P.6) follow from this table with some slack: they allow up to 64 bytes of overhead per chunk page (so `ceil(n / (P - 64))` chunks instead of `c(n)`), one extra read for the stub of an overflow record, and a few writes for the directory and page allocations.

### 2. Insert with and without the map

Figure 5.7 contrasts the two designs of section 3 as the table grows. With a free-space map an insert reads exactly one heap page whatever the table size. Without one, the heap must search, and a table of 1000 pages can need hundreds of reads for one insert. The harness measures average reads and writes per insert at 0, 3000 and 12000 records and requires them to stay flat.

![Page reads per insert against table size: flat with a free-space map, linear without](figures/ch05-insert-cost.svg)

*Figure 5.7. Why the map matters. The shape is illustrative; the test measures the flat line.*

### 3. Space amplification

A heap page spends `16 + 4 × slots` bytes on the slotted layout (chapter 4), plus a kind byte per record, and loses up to one class step to quantization. For 100-byte records at `P = 4096`, a record costs 105 bytes stored and the page holds 38 of them against 37 from the chapter 4 budget. The ratio

```
space amplification = pages used / ideal pages,   ideal = ceil(N / floor((P - 64) / (n + 8)))
```

must stay within 1.15 for the harness (1.3 for records so large that fewer than eight fit in a page, Project P.4), plus a constant for the file header and bookkeeping pages. Deletes and updates create holes the map must find again; a churn test replaces records at random and requires the page count to stay within 15 percent. The real risk in practice is **uneven shrinkage**: a table where each page lost half its records occupies twice the pages it needs, and only a rewrite (`VACUUM FULL` in PostgreSQL) compacts it. Our heap does not return empty pages to the disk manager; Going further asks you to.

### 4. Scans, forwarding and overflow

A scan reads each heap page once: `H` reads for `H` heap pages, or at most `H + (overflow chunks)` when large records exist. The harness bounds it by the total page count minus one, since every page except page 0 is a heap, directory or chunk page.

Forwarding costs one extra read per access to a moved record. A table where many records have outgrown their pages pays it on a large share of its lookups. PostgreSQL limits the damage by leaving room in each page (`fillfactor`), trading density for fewer moves. The extra cost stays at one read only because stubs never form a chain: if a record that moved twice were reached through two stubs, the cost would grow with the number of updates, so the heap rewrites the one stub instead (section 6, case 3).

Overflow records cost one read per chunk. A scan that touches a table full of them is dominated by the chains. That is why real systems store large values out of line, in a side structure that is not read unless the column is needed: PostgreSQL's TOAST, and the overflow pages of SQLite and InnoDB.

### 5. What real systems do

- **PostgreSQL** heaps have 8 KiB pages with line pointers, as in chapter 4, and a TID `(block, offset)` is the RID. Its free-space map is a separate fork with one byte per page arranged as a tree, so that finding a page of at least a given class is logarithmic in the table size, not linear. It is not WAL-logged in the usual sense; after a crash it may be stale, and a vacuum corrects it, which is why the insert path verifies the page, as above. Instead of forwarding stubs, an update creates a new row version at a new TID, and the old version leaves a redirect only if the new one lands on the same page and no indexed column changed (a heap-only tuple, HOT chain); otherwise every index is updated too.
- **SQLite** has no heap file: a table is a B-tree keyed by an internal row ID. Large values spill into chains of overflow pages, as in section 7.
- **InnoDB** stores rows in the leaves of the clustered primary-key B+tree, so a table is not a heap at all. Large values go to off-page storage with a 20-byte pointer kept in the row.
- **SQL Server** has both: heaps with 8-byte row locators, and forwarding records, essentially section 6. Its documentation advises against heaps with many updates for the reason given above.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **heap file** module and the meta-commands `.heap insert`, `.heap get`, `.heap update`, `.heap delete` and `.heap scan`. The heap uses the slotted pages of chapter 4 and the disk manager of chapter 3, and it must work for every page size from 1024 to 65536. There is **one heap per database**: the commands name no table.

New or changed behavior elsewhere: the database must now accept request lines of **at least 4 MiB** (chapter 1 required 1 MiB). A 1 MiB record is a 2 MiB hex string, and the harness sends a `.heap insert` line just under 4 MiB. There are no new flags and no new `.stats` keys.

### P.2 Records and RIDs

- A **record** is a non-empty byte string, given as bare lowercase hex with an even number of digits (chapter 4, P.5). Its bytes are opaque.
- A **RID** is written `page:slot`, two decimal numbers separated by one colon, with no sign and no spaces. `.heap insert` answers `OK <rid>`.
- **A RID names its record until the record is deleted.** `.heap update` never changes it. An insert **never returns the RID of a live record**. A later insert may return the RID of a deleted record.
- Records may have any length from 1 byte to at least **1 MiB**, and as long as fits in a 4 MiB request line. The harness does not check where a record is stored, only that it round-trips.
- A heap that has never held a record scans as `OK 0 rows`, and every RID names nothing in it.
- A heap, with all its records and RIDs, survives a graceful restart, repeated restarts, and any number of operations after one.
- `.heap` commands and the commands of earlier chapters share the data file. In a database where it uses `.heap`, the harness never sends `.page alloc|free|write` or `.slot` commands; it does use `.page count` and `.stats`. Chapter 7 will own the heap's root; until then your root pointer is yours.

### P.3 Commands

Arguments are separated by one or more spaces or tabs. A *RID* is `<digits>:<digits>` of any length. A *hex* argument is lowercase hex with an even number of digits and at least one byte.

| Request | Response |
|---|---|
| `.heap insert <hex>` | `OK <rid>` (no row lines) |
| `.heap get <rid>` | `\| <hex>` then `OK` |
| `.heap update <rid> <hex>` | `OK` |
| `.heap delete <rid>` | `OK` |
| `.heap scan` | one row line `\| <rid>\|<hex>` per live record, in any order, then `OK <n> rows` |

`.heap scan` lists **every live record exactly once, under its stable RID**: a forwarded record under the RID of its home slot, never twice, never under a stub or a target address. The order is not specified; the harness sorts. `<n>` is the number of row lines.

### P.4 Space

Let `P` be the page size. The harness checks the following bounds on the data file's page count (`.page count`), counting page 0, the heap's bookkeeping, and everything else.

1. **Packing.** After inserting `N` records of `s` bytes each, with `s` at least 8 and at most `(P - 64) / 8 - 8` (so at least eight records fit per page), the page count is at most `1.15 × ideal + 3`; for `s` above that and up to `P/4`, where whole records are lost to the class quantization, the bound is `1.3 × ideal + 3`. In both, `ideal = ceil(N / floor((P - 64) / (s + 8)))`. For records of mixed sizes, all in the first range, the bound is `1.15 × ideal + 3` with `ideal = ceil(total of (s + 8) / (P - 64))`.
2. **Large records.** `K` records of `n` bytes, with `n` larger than `P/4`, occupy at most `1.15 × K × ceil(n / (P - 64)) + 3` pages. A chunk page may spend at most 64 bytes on overhead.
3. **Reuse.** After deleting every record and inserting the same again, the page count is at most 2 more than after the first fill. After deleting a random half and inserting that many records, it is at most 5 more, and a further round of deletes and inserts after a restart at most 8 more. Replacing a random record by a new one of the same size 4000 times in a heap of 800 does not grow the file by more than 15 percent plus 2 pages.
4. **No leaks.** Deleting a large record, or replacing it by a different one, frees its chain: repeated delete-and-insert of a 300 KiB record keeps the page count within 2 pages, and repeated shrink-and-grow updates within the size of the smaller chain plus 3. Deleting records that were forwarded frees both the stub and the target: a workload of inserts and growing updates, run again after deleting every record, ends with at most 3 more pages than the first run.

### P.5 Errors

Check in this order. An error response has no row lines, the process keeps running, and nothing changes.

1. **`ERR syntax`.** A missing or unknown subcommand (names are lower case); the wrong number of arguments (`get` and `delete` and `insert` take one, `update` two, `scan` none); a RID that is not two decimal numbers around a colon (`1`, `1:`, `:1`, `-1:0`, `1.5:0`, `+1:0`, `1:2:3`, `a:b`); a hex argument that is invalid, upper case, `0x`-prefixed, of odd length, or empty.
2. **`ERR name`.** A well-formed RID that names no live record: a page that does not exist or is not a heap page (including page 0 and numbers too large for 32 bits), a slot that was never handed out or has been deleted (including very large slot numbers).

There is no `ERR capacity` from a heap: whatever fits in a file fits in the heap. Syntax is checked before names: `.heap get 9:x` is a syntax error.

### P.6 I/O counters

The `.stats` counters of chapter 3 count heap I/O exactly as they count any other. There is still no cache. The harness issues one harmless `.heap get` after every start before it measures, because loading the directory may cost reads the first time.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.heap get`, record stored in its page | at most 1 | 0 |
| `.heap get`, forwarded record, however often it was updated | at most 2 | 0 |
| `.heap get`, record of `n` bytes in an overflow chain | at most `ceil(n / (P - 64)) + 2` | 0 |
| `.heap update` shorter record, `.heap delete`, normal record | at most 1 | at most 2 |
| `.heap update` of a forwarded record | at most 3 | at most 6 |
| `.heap delete` of a forwarded record | at most 2 | at most 4 |
| `.heap scan` | at most `page count - 1` | 0 |
| `.heap scan` with moved records | at most `2 × (page count - 1)` | 0 |
| any command that returns an error | at most 1 | 0 |

For inserts the harness checks averages over 1000 consecutive inserts of 60-byte records: **at most 2 reads and 4 writes per insert**, and the averages measured with 3000 and with 12000 records already in the table must not exceed 1.3 times the average measured on an empty heap, plus 0.2. This is the test that an insert does not search.

### P.7 Example session

RIDs and the page count depend on your layout; the harness never compares them with fixed values. The page size is the default 4096.

```
> .heap scan
OK 0 rows
> .heap insert 68656c6c6f
OK 2:0
> .heap insert 776f726c64
OK 2:1
> .heap get 2:1
| 776f726c64
OK
> .heap update 2:0 68656c6c6f2c20776f726c6421
OK
> .heap delete 2:1
OK
> .heap get 2:1
ERR name: no record at 2:1
> .heap scan
| 2:0|68656c6c6f2c20776f726c6421
OK 1 rows
> .heap insert ab
OK 2:1
> .heap get 1
ERR syntax: a RID is <page>:<slot>, two decimal numbers
> .heap insert zz
ERR syntax: hex argument must be lowercase hex with an even number of digits
```

Here page 1 is the directory and page 2 the first heap page; the third insert reused slot 1 of the same page. The example shows nothing that a different layout could not produce, except the numbers.

### P.8 What you must keep working

Chapters 1 to 4 keep their behavior. The new request-length limit applies to every command.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 5
```

Use `--through 5` to include chapters 1 to 4. The tests are in `harness/chapters/ch05/`: one `.dbt` script and six Python files, 25 tests in all.

| Test | What it checks |
|---|---|
| `errors` | The classification of P.5: about fifty requests, the order of checks, and an empty heap afterwards. |
| `test_basic.test_insert_get_update_delete_scan` | The life of a record: update to shorter, equal and longer bytes, delete, `ERR name` afterwards, scan equals the model, delete-all and reuse. |
| `test_basic.test_every_byte_value_round_trips`, `test_rids_of_live_records_are_distinct` | Opaque bytes; no insert returns a live RID over 500 inserts with deletes. |
| `test_basic.test_records_survive_restarts`, `test_works_at_other_page_sizes` | Three restarts with updates and deletes; page sizes 1024, 16384 and 65536. |
| `test_model.test_random_workload_{4096,1024}` | 10,000 and 3,000 seeded random inserts, updates, deletes and gets, with sizes up to six pages and restarts, against a dictionary model. |
| `test_forwarding.test_growing_record_keeps_its_rid` | Records of a full page grow, shrink and grow again; RIDs, contents, restart, no ghost after delete. |
| `test_forwarding.test_following_a_forward_costs_one_extra_read` | Forty updates of one record: a get never costs more than two reads; update and delete costs of a forwarded record. |
| `test_forwarding.test_forwarding_does_not_leak_pages` | P.4 rule 4 for forwarded records: two rounds of the same workload, the second reuses the first's pages. |
| `test_overflow.test_sizes_around_the_overflow_threshold` | Sizes `P/4 - 1` to `9P` at three page sizes, every transition between sizes, restart. |
| `test_overflow.test_one_mebibyte_record` | A 1 MiB record: round trip, restart, read cost, scan, longer update, shrink, delete. |
| `test_overflow.test_request_line_of_four_mebibytes` | A `.heap insert` line just under 4 MiB (P.1). |
| `test_overflow.test_overflow_pages_are_returned_when_the_record_goes`, `test_many_large_records_pack_into_pages` | P.4 rules 2 and 4. |
| `test_space.test_packing_stays_within_15_percent`, `test_packing_with_mixed_sizes` | P.4 rule 1 over seven page-size and record-size combinations, and random sizes. |
| `test_space.test_deleted_space_is_reused`, `test_steady_churn_does_not_grow_the_file` | P.4 rule 3, including after a restart. |
| `test_costs.*` | The table in P.6: get, update and delete, insert averages at three table sizes, scan, and failing commands. |

### Debugging tips

- **Build the invariant checker of section 8 first.** It finds most bugs before the tests do.
- **`ERR name` for a record you just inserted.** The in-memory map or the page list was not updated when a new page was created, or it was not rebuilt after a restart.
- **A record is listed twice, or under the wrong RID.** A scan reports forward stubs, or reports moved records under their own address. Use the home RID stored in the moved record.
- **Updates of grown records corrupt a neighbor.** A refused slotted-page update left the page half-changed. Restore it before falling back to forwarding.
- **Page count grows when records are deleted and reinserted.** The map is not updated on delete, or a moved record's target is not freed along with the stub. Check chains and targets in the invariant checker.
- **Insert cost grows with table size.** The insert looks for room by reading pages. Use the map and read only the chosen page.
- **A forwarded record costs three reads.** A stub points to a stub. Update the stub, not the target.
- **Timeouts in the 1 MiB tests.** You rebuild the chain on every read, copy bytes quadratically, or read a page per byte.
- As before, `--verbose`, `--seed N` and `--keep-data` help, and every randomized failure prints its seed.

When all 25 tests of chapter 5 pass (and the 98 of chapters 1 to 4 still do), you are done.

## Going further

These are optional and untested.

- **A tree for the map.** Replace the linear search through the in-memory classes by a structure that finds the best page in `O(log pages)`, or `O(1)` with a bucket per class. At what table size does it matter?
- **Pulling a record home.** After a delete or shrink, a forwarded record may fit at home again. Bring it back and remove the stub. How often does it pay?
- **Releasing empty pages.** When a page's last record is deleted, return it to the disk manager and remove its directory entry. What breaks if a stale RID names that page?
- **A fill factor.** Reserve a percentage of each page for growth, so fewer updates forward. Measure insert density against forward rate on an update-heavy workload.
- **Insert hints.** Remember the last page an insert used and try it first. When does it beat best fit?
- **Reading.** The PostgreSQL documentation, "Free Space Map" and "Database Page Layout"; Hellerstein, Stonebraker and Hamilton, *Architecture of a Database System* (2007), section 5.3 on storage; and the SQL Server documentation on heaps and forwarded records.
