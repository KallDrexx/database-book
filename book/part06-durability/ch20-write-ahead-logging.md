# Chapter 20. Write-Ahead Logging

## Where we are

![The ByoDB architecture with the WAL and recovery layer highlighted](figures/ch20-architecture.svg)

*Figure 20.1. The ByoDB architecture. The WAL layer sits between the buffer pool and the disk manager; this chapter builds its first half, the log and the rule that orders it before the data file.*

Parts I to V gave you a database that is correct and fast and that forgets. Chapter 6 said so plainly: a page changed in the buffer pool exists only in memory until it is evicted, flushed or the process exits normally, so `kill -9` or a power cut loses every change since the last `.pool flush`, and can leave the file half-changed, a B+tree split with its new leaf written and its parent not. Chapters 7 to 11 each said "nothing is promised for a crash without a flush until chapter 20", and chapter 15 left a failure in the middle of a statement to this part. This is that chapter.

The promise is **durability**: once the database has answered `OK` to a statement, that statement's effect survives a crash. The tool is a **write-ahead log** (WAL): before a change reaches the data file, a short description of it is appended to a separate file, and the database does not say `OK` until that description is safely on disk. If the process dies, the data file may be stale or inconsistent, but the log says what to do, and on the next start the database *replays* it.

This chapter builds the log, the commit rule that makes `OK` mean what it says, the WAL rule that keeps pages from outrunning the log, group commit, and a recovery that replays the log from its start. Chapter 21 finishes the job: undoing changes that were never committed, checkpoints that keep the log short, and torn pages.

## Goals

By the end of this chapter you will be able to:

- explain why a change that is only in memory, or only partly in the data file, is lost or corrupt after a crash, and why logging fixes both problems;
- distinguish **physical**, **logical** and **physiological** log records, and design a record that redo can apply twice with the same effect;
- state the **WAL rule** (log before data) and the **commit rule** (log flushed before `OK`), and enforce them with **page-LSNs** in the buffer pool;
- implement autocommit: one `COMMIT` record and one log flush per statement, and explain why that flush, not the page writes, sets the cost of a commit;
- batch commits with **group commit** and say what it trades;
- recover from `kill -9` by replaying the log from its start, and explain what that replay cannot yet do.

## Concepts

### 1. What a crash leaves behind

Take one `INSERT INTO t VALUES (...)` on a table with a primary key. It changes a heap page (the row), perhaps the heap's directory (a free-space entry), and a B+tree leaf (the key). Under chapter 6's buffer pool all three changes are made to frames in memory, and each frame is written to `db.byo` whenever the pool evicts it. The pool chooses the order, and the order has nothing to do with the statement.

Now stop the process at an arbitrary moment. What can the file contain?

- **Nothing of the statement.** All three frames were still dirty. The statement was acknowledged, but it is gone. This is a **lost write**, a violation of durability.
- **All of it.** Fine, but nothing forced that.
- **Part of it.** The heap page was evicted and written; the leaf was not. The file now holds a row that no index knows, or, after a split, an index that points to a page nobody wrote. This is a **partial update**, a violation of atomicity, and worse than a loss, because the file looks plausible and is wrong.

The file also has no way to tell the three apart. A page carries no record of which statement wrote it.

Both failures come from the same two choices of the buffer pool, and database texts name them:

| Policy | The pool may... | If it does not, the cost is... | If it does, the risk is... |
|---|---|---|---|
| **steal** | write a dirty page *before* the transaction that changed it has committed | the pool cannot evict a dirty page of a running statement: a big statement needs a big pool | an uncommitted change can reach the file (partial update) |
| **no-force** | leave a committed page dirty in memory after the commit | every commit must write all its pages to the file (and flush them): random writes, many of them, at every commit | a committed change may exist only in memory (lost write) |

The cheap choice for the runtime is steal and no-force, and chapter 6 already made it: a frame is written when the pool needs the space, and never because a statement ended. This chapter keeps both choices and pays for their risks with a log. (The other quadrants exist. **No-steal/force** needs no redo, because every committed page is already in the file, and no undo, because no uncommitted page ever is; it pays by writing every page of every commit synchronously. Even then a commit that forces several pages can be interrupted halfway, so it still needs some atomic switch, such as the shadow paging below.)

A cleverer file layout can avoid a log: **shadow paging** writes changed pages to new locations and switches one root pointer atomically, and **copy-on-write B-trees** (LMDB) never overwrite a page in place. They give atomic commit without a log, at the price of writing a path of pages for every change and losing the sequential locality of the original file. Almost every system that wants high write throughput logs instead. So do we.

### 2. A log is an append-only file

A **write-ahead log** is a file (here, a directory of files) that is only ever appended to. Each **log record** describes one change. The records are numbered in the order they were written, and the number of a record is its **LSN**, the *log sequence number*. Nothing is ever changed in the middle; the only way the log shrinks is by dropping its oldest part (chapter 21).

![Twelve log records with their LSNs, three statements, flushed_lsn and the page-LSN of four pages](figures/ch20-log-and-lsn.svg)

*Figure 20.2. The log is a sequence of records. Statements A and B ended with a `COMMIT` and are on disk (`flushed_lsn` = 9). Statement C is running: its records exist only in memory so far, so a crash now forgets it.*

Three quantities describe the state of the log, and the chapter's rules are all inequalities between them:

- **`lsn`**: the LSN of the last record appended (in memory or on disk).
- **`flushed_lsn`**: the LSN of the last record known to be on disk. Everything up to it survives a crash; everything after it does not. Always `flushed_lsn <= lsn`.
- **page-LSN** of a page: the LSN of the last record that changed that page.

Why is a log cheaper than writing the pages? Three reasons, all about the device. Appending is **sequential**: the next record goes right after the previous one, so a spinning disk does not seek and an SSD does not scatter. Records are **small**: describing a 50-byte change takes about 100 bytes, while the page that holds it is 4,096. And a single flush makes **many changes durable at once**: one `fsync` covers every record appended so far, however many pages they touch. Section 6 and the Performance section turn these into numbers.

