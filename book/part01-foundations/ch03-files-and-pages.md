# Chapter 3. Files and Pages: The Disk Manager

## Where we are

![The ByoDB architecture with the disk manager layer highlighted](figures/ch03-architecture.svg)

*Figure 3.1. The ByoDB architecture. This chapter builds the bottom layer: the disk manager, which owns the data file and moves fixed-size pages between memory and disk.*

Chapter 2 gave you a codec: a way to turn values into bytes and back. Those bytes still live only in memory and vanish when the process ends. This chapter gives them somewhere to go. It builds the lowest layer of the engine, the **disk manager** (also called the *pager*), which owns the single data file `DATA_DIR/db.byo` and treats it as an array of equal-size blocks called **pages**.

The disk manager is small and deliberately dull. It knows nothing about rows, tables, or indexes. It can allocate a page, free a page, read some bytes from a page and write some bytes to a page, and it counts how often it touches the file. Every layer above it, from slotted pages in chapter 4 to the write-ahead log in chapter 20, will be built on those few operations, so the details matter: where the file's first bytes are, what happens when the process stops, and what the word "durable" really promises.

## Goals

By the end of this chapter you will be able to:

- explain why a database stores data in fixed-size pages, and how the page size trades fanout against transfer cost;
- lay out a data file with a self-describing header and compute the byte offset of any page;
- allocate, free and reuse pages with a free list, in constant time;
- say exactly what `write` and `fsync` guarantee, and why a page write can be torn by a crash;
- count page I/Os, and tell sequential from random access;
- implement the `.page` commands, `.stats` and `.stats reset`, and pass the chapter 3 tests.

## Concepts

### 1. Why pages

A storage device does not hand out single bytes. A hard disk reads and writes **sectors**, traditionally 512 bytes and now often 4096. Flash is organized in pages of its own (commonly 4 to 16 KiB) and erases in blocks of many pages. Even RAM is moved to and from the CPU in 64-byte cache lines. Whatever the medium, the unit of transfer is a block, and the cost of a transfer is mostly the fixed price of asking for it, not the number of bytes in it. Reading one byte of a sector costs the same as reading all of it.

A database that wants to run well on such devices adopts the same view. It cuts its data file into **pages** of one fixed size (4096 bytes by default in ByoDB) and does all of its I/O in whole pages. This single decision pays off all through the book.

- **Addressing is trivial.** A page is named by a number, its **page ID**. Page `n` starts at byte `n × page_size`. No directory maps names to locations.
- **Space is reusable.** Because all pages are the same size, any freed page can hold anything else. There is no external fragmentation at this level.
- **Cost is countable.** One page read is one unit of cost. The rest of the book counts page I/Os, because they are what makes a database slow.
- **Everything above can be designed around a block.** A B+tree node is a page; a slotted page holds records; the log tracks changes per page. A uniform block is the common currency.

The page size is a trade-off we revisit in the Performance section. For now: it is a power of two so that page boundaries line up with sector and file-system block boundaries (with pages of 4096 bytes or more every page covers whole blocks; smaller pages share a block and lose that benefit), it is fixed when the database is created, and ByoDB lets you choose any power of two from 1024 to 65536 with `--page-size`.

### 2. The file is an array of pages

ByoDB keeps all table and index data in one file. Page IDs are unsigned 32-bit integers, so a 4 KiB-page database can hold up to 16 TiB. Page `n` begins at byte `n × page_size` and is `page_size` bytes long. The file therefore always has the size

```
file size = page_count × page_size
```

and growing the database means appending pages to the end. Figure 3.2 shows the layout.

![Layout of db.byo: a header page followed by data pages, with byte offsets](figures/ch03-file-layout.svg)

*Figure 3.2. The data file. Page 0 is the file header; pages 1 and up are available to the layers above. The byte offset of a page is its ID times the page size.*

Page 0 is special. It always exists, so a new database is one page long, and it describes the file. It is never given out by the allocator, and it can never be on the free list, which lets the number 0 mean "no page" wherever a page ID is optional (the end of a chain, an empty list).

### 3. The header

The first 20 bytes of page 0 are fixed by Appendix C.2:

| Offset | Size | Field | Notes |
|---|---|---|---|
| 0 | 8 | magic | the bytes `42 59 4f 44 42 00 00 01`, which spell `BYODB`, two zero bytes and a 1 |
| 8 | 4 | page size | unsigned 32-bit little-endian |
| 12 | 4 | page count | unsigned 32-bit little-endian, including page 0 |
| 16 | 4 | free-list head | page ID of the first free page, or 0 |

The rest of page 0 is yours. Later chapters will put the catalog's root pointer there.

