# Chapter 6. The Buffer Pool

## Where we are

![The ByoDB architecture with the buffer pool layer highlighted](figures/ch06-architecture.svg)

*Figure 6.1. The ByoDB architecture. This chapter builds the buffer pool, the layer between everything that uses pages and the disk manager that stores them.*

Chapters 3 to 5 built a stack that works and is slow. Every `.slot` and `.heap` command reads its pages from the file and writes them back, and `.stats` shows it: ask for the same record twice and you pay for the same page twice. The disk manager has no memory, and the layers above it cannot afford to be that forgetful.

This chapter adds the memory. A **buffer pool** keeps a fixed number of pages in RAM and hands them to callers on request. If the page is already there, the request costs nothing; if not, the pool reads it, and to make room it may have to throw another page out, writing it first if it was changed. From now on every page access above the disk manager goes through the pool, and the I/O counters of chapter 3 finally measure something other than the number of commands. Chapter 7 will put tables on top of it, and the B+trees of Part III will depend on it so heavily that they could not work without it.

## Goals

By the end of this chapter you will be able to:

- explain why a database keeps its own page cache, and why `mmap` and the OS cache are not a substitute;
- build a pool of frames with a page table, **pin counts** and **dirty bits**, and use the pin protocol correctly from the layers above;
- implement **LRU** and **Clock** replacement and predict the hit, miss and eviction counts of a short access sequence;
- explain **sequential flooding** and what real systems do about it;
- reason about write-back: when a changed page reaches the disk, and what that costs and risks;
- route the slotted-page and heap code of chapters 4 and 5 through the pool, and measure the effect with `.stats`.

## Concepts

### 1. Why a pool

Memory is about a thousand times faster than an SSD (chapter 1, Figure 1.6), and a database usually has far more data than memory, but far less *hot* data. The queries of a busy system keep returning to the same few pages: the root and upper levels of an index, the catalog, the tail of a table that is being appended to. A cache that holds the hot pages turns most page accesses into memory accesses. That is the whole idea; the rest of the chapter is about doing it correctly.

Three requirements make a database's cache different from, say, a web cache.

1. **The cache must be bounded and predictable.** The pool has a fixed number of **frames**, each one page-sized, set by `--pool-size`. The number of frames is chosen at startup and never grows, so memory use is known and one hungry query cannot take the whole machine.
2. **Callers hold pages while they work on them.** A B+tree split touches several pages at once, and none of them may vanish halfway through. A page being used must be **pinned**: the pool promises not to evict it until the caller releases it.
3. **The pool decides when changed pages reach the disk.** A changed page is **dirty**. Writing every change immediately is slow; writing it never is wrong. The pool keeps dirty pages in memory, writes them later, and from chapter 20 on makes sure the log goes first.

Those three requirements give the pool its three pieces of state: the **frame array** (the memory), the **page table** (which page is in which frame), and per-frame **metadata** (pin count, dirty bit, replacement information).

### 2. The structure

![A page table mapping page IDs to frames, four frames with different states, and the data file below](figures/ch06-pool-structure.svg)

*Figure 6.2. The pool. The page table maps a page ID to its frame in constant time. Frame 1 is pinned (twice), frame 2 is dirty, frame 3 is free. A miss reads from the file; a dirty frame is eventually written back to it.*

**Frames.** A frame is a buffer of exactly one page (`--page-size` bytes) plus metadata:

| Field | Meaning |
|---|---|
| page ID | which page the frame holds, or none if the frame is free |
| pin count | how many callers are using the page right now |
| dirty | the in-memory copy differs from the copy in the file |
| replacement info | the last-use time for LRU, or a reference bit for Clock |

**Page table.** A hash map from page ID to frame. A lookup must be `O(1)`, because it runs on every page access, hits included. A pool of 256 frames could be searched linearly, but a pool of 256,000 frames could not.

**One page, one frame.** A page is in at most one frame at a time. Two frames holding the same page could diverge, and the database would then contain two versions of a page with no way to know which is right. The page table enforces this: you always look a page up before you load it.

**Page 0 is not cached.** The file header (chapter 3) is owned by the disk manager, which reads and writes it for its own purposes (page count, free-list head). It never goes through the pool, and `.pool pin 0` is an error.

### 3. Pin and unpin

The caller's interface has two operations.

- `pin(p)` returns a frame holding page `p`, loading it if necessary, and increments the frame's pin count.
- `unpin(p, dirty)` decrements the pin count and, if `dirty` is true, marks the frame dirty.

A caller that has pinned a page may read it and write it freely through the frame. When it unpins, it promises not to touch the frame again. The pool is then free to give that frame to another page, so a pointer that survives an unpin is a bug that corrupts some other page. This is the single most important rule of the chapter, and the source of the most baffling bugs in a student database: *a page you did not pin can change under you.*