A record is protected by a **checksum**. A crash can interrupt the very last write, so the log may end in a half-written record. Recovery must be able to tell "the last intact record" from "garbage that follows it", and a CRC over each record does it: the first record whose checksum fails ends the log (Concept 8).

### 3. What a record says

A record has to say enough to **redo** a change: to make the page look as it did after the statement, starting from the page as it looked before. There are three styles, and real systems mix them.

**Physical logging** records bytes: "page 17, bytes 100 to 130 became these 30 bytes." Redo is trivial and, importantly, **idempotent**: writing the same bytes twice leaves the same page, so it does not matter whether the change was already in the file. It is also large when a change moves a lot of bytes (compacting a page rewrites most of it) and it is blind to meaning.

**Logical logging** records the operation: "insert key 42 into index 3." It is tiny, independent of the page layout, and the right level for replication across different storage engines. But redo must *re-execute* the operation against whatever state the file is in, and that is not safe if the file is in a half-changed state: re-running "split this leaf" after the split's second page was already written splits it again. Pure logical logging needs the file to be exactly consistent at a known point, which is the one thing a crash takes away.

**Physiological logging** (physical to a page, logical within it) is what most engines use. A record names **one page** and describes the change *inside* that page by an operation: "on page 17, insert this record into slot 4, and set the free-space pointer to 3,900." Redo touches only that page, never needs the rest of the structure to be consistent (the structure is rebuilt from the individual page changes), and the record is as small as a logical one. To make redo safe to repeat, it compares the **page-LSN** with the record's LSN and skips the record if the page already reflects it (the idea chapter 21 builds on).