Why have a header at all? Because a file by itself is just bytes, and the program that opens it needs to know three things before it can do anything: that this really is a ByoDB file, how big its pages are, and where the allocator's state lives.

- The **magic number** guards against opening the wrong file. If someone points `--data-dir` at a directory that holds a different program's file called `db.byo`, you want a clear refusal, not a misinterpreted page 0. A magic that includes a version byte (the final `01`) also lets a future format change be recognized instead of misread.
- The **page size** is a property of the file, not of the process. Every offset in the file depends on it, so the file must record it. If the user asks for `--page-size 8192` on a file created with 4096, there are two defensible responses: reinterpret the file (which would corrupt it) or refuse. ByoDB refuses. If the flag is absent, the file's recorded page size wins.
- The **page count** and **free-list head** are the allocator's persistent state. Section 5 shows how they work together.

Multi-byte integers in the header are little-endian, as chapter 2 recommended for everything except order-preserving keys. A modern CPU is little-endian, so reading the header costs nothing.

**Opening a file** is therefore a short procedure. If the file does not exist or is empty, create it: write a whole zero-filled page 0 containing the header with page count 1 and free-list head 0, make it durable, and make its directory entry durable too (section 6). Otherwise read the first 20 bytes and validate them: the magic must match; the page size must be a power of two between 1024 and 65536; the page count must be at least 1; and the file must be at least `page_count × page_size` bytes long. A file shorter than its header claims is damaged, and a database must refuse to open damaged files rather than "do its best". A file *longer* than the header says is not damaged in the same way: it is what remains if a crash happened after the file was extended but before the header was updated. Truncating the extra bytes is safe. Other consistency checks, such as a free-list head at or beyond the page count, are a good idea too.

### 4. Reading and writing a page

Operating systems offer two ways to move bytes between a file and memory. The older one keeps a **file position**: you seek to an offset and then read or write from there. The better one for a database is **positional I/O**, calls that take the offset as an argument (`pread` and `pwrite` on Unix, `ReadFile` and `WriteFile` with an overlapped offset on Windows). Positional calls do not share a mutable position, so they compose with later chapters that read and write from several threads. They also make it obvious that "read page `n`" is a single operation.

A few facts about the calls themselves that bite first-time implementers:

- **A read or write may transfer fewer bytes than asked.** The call returns the count it actually moved. Reading past the end of the file returns fewer bytes (or zero), and a write may be cut short by a full disk or a signal. A disk manager checks the count every time and loops or reports `ERR io`; it never assumes success.
- **Extending the file.** Writing at an offset beyond the current end of the file makes the file longer. The gap in between is a *hole*: it reads back as zeros but may not occupy any disk space (a *sparse file*). That is convenient, but it postpones the moment the file system discovers it is out of space until some later write. For a database that moment should be now, so ByoDB extends the file by actually writing a full page of zero bytes. The new page is then physically present and genuinely zero.
- **Page-aligned I/O is cheap.** A request that covers whole file system blocks avoids the kernel having to read the old block before it can partly overwrite it. A page that is a multiple of the block size and starts on a block boundary is in the fast case. With the usual 4096-byte blocks that holds for pages of 4096 bytes or more (the offset is `n × page_size`); a 1024- or 2048-byte page is a fraction of a block and gets no such guarantee, nor does a small ranged `.page write`.

The meta-commands of this chapter read and write *byte ranges inside a page*, not whole pages: `.page write <id> <off> <hex>` replaces `len` bytes starting at byte `off` of the page, and `.page read <id> <off> <len>` returns them. In a real engine the unit of transfer is the whole page, and the layer above the buffer pool edits the page in memory. Here, before the pool exists (chapter 6), the command layer has to be able to name a few bytes. The simplest implementation writes those bytes directly at file offset `id × page_size + off`. The contract in section P.5 says this costs exactly one write and no read, which you cannot achieve by reading the whole page, patching it and writing it back.

Every request is checked against the file before any I/O. A page ID at or beyond the page count, a range `off + len` beyond the page size, and any write to page 0 are all `ERR io` and do nothing. Checking first matters: a request for byte 4090 of a 4096-byte page must not quietly spill into the next page.

### 5. Allocation and the free list

Pages are created and destroyed constantly: tables grow and shrink, index nodes split and merge, and temporary data comes and goes. The disk manager needs a way to hand out a page and take one back. It must also remember which pages are free *across restarts*, or a database that is created and dropped a thousand times will grow forever.

Allocation has two cases.

1. **There is a free page.** Reuse it.
2. **There is none.** Extend the file by one page.