Figure 6.3 shows the protocol for `pin`.

![Flowchart of pin: page table lookup, hit path, free frame, victim choice, optional write-back, read](figures/ch06-pin-flow.svg)

*Figure 6.3. `pin(p)`. A hit costs no I/O. A miss costs one read, plus one write if the chosen victim is dirty. If every frame is pinned there is no victim and the answer is `ERR capacity`.*

In pseudocode:

```
pin(p):
    f = table.lookup(p)
    if f exists:                         # hit
        hits += 1
    else:                                # miss
        f = free_frame() or choose_victim()      # victim: pin count 0, by the policy
        if f is none: fail with capacity         # every frame is pinned
        if f holds a page:
            if f.dirty: write f to disk; dirty_writes += 1
            table.remove(f.page); evictions += 1
        read p from disk into f; misses += 1
        table.insert(p, f); f.dirty = false; f.pins = 0
    f.pins += 1
    note_use(f)                          # LRU: stamp the time; Clock: set the reference bit
    return f

unpin(p, dirty):
    f = table.lookup(p)                  # error if absent or pins == 0
    f.pins -= 1
    if dirty: f.dirty = true             # sticky: only a write-back clears it
```

Four details deserve a sentence each.

- **Pins are counted.** Two callers can pin the same page at the same time (two scans reading the same leaf). The frame is evictable only when the count is back to zero, so each pin needs its own unpin.
- **The dirty bit is sticky.** `unpin(p, dirty)` sets the bit and nothing clears it except writing the page. A clean unpin after a dirty one must not hide the earlier change.
- **Failure changes nothing.** A `pin` that fails with `capacity` has not evicted anything and has not counted a miss. Test your error paths against the counters.
- **A page is evicted by its absence of pins, not by its age.** The replacement policy chooses among *unpinned* frames only.

Figure 6.4 summarizes the life of a frame.

![State diagram of a frame: free, pinned, clean unpinned, dirty unpinned](figures/ch06-frame-states.svg)

*Figure 6.4. The four states of a frame. A pinned frame is never evicted. A dirty frame costs one write when it leaves the pool or is flushed.*

**Pin leaks.** If a layer forgets to unpin on an error path, the frame stays pinned forever. A few leaks are invisible; enough of them fill the pool, and the next `pin` fails with `ERR capacity` for no visible reason. Make "unpin on every exit path" a habit: a scoped guard in languages that have one, or a `finally` block. A good debugging aid is a `.pool` counter of pinned frames that you assert is zero between commands.

### 4. Choosing a victim

