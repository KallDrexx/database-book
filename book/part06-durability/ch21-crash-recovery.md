# Chapter 21. Crash Recovery

## Where we are

![The ByoDB architecture with the WAL and recovery layer highlighted](figures/ch21-architecture.svg)

*Figure 21.1. The ByoDB architecture. This chapter finishes the WAL and recovery layer: the log of chapter 20 gains the machinery to undo, to start from a checkpoint, and to repair a page the disk wrote only half of.*

Chapter 20 made one promise and kept it: once a statement has been answered `OK`, a crash cannot take it back. The method was a log, flushed at every commit and replayed from its first record at every start. It also said what that recovery could not do. This chapter does those three things.

- **It cannot undo.** A statement running when the process died may have had dirty pages written to the data file (**steal**, chapter 6) while its `COMMIT` never reached the log. Chapter 20 threw its log records away, but the bytes it had written stayed. Recovery has to *revert* them.
- **It takes time proportional to the whole retained log.** A database that ran for a week has a week of log to replay. Recovery has to start from a recent **checkpoint**, and the log before it has to be deletable.
- **It cannot detect a torn page.** A page write is not atomic: a crash in the middle can leave half of the new page and half of the old. Recovery has to notice, and repair, with a **checksum** and a **full-page image**.

Recovery is where bugs hide longest: it runs rarely, and only after something has gone wrong. So the last piece makes things go wrong on purpose, at exact points: three **fault-injection flags** that kill the process after the *n*th log flush, after the *n*th page write, or in the middle of the *n*th page write. The harness uses them to crash your database hundreds of times, including in the middle of recovery itself.

## Goals

By the end of this chapter you will be able to:

- explain why recovery repeats history, including the history of statements that never committed, before it undoes anything;
- keep the page-LSN in the page itself, and use it to make redo skip the records a page already has;
- undo an unfinished statement with before-images, writing a **compensation log record** (CLR) for every step so that undo itself survives a crash;
- take a **checkpoint**, start recovery from it, and delete the log that came before it;
- detect a **torn page** with a checksum and repair it from a **full-page image** in the log;
- test recovery by injecting faults at exact points, and say why recovering twice must give the same result as recovering once.

## Concepts

### 1. What the file can look like after a crash

Chapter 20 listed what a crash can leave in the data file for one statement: nothing of it, all of it, or part of it. With a log, what matters is no longer how much of a statement reached the file but what the log says about it. Recovery faces three situations, and each is the subject of a section below.

| After the crash, the log has... | and the data file has... | so recovery must... |
|---|---|---|
| a statement's records and its `COMMIT` | some, all, or none of its pages | **redo**: apply what the file lacks |
| a statement's records, no `COMMIT` | some of its pages, written early by the pool | **undo**: revert what the file has |
| records of either kind | a page that is half old and half new | **repair** it before anything touches it |

The second row exists only because the pool *steals*. A pool that never wrote a dirty page before its statement committed (**no-steal**) would need no undo, at the price of a pool big enough for every statement. We keep steal, as chapter 20 decided, and pay with undo.

Notice what recovery does *not* have to do: decide which statements to keep. With one statement at a time, at most one is unfinished, the one running at the crash; everything before it is committed. The unfinished one must leave no trace. That is **statement atomicity**, the chapter's correctness claim: after any crash, at any instant, the database holds every acknowledged statement and, of the statement that was running, all of it or none. Chapter 24 widens "statement" to "transaction" without changing the machinery.

### 2. The page-LSN moves into the page

Chapter 20 kept each page's page-LSN in memory, rebuilt by recovery from the log it replayed. That worked because redo replayed everything and never asked whether a record had been applied before. A recovery that starts at a checkpoint and skips what the file already has needs the answer to survive the crash, and the only place it can is the page. So from this chapter on **every page starts with a 12-byte prefix** (Appendix C.3):

![Byte layout of the page prefix, for page n and for page 0](figures/ch21-page-prefix.svg)

*Figure 21.2. The page prefix. Page-LSN first, then the checksum, then the payload. On page 0 the file header comes first and the prefix follows it.*

- **Page-LSN** (8 bytes): the LSN of the last log record applied to this page. The buffer pool sets it whenever it logs a change to the frame; it travels to disk with the page; recovery sets it as it applies records. The invariant it carries is the whole basis of redo: *a page whose page-LSN is `L` contains the effect of every record that names it with an LSN at most `L`*. That holds because the WAL rule logs a change before it is made, and page writes copy whole pages.
- **Checksum** (4 bytes): the CRC-32 of the entire page, computed with these four bytes treated as zero. It is stamped when the page is written to the data file and verified when a page is read from it. A mismatch means the page is damaged: either torn by an interrupted write (section 7) or corrupted afterwards (bit rot, a bad sector). A page that is entirely zero, never written since the file grew, is valid by definition; it has no checksum to check.

The prefix costs 12 bytes of every page, so every layer above the pool has `P - 12` bytes to work with. The tidy arrangement, and the book's design, is to make the **buffer pool present a page as its payload**: its `read` and `write` take offsets from the end of the prefix, and the slotted pages, heap, B+tree and hash index never learn it exists. The earlier budgets already left room: chapter 4 allows 64 bytes of page overhead, chapter 8 leaves 32 bytes for a node header, and the prefix uses 12.

Two things need more care. The **disk manager** works with whole pages: since the checksum covers the page, it cannot change one byte on disk without rewriting the page and its checksum. Allocation, freeing, a write to page 0 and the raw `.page write` all become "read the page, change it, stamp it, write it". That read is the disk manager's own bookkeeping and is not counted in `disk_reads`: chapter 3's cost of one `disk_write` per `.page write` still holds. And **page 0** keeps its 20-byte header where it is (Appendix C.2 pins its bytes), so its prefix comes right after it, at bytes 20 to 31; the root pointers of chapters 5 to 11 stay where they were, from offset 32.

### 3. Redo repeats history, once

Recovery has three phases, named after the ARIES algorithm (Mohan et al., 1992) that every serious engine's recovery descends from: **analysis**, **redo**, **undo**.