A **free list** answers the first question in constant time. It is a linked list whose nodes are the free pages themselves. Because a free page has no useful content, the first four bytes (from chapter 21, the first four bytes after the page prefix) can store the ID of the next free page (0 for the end of the list). The header's free-list head field names the first one. The list costs no extra space, and its length is limited only by the file. Figure 3.3 shows an allocation and a free.

![Three snapshots of the free list: initial, after alloc, after free](figures/ch03-free-list.svg)

*Figure 3.3. A free list threaded through the free pages. Allocation pops the head; freeing pushes onto it. Each operation touches the header and one page.*

Two operations, in pseudocode:

```
alloc():
    if header.free_head != 0:
        id   = header.free_head
        next = read the first 4 bytes of page id        # 1 read
        write a page of zeros to page id                # 1 write
        header.free_head = next
    else:
        id = header.page_count
        write a page of zeros to page id                # extends the file
        header.page_count += 1
    write the header to page 0                          # 1 write
    return id

free(id):                          # caller guarantees: id != 0, id < page_count, in use
    write (header.free_head as 4 bytes) at offset 0 of page id   # 1 write
    header.free_head = id
    write the header to page 0                          # 1 write
```

The zero-fill on reuse matters. The page was left holding a next pointer and perhaps old data. Handing it out with its old content would leak a previous table's bytes into a new one, and would make later chapters' pages start in a state that depends on history. A new page is always all zeros, whichever way it was found. (From chapter 21 every page starts with a 12-byte prefix, so "all zeros" means from byte 12 on, and `.page write` may not touch bytes 0 to 11; the harness's chapter 3 tests write and read at offset 12 or above.)

**Ordering and crashes.** Notice that each operation changes two places (the page and the header), and a crash can land between them. If `alloc` extends the file and the process dies before the header is updated, the file is one page longer than the header says: a harmless leak, and the open procedure of section 3 truncates it. If `free` links the page into the list and dies before the header names it as the head, the page is simply never reachable from the list: another leak, never a corruption. The order "write the page, then the header" is chosen so that a crash can only waste space, not give the same page to two owners. Chapter 21 will make all of this precise with logging. For now the rule is: *an update to the pointer that makes a page reachable goes last*.

**Alternatives.** A **bitmap** (one bit per page) can sit in dedicated pages: allocation scans for a zero bit, and it can find a run of adjacent free pages, which helps keep a table's pages together on disk. SQLite uses a list (with "trunk" pages that each hold many free page IDs, so it needs fewer reads), PostgreSQL keeps a separate free-space map per relation, and InnoDB allocates in 64-page extents so related pages stay adjacent. The linked list used here is the simplest and costs O(1), at the price of locality: a LIFO list hands pages back in reverse order of freeing, so a table that is dropped and recreated may be scattered. That is acceptable. On flash storage, scatter costs little.

**The file never shrinks.** Freeing the last page does not shorten the file. Truncating the tail would require knowing that every page beyond the new end is free, which the list does not tell you without a scan. Real systems offer a separate offline *vacuum* operation that rewrites the file. ByoDB's promise is weaker and sufficient: freed pages are reused *before* the file grows, so a workload that creates and drops tables in a loop stays at a constant size.

**A caution.** Freeing a page that is already free, or a page that is still in use, corrupts the list: the same page can then be allocated twice. The disk manager trusts its callers. In ByoDB the `.page free` command is a developer tool, and double frees are not tested. Every later layer that calls `free` must therefore keep an exact account of the pages it owns, which chapters 5 and 7 will do.

### 6. What "durable" means

When `write` returns, has your data reached the disk? No. This is one of the most important facts in the book. Figure 3.4 shows the path a page takes.

![The path from process memory through the OS page cache and the drive cache to stable media](figures/ch03-storage-stack.svg)

*Figure 3.4. Where your bytes are after each call. A write that has returned is in the kernel's page cache; only `fsync` pushes it toward stable media, and a drive that ignores the flush command can still lose it.*

- A call to `write` copies your bytes into the operating system's **page cache**, a region of kernel memory. The kernel writes it to the device later, on its own schedule (seconds, typically). If your *process* crashes or is killed, the kernel still holds the data and will write it. If the *machine* loses power or the kernel panics, the data is gone.
- The call that pushes the data out is `fsync` (and its relatives such as `fdatasync`). It returns only after the kernel has handed the file's dirty data to the device and asked the device to flush its own volatile write cache to stable media.
- Even then, the promise rests on the hardware. Some drives acknowledge a flush without doing it, because that makes them look fast. Enterprise drives and some SSDs carry capacitors that make the cache safe. A database can only do what the operating system allows, and the manual for the storage device decides the rest.

This explains the word **durable**: an operation is durable once the data is on stable media, so that it survives power loss. Not before. There are four rules a disk manager must follow.

1. **Make the file's existence durable.** When you create a file, the new directory entry is itself data in the directory. Calling `fsync` on the file does not necessarily persist the entry; you must `fsync` the directory as well, or the whole file can vanish in a crash.
2. **`fsync` is expensive, so use it deliberately.** One `fsync` costs from tens of microseconds on an SSD with power-loss protection to around ten milliseconds on a spinning disk. Chapter 20 spends a whole chapter on batching them. In this chapter ByoDB `fsync`s only at creation and at graceful shutdown; no test can observe an `fsync`, and nothing in this chapter needs more.
3. **Treat a failed `fsync` as fatal.** On some systems a failed flush marks the affected pages clean in the cache, so a later retry succeeds without having written anything. PostgreSQL discovered this in 2018 (the "fsyncgate" episode) and now stops rather than retry. Report the failure (`ERR io`, or a non-zero exit at shutdown), and never pretend the data is safe.
4. **A graceful shutdown makes everything consistent.** When stdin closes or `.exit` arrives, the disk manager writes every pending change, makes the header correct, calls `fsync` and exits with code 0. After that, the file size is exactly `page_count × page_size`, and a restart sees exactly what was written. That is the guarantee the harness checks in this chapter. Surviving `kill -9` is the job of Part VI.

### 7. Torn writes

A page is larger than the unit a drive promises to write atomically. A drive guarantees that a single *sector* is either entirely old or entirely new, never half and half. A 4096-byte page on a 512-byte-sector drive is eight sectors, and the drive makes no promise about all eight together. If power fails in the middle, some sectors hold the new version and some the old one. This is a **torn write**, and the resulting page is neither the old version nor the new one (figure 3.5).

![A 4096-byte page written as eight sectors, interrupted after three](figures/ch03-torn-write.svg)

*Figure 3.5. A torn write. The page on disk after the crash is a mixture that no one ever wrote.*

You cannot prevent tearing at this layer, but you must be able to *detect* it, because a torn page that is believed to be good silently corrupts data. The standard tool is a **checksum** stored in the page and verified on read, and the standard cure is to keep a clean copy of the page somewhere else (a full-page image in the log, or InnoDB's doublewrite buffer). Chapter 21 adds both, and Appendix C.3 reserves the first 12 bytes of every page from chapter 21 on for the page-LSN and the checksum. For now, remember the lesson for the design: *never rely on a multi-sector write being atomic*. A smaller page makes the problem less likely; the filesystem's own atomic write, where available, can make it vanish; neither is a guarantee.

### 8. Direct I/O, the OS cache and `mmap`

The kernel already caches files. Why would the database add its own cache (the buffer pool, chapter 6)? Chapter 1 gave the reasons; two matter most here, and this chapter's disk manager makes them concrete.

- **The database knows what it will read next.** A scan, an index traversal and a log append have very different access patterns. The kernel sees only a stream of reads and guesses.
- **The database must control when data reaches disk.** The write-ahead rule of chapter 20 says a page may be written only after the log records describing its changes are on disk. The kernel's writeback ignores that rule and can write a page at any moment.
A cache of its own has a cost, **double caching**: data in the buffer pool is also cached in the kernel, which wastes memory. The way to bypass the kernel's cache is **direct I/O** (`O_DIRECT` on Linux). Reads and writes then go straight to the device, but with constraints: the memory buffer, the file offset and the length must all be multiples of the device's logical block size. This is another reason pages are powers of two and aligned. Direct I/O also means *you* provide all readahead and caching. InnoDB is commonly run with it. PostgreSQL uses the kernel cache by default and lets the OS do some of the work. SQLite combines the kernel cache with a modest page cache of its own. Each choice is a trade: direct I/O gives control and predictability but takes away the free readahead and sharing; buffered I/O is simpler and often fast enough.

A third option is **memory-mapping** the file (`mmap`) so that pages appear as memory. It is tempting, but you lose control over when pages are written, an I/O error appears as a signal instead of a return code, and the cost of page faults is hidden. Chapter 6 returns to this. In this chapter, use ordinary positional reads and writes. Whether the kernel caches them is invisible to the tests, because ByoDB counts its own requests.

### 9. Counting I/O

The disk manager keeps two counters: `disk_reads` and `disk_writes`. They count requests the disk manager makes to the file, one per read or write, whatever its size. The harness reads them with `.stats` and uses them as the performance measure for the rest of the book. They are deterministic, which wall-clock time is not: the same workload on the same flags always produces the same counts, on a laptop or a server, in Python or in C.

Section P.5 fixes the counting rules. There is no cache yet, so reading the same page twice counts twice. When the buffer pool arrives in chapter 6, `disk_reads` will count only cache misses, and the harness will use that difference to prove the pool works.

## Performance

### 1. Sequential versus random access

A storage device is fast at sequential access and slow at random access, though by different margins.

| Device | Random 4 KiB read | Sequential read | What a seek costs |
|---|---|---|---|
| 7200 rpm hard disk | 5 to 10 ms | 150 to 250 MB/s | arm movement plus half a rotation |
| SATA SSD | 70 to 150 µs | about 500 MB/s | no moving parts, but a command round trip |
| NVMe SSD | 20 to 100 µs | 2 to 7 GB/s | command round trip |
| RAM (for comparison) | about 100 ns | tens of GB/s | cache miss |

On a hard disk the gap is a factor of a thousand per page: reading a thousand adjacent pages costs about as much as reading two scattered ones. On an SSD the gap narrows to a factor of ten or less, but it does not vanish, because the drive can read a large contiguous region with many internal channels in parallel and the operating system can read ahead. The consequence for design is consistent: make access sequential where you can. Appending to a log is sequential; scanning a heap file whose pages were allocated in order is sequential; the leaves of a B+tree chained in key order (chapter 9) are sequential only if the tree was built in order.

The disk manager's free list works against this a little, as section 5 noted: reused pages come back in LIFO order. A real system also tries to allocate related pages together (InnoDB's extents). For ByoDB, we accept the simpler design and measure with page counts rather than with a clock.

### 2. Page size

The page size sets the **fanout** of tree structures, the number of keys that fit in a node, and so the height of the tree. A B+tree with 24-byte entries has roughly `page_size / 24` entries per page. Figure 3.6 puts numbers on an assumed device: 100 µs of latency per read plus transfer at 2 GB/s.

![Fanout, tree height and cold lookup cost for four page sizes](figures/ch03-page-size-tradeoff.svg)

*Figure 3.6. A larger page raises fanout and lowers the tree, but costs a little more per read. For the assumed device, the lookup cost is lowest near 16 KiB (325 µs, against 503 µs at 1 KiB and 398 µs at 64 KiB). The numbers are illustrative.*

Read the figure by its trends. For the 10^8 keys of the figure, going from 1 to 4 to 16 KiB removes a level each time; the next quadrupling removes none. Height is log N / log f, and each quadrupling of the page adds a constant two bits to log2 f, so it saves less in proportion as pages grow. The extra transfer time for the larger page is small next to the fixed latency, until the page becomes very large. Large pages have costs that do not show in a lookup: a page that is mostly read for one record wastes memory and bandwidth; a write of one small record rewrites the whole page (write amplification); and the buffer pool holds fewer distinct pages, so a random workload gets a worse hit rate. Small pages are the reverse: deeper trees, more I/Os per lookup, but cheaper writes and finer-grained caching.

Real systems settle around 4 to 16 KiB: SQLite and many file systems use 4 KiB, PostgreSQL 8 KiB, InnoDB 16 KiB. ByoDB defaults to 4096 and lets you vary it from 1024 to 65536, so the harness can make a tree tall with a small page and test deep structures with little data.

### 3. Write amplification and the cost of `fsync`

A database that changes one 8-byte value rewrites a whole page: 4096 bytes, an amplification of 512. The flash underneath may rewrite even more internally. Reducing write amplification is a recurring theme: logging only the change (chapter 20), batching many changes into one page write (the buffer pool), and appending instead of updating in place.

The deeper cost is `fsync`. Its latency sets a ceiling on how many separate durable commits per second a device can handle: a disk with a 10 ms flush allows about 100 durable commits per second if each waits for its own flush; an SSD with 100 µs flush allows about 10,000. **Group commit** (chapter 20) amortizes one flush over many transactions. In this chapter there are no commits, so the cost shows only at creation and shutdown. But keep the figure in your head: a page write that is not followed by an `fsync` is fast because it is not yet real.

### 4. What each command costs

Section P.5 fixes these costs as bounds the harness checks:

| Operation | `disk_reads` | `disk_writes` | Why |
|---|---|---|---|
| `.page read` | exactly 1 | 0 | one positional read |
| `.page write` | 0 | exactly 1 | one positional write of the byte range |
| `.page alloc` (extend) | 0 | 2 | zero page, header |
| `.page alloc` (reuse) | 1 | 2 | read the next pointer; zero the page; header |
| `.page free` | 0 | 2 | link into the page; header |
| `.page count`, `.stats`, errors | 0 | 0 | memory only |

The harness allows a total of at most 4 I/Os for each `alloc` and `free`, not exactly the numbers above, since an implementation may read before writing, or keep the header in memory and write it back lazily, provided that `.page read 0` always shows the current page count and free-list head (P.3). What matters is the shape: the cost is **constant**. It does not depend on how many pages the file has or how long the free list is, because both operations touch only the head of the list. A design that scanned a bitmap or walked the list to its end would cost more as the file grows, and the test with a 3,000-page file catches exactly that.

### 5. Space and file growth

The header costs one page, or 1/N of the file. A free page costs the whole page until it is reused, and there is no way to give the space back to the file system without rewriting the file. Growth by one page per allocation is simple but makes many small file extensions; systems that care about throughput extend the file in larger chunks (`fallocate` on Linux) and keep a count of how many are pre-extended. PostgreSQL goes the other way and splits a relation into 1 GiB segment files, so a single file never grows without bound. We keep one file, written whole-page, and note the trade.

### 6. What real systems do differently

- **PostgreSQL** stores each table and index in its own file (split into 1 GiB segments), with 8 KiB pages and a separate free-space map file; it reads and writes through the OS cache by default and calls `fsync` at checkpoints.
- **SQLite** uses a single file with a 100-byte header, a configurable page size (4096 by default) and a free list of "trunk" pages, each holding up to a page's worth of free page numbers.
- **InnoDB** groups pages into 1 MiB extents of 64 pages, 16 KiB each, is commonly run with direct I/O, and writes every page twice (once to the *doublewrite buffer*, then in place) so a torn write always leaves one good copy.
- SQLite puts a magic string and the page size at the front of the file; PostgreSQL records the block size in its control file and in every page header; InnoDB encodes it in the tablespace flags of page 0. All of them refuse to open a file whose page size does not match.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **disk manager** that owns `DATA_DIR/db.byo` as an array of pages, with allocation, a free list, ranged reads and writes, and I/O counters, plus the meta-commands `.page alloc`, `.page free`, `.page write`, `.page read`, `.page count`, `.stats` and `.stats reset`. Write the disk manager as a module with a clean interface, because chapters 4 to 6 build on it. The harness cannot see how you structured it.

### P.2 Flags and startup

`--data-dir DIR` names the directory. If it does not exist, create it. The database file is `DIR/db.byo`. (If the flag is absent or empty, you may keep the database in a temporary directory that you remove on exit; the harness always passes a directory.)

`--page-size B` sets the page size for a **new** database. It must be a power of two from 1024 to 65536; the default is 4096.

On startup, before answering the first `.ping`:

- **No file, or an empty file.** Create `db.byo` containing exactly one page. Page 0 begins with the 20-byte header of Appendix C.2 (page count 1, free-list head 0); every other byte is zero. Make the file durable and its directory entry durable.
- **An existing file.** Read and validate the header (section 3). The recorded page size is authoritative: if `--page-size` is given and differs, the start fails.
- **Refusing to start.** If the start fails (an invalid `--page-size`, a mismatch with the file, wrong magic, a page size in the header that is not valid, a page count of zero, or a file shorter than `page_count × page_size`), write a message to **stderr**, write nothing to stdout, leave `db.byo` unmodified, and exit with a **non-zero** exit code, without waiting for any input. The harness sees this as a process that exits and never answers `.ping`. You may refuse other inconsistencies you detect (such as a free-list head at or beyond the page count); the harness does not test them.

On a graceful end (`.exit`, or EOF on stdin): make sure the header on disk matches your in-memory state, `fsync` the file, and exit 0. Afterwards `db.byo` is exactly `page_count × page_size` bytes long and its header is correct. The harness inspects the file only when the process is not running, except that it checks page 0's header right after startup.

### P.3 Pages and page IDs

- Page IDs are unsigned integers. Page `n` occupies bytes `n × page_size` to `(n + 1) × page_size - 1` of the file.
- Page 0 is the file header page. It can be read but never written or freed. `.page read 0` always shows the current page count and free-list head: an implementation that defers header writes must write the header first, or serve those bytes from memory.
- **`.page alloc`** returns the ID of a page whose every byte is zero. If there is a free page, it returns one of them (you choose which). Otherwise it extends the file by one page and returns the old page count, so a new database hands out 1, 2, 3, and so on. A freed page is therefore always reused **before** the file grows.
- **`.page free`** returns a page to the free list. The page count does not change, and the file does not shrink. The free list and the page count survive a graceful restart.
- Freeing a page that is already free is a caller error. Its behavior is not specified and not tested.
- The content of a free page is unspecified. Reading or writing a page that is free is not tested.

### P.4 Meta-commands

Arguments are separated by one or more spaces or tabs. A *number* is one or more decimal digits (`0`-`9`) with no sign, no point and no prefix, and may be arbitrarily long. A *hex* argument follows the rules of chapter 2 (P.2): lowercase, an even number of digits.

| Request | Response |
|---|---|
| `.page alloc` | `OK <id>` (no row lines) |
| `.page free <id>` | `OK` |
| `.page write <id> <off> <hex>` | `OK` (replaces `len(hex)/2` bytes starting at byte `off`, no other byte changes) |
| `.page read <id> <off> <len>` | `\| <hex>` (lowercase, `2 × len` digits) then `OK` |
| `.page count` | `OK <n>` where `n` is the page count including page 0 |
| `.stats` | one row line per counter, `\| <key>=<integer>`, then `OK` |
| `.stats reset` | `OK`; sets every counter to 0 |

`.stats` in this chapter has the keys `disk_reads` and `disk_writes` (in either order). Later chapters add keys; do not rely on the set being exactly these two once you move on.

### P.5 I/O counters

Both counters start at 0 when the process starts and increase by one for each *read from* or *write to* `db.byo` that the disk manager performs while processing a command, whatever its length. The header read at startup and the writes and `fsync` at shutdown are not counted. No cache sits between the commands and the file. In detail:

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.page read` | exactly +1 | +0 |
| `.page write` | +0 | exactly +1 |
| `.page alloc` | `disk_reads` + `disk_writes` increase by at most 4 together | |
| `.page free` | `disk_reads` + `disk_writes` increase by at most 4 together | |
| `.page count`, `.stats`, `.stats reset`, `.ping`, `.echo`, and every command that returns an error | +0 | +0 |

So `.page write` must write the byte range directly. Reading the page, patching it in memory and writing it back would add a read and is not allowed. Reading the same page twice counts twice. A request that fails its checks does nothing to the file, and therefore costs nothing.

### P.6 Errors

Check in this order. An error response has no row lines, the process keeps running, and nothing changes.

1. **`ERR syntax`.** An unknown `.page` subcommand (names are lower case; a bare `.page` is also unknown); the wrong number of arguments for the subcommand (`alloc` and `count` take none, `free` one, `read` and `write` three); a number that is not a number (`-1`, `1.5`, `x`, `+3`); a hex argument that is not valid hex (odd length, upper case, non-hex characters, a `0x` prefix) or is empty; a `.page read` with length 0; `.stats` followed by anything but `reset`.
2. **`ERR io`.** A well-formed request that does not fit the file: a page ID at or beyond the page count (including values too large for 32 bits and numbers too large for any integer type); `off + len` beyond the page size (for any numbers, however large); a write to page 0; a free of page 0.

Syntax is checked before range: `.page write 99 0 abc` is a syntax error, not an I/O error.

### P.7 Example session

```
> .page count
OK 1
> .page alloc
OK 1
> .page alloc
OK 2
> .page write 1 16 deadbeef
OK
> .page read 1 16 8
| deadbeef00000000
OK
> .page read 0 8 8
| 0010000003000000
OK
> .page write 1 4095 aabb
ERR io: bytes 4095..4097 are outside a 4096-byte page
> .page free 1
OK
> .page alloc
OK 1
> .page read 1 16 4
| 00000000
OK
> .stats reset
OK
> .page read 2 0 1
| 00
OK
> .stats
| disk_reads=1
| disk_writes=0
OK
> .page read 99 0 1
ERR io: page 99 is out of range (page count 3)
> .page write 1 0 abc
ERR syntax: hex argument must be lowercase hex with an even number of digits
```

The `0010000003000000` is the page size 4096 and the page count 3, each as four little-endian bytes (Appendix C.2).

### P.8 What you must keep working

All earlier commands keep their behavior; the chapter 1 and 2 commands never touch `db.byo` and cost no I/O. The new `.stats` and `.page` commands must continue to work in every later chapter.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 3
```

Use `--through 3` to include chapters 1 and 2. The tests are in `harness/chapters/ch03/`. Nine `.dbt` scripts show exact requests and responses, and three Python files hold the randomized, file-inspecting and counting tests.

| Test | What it checks |
|---|---|
| `basic` | Count, alloc, zeroed pages, partial writes touching only the named bytes, the last bytes of a page, spaces and tabs between arguments. |
| `header` | Page 0 reads back as Appendix C.2 says (magic, page size, page count); it cannot be written or freed. |
| `errors` | The classification of P.6: about forty requests, syntax before range, and unchanged state afterwards. |
| `freelist` | A freed page is reused before growth, comes back zeroed, and the page count never shrinks. |
| `restart` | Data, page count and free list survive three graceful restarts. |
| `pagesize_1024`, `pagesize_16384`, `pagesize_65536` | The same checks at other page sizes, including the page boundary. |
| `stats` | One `disk_read` per read, one `disk_write` per write, no caching, no cost for commands that touch no page, `.stats reset`. |
| `test_file_format.test_fresh_header_for_every_page_size` | Magic, page size and page count in the file's first bytes, for five page sizes, both while running and after shutdown. |
| `test_file_format.test_default_page_size_is_4096`, `test_header_and_file_size_track_growth`, `test_header_page_is_readable` | Defaults, and that file size equals `page_count × page_size` after growth and frees, after both EOF and `.exit`. |
| `test_file_format.test_missing_data_dir_and_empty_file_are_created` | A data directory that does not exist, and an empty `db.byo`, both give a new one-page database. |
| `test_file_format.test_existing_file_keeps_its_page_size`, `test_page_size_mismatch_is_refused`, `test_invalid_page_sizes_are_refused`, `test_bad_magic_is_refused`, `test_header_page_count_beyond_file_is_refused`, `test_corrupt_header_fields_are_refused` | Startup refusals: a non-zero exit, no stdout, and no change to the file. |
| `test_model.test_random_workload_matches_model` | 1,500 seeded random commands (alloc, free, partial writes and reads, out-of-range requests, restarts) checked against a dictionary model. Allocation must reuse free pages before extending. |
| `test_model.test_free_pages_are_reused_before_growth`, `test_create_drop_cycles_do_not_grow_the_file` | Reuse sets are exact; live pages are never disturbed; six allocate-all/free-all cycles leave the file the same size. |
| `test_costs.test_stats_output_format`, `test_read_and_write_cost_one_io_each`, `test_there_is_no_cache_yet`, `test_commands_without_page_access_cost_nothing` | The counting rules of P.5, on 120 random operations. |
| `test_costs.test_alloc_and_free_cost_a_constant_number_of_ios` | In a file of 3,000 pages with a long free list, sampled `alloc` and `free` calls each cost at most 4 I/Os. |

The performance checks are the cost table of Performance section 4: exact counts for read and write, a constant bound for alloc and free. Nothing is timed.

### Debugging tips

- **Look at the file.** `ls -l` on `db.byo` should give `page_count × page_size`. A hex dump of the first 32 bytes (`xxd -l 32 db.byo` or `od -A d -t x1 -N 32 db.byo`) should read `4259 4f44 4200 0001` followed by the page size, page count and free-list head in little-endian.
- **File size is wrong after shutdown.** You extend the file without updating the header or vice versa, or you do not write the zero page when extending. Check the order in `alloc`.
- **Page size or header tests fail after restart.** The header must be current whenever page 0 is read, and rewritten at the latest at shutdown; and the file on open must trust its own header, not the flag.
- **A reused page is not zero.** You returned it without zero-filling it, or you zeroed only the first four bytes.
- **`.stats` shows two reads for one `.page write`.** You read, patched and wrote the page. Write the byte range directly.
- **`alloc` gets slower as the file grows.** You scan for a free page. Use the free-list head.
- **A refused start test hangs.** Your process printed a message and then kept reading stdin. On a fatal startup error, exit at once.
- As before, `--verbose`, `--seed N` and `--keep-data` help, and every randomized failure prints its seed.

When all 28 tests of chapter 3 pass (and the 48 of chapters 1 and 2 still do), you are done.

## Going further

These are optional and untested.

- **Lock the file.** Take an advisory exclusive lock on `db.byo` at startup so that two processes cannot open one data directory. What should the second one do?
- **Extend in chunks.** Grow the file by 16 pages at a time and keep a count of spare pages in the header. Measure how much faster a bulk load is, and think about what the page count in the header now means.
- **A bitmap allocator.** Replace the free list with a bitmap kept in dedicated pages. Make `alloc` prefer the lowest-numbered free page and measure how much more compact a table becomes after churn.
- **Trunk pages.** Store many free page IDs per free page, as SQLite does, and compare the I/O cost of freeing 1,000 pages against the simple list.
- **Detect double frees.** Add a check that a page is not already in the list without walking the whole list. What does it cost in space?
- **Shrink the file.** When the free list contains the last pages of the file, truncate them. What data structure lets you find out cheaply?
- **Direct I/O.** Open the file with direct I/O and see what alignment errors you hit. Measure the difference against buffered I/O with `--fsync` ignored.
- **Reading.** SQLite's "Database File Format" document describes a header and free list in detail and is short. The PostgreSQL documentation chapter "Database Physical Storage" describes pages and segment files. The LWN articles on "fsync errors" and the PostgreSQL mailing list thread known as "fsyncgate" (2018) explain why a failed `fsync` must be fatal. Zheng et al., *Understanding the Robustness of SSDs under Power Fault* (FAST 2013), measure what drives do when power fails. The InnoDB documentation on the doublewrite buffer describes the standard torn-page defense.