When the pool is full and a new page is needed, some unpinned page must go. The ideal victim is the page that will be needed furthest in the future (Belady's optimal policy), which no real system can know. Every practical policy guesses from the past, relying on **locality**: pages used recently are likely to be used again soon.

**LRU (least recently used).** Evict the unpinned frame whose most recent use is oldest. Each frame carries a timestamp, set on every `pin` from a counter that increases by one each time. The victim is the unpinned frame with the smallest timestamp. (Real implementations keep a doubly linked list so the victim is at the end in `O(1)`; a scan for the minimum is `O(frames)` and fine for a first version.)

In this book, **use means `pin`**, whether a hit or a miss, and `unpin` does not change the recency. This keeps the definition short and the counts exact: for a given sequence of commands, LRU is fully determined, so the harness can predict every counter. Figure 6.5 traces twelve pins against four frames.

![An LRU trace: twelve pins of pages 1 2 3 4 1 5 2 1 4 3 5 1 against four frames, with hit or miss, the evicted page, and the recency order](figures/ch06-lru-trace.svg)

*Figure 6.5. LRU with four frames. Totals: 4 hits, 8 misses, 4 evictions. The first four pins fill the pool; from then on each miss evicts the page at the bottom of the column, the least recently used.*

Read the figure column by column. At the fifth pin, page 1 is a hit and moves to the top, so page 2 becomes the oldest; the sixth pin (page 5) therefore evicts page 2, not page 1. The very next pin wants page 2 again and misses: the policy guessed wrong, as it will on any pattern that is not recency-friendly.

**Clock (second chance).** LRU's cost is bookkeeping on every hit: a timestamp or a list move. In a busy system with many threads this is a hot spot. **Clock** approximates LRU with one bit per frame. Imagine the frames in a ring with a hand:

- every `pin` (hit or miss) sets the frame's **reference bit** to 1;
- to find a victim, move the hand forward around the ring: a *pinned* frame is skipped; an unpinned frame with bit 1 gets its bit cleared and the hand moves on (a second chance); an unpinned frame with bit 0 is the victim;
- after choosing a victim the hand rests on the *next* frame.

![Two rings of six frames: the hand starts at frame 1, clears its bit, skips a pinned frame, and evicts frame 3, which has bit 0](figures/ch06-clock.svg)

*Figure 6.6. One Clock sweep. The hand clears the bit of frame 1, skips pinned frame 2, and evicts frame 3. The new page enters with its bit set and the hand rests on frame 4.*

If every unpinned frame has its bit set, the hand clears them all in one revolution and picks the first one on the second. If all frames are pinned, the hand would loop forever, so first check for that and fail with `capacity`.

Use the **lowest-numbered free frame** when there is one; the hand only moves when something must be evicted. That is the recommended behaviour, but the harness does not depend on a particular starting position or on tie-breaking among free frames, which is why Clock's counts are tested with bounds (Project P.4) while LRU's are tested exactly.

Clock is what PostgreSQL uses in a more elaborate form, and what the default `--eviction clock` selects. You will implement both and compare them in Performance.

### 5. Sequential flooding

LRU has a famous weakness. Suppose a pool of 1,000 frames holds a hot set of 400 pages that a workload uses constantly, and then a query scans a 10,000-page table once. Every page of the scan is pinned and unpinned exactly once, so every scanned page is "most recently used" at the moment it arrives, and LRU evicts older pages to hold it. After 1,000 scan pages the whole hot set is gone, replaced by pages that will never be touched again. The next 400 hot accesses all miss. This is **sequential flooding**, and Figure 6.7 (in Performance) shows its cousin: a loop over a set one page larger than the pool misses *every* time under LRU, because each page is evicted just before it is needed again.

The remedies, in rough order of complexity:

- **Don't let scans use the whole pool.** PostgreSQL reads large sequential scans through a small **ring buffer** of 256 KiB, so a scan can only displace its own pages. This is the simplest fix and the one used most.
- **Insert new pages in the middle.** InnoDB splits its LRU list into a "young" and an "old" part (by default 5/8 and 3/8). A new page enters at the head of the old part and is promoted only if it is used again after a short delay. A scan flows through the old part and never touches the young one.
- **Count references.** **LRU-K** (O'Neil et al., 1993) evicts the page whose K-th most recent reference is oldest, so a page seen once ranks below a page seen twice. **2Q** (Johnson and Shasha, 1994) keeps pages seen once in a FIFO and promotes them to the main LRU only on a second reference. ARC adapts between recency and frequency automatically.
- **Use hints.** A scan operator can tell the pool "I will not need this page again", for example by unpinning without updating recency. Chapter 16's sorts and chapter 17's joins will benefit.

Clock floods the same way: every scanned page arrives with its bit set and survives one sweep, so a scan longer than the pool still displaces every hot page that is not re-pinned within one revolution. The ring buffer and midpoint ideas apply to it too, and PostgreSQL's clock sweep with a small usage counter (0 to 5, incremented on use, decremented by the sweep) is a blend of Clock and frequency counting.

Your pool does not have to resist flooding; Going further asks you to add one defence and measure it. What you must do is understand it: the harness includes a test that demonstrates the flood on LRU and expects you to see the hit ratio fall to zero.

### 6. Writing back

A write to a page changes the in-memory frame and sets the dirty bit. When does the page reach the file? Four events write a dirty frame, each at most once per dirtying:

1. **Eviction.** The pool needs the frame for another page. This is the **steal** policy of chapter 20: uncommitted changes may reach the disk. It is also the reason a tiny pool is expensive (Performance, section 4).
2. **Flush.** `.pool flush` writes every dirty frame, pinned or not, and `fsync`s the file. The frames stay in the pool, now clean.
3. **Clear.** `.pool clear` flushes, then drops every unpinned frame. It makes the pool cold, which tests need in order to measure cold-cache I/O.
4. **Shutdown.** A graceful exit (`.exit` or end of input) flushes everything and `fsync`s, so that restarting finds all the data.

Writing *later* is the point. A page that receives twenty updates is written once, not twenty times. This is **write-back** (also "copy-back") caching; the alternative, **write-through**, writes on every update and is simpler but multiplies the write count. The harness distinguishes the two: after many commands that change one page, `disk_writes` must still be zero until the flush.

The price is risk. Until a page is written, the only copy of the change is in volatile memory. Today a crash (`kill -9`, power loss) loses every unflushed change, and can leave the file with some of a command's pages written and others not. **Chapter 6 does not fix this.** It makes one promise: after `.pool flush` returns `OK`, every change made before it is in the file, so a crash cannot lose it. The write-ahead log of chapters 20 and 21 will make the same promise for every committed statement, without a flush and without waiting for page writes. Until then, treat the pool as a cache that you flush on purpose.

The order of write-backs matters later as well. In chapter 20 the rule will be that **the log record describing a change must reach the disk before the page containing that change**. The pool is where that rule will be enforced, so keep a clean place in `write_back(frame)` for it.

### 7. The layers above, and the raw `.page` commands

From now on the slotted-page code of chapter 4 and the heap code of chapter 5 do not call the disk manager to read or write a page. They call `pin`, work on the frame, and call `unpin`. Almost nothing in those chapters has to change besides the replacement of "read page, change it in a buffer, write page" by "pin, change the frame, unpin dirty". That is a sign the layering was right.

A few rules keep the layers honest:

- **Unpin on every exit path, with the right dirty flag.** `dirty` is true exactly when you changed the page.
- **Hold few pins for a short time.** A heap insert needs the directory page and one heap page, perhaps a second heap page; a B+tree split needs a handful. A command that pins a lot for a long time shrinks the pool that everyone else sees. In this book no command holds more than a few pins while it runs, and none except `.pool pin` holds any when it returns.
- **Bookkeeping caches are not page caches.** Chapter 5's in-memory free-space map is a summary of the heap, rebuilt from pages. It stays. A private cache of page *contents* inside the heap module does not: it would be a second, unmanaged pool that the counters never see. Remove it, or keep it only for the duration of one command.
- **Don't cache the file header.** Page 0 stays with the disk manager.

The `.page` commands of chapter 3 (`alloc`, `free`, `write`, `read`) are different. They exist to test the disk manager. They keep working, but they must not break the pool's promise that a page has one truth. The simplest consistent rules:

| Command | Behavior from chapter 6 on |
|---|---|
| `.page alloc`, `.page count` | unchanged: handled by the disk manager |
| `.page write <id> <off> <hex>` | exactly one disk write, as before; if the page is in the pool, the same bytes are also applied to the frame (the dirty bit does not change) |
| `.page read <id> <off> <len>` | returns the current contents, including changes that are only in the pool; at most one disk read |
| `.page free <id>` | if the page is pinned: `ERR io`; otherwise the frame, if any, is discarded **without** a write-back, then the page is freed |

The second rule of the `.page write` row deserves an example. Without it, a raw write to a page that is cached and dirty is lost the moment the pool writes the stale frame back over it. With it, the raw write and the frame agree. The `free` rule protects the opposite case: a frame for a page that has been freed must never be written, since the page may already belong to someone else.

### 8. Why not `mmap`

Memory-mapping the file looks like a free buffer pool: the OS pages it in and out, and the code reads memory. Several database systems tried it and most later retreated. The problems are exactly the three requirements of section 1:

- **No control over write-back.** The OS may write a dirty mapped page at any time, in any order. The WAL rule of chapter 20, log before data, cannot be enforced if the kernel can flush a page whenever it likes. (There are partial remedies with `msync`, but they bring the control back by hand.)
- **No pinning.** The OS may evict a mapped page you are about to use, and you cannot ask it not to. A hot index root is as evictable as any cold page.
- **Hidden stalls and errors.** A page fault is an I/O that looks like a memory read; it blocks the thread with no way to schedule other work. An I/O error is delivered as a signal (`SIGBUS`), not as an error code you can handle at the call site.

An explicit pool is more code, but it gives you the three properties the rest of the book needs: bounded memory, pinned pages, and a write-back you control.

## Performance

### 1. The value of a hit

If a hit costs `t_mem` and a miss costs `t_disk`, and the hit ratio is `h`, the average cost of a page access is

```
T = h × t_mem + (1 − h) × t_disk
```

With the numbers of chapter 1 (`t_mem` about 100 ns, `t_disk` about 100 µs for an SSD) the result is dominated by the misses:

| Hit ratio `h` | Average page access |
|---|---|
| 0.50 | about 50 µs |
| 0.90 | about 10 µs |
| 0.99 | about 1.1 µs |
| 0.999 | about 0.2 µs |

Going from 90% to 99% makes accesses nine times faster; from 99% to 99.9%, about five times faster again. This is why database engineers look at the **miss ratio** (`1 − h`), and why a pool that is a bit too small can be much slower than one that is a bit bigger. In the harness the hit ratio is `pool_hits / (pool_hits + pool_misses)`, and its disk-side shadow is `disk_reads`.

### 2. Working set versus pool size

The hit ratio is determined by how much data the workload touches relative to the pool. Call the number of distinct pages a workload uses regularly its **working set** `W`, and the pool size `B` (in frames). Two simple cases:

- **Uniform random access** over `W` pages with `B < W` frames: every page is equally likely to be resident, so the hit ratio is about `B / W`. Doubling the pool doubles the hits, up to `W`.
- **A repeated sequential scan** of `W` pages under LRU: if `W ≤ B` every page after the first pass is a hit; if `W > B` *every* access misses, because each page is evicted before its next use. A single extra page turns a hit ratio of 1 into 0.

![Hit ratio against W/B: a smooth 1/x curve for random access and a cliff at 1 for a looping scan under LRU](figures/ch06-hit-ratio.svg)

*Figure 6.7. Two ways to run out of cache. Random access degrades gracefully; a looping scan falls off a cliff at `W = B`. The harness reproduces the cliff with an 8-frame pool and a scan of 32 or more pages.*

Real workloads are skewed: a small fraction of pages gets most of the accesses (a common rule of thumb is 80% of the accesses to 20% of the pages). With skew, a pool covering the hot 20% captures most of the benefit, and the curve flattens early. The practical advice is to size the pool for the hot set, not the table.

### 3. What a scan costs, and what it does to others

A first (cold) full scan of `N` pages costs `N` reads however big the pool is: it touches each page once, so none is a hit. Its second cost is **cache pollution**: when `N > B` under LRU, the scan flushes the hot set, and the workload that was running pays up to `H` extra misses (the hot-set size) to refill it. A scan whose total cost is `N` reads therefore costs `N + H` for the system. Ring buffers and midpoint insertion cap the second term.

If `N ≤ B`, a *repeated* scan is free after the first pass; this is what the harness checks with a 256-frame pool and a heap of several dozen pages.

### 4. Write cost: one write per dirtying, if you are lucky

A page changed `k` times while it sits in the pool costs one write, not `k`. Where updates concentrate (an index leaf receiving inserts, a counter), write-back removes almost all the writes. Two things reverse this:

- **A pool that is too small.** If a hot dirty page is evicted between updates, it is written and re-read each time. In the worst case writes approach the number of updates, and you have write-through with extra steps. Count the ratio `dirty_writes / updates` to see it.
- **Early flushing.** Flushing after every command defeats the purpose. Flush rarely, by choice.

The harness's write-back test runs 300 inserts into a heap of a few pages and allows at most 30 page writes before the flush. Those few are page allocations, which still go straight to the disk manager (chapter 3).

### 5. Policy cost versus policy quality

| | LRU | Clock |
|---|---|---|
| Work per hit | stamp or list move | set one bit |
| Work per eviction | `O(1)` with a list; `O(frames)` with a scan | amortized `O(1)`: the hand moves a few steps |
| Hit ratio | the best simple recency policy | usually within a few percent of LRU |
| Concurrency | the list is a contention point | bit sets need no lock |
| Weakness | sequential flooding | same: every scanned page survives one sweep |

For one thread the difference is academic. With dozens of threads, LRU's list must be locked on every hit and Clock's bit can be set without a lock; this is why PostgreSQL, Linux's page cache and most production pools use some Clock variant. The book's single-process database does not hit that problem, but chapter 25 has sessions, and the lesson carries.

### 6. Memory and the page table

The pool's memory is `frames × page size` plus metadata, about 50 to 100 bytes per frame in most languages and implementations. The default of 256 frames of 4 KiB is 1 MiB; a gigabyte of cache is 262,144 frames and about 25 MiB of metadata. A larger page size does not by itself help the hit ratio: a 16 KiB page holds more records but also pulls in more cold neighbours per access, and the same memory holds a quarter of the frames. Chapter 28 runs the experiment.

### 7. Two caches

Under the pool is the OS page cache, which holds data you have read as well. On a miss the pool's `pread` may be served from the kernel's memory without touching the disk. Then a page is cached twice, and memory is wasted. Systems that take buffering seriously (InnoDB, Oracle) bypass the kernel cache with direct I/O and size their pool to most of the machine; PostgreSQL deliberately keeps a modest pool and lets the kernel do the rest. Your counters measure *your* misses, not the kernel's, so ByoDB's `disk_reads` can exceed what the disk actually did. That is fine: the book counts the requests the database makes.

### 8. What real systems do

- **PostgreSQL** has `shared_buffers` (128 MiB by default) of 8 KiB buffers, a hash table for the page table, and a clock sweep with usage counts up to 5. Sequential scans of big tables, `VACUUM` and bulk writes use small ring buffers. A background writer and the checkpointer write dirty buffers ahead of need.
- **InnoDB** has the buffer pool as its main memory consumer, usually set to 50 to 80 percent of RAM. It uses an LRU list with the young/old split of section 5, a separate flush list ordered by the oldest modification (which recovery depends on), and linear read-ahead for sequential access.
- **SQLite** has a small per-connection page cache (about 2 MB by default) and relies on the OS cache underneath. A page in its cache may be dirty, and the pager keeps the journal discipline itself.
- **LeanStore and similar research systems** replace the page table by tagged pointers and track hotness with sampling, to remove the hash lookup from the hit path altogether.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **buffer pool** and the meta-commands `.pool pin`, `.pool unpin`, `.pool flush` and `.pool clear`, two new flags, four new `.stats` keys, and the routing of the slotted-page and heap commands of chapters 4 and 5 through the pool. Everything else of earlier chapters keeps working.

### P.2 Flags

| Flag | Meaning | Default |
|---|---|---|
| `--pool-size N` | the number of frames, a positive integer | 256 |
| `--eviction clock\|lru` | the replacement policy | `clock` |

- A value that is not a positive integer for `--pool-size`, or anything but `clock` or `lru` (lower case) for `--eviction`, makes the process refuse to start: it prints a diagnostic to stderr, writes **nothing** to stdout and exits with a non-zero code. (This is how chapter 3 treats a bad `--page-size`.)
- Any pool size from 1 up must start and support the `.pool` commands. The layers above (`.slot`, `.heap`) need only work with pools of **at least 8 frames**; the harness never runs them with fewer.
- The pool size does not change with the page size. A page size of 65536 with the default pool is 16 MiB of frames.

### P.3 Pages and frames

- Page ids are the ids of chapter 3. The pool serves pages 1 and up. **Page 0 is never cached:** `.pool pin 0` is an error.
- A page is in at most one frame. A frame is **free** or holds one page.
- A `.pool pin` of a page that is not resident takes a **free frame** if there is one (a policy must never evict while a frame is free) and otherwise evicts a victim chosen from the **unpinned** frames.
- A graceful shutdown (`.exit` or end of input) writes every dirty frame and `fsync`s before the process exits. Restart finds all data.
- No command leaves a page pinned when it returns, except `.pool pin`. A `.slot` or `.heap` command that needs a frame when all frames are pinned answers `ERR capacity` and changes nothing; the harness does not test this.

### P.4 Commands

Arguments are separated by one or more spaces or tabs. A *page id* is a decimal number of any length.

| Request | Effect and response |
|---|---|
| `.pool pin <id>` | If page `<id>` is in the pool: a **hit**. Otherwise a **miss**: find a frame as above, read the page (one disk read). In both cases the pin count rises by one and the page counts as used now. Response `OK`, no row lines. |
| `.pool unpin <id> [dirty]` | The pin count of the frame falls by one; with the word `dirty`, the frame is marked dirty (sticky). Response `OK`. |
| `.pool flush` | Writes **every** dirty frame, pinned or not, to the file (one disk write each), marks them clean, and `fsync`s. Response `OK <n>`, `n` the number of pages written. The frames stay in the pool. |
| `.pool clear` | Does what `flush` does, then drops every **unpinned** frame; pinned frames stay. Response `OK <n>`, `n` the number of frames dropped. |

**LRU** (exact). Every `pin`, hit or miss, stamps the frame with the next value of an increasing counter; `unpin` does not stamp. The victim is the unpinned frame with the smallest stamp.

**Clock** (recommended; the harness checks the properties below, not the order of evictions). Frames form a ring with a hand that starts at frame 0. `pin` sets the frame's reference bit. To find a victim the hand moves forward: pinned frames are skipped; an unpinned frame with the bit set has it cleared; an unpinned frame with the bit clear is the victim, and the hand rests on the following frame.

**Counters.** `.stats` (chapter 3) gains four keys, printed after `disk_writes`:

| Key | Counts |
|---|---|
| `pool_hits` | `.pool pin` and page accesses of the layers above that found the page in the pool |
| `pool_misses` | accesses that did not; each costs one disk read |
| `evictions` | frames that held a page and were reclaimed for another page |
| `dirty_writes` | write-backs of dirty frames, by eviction, flush or clear |

- Every write-back is one `dirty_write` **and** one `disk_write`; every miss is one `disk_read`. `.stats reset` zeroes all of them.
- A command that returns an error changes no counter. In particular, a `.pool pin` that fails with `capacity` is not a miss and evicts nothing.
- Dropping a frame in `.pool clear`, or discarding one in `.page free`, is not an eviction.

### P.5 Errors

Check in this order. An error response has no row lines, the process keeps running, and nothing changes.

1. **`ERR syntax`.** A missing or unknown subcommand (names are lower case); the wrong number of arguments (`pin` one; `unpin` one or two; `flush` and `clear` none); a page id that is not a decimal number (`x`, `-1`, `1.5`, `0x1`); a second argument to `unpin` other than the word `dirty`.
2. **`ERR io`.** `.pool pin` of page 0, or of a page id that is not smaller than the page count (`.page count`).
3. **`ERR name`.** `.pool unpin` of a page that is not pinned: not in the pool, or in the pool with pin count 0. This includes page ids that do not exist, and 0.
4. **`ERR capacity`.** `.pool pin` of a page that is not in the pool when every frame is pinned. (Pinning a page that is already in the pool never fails, whatever the pin counts.)

### P.6 Interaction with earlier chapters

1. **`.slot` and `.heap` use the pool.** They pin the pages they use and unpin them dirty if they changed them, and do not touch the file directly (page 0 and the disk manager's own allocation excepted). Their results do not change. Their I/O bounds of chapters 4 and 5 still hold, and the harness now also checks that a resident page costs nothing and that changes are written back lazily (P.7).
2. **`.page` commands** keep their syntax, errors and responses, with these rules: `.page write` is exactly one disk write and also updates a resident frame, leaving its dirty bit alone; `.page read` returns the current contents of the page, including changes that are only in the pool, and costs at most one disk read; `.page free` of a pinned page is `ERR io`, of an unpinned resident page discards the frame without writing it; `.page alloc` and `.page count` are unchanged.
3. **`.stats reset`** zeroes the pool counters as well.
4. Chapter 3's rule "one `.page read` costs exactly one `disk_read`" becomes "at most one", since the page may be resident. Appendix D has the counting rules.

### P.7 I/O counters

With the pool, the page I/O of each command is as follows. Let `P` be the number of pool frames.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.pool pin`, hit | 0 | 0 |
| `.pool pin`, miss, free frame available | exactly 1 | 0 |
| `.pool pin`, miss, victim clean | exactly 1 | 0 |
| `.pool pin`, miss, victim dirty | exactly 1 | exactly 1 |
| `.pool unpin`, and any failing command | 0 | 0 |
| `.pool flush`, `.pool clear` | 0 | the number of dirty frames |
| `.slot` and `.heap` commands, page resident | 0 | 0 |
| `.slot` command, page not resident | at most 1 | 0 (at most 1 if a dirty victim must be written) |

For LRU the harness predicts **every counter** of a scripted or random sequence with a model (a script of up to 700 commands with pins held, dirty unpins, flushes and clears). For Clock it checks, for sequences of `pin`/`unpin` pairs:

- `pool_hits + pool_misses` equals the number of pins;
- `disk_reads` equals `pool_misses`, `disk_writes` equals `dirty_writes`;
- `evictions` equals `pool_misses` minus the number of frames ever filled (`min(B, distinct pages)`), that is, **nothing is evicted while a frame is free**;
- `pool_hits` is no more than the best any policy could achieve on the sequence;
- `dirty_writes` is at most the number of evictions and at most the number of dirty unpins;
- a working set no larger than the pool is read once and then always hit; a pinned page is never evicted.

For both policies, `.heap` and `.slot` writes are **deferred**: 300 heap inserts into a few pages cost at most 30 `disk_writes` and no `dirty_writes` before the flush (allocation writes only). With LRU:

- a second `.heap scan` over a heap that fits in the pool reads **0** pages, and a cold scan reads each page at most once;
- with 8 frames and a heap of more than 60 pages, the second scan still reads at least 80% of the heap's pages (sequential flooding);
- 2,000 random `.heap get`s over a heap of about 30 pages read each page at most once with 256 frames, and at least four times as many pages with 8 frames.

### P.8 Example session

The data file has pages 1 to 6, the pool has four frames, and the policy is LRU (`--pool-size 4 --eviction lru`). Lines starting with `#` are annotations, not input.

```
> .stats reset
OK
> .pool pin 1
OK
> .pool unpin 1
OK
> .pool pin 2
OK
> .pool unpin 2 dirty
OK
> .pool pin 3
OK
> .pool pin 4
OK
> .pool pin 5                      # frames: 1 (clean, unpinned), 2 (dirty), 3 and 4 (pinned)
OK                                 # page 1 is the least recently used unpinned frame: evicted
> .pool pin 6                      # page 2 is dirty: 1 disk write, then evicted
OK
> .pool pin 1                      # 3, 4, 5, 6 are all pinned and 1 is gone
ERR capacity: every frame is pinned
> .stats
| disk_reads=6
| disk_writes=1
| pool_hits=0
| pool_misses=6
| evictions=2
| dirty_writes=1
OK
> .pool unpin 3
OK
> .pool unpin 3
ERR name: page 3 is not pinned
> .pool flush
OK 0
> .pool clear
OK 1
```

At the end, page 3 is unpinned and clean, so `.pool clear` drops it; pages 4, 5 and 6 are still pinned and stay.

### P.9 What you must keep working

Chapters 1 to 5 keep their behavior, including every I/O bound of chapters 3 to 5. Chapter 3's persistence tests still hold, because a graceful shutdown flushes the pool.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 6
```

Use `--through 6` to include chapters 1 to 5. The tests are in `harness/chapters/ch06/`: seven `.dbt` scripts and two Python files, 18 tests in all.

| Test | What it checks |
|---|---|
| `example` | The example session of P.8, line for line, with its counter values. |
| `lru_trace` | The trace of Figure 6.5 and a pinned page that is never the victim, with `.stats` checked after every step. |
| `errors` | The classification of P.5, pin counts (two pins need two unpins), `capacity` without any counter change, and recovery once a frame is unpinned. |
| `dirty` | Dirty pages written once, clean pages never, the sticky dirty bit, flush of a pinned dirty frame, `clear` semantics and counts. |
| `clock` | Properties of Clock: a fitting working set is read once, exactly one eviction for one extra page, a held page is never evicted. |
| `writeback` | `.slot` commands run on a resident page cost no I/O; flush writes once; the data survives `kill -9` after a flush and a graceful restart without one. |
| `coherence` | The `.page` rules of P.6: a raw write is not overwritten by a stale frame, a freed dirty page is not written back, a freed page comes back zeroed. |
| `test_model.test_lru_matches_the_model_exactly` | Random scripts at three pool sizes against an exact LRU model: every reply and every counter. |
| `test_model.test_clock_and_lru_obey_the_policy_independent_bounds` | The bounds of P.7, for both policies, at three pool sizes. |
| `test_model.test_a_loop_that_fits_is_all_hits_after_the_first_round` | A working set equal to the pool. |
| `test_model.test_sequential_flooding_wipes_out_an_lru_pool` | A hot set of 4 pages survives in an 8-frame LRU pool until a 32-page scan; then all 4 miss. |
| `test_layers.test_heap_workload_with_a_small_pool_{lru,clock}` | 4,000 random heap operations with an 8-frame pool and a cold pool in the middle, against the chapter 5 model; restarts. |
| `test_layers.test_reads_drop_when_the_pool_covers_the_working_set` | 2,000 random gets: at most one read per page with 256 frames, at least four times more with 8. |
| `test_layers.test_a_second_scan_is_free_when_it_fits_and_not_when_it_does_not` | The heap scan twice, with a pool that holds it (0 reads the second time) and one that does not (about all of them). |
| `test_layers.test_heap_writes_are_deferred_until_flush` | 300 inserts write almost nothing before the flush. |
| `test_layers.test_data_survives_a_crash_after_flush` | A heap with deletes and a 20 KB overflow record, flushed, then `kill -9`. |
| `test_layers.test_pool_flags` | The defaults, a one-frame pool, and the refused values of P.2. |

### Debugging tips

- **Print the counters after each command** while debugging a failing script. The LRU tests print the whole conversation on failure; compare it with a hand trace like Figure 6.5.
- **Capacity errors you did not expect** are almost always pin leaks. After each command, the number of pinned frames must be what the script left behind. Check error paths too.
- **Counts off by one at the start** usually mean the stamp is set on `unpin` instead of `pin`, or a miss is counted before the capacity check. A failing `pin` must change nothing.
- **A page "reverts" after a flush** means a stale frame was written over a newer page. Look at `.page write` and `.page free`.
- **Writes that are not deferred.** If `disk_writes` grows with every `.slot` or `.heap` command, something writes through: a private cache, a flush inside the command, or `unpin` always writing.
- **Reads that do not drop.** If the second `.heap scan` reads again with a big pool, a layer is still calling the disk manager directly, or evicting on every command.
- **Data lost after restart.** The graceful shutdown did not flush, or flushed before the last `unpin`.
- **Clock loops forever.** All frames are pinned and nobody checked; or the hand never clears a bit because it skips unpinned frames.
- **Use `--seed N`** to replay a random run exactly, and `--keep-data` to look at the file.

## Going further

These are optional and untested.

- **A linked list for LRU.** Replace the timestamp scan with a doubly linked list threaded through the frames and measure the cost of an eviction at 100,000 frames.
- **Resist the flood.** Add a ring buffer for sequential scans or the young/old split. Rerun the flooding test and watch the hot set survive. What does the change cost on workloads without scans?
- **LRU-K or 2Q.** Implement `LRU-2` and compare its hit ratio with LRU and Clock on a skewed access sequence you generate.
- **Hints.** Add `.pool unpin <id> dirty cold` that tells the pool the page will not be used again soon, and use it in the heap scan.
- **Background writing.** Write dirty frames ahead of need, when the pool is idle, so that evictions find clean victims. When does it help, and when does it only cost extra writes?
- **A pinned-frame counter.** Add a `.stats` key counting pinned frames and assert zero after every command in your own tests. Chapter 27's cursors will need it.
- **Reading.** O'Neil, O'Neil and Weikum, "The LRU-K page replacement algorithm for database disk buffering" (SIGMOD 1993); Johnson and Shasha, "2Q: a low overhead high performance buffer management replacement algorithm" (VLDB 1994); Crotty, Leis and Pavlo, "Are you sure you want to use MMAP in your database management system?" (CIDR 2022); the PostgreSQL source README for `src/backend/storage/buffer`; and Effelsberg and Härder, "Principles of database buffer management" (TODS 1984).