![Byte layout of one log record and of a PAGE record's payload](figures/ch20-record-layout.svg)

*Figure 20.3. A record: an 8-byte frame (length and CRC-32 of the body), then the LSN, a type, and a payload. A `PAGE` record lists byte runs, each with the new bytes and the old ones.*

**What you will log.** Your records are page-addressed like physiological records, and describe the change inside the page as **byte runs**: an offset, the bytes there after the change, and the bytes there before it. This is physical logging *within* a page, and it needs no knowledge of slots, headers or B+tree nodes, so the same record format serves chapters 4 to 11 without change; it works because every layer already changes pages through the buffer pool as "write these bytes at this offset". The price is size. A real physiological record for a slotted-page insert is a few tens of bytes; a byte-run record for the same insert is the record's bytes, the slot entry and the header fields, plus offsets, a few times as large, but still 1/10 to 1/20 of a page. The book's design chooses byte runs and says so; Going further suggests the slot-level alternative, and nothing you build depends on the choice except the byte counts in the Performance section.

The **before-images** in each run are not needed to *redo* anything. They are there because chapter 21 needs them to *undo*: a change by a statement that never committed has to be reverted, and the old bytes are the simplest way to say how. Logging them now costs nothing extra to design and saves rewriting the record format next chapter.

Three other kinds of change need records because they do not go through a buffer pool frame:

- **Allocating a page** (`ALLOC`): the disk manager zeroes the page, grows the file if it must, and rewrites the header's page count and free-list head. The record names the new page and gives the header's two fields *after* the change, so redo can set them without re-running the allocator.
- **Freeing a page** (`FREE`): the disk manager writes the next-free pointer into the page and moves the free-list head. The record names the page and the *previous* head.
- **Writing page 0** (the root pointers of chapters 5 to 11): logged as a `PAGE` record for page 0.

Last, a statement is made durable by a **`COMMIT`** record, with no payload, that says "every record since the previous `COMMIT` belongs to one finished statement". It is the only record whose arrival changes what recovery does.

### 4. Two rules

Everything above would be useless if the log and the data file could drift apart in the wrong order. Two rules fix the order.

**The WAL rule (log before data).** A dirty page may be written to the data file only after every log record that describes a change to that page is on disk. In terms of the three quantities: before writing a frame, require `page-LSN <= flushed_lsn`; if it is not, flush the log first.

Why? Suppose the page went first. The pool evicts a dirty leaf, the process dies before the log record is flushed, and the file holds a change that the log has never heard of. If that statement never commits (and without a log record nobody can know it must be undone), the change stays forever. With the rule, whenever the file contains a change, the log contains its description.

![The write-ahead rule: a frame with page-LSN 17, a log flushed through 16, and the order of steps that lets the page be written](figures/ch20-write-ahead-rule.svg)

*Figure 20.4. The frame for page 5 was changed by the record with LSN 17. The log is flushed only through 16, so the frame may not be written. After step 3 (`flushed_lsn` = 17), it may.*

**The commit rule (log before acknowledgment).** The database may answer `OK` to a statement only after that statement's `COMMIT` record is on disk (`flushed_lsn >= ` its LSN). Why? An `OK` is a promise to the client. If the `COMMIT` is still in memory when the client hears `OK`, a crash breaks the promise.

These two rules are all the machinery the **buffer pool** needs: it must remember each frame's page-LSN, and call "flush the log through *this* LSN" before it writes the frame. The place to do it is the one chapter 6 told you to keep clean: `write_back(frame)`.

Where does the page-LSN live? In a real engine, on the page itself, in a header field that travels to disk with the page; chapter 21 adds that prefix to every page (Appendix C.3). That needs a layout change in every page type, and for redo it is only needed to *skip* records. This chapter's redo does not skip anything (Concept 8), so the page-LSN can stay in memory: a table from page id to LSN, updated whenever a record that names the page is appended, and rebuilt by recovery. It costs 8 bytes per page that has been changed since the log was last emptied, and `.page lsn` reports it.

### 5. Commit: a statement is a transaction

Until chapter 24 there is no `BEGIN`. Every statement, and every meta-command that changes something, is its own transaction: **autocommit**. The unit of commit is one request line.

![An INSERT's life: PAGE records appended in memory, a COMMIT record, one log flush, the OK, and later page writes](figures/ch20-commit-timeline.svg)

*Figure 20.5. The life of one autocommit statement. Page changes only append records in memory. The flush at the end is the only disk wait on the statement's path; the pages themselves reach the data file later.*

The sequence for a command that changes data:

1. Run the command as before. Every page change goes through the buffer pool; for each one, append a `PAGE` record and set the frame's page-LSN to its LSN. Allocations and frees append `ALLOC` and `FREE`.
2. When the command finishes, append `COMMIT`.
3. **Flush the log** through the `COMMIT`: write the buffered records to the log file and `fsync` it.
4. Only now print the reply.

A command that **changes nothing** appends nothing, not even a `COMMIT`, and flushes nothing. `SELECT` is free. So is a command that fails before it touches a page (a constraint violation found by chapter 15's check phase).

What about a command that changed pages and then failed? Chapter 15 arranged for failures to happen before the first page change, so it is rare; when it happens, the changes are in the buffer pool and will reach the file whether or not the log mentions them, so the log must mention them: commit them. Chapter 24 replaces this with a rollback of the failed command.

Opening the database logs nothing. A new file's header is written before the first request, and the catalog's first pages are created lazily by the first `CREATE` (chapter 7), so they are logged and committed with that command.

Two details of step 1 are worth a sentence each. First, the records of a statement are not flushed one by one; they sit in a **log buffer** (a byte array) and one write sends them all. A statement that changes ten pages costs one flush, not ten. Second, if the **WAL rule** forces a flush earlier (a frame has to be evicted mid-statement), that flush happens then, and the `COMMIT` flush at the end covers only what was appended since. Both effects show up in `flushes`, the counter this chapter adds to `.stats`.

### 6. Group commit

An `fsync` takes from tens of microseconds to ten milliseconds, and it covers *everything appended so far*. Two commits that arrive a millisecond apart do not each need their own: the second could ride along with the first. **Group commit** makes that happen on purpose. When a commit arrives, the database does not flush immediately; it waits a short **window** for other commits to join, then flushes once and releases all the replies.

![Three commits with three flushes, and three commits sharing one flush inside a window](figures/ch20-group-commit.svg)

*Figure 20.6. Without group commit each commit pays for its own `fsync`. With it, commits that arrive inside the window share one, and all three clients are answered after it.*

In a multi-threaded server this is natural: the first committer becomes the *leader*, sleeps for the window, flushes, and wakes the others. ByoDB has one thread and one input stream, so the same effect comes from a different angle. A client that sends a batch of commands without waiting for each reply (a **pipelined** client; the harness does it) leaves the next commands already waiting in the input. The rule is:

- With `--group-commit-us N` (N > 0), when a command's `COMMIT` has been appended, do not flush yet and **do not print its reply**. Hold every reply (of this command and the following ones) in an output buffer, and keep reading and executing commands. This needs a read of the input that can time out: poll or select on stdin with the remaining window, a non-blocking read, or a reader thread feeding a queue. A blocking read would hold the replies until the next command arrived.
- Flush once, then release every held reply in order, when the window has expired (N microseconds after the first held commit), or the input is exhausted (end of file).
- If no further command arrives, the window runs out and the one commit is flushed alone: a lone client pays up to N microseconds of extra latency.

That last sentence is the whole trade-off: group commit buys throughput with latency, and it can only help when there is concurrency, here, a pipelined client; chapter 25's concurrent sessions will bring more. The commit rule is untouched: no reply leaves before its `COMMIT` is on disk. With `N = 0` (the default) each commit flushes at once.

### 7. Segments, and the end of a log

A log that is one file that grows for ever is awkward: you cannot drop its old part without rewriting it. So the log is a **directory of segment files**, each of a fixed maximum size (here 1 MiB), named so that sorting the names sorts the log. When the next record would push the current segment over the limit, close it and start a new one. Dropping the old part of the log (chapter 21) is then deleting files.

Which part of the log is needed? Recovery needs every record whose effect might not be in the data file. Right after a **graceful shutdown** nothing is: the shutdown flushes every dirty page and `fsync`s the data file, so the file is complete and the log's whole content is already in it. The first rule of log trimming is therefore simple and you can apply it now: **after a clean shutdown the log is retired**, the segments are deleted and an empty one is left that remembers where the numbering stands (named after the next LSN, say), so that LSNs never go backwards. After a crash the log is kept until the next clean shutdown.

The effect is a useful shape: the retained log is "everything since the last clean shutdown". Its size grows with the work done, which is why chapter 21 will let the database trim it while running, with checkpoints.

### 8. Recovery: redo from the start

On startup, before the first command, the database looks at the log directory.

**Read.** Read the segments in order and parse the records one after another. Stop at the first record that is **damaged**: its length runs past the end of the file, or its checksum does not match, or its LSN is not the previous one plus one. A crash that interrupted the last write leaves exactly such a tail. Truncate the file there: whatever follows is garbage, and new records will be appended after the last intact one.

**Cut.** Statements have no undo yet, and a statement is only complete if its `COMMIT` is in the log. So drop every record after the **last `COMMIT`** record (truncate the log there too). Those records belong to a statement that never finished, and replaying half of it would produce exactly the partial update the log is supposed to prevent. They can only exist if the WAL rule flushed them early, because a statement that does not commit does not flush. (Chapter 21 replaces this step: those records are undone, not dropped.)

**Replay.** Apply the surviving records **in order**, to the data file directly (not through the buffer pool: no frames yet, and these writes do not count in `disk_writes`):

- `PAGE`: write each run's *after* bytes at its offset in the page.
- `ALLOC`: zero the page, and set the file header's page count and free-list head to the values in the record.
- `FREE`: write the previous head into the page's first four bytes, and make the page the new free-list head.

Then write the header's final page count and free-list head and make the file exactly `page count x page size` bytes.

![A stale data file, a log with a committed prefix and a dropped tail, and the pages after replay](figures/ch20-redo-from-start.svg)

*Figure 20.7. Recovery reads the log up to the first damaged record, drops the records after the last `COMMIT`, and replays the rest in order. The data file may be older than the log in any way: replay brings every page it touches to its last committed state.*

Why is that correct, whatever the data file contains? Replay starts at the **first record that is still in the log**, which is the first record written since the data file last was complete (Concept 7). Every record sets bytes to a value that the log fixes; applying them in order writes each byte of each touched page to the last value any record gave it. A page the data file already had in a newer state is overwritten with the older records' values first and the newer ones afterwards, ending in the same final bytes. That is what **idempotent** and **redo of history** mean here: replaying the whole sequence from the start gives the same result no matter how much of it had already reached the file. A crash in the middle of recovery is harmless for the same reason: replay again.

A detail worth stopping at: replay rebuilds the **page-LSN table**. Each record sets its page's LSN to its own, so after recovery `.page lsn` has the value it had before the crash, for every page the retained log touches. (Chapter 21 moves the page-LSN into the page, and this table goes away.)

This recovery is deliberately incomplete, and you should know how:

- It cannot **undo**. If a big statement's dirty pages were stolen and written before the crash and its `COMMIT` never arrived, the file contains changes that the log tells you to ignore, and nothing removes them. Chapter 21's undo pass does. The harness cannot stage this crash yet (it needs fault injection, chapter 21's flags); it kills the database between commands, where every statement is complete.
- It cannot detect a **torn page**. Page writes are not atomic; a crash during one may leave half a page. Replay, being redo of byte runs, repairs a torn page only if the log happens to cover all its bytes since the file was complete. Chapter 21 adds checksums and full-page images.
- It **takes time proportional to the retained log**. Chapter 21's checkpoints bound it.

## Performance

### 1. The cost of a commit is the cost of a flush

Before the log, a statement cost page I/O only when the pool evicted something. Now every changing statement ends with a wait for the device. Orders of magnitude (chapter 1's table, once more, for a *durable* write):

| Device | One `fsync` of a few KB | Durable commits per second, one at a time |
|---|---|---|
| Spinning disk | 5 to 10 ms | 100 to 200 |
| SATA SSD | 0.1 to 1 ms | 1,000 to 10,000 |
| NVMe SSD with power-loss protection | 20 to 100 us | 10,000 to 50,000 |
| Battery-backed or NVRAM write cache | under 20 us | 50,000 and up |

The page writes that used to be the cost are now off the commit path: they happen at eviction, in whatever order, as many times as the policy needs. **A commit makes one sequential write of a few hundred bytes durable, however many pages it changed.**

### 2. Log volume per operation

A `PAGE` record costs a constant overhead plus, per byte run, 12 bytes of run header and **twice** the run's length (after and before bytes). With `R` runs totalling `b` bytes, one record is

```
8 (frame) + 9 (lsn, type) + 6 (page, run count) + 12 R + 2 b   bytes
```

and a `COMMIT` record is 17 bytes. An insert of a 50-byte row into an indexed table changes, in the heap, the record, the slot entry and the page header; in the free-space directory, one byte or four; in the B+tree leaf, the new entry, the shifted entries, and the count. These figures assume ascending keys (the harness's workload), where the new entry is appended to the leaf and nothing shifts. With byte runs, one such insert then logs roughly 280 to 450 bytes. A key that lands mid-leaf in a sorted array of entries is much worse: on average half the leaf's entries shift, and a byte-run record logs the shifted bytes twice (after and before). On a half-full 4 KiB leaf that is about 1 KB shifted and 2 KB of log, and four times that at 16 KiB. That growth with page size is the main reason real engines log the slot-level operation (insert this entry at this position), or keep a slot directory in index nodes so that an insert shifts only 2-byte slot pointers, not entries. **The harness requires at most 1,024 bytes per single-row insert at page sizes 4,096 and 16,384, measured with ascending primary keys.** Page images would cost `2 x P` for each page touched, many times that.

| Logging style | Bytes for one 50-byte insert (3 pages touched), P = 4096 |
|---|---|
| Whole-page before and after images | about 25,000 (3 pages x 2 x 4,096 = 24,576) |
| Byte runs (this chapter) | about 350 |
| Physiological, slot-level (PostgreSQL, InnoDB) | about 100 to 150 |
| Logical, statement-level | about 60 |

Log volume matters in three places: the `fsync` of a large buffer takes longer (a 1 MiB flush on an SSD is milliseconds), the retained log takes longer to replay, and replication (chapter 22) ships exactly these bytes.

### 3. Sequential log, random data

The log is written strictly in order; the data file is written in whatever order evictions come. The asymmetry is the point: a page that is changed twenty times is written to the data file once (chapter 6's write-back), but each of the twenty changes is logged, in sequence, cheaply. Every change is now written twice, once to the log and once (eventually) to the data file, and commits are still faster, because only the small, sequential half is waited on. The data-file writes go on in the background: a **no-force** system defers them, and a write-heavy workload turns them into big, well-ordered batches.

### 4. Group commit: throughput for latency

If commits arrive at a rate `L` per second and the window is `W` seconds, a flush covers on average `1 + L W` commits (all that arrive within one window, plus the one that opened it). The flushes needed for `n` commits are about `n / (1 + L W)`. The cost is up to `W` of added latency per commit. With one thread (`F` is the flush time), a cycle is the window plus the flush, `W + F`, so throughput is about `(1 + L W) / (W + F)` commits per second, never more than `L`. With a 1 ms flush, `W` = 200 us and commits arriving at 25,000 per second, each flush covers 6 commits and the first of them waits 20% longer.

| Setting | Commits per second at best (flush = 1 ms) | Added latency |
|---|---|---|
| `W = 0`, one client | 1,000 | 0 |
| `W = 200 us`, 25,000 commits/s offered | about 5,000 | up to 200 us |
| `W = 2 ms`, 25,000 commits/s offered | about 17,000 | up to 2 ms |

The harness's check is modest and independent of speed: for 300 pipelined commits it requires `flushes <= 0.8 x commits` with `--group-commit-us 2000`.

### 5. A flush per allocation, and other costs of strictness

The WAL rule applies to *every* write to `db.byo`, including the disk manager's own: allocating a page writes the zeroed page and the header. A design that flushes the log before each allocation pays an extra flush for every new page: about one insert in fifty into a table of 50-byte rows on 4 KiB pages, one in ten on 1 KiB pages. The harness allows for it: it requires between 1.0 and 1.25 flushes per single-row insert. A cleverer design defers the file extension and the header write until a page needs to be written (Going further).

### 6. Recovery time

Replay reads the whole retained log once, sequentially, and applies each record with one small write: a few microseconds per record in a compiled engine, tens in a scripting language. Recovery time is proportional to the log since the last clean shutdown. A database that runs for a week without stopping and crashes has a week of log to replay. This is the whole motivation for chapter 21's checkpoints.

### 7. What real systems do

- **PostgreSQL** writes WAL in 16 MiB segments, numbers records by byte offset (an LSN is a 64-bit position in the logical log), keeps the page-LSN in each page's header, and logs a **full page image** the first time a page changes after a checkpoint, to repair torn pages (chapter 21). Its `commit_delay` setting is group commit; `synchronous_commit = off` acknowledges before the flush at the risk of losing the last few commits, never of corrupting data.
- **SQLite** in WAL mode appends changed *pages* (whole-page frames) to a `-wal` file and reads through an index of it; a checkpoint copies them back. Whole-page records are large and trivial.
- **InnoDB** has a fixed-size circular **redo log**, written in *mini-transactions* (atomic groups of page changes), plus a separate **undo log**; group commit is built in, and a *doublewrite buffer* repairs torn pages.
- **LMDB** has no log: copy-on-write pages and an atomic root switch.

## Project

This section is normative: the harness tests exactly what is written here.

### P.1 What to build

1. **A write-ahead log** in `DATA_DIR/wal/`: P.2.
2. **Autocommit logging**: every change to the data file is logged and every changing command ends with a flushed `COMMIT`, before its reply: P.3.
3. **The meta-commands** `.wal stats`, `.wal dump [n]` and `.page lsn <id>`, and the `.stats` key `flushes`: P.4.
4. **The WAL rule** in the buffer pool's write-back: P.5.
5. **Compact records**: the changed bytes, not whole pages: P.6.
6. **Recovery** by redo from the start of the log at every start, and the **retirement** of the log at a graceful shutdown: P.7 to P.9.
7. **Flags** `--fsync on|off` and `--group-commit-us N`, and **group commit**: P.1.1 and P.10.

Everything in chapters 1 to 19 keeps working and keeps its numbers: the log is not part of `disk_reads`, `disk_writes` or any pool counter (P.11).

#### P.1.1 Flags

| Flag | Meaning |
|---|---|
| `--fsync on` (default) | `fsync` the log file at every flush, and `fsync` the data file where earlier chapters did (`.pool flush`, `.pool clear`, shutdown). |
| `--fsync off` | Never call `fsync`. Writes still reach the operating system, so every behavior in this chapter is the same; only a power cut can tell the difference. |
| `--group-commit-us N` (default 0) | A non-negative integer. 0: flush at every commit. N > 0: group commit with a window of N microseconds (P.10). |

**The harness runs your database with `--fsync off`** unless a test passes `--fsync` itself, because a `kill -9` cannot lose data the operating system already holds, and tens of thousands of statements each waiting for the disk would make the whole suite slow. A power failure cannot be simulated from a test, so your `--fsync on` is tested only for working.

### P.2 The log files

1. The log lives in the directory `DATA_DIR/wal/`, created if it does not exist. It contains **segment files** and nothing else. A segment's name is `wal-` followed by the LSN of its first record as 16 decimal digits (zero padded), then `.log`: sorting the names sorts the log.
2. A segment holds **nothing but records**: no header, no padding, no preallocated space. So the sizes of the files add up to `bytes` of `.wal stats` (P.4).
3. **Segment size.** A segment is at most **1,048,576 bytes**. When appending a record would take the current segment above that, start a new segment (a segment holds at least one record, so a record larger than the limit gets a segment of its own; the harness does not produce one).
4. **LSNs are sequence numbers.** The first record ever written has LSN 1 and every record has the previous LSN plus 1. LSNs survive restarts: the first record after a restart continues the numbering (P.8).
5. **Framing.** Every record is protected by a checksum covering all of it except the checksum itself and can be found without reading anything after it. Recovery treats a record that is cut short, or whose checksum fails, or whose LSN is not the previous plus one, as the end of the log (P.9). The layout recommended in Appendix C.11, and used in Figure 20.3, is `u32 body length | u32 CRC-32 of the body | body`, with `body = u64 lsn | u8 type | payload`, all little endian. The harness never reads a record's bytes; it relies only on the sizes of files and on appending or cutting bytes at the end of the newest non-empty segment.
6. **Record types.** Exactly these four (the names are what `.wal dump` prints):

| Type | Payload (recommended) | Written when |
|---|---|---|
| `PAGE` | page id; list of runs, each with offset, after-bytes, before-bytes | bytes of a page change through the buffer pool, a raw `.page write`, or a write to page 0 (the root pointers) |
| `ALLOC` | page id, header page count after, header free-list head after | a page is allocated |
| `FREE` | page id, previous free-list head | a page is freed |
| `COMMIT` | none | a command that logged changes finishes |

A change that does not alter any byte (a write of the bytes already there) need not be logged.

### P.3 Autocommit

1. **What is logged.** Every change to the data file `db.byo` made while a command runs, except the **file header's** own fields, which `ALLOC` and `FREE` carry. This covers SQL statements, `.table`, `.insert`, `.delete`, `.update`, `.index`, `.heap`, `.slot`, `.btree`, `.hash`, `.page alloc`, `.page free`, `.page write` and the catalog's first creation. Temporary files in `tmp/` are not logged. Neither are `.pool pin` and `.pool unpin ... dirty`, which change no byte.
2. **The unit of commit is one request line.** A command that logged at least one change ends with one `COMMIT` record; a command that logged nothing writes no record, flushes nothing, and its reply is not delayed by anything in this chapter, except that under group commit it waits behind an earlier held reply so that replies stay in order (P.10). This holds whether the reply is `OK` or `ERR`. (Chapter 24 changes the `ERR` case: a command that fails after logging is reverted and ends with `ABORT`, not `COMMIT`.)
3. **The commit rule.** Flush the log through the `COMMIT` before printing the command's reply (with group commit, before printing any held reply: P.10). `flushed_lsn >= ` the `COMMIT`'s LSN when a client reads the reply.
4. **Write ahead for the disk manager.** Before the disk manager changes `db.byo` directly (allocation, free, a write to page 0, a raw `.page write`), the record describing the change is appended and the log flushed through it. A raw `.page write` therefore logs `PAGE` then `COMMIT`; its flush may serve both. Its `PAGE` record may leave out the before-bytes, since reading them would cost a `disk_read` (P.11).
5. **Start-up and refused commands log nothing.** Opening a database writes no record (on a new database `.wal stats` is all zeros); the catalog is created inside the first command that needs it (chapter 7) and logged with it. A command refused by the checks of chapters 14 and 15 (`ERR syntax`, `name`, `type`, `constraint`, including a division by zero) changes no page (chapter 15, P.2), so it writes no record.

### P.4 `.wal stats`, `.wal dump`, `.page lsn`, `.stats`

**`.wal stats`** prints five row lines in this order, then a plain `OK`:

```
| lsn=<n>           LSN of the last record appended; 0 if none was ever written
| flushed_lsn=<n>   LSN of the last record on disk
| records=<n>       records in the retained log (what recovery would replay)
| bytes=<n>         total size of those records
| flushes=<n>       log flushes since the process started or `.stats reset`
```

`records` and `bytes` count the log files' content; after a clean restart both are 0 while `lsn` is not (P.8). `flushes` counts every operation that writes buffered records to the log file, however it was caused; an operation with nothing to write is not a flush.

**`.wal dump [n]`** prints one row line per record, oldest first, then `OK <count> rows`. Without `n`, every retained record; with `n` (a non-negative decimal integer), the last `n` of them (`n = 0` gives `OK 0 rows`; `n` larger than the log gives the whole log). A row line is four columns:

```
| <lsn>|<TYPE>|<page>|<size>
```

`<TYPE>` is one of `PAGE`, `ALLOC`, `FREE`, `COMMIT`; `<page>` is the page the record names (for `COMMIT`, a single `-`); `<size>` is the size in bytes of the record in the log file.

**`.page lsn <id>`** answers `OK <lsn>`: the page-LSN, the LSN of the newest retained record of type `PAGE`, `ALLOC` or `FREE` that names the page, or 0 if there is none (never changed, or the log was retired). Page 0 has one too. (From chapter 21 the page-LSN is stored in the page, so after a graceful restart `.page lsn` is no longer 0.) `<id>` past the end of the file is `ERR io`.

**`.stats`** gains the key `flushes`, printed after `temp_pages_written`; `.stats reset` zeroes it, and nothing else of the log.

**Errors.** Requests are classified `ERR syntax` (unknown or missing subcommand, extra arguments, an argument that is not a non-negative decimal integer), then `ERR io` (`.page lsn` of a page past the end). A refused command logs nothing.

### P.5 The WAL rule, in the buffer pool

Before a dirty frame is written to the data file (eviction, `.pool flush`, `.pool clear`, shutdown), flush the log through the frame's page-LSN if `flushed_lsn` is lower. If the log is already flushed that far, do nothing. Consequences the harness checks:

- With a pool far smaller than a statement's working set, a single statement flushes more than once (the evictions of its own dirty pages force it), and ends with `flushed_lsn = lsn`.
- `.pool flush` right after a commit does not flush the log: every record is already on disk.
- Reading flushes nothing, whatever the pool evicts.
- Whenever a command's reply has been read, no page-LSN is above `flushed_lsn`.

### P.6 Compact records

The log of one single-row `INSERT` into a table with a primary key and a 40-byte text column, at page sizes 4,096 and 16,384, averaged over 300 inserts, is **at least 40 and at most 1,024 bytes** (ascending primary keys), and costs **at least 1.0 and at most 1.25 flushes** per insert on average. (Log a byte run, or a slot operation, not a page.)

### P.7 Recovery at start

Every start, before the first request, performs the three steps of Concept 8 on the log in `DATA_DIR/wal/`:

1. **Read** the records in order and stop at the first damaged one (P.9).
2. **Cut**: discard everything after the last `COMMIT`, and remove the discarded bytes from the files (so later records are appended after the last intact record, not after the garbage). Chapter 21 keeps the garbage cut but replaces the cut at the last `COMMIT` by undo.
3. **Replay** the remaining records in order against `db.byo`, and rebuild the page-LSN table. The writes of recovery are not counted in `disk_reads`, `disk_writes`, or any `.stats` counter, and `flushes` starts at 0 after recovery.

After recovery, the database state is the state after the last acknowledged command, `.wal stats` shows the retained log (after a crash between commands, `records`, `bytes`, `lsn` and `flushed_lsn` are all what they were at the crash, since every record was committed and flushed), and the log is **kept**: a crash right after recovery, repeated any number of times, must give the same state and the same `.wal stats` (`records`, `bytes`, `lsn`). The file is exactly `page count x page size` bytes afterwards (Appendix C.2).

The database must also start when the log directory is missing or empty, and whether `db.byo` already contains some of the retained log's changes, all of them, or none: replay is correct for all three, because the file is never older than the first retained record (Concept 7).

### P.8 Graceful shutdown retires the log

`.exit` and end of input: flush the log, write every dirty frame to the data file (the WAL rule is satisfied), `fsync` the data file (if `--fsync on`), and **retire the log**: delete every record, leaving no byte of log in `wal/`, only something that remembers the numbering (the book's design: an empty segment named for the next LSN). After the next start, `.wal stats` shows `records=0`, `bytes=0`, and **the same `lsn` and `flushed_lsn` as at shutdown**; the first record of the new run has LSN `lsn + 1`; `.page lsn` is 0 for every page (until chapter 21, which keeps it in the page, where it survives).

### P.9 Damaged tails

After a crash the newest segment may end in bytes that are not a complete, valid record (a record cut short, or garbage). The harness simulates both by killing the database and appending 1 to 150 bytes of garbage (zeros, `ff` bytes, random bytes) to the newest non-empty file in `wal/`, and by cutting the last 1, 3 or 7 bytes of it. Required:

- The database starts, the garbage is ignored **and removed**, every earlier record is replayed. After the append, statements acknowledged before the crash are all present.
- When the cut falls inside the last `COMMIT` record, the statement it ended is absent as a whole, and the statement before it is present as a whole.
- Statements executed after such a recovery are logged after the intact prefix, and survive a further crash.

### P.10 Group commit

With `--group-commit-us N` and N > 0:

1. When a command that logged changes finishes, append its `COMMIT` but **do not flush and do not print its reply**. From then on, hold the replies of this and every following command in an output buffer, in order, whether or not they logged anything, and keep executing commands as they arrive.
2. When N microseconds have passed since the first held commit, or the input has ended, flush the log once and print all the held replies, in order, as one write.
3. With no further input the window simply expires: one commit, one flush, a reply N microseconds late.

The harness checks: 300 pipelined single-statement commits with N = 2000 use at most 80% as many flushes as commits (`flushes <= 0.8 x commits`); `flushed_lsn = lsn` once the replies are in; a crash right after the last reply loses nothing; one lone statement is answered. With N = 0 each commit has its own flush.

### P.11 What stays the same

`.stats` counters of chapters 3 to 6 are unchanged: **the log's writes and reads are not counted in `disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions` or `dirty_writes`**; a `.page write` still costs exactly one `disk_write` and no `disk_read`; page-LSNs and the log add no `disk_read`. A `SELECT` writes nothing to the log. All chapter 1 to 19 tests pass (the harness adds `--fsync off`).

### P.12 Example session

The numbers of records, bytes and pages depend on your layout; the shape does not. Run with `--page-size 1024`.

```
> .wal stats
| lsn=0
| flushed_lsn=0
| records=0
| bytes=0
| flushes=0
OK
> CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)
OK
> INSERT INTO t VALUES (1, 'ann')
OK 1
> INSERT INTO t VALUES (2, 'bob')
OK 1
> .wal dump 5
| 27|COMMIT|-|17
| 28|PAGE|9|103
| 29|PAGE|1|37
| 30|PAGE|6|139
| 31|COMMIT|-|17
OK 5 rows
> .page lsn 9
OK 28
> SELECT * FROM t
| 1|ann
| 2|bob
OK 2 rows
> .wal stats
| lsn=31
| flushed_lsn=31
| records=31
| bytes=1633
| flushes=15
OK
```

Reading it: record 27 is the `COMMIT` of the first insert. The second insert changed three pages (a heap page, a directory page and an index leaf), and its records, 28 to 30, are followed by the `COMMIT` at LSN 31, flushed before `OK 1` was printed. `.page lsn 9` is 28, the newest record naming page 9. The `SELECT` changed nothing, so `lsn` is still 31. The insert cost 296 bytes of log (103 + 37 + 139 + 17), about a third of one 1,024-byte page.

Now a crash:

```
@crash                      # SIGKILL, relaunch with the same --data-dir
> SELECT id, name FROM t
| 1|ann
| 2|bob
OK 2 rows
> .wal stats
| lsn=31
| flushed_lsn=31
| records=31
| bytes=1633
| flushes=0
OK
> .page lsn 9
OK 28
```

Both rows are back, though no page had been written. Recovery replayed the 31 records; `flushes` starts again at 0, and the page-LSN is as it was.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 20
```

Use `--through 20` to include chapters 1 to 19. The tests are in `harness/chapters/ch20/`: two `.dbt` scripts and two Python files with 24 tests, plus a helper, `dbtest/walmodel.py`, with a model of a random workload over a table with a primary key and a secondary index. The randomized tests are seeded (`--seed N` replays a run). Because a `kill -9` cannot lose what the operating system holds, the harness adds `--fsync off` to every launch that does not name `--fsync` (P.1.1).

| Test | What it checks |
|---|---|
| `durable` | A script: DDL, DML, a refused insert, three `@crash`es and a graceful restart; every acknowledged statement is there each time. |
| `log_commands` | Syntax errors of `.wal` and `.page lsn`, `ERR io` past the end of the file, `.wal dump 0`. |
| `test_fresh_database_has_an_empty_log`, `test_arguments_and_errors` | The initial counters; every refused form logs nothing. |
| `test_every_changing_statement_commits_once` | For 15 changing commands (SQL, `.table`, `.heap`, `.btree`, `.hash`, DDL): new records end in exactly one `COMMIT`, `flushed_lsn = lsn` when the reply arrives, `flushes` grew. For 12 reading commands: no record, no flush. |
| `test_failed_statements_log_nothing` | `ERR constraint`, `type`, `name`, `syntax` and a division by zero add no record. |
| `test_dump_arguments_and_totals` | LSNs are 1, 2, 3, ...; `.wal dump n` is the last `n`; `bytes` equals the sum of the sizes in the dump and of the files in `wal/`; every statement has a `COMMIT`; `ALLOC` records appear. |
| `test_page_lsn_is_the_last_record_that_touched_the_page` | For every page, `.page lsn` equals the newest dump record that changed it (chapter 21: an `FPI` changes nothing), and no page-LSN exceeds `flushed_lsn`. |
| `test_the_wal_rule_forces_flushes_before_page_writes` | A 4-frame pool and one 800-row statement: dirty write-backs happen and the statement flushes more than once; `.pool flush` and reads flush nothing. |
| `test_raw_page_write_is_logged_before_it_is_written` | `.page write` logs `PAGE` then `COMMIT`, with one `disk_write` and no `disk_read`. |
| `test_log_volume_is_a_delta_not_a_page` | 300 single-row inserts at two page sizes: 40 to 1,024 bytes of log and 1.0 to 1.25 flushes per insert. |
| `test_stats_reset_zeroes_flushes_only` | `.stats` has `flushes` last; reset zeroes it and nothing of the log. |
| `test_every_acknowledged_statement_survives_kill` | 12 rounds of random statements and `kill -9`, each compared with the model, through the table and the secondary index. |
| `test_crash_loops_with_assorted_settings` | Five configurations (page size 1,024 to 16,384; a pool of 3 to 256 frames; both policies; group commit) with crash loops. |
| `test_redo_is_idempotent_and_the_log_survives_recovery` | Four recoveries in a row see the same log and state, and later work builds on it. |
| `test_clean_shutdown_retires_the_log_and_keeps_the_numbering` | After a graceful restart `records=0`, `bytes=0`, `lsn` unchanged, no page-LSN above `lsn` (chapter 21: they persist in the page), the next record is `lsn + 1`. |
| `test_log_segments` | More than 3 MiB of log: at least 3 files of at most 1,048,576 bytes whose sizes add up to `bytes`, each named after the LSN of its first record; recovery reads them all. |
| `test_a_damaged_log_tail_is_cut_not_trusted`, `test_a_cut_commit_record_loses_exactly_that_statement` | Garbage appended to the newest segment; the last record cut by 1, 3 and 7 bytes. |
| `test_big_statement_with_stolen_pages_commits_whole` | A 1,500-row insert and a 1,500-row update with a 4-frame pool, then `kill -9`. |
| `test_meta_command_structures_survive_kill` | Heap (with a 30,000-byte overflow record), B+tree, hash index, raw pages and a table, then `kill -9`. |
| `test_a_missing_or_empty_log_directory_is_fine_after_a_clean_shutdown` | After a graceful exit the log directory is removed, or emptied, and the database starts with all its data. |
| `test_alloc_and_free_are_redone` | Page count, file size and free-list reuse after `.page alloc`, `.page write`, `.page free` and a crash. |
| `test_group_commit_batches_flushes`, `test_without_group_commit_every_commit_flushes` | P.10. |
| `test_fsync_on_and_off` | Both flag values work and survive a crash. |

If a test fails:

- **`--verbose` and `.wal dump`.** Reproduce the sequence by hand and look at the end of `.wal dump 20`. A statement that does not end in `COMMIT`, or a change after it, shows the broken rule at once.
- **A row missing after a crash.** Is the `COMMIT` flushed before the reply? Does the *error* path commit too? Is the page that held the row logged on *every* write path (the heap's directory, the root pointer on page 0, allocation)? A path that changes a page without logging is invisible until a crash.
- **A row present that should not be, or a doubled row.** Recovery applied records after the last `COMMIT`, or applied a record twice with a non-idempotent effect (byte runs written, not "add 1").
- **The database does not start after garbage was appended.** The reader treated garbage as a record, or left it in place and appended after it.
- **`flushes` too high.** Flushing once per page or per record, flushing on reads, or flushing at each eviction when the log is already flushed that far.
- **`--seed N`** replays a random run; **`--keep-data`** keeps the data directory, including `wal/`.

## Going further

These are optional and untested.

- **Slot-level records.** Log "insert this record into slot 4 of page 17" instead of byte runs. Measure the bytes per insert before and after; redo must re-apply the operation to a page that is in the *before* state, which is where the page-LSN comparison of chapter 21 becomes necessary.
- **A page-LSN in the page.** Reserve the first 8 bytes of every page for it (Appendix C.3), update it on every logged change, and make redo skip records whose LSN is at most the page's. Recovery then costs one read per distinct page rather than one write per record.
- **LSNs as byte offsets.** Number records by their position in the log, as PostgreSQL does: the LSN then also says where the record is. Rewrite `.wal dump` accordingly (the harness requires only increasing LSNs from the first dump line on).
- **A deferred allocation write.** Do not touch the file when a page is allocated; log the `ALLOC` and write the zero page lazily. How many flushes per insert does it save at page size 1,024?
- **Asynchronous commit.** A `--fsync off`-like mode for the log only: acknowledge before the flush and let a background timer flush every 10 ms. What can be lost? What can never be?
- **Preallocated, recycled segments.** Allocate segments of 1 MiB up front and reuse old ones. `fsync` of a file whose blocks already exist is cheaper than one that extends the file; measure it.
- **Reading.** Mohan et al., *ARIES: A Transaction Recovery Method Supporting Fine-Granularity Locking and Partial Rollbacks Using Write-Ahead Logging* (1992); Gray and Reuter, *Transaction Processing*, chapter 9; the PostgreSQL documentation, "Reliability and the Write-Ahead Log" and `src/backend/access/transam/xlog.c`; the SQLite documentation, "Write-Ahead Logging" and "Atomic Commit in SQLite"; Pillai et al., *All File Systems Are Not Created Equal: On the Complexity of Crafting Crash-Consistent Applications* (OSDI 2014), on what `write` and `fsync` actually promise.