![A log with a checkpoint, a committed statement and an unfinished one; the three recovery phases below it](figures/ch21-three-phases.svg)

*Figure 21.3. The three phases. Analysis reads the log to find where redo starts and which statement was unfinished; redo goes forward over the whole range; undo goes backward over the unfinished statement only.*

**Analysis** reads the retained log from its start (stopping at the first damaged record, as in chapter 20) and learns two things: the LSN where redo must begin (section 6: the last complete checkpoint), and which records belong to the unfinished statement (the page-changing records after the last `COMMIT` or `ABORT`). A real ARIES analysis also rebuilds the table of dirty pages and the table of active transactions; section 5 says what ByoDB can do without.

**Redo** goes forward from the starting LSN to the end of the log and, for each record that changes a page, makes the page contain it. The surprising rule is that redo applies *every* record, **including those of the unfinished statement**, and only afterwards does undo remove that statement. This is called **repeating history**. It looks wasteful, so why?

Because the alternative breaks. If redo skipped the unfinished statement's records, the data file might still contain *some* of that statement's changes (the pages the pool stole), and undo would revert changes that may not be there. Repeating history first brings every page to exactly its state at the instant of the crash, which undo can reason about one record at a time.

For each record, redo decides with the page-LSN:

![Flowchart: read the page; checksum bad leads to repair or stop; page-LSN at least the record's LSN leads to skip; otherwise apply](figures/ch21-redo-decision.svg)

*Figure 21.4. What redo does with one record that names page p. The page-LSN test is what makes redo idempotent.*

1. Read the page named by the record from the data file.
2. If its checksum fails, the page is torn. A full-page image (section 7), or a record that sets the whole payload (`ALLOC`, `FREE`, and the `CLR`s that revert them), rebuilds it; any other record cannot be applied to a page of unknown content, and recovery stops with an error.
3. If the page-LSN is at least the record's LSN, the page already has the change: **skip**.
4. Otherwise **apply** the record (write its after-bytes) and set the page-LSN to the record's LSN.

Why is that enough? Take a page and the records naming it, `r1 < r2 < ... < rk`. The file holds the page as of some `ri` (page writes are whole pages, so it is a prefix of the sequence). Redo skips `r1` to `ri` and applies the rest in order: exactly the page after `rk`, the same as replaying everything as chapter 20 did, but with one read per page and a write only for pages that were behind. And since the test is `page-LSN >= LSN`, a second run skips everything the first applied: redo is **idempotent**, and a crash during redo is repaired by running it again.

Records that set a page's content outright, an `ALLOC` (zeros) and a `FREE` (a pointer and zeros), and the compensation records that revert them (section 4), are self-contained: they need not trust the page they overwrite, so they are the one kind that redo can also apply to a torn page without an image. The header fields (page count, free-list head) that `ALLOC` and `FREE` carry are plain assignments, so redo makes them in order and ends with the last values.

### 4. Undo, compensation records, and a crash in the middle of undo

After redo, the data file is exactly what it was at the instant of the crash. If the last statement did not finish, undo reverts it. The tool is the **before-image** that chapter 20 asked you to log, and it needs a rule more careful than "write the old bytes back".

The unfinished statement is the sequence of page-changing records after the last `COMMIT` or `ABORT`. Undo walks it **backwards**, newest first, writing the inverse of each: a `PAGE` record's before-bytes go back at their offsets, an `ALLOC` is taken back (the page returns to the free list, or the file shrinks if the allocation had grown it), a `FREE` is taken back (the page gets its old contents and leaves the free list). Reverse order matters: a record may depend on an earlier one (an `ALLOC` of page 12, then changes to page 12).

A `FREE` hides the chapter's subtlest bug. A statement can free a page and, later in the same statement, allocate it again (a long value moves; a chain is freed and rebuilt). The `ALLOC` zeroes the page. If the `FREE` had logged only the pointer it overwrote, undoing the two in reverse would restore a pointer onto a zeroed page and the old contents would be gone. So a `FREE` record carries **the page's whole payload as it was**: a page of log per page freed, and the reason the free is undoable whatever happened in between. (The old bytes come from the frame if the page is in the pool; they may be newer than the page on disk.)

Undo itself changes pages, and it can be interrupted. A crash during undo must not lose track of what was already reverted, and the next recovery must not revert a change twice: writing a before-image again is harmless when nothing else has touched the page, and wrong when something has (chapter 25's concurrent transactions will). The fix is to log the undo:

![Records 100 to 103 are the unfinished statement; CLRs 104 and 105 revert 103 and 102; a crash; restart resumes at 101](figures/ch21-undo-clr.svg)

*Figure 21.5. Undo logs a compensation record before each revert. After a crash, the last CLR's `undo_next` says where to resume.*

A **compensation log record** (CLR) is a log record that says "the change of record R has been reverted, and the next record to undo is `undo_next`". The rules:

- Before reverting a record, append a CLR that describes the revert as an ordinary redoable change (the bytes to write, or the header values to set), plus `undo_next`, the LSN of the record that comes before the one being undone (0 if there is none).
- Then change the page, with the CLR's LSN as page-LSN. The WAL rule holds: the CLR is logged first.
- **A CLR is never undone.** It is a redo-only record. Undo that meets a CLR does not revert it; it jumps to the CLR's `undo_next`, skipping the records that CLR (and the ones before it) already reverted.
- When the last record is reverted, append an **`ABORT`** record. It ends the statement exactly as `COMMIT` would, and flush.

Now trace a crash inside undo. Redo, at the next start, repeats history including CLRs 104 and 105, so the pages show the first two reverts. Analysis finds the unfinished statement: records 100 to 105, no end record. Undo starts from the end; the last record is CLR 105, so it jumps to 105's `undo_next`, 101, and carries on from there: CLR 106 reverts 101, CLR 107 reverts 100, `ABORT` 108. Nothing was reverted twice, and the statement that was undone half the time is undone entirely. Each crash during recovery costs a little repeated redo and no more.

The `ABORT` ends the statement, so the recovery after this one finds no unfinished statement: a recovery that finishes leaves a log in which *another* recovery would undo nothing and append nothing.

### 5. What ARIES has and ByoDB leaves out

Recovery as described is ARIES with things removed, because ByoDB runs one statement at a time. Each simplification comes back later.

| ARIES | ByoDB in this chapter | Comes back |
|---|---|---|
| Many concurrent transactions; analysis rebuilds the table of those active at the crash | One statement at a time: the unfinished one is the records after the last `COMMIT` or `ABORT` | Chapters 24, 25 |
| A `prevLSN` in every record links a transaction's records | The unfinished statement (chapter 24: transaction) is a contiguous run of LSNs, because only one runs at a time | Never needed by ByoDB (one writer in chapter 25; chapter 26 undoes logically from an in-memory list and a table scan); an optional extension |
| Analysis rebuilds the **dirty page table** so redo can skip pages unread; the checkpoint saves it and the active transactions | A checkpoint writes every dirty page; redo starts there and reads each page for its own page-LSN; `CKPT_END` holds only its `CKPT_BEGIN`'s LSN | Going further |
| Runtime rollback uses the same undo code | A statement that fails after changing a page is still committed, as in chapter 20 (chapter 15 arranged for errors to come before the first change) | Chapter 24 |

### 6. Checkpoints

Redo from the start of the log is correct and unbounded. A **checkpoint** bounds it: a point in the log such that every change before it is already in the data file, so recovery can begin there. The difficulty is making that true while the database keeps working.

The simple way is a **sharp checkpoint**: stop everything, write every dirty page, note the log position, resume. It is easy to get right and stalls the database for as long as the writes take. ARIES uses a **fuzzy checkpoint**: it writes no pages, only a `begin` record and an `end` record holding the dirty page table and the active transactions, and lets work continue; redo then starts at the oldest first-dirtied LSN in that table, which can lie well before the `begin`. PostgreSQL and ByoDB use a simpler fuzzy variant: it logs a `begin`, lets work continue, and promises that *every page that was dirty at the `begin` is written by the `end`*. Redo can then start at the `begin`, since only pages dirtied after it can be behind, and their changes are all later in the log. A crash in the middle leaves a `begin` with no `end`, and the previous checkpoint is still the one to use.

![Segments of the log; CKPT_BEGIN and CKPT_END; dirty frames written to the data file; the first change after the begin preceded by an image](figures/ch21-checkpoint.svg)

*Figure 21.6. A checkpoint. After CKPT_END, the segment holding only older records is deleted. The next change to each page is preceded by a full-page image (section 7).*

ByoDB's checkpoint is fuzzy in structure and degenerate in practice: it runs between commands, and nothing else happens meanwhile. The steps:

1. Append `CKPT_BEGIN`; flush the log. Remember its LSN.
2. Write every dirty frame of the buffer pool to the data file (the WAL rule applies to each), and make the file durable.
3. Append `CKPT_END`, which records the LSN of its `CKPT_BEGIN`; flush the log.
4. **Delete the log segments** whose records are all older than `CKPT_BEGIN`: a segment can go if the next one starts at or before that LSN. The newest segment stays.
5. From now on treat every page as untouched since the checkpoint: the first change to each will log a full-page image (section 7).

Recovery finds the last checkpoint by reading the log: the last `CKPT_END` points back to its `CKPT_BEGIN`, and that LSN is where redo starts. A `CKPT_BEGIN` without a `CKPT_END` is ignored. If there is no checkpoint at all, redo starts at the first record that is still retained, which, after a clean shutdown retired the log (chapter 20), is exactly the first record since the data file was last complete.

Deleting the old segments only *after* `CKPT_END` is durable makes a crash anywhere in the sequence safe: before it, the old checkpoint is still the last complete one and its log is all there; after it, the new one is. There is no instant at which neither works.

**When to checkpoint.** A checkpoint writes pages: the more often it runs, the more write traffic, and the less log recovery reads. Systems let the operator choose, by time or by volume of log. ByoDB has `.checkpoint`, and an **automatic** checkpoint: after a command has finished and its reply has been printed, if at least `--checkpoint-bytes N` bytes of log have been written since the last checkpoint began, take one. Never inside a command, where the checkpoint would have to record the running statement (Going further). A graceful shutdown is a checkpoint that also deletes everything, as in chapter 20.

### 7. Torn pages

The disk writes in units of a sector (512 bytes or 4 KiB), and a database page is often larger: 8 KiB for PostgreSQL, 16 KiB for InnoDB, 1 KiB to 64 KiB for ByoDB (4 KiB by default). An operating system may split one `write` into several, and a power cut or a crash can interrupt it between. A page that was half written is a **torn page**: some sectors new, some old.

![A torn page in the data file, and the log that repairs it](figures/ch21-torn-page.svg)

*Figure 21.7. A torn page and its repair. The checksum catches the tear; the full-page image in the log is a complete copy of the page as it was, and replaying the changes on top of it produces the new page.*

Redo of byte runs cannot be trusted on a torn page. If it is half old and half new, the page-LSN (in the first bytes) may describe a page that does not exist. Two defences cover it:

- **Detection by checksum.** A torn page fails its checksum, nearly always: the stored checksum is of the whole new page, and the page is not that. Recovery verifies a page before relying on anything in it.
- **Repair by full-page image.** A **full-page image** (FPI) is a log record holding a complete copy of a page, **taken before the page's first change after a checkpoint**. Whatever a later write does to the page, it can be rebuilt as *the image, plus every change record after it*: the image is the page as the checkpoint left it, and every change since is in the log. Only the *first* change needs an image, because the same one underlies all later changes in this cycle. When redo reads the page and it fails its checksum, the FPI restores it (setting its page-LSN to the FPI's LSN, so that every later record applies), and the ordinary rule takes over.

The cycle has one condition: no page may reach the data file without an image in the log since the last checkpoint. The first change logs the image; the WAL rule flushes it before the page can go out; so a page written during the cycle has its repair in the log. The same logic puts an image before the first change to page 0 (every header write rewrites it) and applies after a start, when every page was last written by an unknown earlier run. A freshly allocated page needs none: the `ALLOC` record rebuilds it from zeros.

The alternative is the **doublewrite buffer** (InnoDB): write every page twice, first to a scratch area, then to its place, so that one of them is always whole. It trades log volume for write volume; the Performance section compares them.

### 8. Crashing on purpose

Recovery cannot be tested by running a workload and hoping for a crash at an interesting moment. A `kill -9` lands between two statements nearly every time; the dangerous moments are inside one. The chapter's last tool is a set of flags that kill the process at an exact, countable point. They are **fault injection**:

![The life of a statement with the places each fault flag can fire](figures/ch21-fault-points.svg)

*Figure 21.8. Where the three flags stop a statement. A statement that dies before its commit flush is absent after recovery; after it, present.*

- `--crash-after-wal-flushes N`: die right after the *N*th log flush completes.
- `--crash-after-page-writes N`: die right after the *N*th write of a page image to the data file.
- `--torn-write-at N`: in the *N*th page write, write only the first half of the page, then die.

All three count from the moment the process starts, **and the count includes what recovery does at startup**. A test that starts a crashed database with `--crash-after-page-writes 3` kills it in the middle of its own recovery; the next start must still give the right database. That is the strongest test of redo's idempotence and undo's CLRs, and it is only possible if recovery's own writes can be killed. "Die" means what `kill -9` means: nothing flushed, nothing printed.

The harness cannot know your counts (they depend on how you write pages and flush the log), so its tests never say "crash at write 17"; they sweep *N* over a range and check that every outcome is legal. For the statement that was running a legal outcome is exactly one of two: absent, or entirely present, verified through the table and the secondary index.

## Performance

### 1. Recovery time

Recovery has three costs: reading the log, reading the data pages the log names, and writing them back.

- **Log read.** The retained log, sequentially: at most `S + C + s` bytes (`S` the 1 MiB segment, `C` the checkpoint interval, `s` the largest statement). Analysis scans all of it for the last checkpoint.
- **Page reads.** Redo reads each page named by a record from the starting LSN on, once: `D` distinct pages, at random. About 10 ms each on a spinning disk, 0.1 ms on an SSD: 10,000 pages is 100 seconds on the first and a second on the second. A page that already has all its records is read and skipped.
- **Page writes.** At most `D`: each page that was behind, once.

The number of *records* examined is at most the LSNs written since the checkpoint began, and the harness checks it: after a checkpoint, a few statements and a crash, `redo_records + redo_skipped` must not exceed the records written since `CKPT_BEGIN`. Applying a record copies a few tens of bytes; reading its page dominates, which is why real systems **prefetch** the pages a log will touch (PostgreSQL's `recovery_prefetch`).

### 2. The price of a checkpoint, and of not taking one

A checkpoint writes every dirty page. Most of these the pool would have written anyway at eviction. The extra cost is the hot pages: a page that stays in the pool and would never be evicted is now written once per checkpoint, so halving the interval doubles those writes.

```
retained log      <=  S + C + s     (S = 1 MiB segment, C = interval, s = one statement)
redo volume       <=  C + s         (redo starts at CKPT_BEGIN, not at the segment start)
checkpoint write  <=  min(dirty pages, pool size) pages per interval
```

| Interval `C` | Worst-case redo volume | Checkpoint writes (a pool of 10,000 4 KiB pages) | Full-page-image overhead |
|---|---|---|---|
| 4 MiB | 4 MiB: about a second | up to 40 MB per 4 MiB of log | large |
| 64 MiB | 64 MiB: ten seconds | up to 40 MB per 64 MiB | moderate |
| 1 GiB | 1 GiB: minutes | up to 40 MB per GiB | small |

The right interval is a business number: "back within 30 seconds of a crash" means `C` is about 30 seconds of replay. PostgreSQL checkpoints every five minutes or 1 GiB of log, spreading the writes over most of the interval. ByoDB's default is 64 MiB; the tests ask for 0.1 to 0.5 MiB to see several checkpoints in seconds. The harness checks the log bound directly: at most one segment (and a little) after `.checkpoint`, and at most `S + N` plus 100 KiB under `--checkpoint-bytes N`, while the same work without checkpoints exceeds it.

### 3. Full-page images and log bloat

An image costs `P` bytes, **per page, at its first change after each checkpoint**. For `d` distinct pages changed in an interval, that is `d x P` bytes on top of the records. Take 10,000 single-row updates of 100 bytes spread over 100,000 pages of 4 KiB, right after a checkpoint: the records are about 2.5 MB, the images 10,000 x 4,096 = 41 MB. The log is 17 times larger than it would be without images. The effect fades as hot pages get their image, and it is why PostgreSQL's log volume spikes after each checkpoint, and why *shortening* the interval **increases** log volume: more cycles, more images. Alternatives: the doublewrite buffer (no images in the log, twice the page writes), file systems or SSDs with atomic writes, and compressing the images.

The harness checks only that a page changed after a checkpoint has an image before its first change, that an image is at least a page long, that there is at most one per page per checkpoint, and that chapter 20's bound on the log of a single-row insert still holds.

### 4. Undo costs more than commit

A statement that commits costs its records and one flush. One that is undone costs those, a CLR for each, and the random page accesses to revert them. Undo is typically as expensive as the work and leaves a log about twice as long. A 100,000-row insert that dies halfway has 50,000 rows to undo, and the undo pass can outlast the redo pass. It is also why long transactions are discouraged (chapter 24).

### 5. Checksums are cheap

A CRC-32 runs once per page read from disk and once per page written. Software CRC-32 handles about 1 GB per second; the hardware instruction behind CRC-32C, which many systems prefer for that reason, does 10 GB per second or more. A 4 KiB page costs 4 microseconds or a few hundred nanoseconds, against 20 to 100 microseconds for an SSD read. ByoDB uses the plain CRC-32 that every standard library has.

### 6. What real systems do

- **PostgreSQL** is the closest relative: a fuzzy checkpoint with a *redo pointer* (our `CKPT_BEGIN`) kept in a control file, a **full-page image** at the first change after it (`full_page_writes`), a page-LSN in every page header and optional page checksums. It has no undo log (old row versions stay in the table, chapter 26), so transactions that did not commit are simply invisible after redo.
- **InnoDB** has a circular redo log and a separate **undo log**; its checkpoint flushes the oldest dirty pages and advances the log's tail; a **doublewrite buffer** repairs torn pages; recovery is redo, then rollback of uncommitted transactions from the undo log.
- **SQLite** in rollback-journal mode saves the *old* content of each page before overwriting it: undo only, no redo, and recovery is "if there is a journal, copy the old pages back". In WAL mode it appends new pages and a checkpoint copies them home.
- **ARIES** (IBM, 1992) is the model: repeating history, CLRs, fuzzy checkpoints, page-LSNs, steal/no-force. The names in this chapter are its names.

## Project

This section is normative: the harness tests exactly what is written here.

### P.1 What to build

1. **A page prefix** on every page: the page-LSN and a CRC-32 checksum (P.2).
2. **Five new record types** in the log, and enough information in the old ones to undo them (P.3).
3. **Checkpoints**: `.checkpoint`, an automatic one with `--checkpoint-bytes`, log truncation and full-page images (P.4).
4. **Recovery in three phases** at every start, and `.recovery stats` (P.5).
5. **Undo with compensation records** (P.6).
6. **Fault injection**: `--crash-after-wal-flushes`, `--crash-after-page-writes`, `--torn-write-at` (P.7).

Everything from chapters 1 to 20 keeps working, with the changes P.8 lists.

#### P.1.1 New flags

| Flag | Meaning |
|---|---|
| `--checkpoint-bytes N` | Take a checkpoint automatically once `N` bytes of log have been written since the last checkpoint began (P.4). `0` turns the automatic checkpoint off. Default: 67,108,864 (64 MiB). |
| `--crash-after-wal-flushes N` | Die after the `N`th log flush (P.7). `0` (default): off. |
| `--crash-after-page-writes N` | Die after the `N`th write of a page image to the data file (P.7). `0` (default): off. |
| `--torn-write-at N` | Make the `N`th page write a torn one (P.7). `0` (default): off. |

These flags take non-negative decimal integers; anything else (a negative number, a fraction, a word) is refused at start with a message on stderr and a non-zero exit, before any protocol output. The harness runs with `--fsync off` as in chapter 20.

### P.2 The page prefix

1. **Layout** (Appendix C.3, byte-exact). On every page other than page 0, bytes 0 to 7 are the **page-LSN** (unsigned 64-bit little endian) and bytes 8 to 11 the **checksum** (unsigned 32-bit little endian). On page 0 the same two fields are at bytes 20 to 27 and 28 to 31, after the 20-byte file header. The **checksum** is the CRC-32 (IEEE 802.3, as in zlib) of the whole page, computed with the four checksum bytes treated as zero.
2. **All-zero pages are valid.** A page whose every byte is zero has no checksum to verify. (A page a database has just allocated has the page-LSN of its `ALLOC` record in its prefix and zeros after it; it has a checksum like any written page.)
3. **When they are written.** The page-LSN is the LSN of the last `PAGE`, `ALLOC`, `FREE` or `CLR` record that changed the page. An `ALLOC` or `FREE` sets the page-LSN of the page it names only; page 0's page-LSN is advanced only by `PAGE` records (and `CLR`s) for page 0, although its header fields change. The checksum is computed when the page image is written to the data file. After a graceful shutdown, every page in the file is intact (zero, or with a correct checksum) and the harness verifies it by reading `db.byo` directly.
4. **Verification on read.** A page read from the data file into the buffer pool whose checksum fails is `ERR io` (the message should say a checksum failed); the page is not cached, the process keeps running. The raw `.page read` does not verify; it shows the bytes that are there.
5. **`.page read <id> <off> <len>`** addresses the whole page, physical offsets as in chapter 3, and returns the prefix as part of the page: the first 8 bytes are the page-LSN, and the checksum bytes are **consistent with the page as read**, even when the page is in a dirty frame whose checksum has not been computed yet. (A read of a cached page may have to compute it.)
6. **`.page write <id> <off> <hex>`** is refused with `ERR io` if the range includes any of bytes 0 to 11 of the page. Any other write works as in chapter 3 (one `disk_write`, no `disk_read`: the disk manager's own read of the page it rewrites, for the before-bytes and the checksum, is not counted), is logged as in chapter 20, and leaves the page with the record's LSN as page-LSN and a correct checksum.
7. **`.page lsn <id>`** answers `OK <page-LSN>`, read from the frame if the page is cached and from the page otherwise (without counting a `disk_read`). Since the value lives in the page, it **survives a graceful restart**: chapter 20 reported 0 for every page after the log was retired, and that is no longer so. Page 0 has a page-LSN as well.
8. **What the layers see.** From the layers above the buffer pool a page is its payload: `P - 12` bytes (page 0 is the exception: it keeps absolute offsets, since its header is fixed by Appendix C.2). Chapter 3's and chapter 4's byte budgets still hold, because they left room for the prefix (Appendix C.5, C.8).

### P.3 New log records and the information to undo

`.wal dump` (chapter 20, P.4) prints the type of each record. The set of types grows to nine; the first column of the dump is still the LSN, and the page column is a page id for the types that name one and `-` otherwise.

| Type | Page column | Written when |
|---|---|---|
| `PAGE`, `ALLOC`, `FREE`, `COMMIT` | as in chapter 20 | as in chapter 20 |
| `FPI` | the page | before the first change to a page since the last checkpoint began (or since the start), P.4.5 |
| `CLR` | the page it changed | undo reverted one record (P.6) |
| `ABORT` | `-` | undo of a statement is finished (P.6) |
| `CKPT_BEGIN` | `-` | a checkpoint starts (P.4) |
| `CKPT_END` | `-` | a checkpoint is complete (P.4) |

Requirements on the records, all needed for undo:

1. **Every `PAGE` record carries the before-bytes of every run** (chapter 20 allowed leaving them out for a raw `.page write`; no more). Record the bytes the page had *in the pool*, not the possibly older bytes on disk.
2. **An `ALLOC` record** says enough to take the allocation back: whether the page came from the free list or extended the file and, if from the list, the pointer it held.
3. **A `FREE` record** carries the page's **payload before the free** (P - 12 bytes), from the frame if the page is cached. In redo its effect is to make the payload the 4-byte next-free pointer followed by zeros.
4. **An `FPI` record** carries the whole page (P bytes) **as it was before the change it precedes**, again from the frame if cached. Its size in `.wal dump` is therefore at least `P`.
5. **A `CLR` record** carries what is needed to redo the revert (bytes or header values) and its `undo_next` (P.6). **`CKPT_END`** carries the LSN of its `CKPT_BEGIN`.

Appendix C.11 gives the recommended layouts. Redo of every type must be repeatable (idempotent) and safe on a page that already has the change (P.5).

### P.4 Checkpoints

1. **`.checkpoint`** takes a checkpoint now and answers a bare `OK` when it is complete. Extra arguments are `ERR syntax`. The steps (Concept 6): append `CKPT_BEGIN` and flush the log; write every dirty frame (each with the WAL rule) and make the data file durable; append `CKPT_END` and flush; delete the segments that hold only older records. The page writes count as `dirty_writes` and `disk_writes`, as for `.pool flush`; afterwards no frame is dirty (`.pool flush` answers `OK 0`).
2. **The last two records** of the log after `.checkpoint` are `CKPT_BEGIN` then `CKPT_END`, both flushed (`flushed_lsn = lsn`).
3. **Truncation.** The deletion rule: let `B` be the LSN of the `CKPT_BEGIN` just logged. Delete every segment file whose *successor* starts at an LSN at most `B`; the newest segment is never deleted. `.wal stats` then counts only what is retained (`records`, `bytes`), as before, and `lsn` keeps counting. After a checkpoint the files in `wal/` add up to at most one segment plus the records since.
4. **Automatic checkpoints.** When a command has finished and its reply has been printed (and, with group commit, released), if the log bytes appended since the last `CKPT_BEGIN` (or since the start of the retained log, if there is none) have reached `--checkpoint-bytes`, take a checkpoint as `.checkpoint` does. Never during a command. The retained log of a long run then stays below `S + N` plus one statement (`S` = 1 MiB segment, `N` = the flag).
5. **Full-page images.** After `CKPT_BEGIN` is logged, and after a start, **the first change to a page** is preceded by an `FPI` record of that page, logged before the change's own record. Later changes to the same page in the same cycle log none; the next `CKPT_BEGIN` starts the cycle over. The changes meant are those that rewrite part of an existing page: `PAGE` records (from the pool or the disk manager), and the header of page 0, which `ALLOC` and `FREE` change. A `FREE` carries the old payload itself and an `ALLOC` rebuilds its page from zeros, so neither needs an image of that page. The harness checks that a page it sees changed after a checkpoint shows an `FPI` with its id before its first `PAGE`.
6. **Graceful shutdown** (`.exit`, end of input) flushes the log, writes every dirty frame and retires the log as chapter 20 says, and still keeps the LSN numbering: the next start continues at `lsn + 1` **even if `wal/` is deleted in between** (chapter 20's harness does that). The book's design keeps the last LSN in page 0 (suggested: 8 bytes at offset 64) for that case, written to page 0 at graceful shutdown after the dirty frames and the log are flushed; that write is not logged. This matters for correctness, not only for the harness: page-LSNs are stored in the pages, and a log that restarted its numbering below them would have its records skipped by redo.

### P.5 Recovery at start

Before the first request, with the log in `DATA_DIR/wal/` and the file `db.byo`, in this order:

1. **Analysis.** Read the records in order and stop at the first damaged one (chapter 20, P.9: cut garbage, as before, and remove it from the files). Find the last `CKPT_END` that is in the log: `start_lsn` is the LSN of its `CKPT_BEGIN`. With no `CKPT_END`, `start_lsn` is the LSN of the first record retained; with no records, 0. The **unfinished statement** is the `PAGE`, `ALLOC`, `FREE`, `FPI` and `CLR` records after the last `COMMIT` or `ABORT`; it may be empty.
2. **Redo.** For every record from `start_lsn` to the end of the log (the unfinished statement's included): read the page it names (a page at or beyond the end of the file is read as all zeros with page-LSN 0; the file is extended as records are applied, and its final size is set in step 4) and apply the rule of Figure 21.4: a page whose checksum fails is repaired by an `FPI` record for it (and counted as torn); an `FPI` for a page whose checksum is valid is never applied and counts as skipped; a page whose page-LSN is at least the record's LSN keeps its bytes (the record is skipped); otherwise apply the record and set the page-LSN. `ALLOC`, `FREE` and `CLR` records that set a page's payload outright apply on a torn page too. The header's page count and free-list head are set from `ALLOC`, `FREE` and `CLR` records in order. A page that fails its checksum and has no image to repair it stops the start with a message on stderr and a non-zero exit.
3. **Undo.** If the unfinished statement has any page-changing record other than `FPI`, undo it (P.6).
4. **Finish.** Write the repaired pages to the data file (logging rule: the log is flushed through a page's page-LSN first), set the page count and the free-list head in the header, make the file exactly `page count x page size` bytes, make it durable. Recovery **does not take a checkpoint** and appends nothing but what undo needs: after a crash between commands, `lsn`, `records` and `bytes` of `.wal stats` are what they were before the crash (the chapter 20 test); `flushes` starts at 0.

None of recovery's reads and writes is counted in `disk_reads`, `disk_writes` or any `.stats` counter (chapter 20, P.7). They count toward the fault flags (P.7).

**`.recovery stats`** describes the recovery that ran when this process started, in five row lines then a plain `OK`:

```
| redo_records=<n>    records that redo applied
| redo_skipped=<n>    records that redo found already in the page (page-LSN at least the record's LSN)
| undo_records=<n>    records that undo reverted (one CLR each)
| start_lsn=<n>       where redo began (P.5.1); 0 if there was no log
| torn_pages=<n>      pages whose checksum failed during recovery
```

A start after a graceful shutdown shows all zeros. The harness checks: after `.pool flush` and a crash, `redo_records` is 0 and `redo_skipped` positive; after a crash with nothing written, `redo_records` is positive; `redo_records + redo_skipped` is at most the records written since the last `CKPT_BEGIN`, and `start_lsn` equals its LSN; `torn_pages` is at least 1 when a torn write left a page with a bad checksum, and 0 when no page is bad. `.recovery` with any other arguments is `ERR syntax`.

### P.6 Undo and compensation records

1. Undo walks the unfinished statement **newest record first**. For each `PAGE`, `ALLOC` or `FREE` record: append a `CLR` (with `undo_next` = the LSN of the record before it in the statement, 0 for the first), then change the page or the header to revert the record. `FPI` records are skipped (they change nothing). Reverting an `ALLOC` takes the page back (to the free list, or off the end of the file: the page count goes back); reverting a `FREE` gives the page its old payload and the free list its old head; reverting a `PAGE` writes its before-bytes.
2. **A `CLR` is never undone.** If the last record of the unfinished statement is a `CLR`, undo resumes from its `undo_next` and does not revert anything twice. Undo of a statement already partly reverted by an earlier, interrupted recovery therefore writes only the remaining CLRs.
3. When the last record is reverted, append `ABORT`, and flush the log. `.wal dump` then shows, after the last `COMMIT`: the statement's records (and perhaps its `FPI`s), one `CLR` for every record undone, and a final `ABORT`.
4. `undo_records` in `.recovery stats` is the number of `CLR`s this recovery wrote.
5. **Statement atomicity.** After recovery from any crash, the table and its indexes hold the acknowledged statements and, of the unfinished one, either all or nothing. The page count is what it was before the statement (an `ALLOC` that extended the file is taken back).
6. **Recovery is idempotent.** A recovery that finishes leaves no unfinished statement: a second crash and start finds `undo_records = 0`, appends nothing (same `lsn`), and gives the same tables. A recovery that is itself killed, at any point, leaves a state from which the next recovery gives the same final result.

### P.7 Fault injection

The three flags count events **from process start**, including recovery:

- A **log flush** is the event counted by `flushes` of `.wal stats` (chapter 20): an operation that writes buffered log records to the log file.
- A **page write** is a write of one whole page image to `db.byo`: the buffer pool writing a frame back (eviction, `.pool flush`, `.pool clear`, a checkpoint, shutdown), the zero image of an allocation, the rewrite of page 0 that follows a change of the header or a root pointer, a free, a raw `.page write`, and each page written by recovery. Counting reads or log writes is not part of it.

`--crash-after-wal-flushes N` kills the process immediately after the `N`th flush has completed. `--crash-after-page-writes N` kills it immediately after the `N`th page write has completed. `--torn-write-at N` performs the `N`th page write incompletely, writing **only the first half of the page's bytes** to the file, and kills the process immediately. With several flags the first to fire wins. "Kills" means as by `SIGKILL`: nothing is flushed or closed and nothing more is printed (the harness sees a closed pipe and an exit status that is not 0). A count that is never reached changes nothing; `0` means off.

Consequences the harness relies on, none of which depends on your counts: a statement that changes data flushes the log at least once; a database with a 4-frame pool writes pages all the time; dying after the flush that carries a statement's `COMMIT` leaves that statement present after recovery, and dying after any earlier flush leaves it absent.

### P.8 What changes in earlier chapters

1. **Chapter 3.** `.page read` and `.page write` still address whole pages by physical offset, but bytes 0 to 11 belong to the prefix: writing them is `ERR io`, reading them returns the prefix. A newly allocated page is zeros except its prefix. The harness's chapter 3 and 4 tests write at offset 12 or above and read from there.
2. **Chapter 20.** `.page lsn` survives a restart (P.2.7). Recovery no longer *drops* the records after the last `COMMIT`; it undoes them, so the log can end in `ABORT`. The numbering floor (P.4.6) keeps `lsn` going even without `wal/`. `.wal dump` shows new type names, and records are larger by the before-bytes, `FREE` payloads and images; chapter 20's bounds (at most 1,024 bytes of log and 1.25 flushes per insert, on average) still hold for the harness's workload.
3. **Failed statements** that changed pages are committed, as in chapter 20 (P.3.2); chapter 24 changes that: such a statement is reverted at run time and ends with `ABORT`.

### P.9 Example session

Run with `--page-size 1024 --pool-size 8`. The numbers depend on your layout; the shape does not.

```
> CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)
OK
> INSERT INTO t VALUES (1, 'ann')
OK 1
> INSERT INTO t VALUES (2, 'bob')
OK 1
> .checkpoint
OK
> .wal dump 3
| 34|COMMIT|-|17
| 35|CKPT_BEGIN|-|17
| 36|CKPT_END|-|25
OK 3 rows
> INSERT INTO t VALUES (3, 'cy')
OK 1
> .wal dump 7
| 37|FPI|9|1045
| 38|PAGE|9|109
| 39|FPI|1|1045
| 40|PAGE|1|37
| 41|FPI|6|1045
| 42|PAGE|6|189
| 43|COMMIT|-|17
OK 7 rows
```

Reading it: the checkpoint is records 35 and 36. The next insert changes three pages for the first time since then, so each is preceded by an `FPI` of 1,045 bytes (1,024 for the page, 21 for the record's frame and header). Now a crash in the middle of a 60-row insert, with a 3-frame pool and `--crash-after-page-writes 6`:

```
@flags --page-size 1024 --pool-size 3 --crash-after-page-writes 6
> INSERT INTO t VALUES (10, 'name 10 xxxx...'), ... (69, 'name 69 xxxx...')
(the process dies; no reply)
@restart without the flag
> .recovery stats
| redo_records=68
| redo_skipped=38
| undo_records=102
| start_lsn=44
| torn_pages=0
OK
> SELECT count(*) FROM t
| 3
OK 1 rows
> .wal dump 6
| 247|CLR|1|45
| 248|CLR|9|141
| 249|CLR|6|77
| 250|CLR|1|45
| 251|CLR|9|137
| 252|ABORT|-|17
OK 6 rows
```

The statement is entirely absent: 3 rows, as before. Recovery redid 68 records and skipped 38 (pages the pool had already written), undid the statement's 102 records with one CLR each, and finished with `ABORT`.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 21
```

Use `--through 21` to include chapters 1 to 20. The tests are in `harness/chapters/ch21/`: two `.dbt` scripts and five Python files with 22 tests, plus a helper, `dbtest/recmodel.py`. The randomized tests are seeded (`--seed N` replays a run). The same model as chapter 20 (a table with a primary key and a secondary index, random inserts, updates and deletes) checks every recovered state through the table *and* the index, and it accepts exactly two outcomes for a statement that was running when the process died: before it, or after it.

| Test | What it checks |
|---|---|
| `recovery_syntax` | A script: `.recovery stats` on a fresh database (five keys, in order, all 0); wrong arguments to `.checkpoint` and `.recovery`. |
| `checkpoint_script` | A script: DML, checkpoints, crashes and a restart; the table and index are the same every time. |
| `test_prefix` (4 tests) | Reads `db.byo` directly at two page sizes: every page's checksum is the CRC-32 of the page, page-LSNs are on the pages and agree with `.page lsn` after a restart; `.page read` shows a consistent prefix; `.page write` into bytes 0 to 11 is `ERR io`; a bit flipped in every used page makes reads `ERR io` and nothing worse. |
| `test_faults` (7 tests) | The flags are accepted and inert when out of reach, and a negative, fractional or non-numeric value is refused at start; `--crash-after-wal-flushes N` and `--crash-after-page-writes N` kill the process and recovery gives acknowledged statements plus at most the running one; a 260-row insert killed after each of its log flushes is absent for all but the last (present for it), the page count is back, undo wrote one `CLR` per record then an `ABORT`, a second recovery does nothing; the same statement killed at sampled page writes (stolen pages undone); 40 runs with `--torn-write-at`: bad checksums are counted in `torn_pages`, repaired, and every page is intact after shutdown. |
| `test_recovery` (4 tests) | After `.pool flush` and a crash redo applies nothing and skips records; without it, it applies; a clean start shows zeros; undo's `CLR`s and `ABORT` match `undo_records`; six crashed directories are recovered again and again with the fault killing recovery itself at growing counts, and end where an uninterrupted recovery ends. |
| `test_loops` (1 test) | 270 seeded crash loops over six configurations (page size, pool, policy, group commit, automatic checkpoints): a random fault, random statements until death, restart, comparison with the model; deaths in recovery and in checkpoints too. |
| `test_checkpoint` (6 tests) | `.checkpoint` writes the dirty pages and ends the log with `CKPT_BEGIN`, `CKPT_END`; `start_lsn` is the last `CKPT_BEGIN` and redo examines only later records; an unfinished checkpoint is ignored; four 1.6 MiB cycles leave at most one segment; `--checkpoint-bytes` keeps the log under `segment + N + 100 KiB` where `0` does not; every page changed after a checkpoint (and not newly allocated) has an `FPI` before its first `PAGE`, one per page, at least a page long. |

If a test fails:

- **`--verbose` and `.wal dump`.** Look at the end of `.wal dump 40` after the crash and again after recovery. A statement with no `COMMIT` and no `CLR`s means undo did not run; `CLR`s but no `ABORT` means recovery stopped halfway or forgot its end record.
- **A row of the interrupted statement is present, or an index entry without its row.** Undo skipped a record type (`ALLOC`, `FREE`, a header change) or restored the bytes on disk instead of the bytes in the pool. A freed page that comes back zeroed means the `FREE` record held only the pointer (Concept 4).
- **Data lost after a crash at a page write.** Compare page-LSN with the record's LSN the right way round (`>=` means skip), and make undo set page-LSN as redo does.
- **`ERR io` after a torn-write test.** A page failed its checksum and was never repaired: is an image logged before the first change since the checkpoint *and since the start*, for every page, and flushed before the page can be written?
- **The second recovery differs from the first.** A `CLR` was undone like an ordinary record, `ABORT` is missing, or recovery appended records when it found nothing to do.
- **A test that kills during recovery never finishes.** Each attempt must write the pages it fixed, so the next has less to do.
- **`--seed N`** replays a random run; **`--keep-data`** keeps the data directory, including `wal/`.

## Going further

These are optional and untested.

- **A dirty page table.** Make analysis build it (page to first LSN that dirtied it) and `CKPT_END` save it, so that redo can skip a record without reading the page. Count the reads saved.
- **A truly fuzzy checkpoint.** Let statements run while the checkpoint writes. What must `CKPT_END` carry once a statement can be active during it?
- **Prefetching redo.** Scan the log once for the pages redo will touch, read them in parallel, apply as they arrive.
- **A doublewrite buffer.** Replace full-page images by writing every page to a scratch file first, and compare log and write volume after a checkpoint.
- **Slot-level undo.** Log "insert this record in slot 4" and its inverse instead of before-bytes: logical undo, as in real engines, and the reason undo cannot stay page-physical once a B+tree split can fall between a change and its undo.
- **Reading.** Mohan et al., *ARIES: A Transaction Recovery Method Supporting Fine-Granularity Locking and Partial Rollbacks Using Write-Ahead Logging* (1992), the sections on restart processing and checkpoints; Gray and Reuter, *Transaction Processing: Concepts and Techniques* (1993), the chapters on logging and recovery; the PostgreSQL documentation on WAL internals and `src/backend/access/transam/xlog.c` (`StartupXLOG`, `CreateCheckPoint`); the InnoDB documentation on the doublewrite buffer; Pillai et al., *All File Systems Are Not Created Equal* (OSDI 2014).
