# Chapter 24. Transactions and Atomicity

## Where we are

![The ByoDB architecture with the transaction manager highlighted](figures/ch24-architecture.svg)

*Figure 24.1. The ByoDB architecture. This chapter builds the transaction manager. It sits beside the access methods and uses everything below them: the buffer pool, the log and recovery.*

Until now the unit of work has been one request line. A statement either happened or it did not, and the log of chapters 20 and 21 made that true across crashes: a command's `COMMIT` record reaches the disk before the reply, and a command that was running when the process died is undone at the next start. That is a strong guarantee, but a small one. A real application does not think in statements. Moving money between two accounts is two `UPDATE`s, and if the process dies between them, or the second one fails a constraint, the database must not keep the first.

This chapter widens the unit. `BEGIN` opens a **transaction**, any number of statements run inside it, and `COMMIT` or `ROLLBACK` ends it: all of it happens, or none of it does. Nothing underneath has to be rebuilt, because chapter 21 already wrote the hard part. What is new is the **bookkeeping** (which records belong together), a second use of the undo code (a `ROLLBACK` while the database keeps running, not only after a crash), and one discipline: **a statement that fails halfway must undo itself**, so that it never leaves a half-done change inside a transaction that carries on.

Three questions get a section each: **what is a unit of atomicity and what a unit of failure** (the transaction, and inside it the statement); **what a rollback must revert besides pages** (what the engine keeps in memory about them); and **what a transaction changes for checkpoints, replicas, `--sync-commit` and shutdown**, each of which had a rule that assumed "a command" was "a transaction".

## Goals

By the end of this chapter you will be able to:

- explain atomicity and durability as properties of the log (a `COMMIT` record, a flush, undo), and say where consistency and isolation come from instead;
- implement `BEGIN`, `COMMIT` and `ROLLBACK` over chapter 20's log, with a transaction id, a lazily written `BEGIN` record and the commit rule;
- undo a failed statement **inside** a transaction without ending it, using the LSN where the statement started;
- implement runtime rollback with compensation records, sharing the undo logic with recovery, including the undo of allocations, frees, catalog changes and index entries;
- say what else a rollback must repair (derived in-memory state) and how a crash in the middle of a transaction, or in the middle of its rollback, is repaired;
- predict the cost of commit, of rollback and of a long transaction in log flushes, log bytes, retained log and page accesses.

## Concepts

### 1. What a transaction promises

A **transaction** is a sequence of statements that the database treats as one unit. The classic summary is **ACID**, and it helps to say where each letter lives in this book.

| Letter | Promise | Where ByoDB provides it |
|---|---|---|
| **A**tomicity | All of the transaction's changes happen, or none | This chapter: undo, rollback, recovery |
| **C**onsistency | Every committed state satisfies the declared constraints | Chapters 10 and 15: unique, primary key and `NOT NULL` are checked by each statement; a transaction cannot commit a state the statements would have refused |
| **I**solation | Concurrent transactions do not see each other's half-done work | Chapters 25 and 26. There is one connection until then, so there is nothing to isolate from |
| **D**urability | After `COMMIT` answers `OK`, the changes survive a crash | Chapter 20: the commit rule |

Two of the four are already in place, and this chapter makes them apply to more than one statement. "C" is a property of every statement, so a sequence of valid statements cannot reach an invalid state, and "I" is vacuous with one user. Chapter 25 spends most of its length on the "I", and its design depends on choices made here (section 10).

One more word is needed before the mechanism. A transaction in this book has an **outcome**: **committed** (its `COMMIT` record is durable) or **aborted** (all of its changes have been reverted, and an `ABORT` record says so). There is no third outcome. A transaction that is neither is **active**, and an active transaction at a crash is aborted by recovery.

### 2. The unit of commit

In chapter 20 every command was its own transaction ("autocommit"): the command appended its `PAGE` records, appended `COMMIT`, flushed the log, and only then printed `OK`. That costs one flush per command. It still does: a request line sent while no transaction is open behaves exactly as before.

`BEGIN` changes the unit. From its `OK` until the `OK` of `COMMIT` or `ROLLBACK`, commands still run and log as before, but **nothing is committed between them**: the commands append page records and answer at once, with no `COMMIT` and no commit flush on their path (Performance, section 1, lists the flushes that remain). The one `COMMIT` at the end covers all of them.

![Three autocommit statements, each with its own COMMIT and flush; the same statements in one transaction with one COMMIT and one flush](figures/ch24-unit-of-commit.svg)

*Figure 24.2. The unit of commit. Top: three autocommit statements cost three flushes. Bottom: the same three in one transaction cost one flush, at the end. The replies of the first two statements do not wait for the disk.*

What a client gains is **atomicity across statements** and a much lower **commit cost per statement**. What it gives up is that an `OK` from an `INSERT` inside a transaction is no longer a promise about the disk: it says the statement ran and its effect is visible to the transaction, nothing more. Only the `OK` of `COMMIT` is the promise. That is the whole of the durability story, and it is the commit rule of chapter 20 applied to the end of the transaction instead of the end of the statement.

A command line that is not SQL still runs in the open transaction if it changes pages. The meta-commands of chapters 3 to 11 (`.insert`, `.btree insert`, `.page alloc`...) and the SQL statements all log through the same buffer pool, so one rule covers them: **while a transaction is open, every page change belongs to it.** There is no list of "transactional commands" to keep.

### 3. A transaction in the log

The log already says what a transaction needs to be recognised: the page-changing records between two end records (`COMMIT` or `ABORT`) belong to one unit. Chapter 21 used exactly that ("the unfinished statement is the records after the last end record") to find what to undo. A transaction is that unit, made longer, and recovery's analysis needs no change.

What is new is a way to **name** it, for the benefit of the reader of the log and of chapters 25 and 26, and a way to find its records without reading the whole log.

**The `BEGIN` record.** The first time a transaction changes a page, the log gets a `BEGIN` record just before the change (before the full-page image, if one is due). It names the page `-`, like `COMMIT`, and carries the **transaction id**. A transaction that changes nothing, a `BEGIN` followed by `SELECT`s and a `COMMIT`, writes no record at all and costs no flush. Writing `BEGIN` **lazily** is a small choice with a visible effect: read-only transactions are free, and the log of a database with a thousand `BEGIN; SELECT; COMMIT` has no trace of them.

**The transaction id.** An integer that is larger than every earlier one and never reused. A counter that starts at 1 would be reused after a restart, which is wrong once ids appear in the log of a database that lives across restarts. The simplest source that survives restarts is the log itself: let the id be at least the next LSN, so a restart (which keeps LSNs going, chapter 21) never goes back. Nothing here uses the id except `.txn status`; chapters 25 and 26 attach locks and row versions to it.

**The transaction table.** A real engine keeps one entry per active transaction: id, state, the LSN of its first and last record, and the **undo list** (the records it must revert if it aborts). With one transaction at a time the table is a few variables: `active`, `id`, and the list of its log records so far. Reading the log backwards from its tail visits exactly the transaction's records, because nothing else writes to the log while it is open, so the undo list can live in memory or be read back from the log files. A real system adds to every record the LSN of the transaction's **previous** record (`prevLSN`), so that the chain can be followed in a log where many transactions interleave. ByoDB does not need it: chapter 25 keeps one writing transaction at a time, so the log of an open transaction stays contiguous, and chapter 26, where writers interleave, undoes from an in-memory list instead.

![States of a transaction: no transaction, active, committing, aborting, committed, aborted](figures/ch24-txn-states.svg)

*Figure 24.3. The life of a transaction. A failed statement leaves it active. `COMMIT` and `ROLLBACK` each end it through a state that a crash can interrupt.*

Figure 24.3 shows the states that matter. Note the two that exist only briefly. **Committing** is the interval between appending `COMMIT` and its flush completing: a crash before the flush means the transaction was never committed (recovery aborts it), a crash after means it was. **Aborting** is the interval during which rollback writes compensation records: a crash there leaves a transaction that recovery will finish aborting, which is why every revert is logged before it is made (section 5).

### 4. Two levels of failure

A statement can fail. Chapter 15 arranged for most failures to come before the first page is touched (**check everything, then change anything**), and a refused statement then costs nothing: no record, no undo. That arrangement still holds, and it remains the common path. But "most" is not "all". The disk can fill; a page can fail its checksum; the buffer pool can find every frame pinned in the middle of a B+tree split. Such a failure comes in the middle of chapter 15's third phase (find the rows, check, then change the pages), with some pages already changed. Before this chapter, ByoDB committed a statement like that (chapter 20 P.3.2: the changes were in the pool and would reach the file whatever the log said, so the log had to say so). With transactions that choice is no longer available, and it was never a good one.

The policy is a **hierarchy of failure units**:

| What failed | What is undone | What happens to the transaction |
|---|---|---|
| The request does not parse; a name or type is wrong; a check fails before any page changed | Nothing: nothing changed | Unaffected |
| A command fails after it changed pages (I/O error, no free frame, ...) | **That command's changes only** | Still open; earlier statements intact |
| `ROLLBACK`, or the process exits or dies with the transaction open | **All** of the transaction | Over |
| (chapter 25) a deadlock victim | All of the transaction | Over |

The second row needs a mechanism: **partial rollback**. The mechanism is the same as full rollback, run from the tail of the transaction back to a stopping point instead of to its beginning. The stopping point is the LSN of the last record before the statement started, which the transaction manager reads off the log's end when the command begins. (SQL calls such a stopping point a **savepoint**, and exposing it to the client as `SAVEPOINT` and `ROLLBACK TO` is a small step: Going further.)

![Statement 2 fails after three records; three CLRs revert them; the transaction goes on with statement 3](figures/ch24-statement-undo.svg)

*Figure 24.4. A failed statement inside a transaction. The records 103 to 105 of statement 2 are reverted by compensation records 106 to 108; the last one's `undo_next` is 102, the last record of statement 1. The transaction carries on, and statement 3 appends 109.*

The undone statement leaves its records and their compensation records in the log. That is not waste, it is correctness: the log is a history, and the page changes happened, and so did their reverts. A crash after figure 24.4 and before `COMMIT` is recovered exactly like any other: redo repeats 100 to 109, then undo starts at the tail (109), reverts it, reaches CLR 108, follows its `undo_next` to 102, and goes on from there. Records 103 to 108 are never reverted twice. This is why compensation records carry `undo_next`: it lets undo **skip what an earlier undo already did**, and chapter 21 introduced it for the crash-in-undo case. A statement-level undo that does not use it would need a second mechanism for the same job.

In autocommit mode, with no transaction open, a command that fails after logging is its own transaction: its changes are reverted, and its record run ends with `ABORT` where a successful one ends with `COMMIT`. The command's reply is `ERR`, and the log shows that it was aborted.

### 5. Rollback at run time

The code that does it is a loop over the transaction's records, newest first:

```
rollback_to(stop_lsn):                  # stop_lsn = 0 reverts everything
    i = last record of the transaction
    while i exists and lsn(i) > stop_lsn:
        if i is a CLR:
            i = record named by i.undo_next        # skip what is already reverted
            continue                               # (stop if that is <= stop_lsn)
        if i is PAGE, ALLOC or FREE:
            previous = record before i
            append CLR(i.page, undo_next = lsn(previous), the revert as a redoable change)
            make the revert on the page, set page-LSN = lsn(CLR)
        i = previous record                        # BEGIN and FPI revert nothing
```

Nothing in it is new. It is chapter 21's undo, the same loop, the same CLRs. What differs is **who calls it and what it works through**. Recovery calls it at start, on the data file, before the buffer pool exists; rollback calls it at run time, through the buffer pool. Both write the same compensation records, so recovery's redo can replay a rollback that was interrupted, and its undo can finish one.

The revert of each record type is the inverse of what the record did (figure 24.5):

![A transaction's records and the compensation records that revert them in reverse order; a table of the inverse of PAGE, ALLOC and FREE](figures/ch24-rollback.svg)

*Figure 24.5. ROLLBACK walks backwards. Each page-changing record gets one CLR, newest first, and an `ABORT` ends the transaction. The table gives the inverse of each record type.*

- **`PAGE`**: write the **before-bytes** back at the offsets the record names. That needs the before-bytes in the record, which is why chapter 20 asked for them. The page-LSN becomes the CLR's LSN.
- **`ALLOC`**: if the allocation grew the file, **shrink it again** (page count one less); if it took a page from the free list, **put it back at the head**. In both cases the page's frame in the buffer pool is dropped without being written, because the page no longer means what the frame says.
- **`FREE`**: give the page back its old payload (the record kept it) and take it off the free list.

Reverse order is what makes these inverses valid: an `ALLOC` of page 12 may be followed by changes to page 12, and the changes must be reverted first. A file that grew when the transaction started must shrink by exactly the allocations that grew it, so the page count after a rollback is the page count at `BEGIN`, a number the harness checks.

Two details deserve a sentence each.

**The CLR is logged first.** As in recovery, a revert is written to the log before it is made on the page: the WAL rule applies to undo as to anything else. A crash after the CLR and before the page changes is repaired by redo, which applies the CLR.

**`ABORT` ends it, and is flushed.** After the last revert comes an `ABORT` record, and the reply waits for it to be on disk, as for a commit. Strictly a rolled-back transaction needs no flush: if the process died now, recovery would undo what was left of it and arrive at the same state. The flush is kept for a practical reason: `ABORT` is what tells a secondary (section 9) that the transaction is over, and a rollback whose end record sits in a buffer for an arbitrary time looks, from outside, like a transaction that is still open.

### 6. What else a rollback must repair

Every change the engine makes to the database is a change to pages, and pages are what the log records. So a rollback that reverts the pages reverts **everything**: the heap rows, the index entries in B+trees and hash buckets, the catalog's rows, even a `CREATE TABLE`, which is a handful of page changes plus an allocation. That is one of the best properties of physiological logging, and it is worth saying plainly: **a `ROLLBACK` of an `INSERT` into a table with three indexes reverts four structures, and no code in the rollback knows indexes exist**. A `DROP TABLE` inside a transaction can be rolled back with its rows, because the freed pages' payloads are in the log. In many systems DDL is not transactional (MySQL commits a transaction implicitly at a `CREATE TABLE`); here it is, at no extra cost, because it is made of the same records.

There is one trap, and the trap is that **the engine's memory is not pages**. The database caches what it has read: the catalog's table definitions, each heap's free-space map, the roots of B+trees, decoded index nodes, the statistics store. Each is a copy of something on a page. After a rollback the pages are right and the copies are not: a table that was created and rolled back still exists in the catalog cache; a free-space map still lists room on a page that the undo emptied or released; a B+tree root that moved in a split moves back on the page, and the cached pointer still names the new root.

![Pages restored by compensation records; the in-memory structures derived from them marked stale and rebuilt](figures/ch24-derived-state.svg)

*Figure 24.6. After an undo, the pages are the truth. Whatever the engine derived from pages is discarded and rebuilt from the restored pages.*

There are two ways to keep the copies right. **Maintain them by inverse** (when a row insert is rolled back, remove its entry from the free-space map by hand), which means every cache needs undo code of its own and every future cache needs more. Or **discard and rebuild** (after any undo, forget the copies and read them again from the pages), which costs a re-read and needs no knowledge of what changed. ByoDB rebuilds. It happens only after an undo that reverted something, so a transaction that commits pays nothing, and the cost of a rollback, already proportional to the work being undone, grows by the cost of reading the catalog: a handful of page reads that the buffer pool probably holds. PostgreSQL's relation cache and SQLite's schema do the same: **invalidate** on rollback, reload on next use.

The buffer pool itself needs no repair, because the undo goes through it. The one case that does is a page the undo hands back to the file: a frame holding a page whose allocation was undone, or whose free was undone, is dropped without being written (its bytes are about to be replaced).

### 7. Commit, again

A commit does what chapter 20 said, once for the whole transaction: append `COMMIT`, flush the log through it, then reply. The cost does not depend on the transaction's size: all the work was logged as it went, and the commit is a single sequential write that touches no data page. The pages are written later, when the pool evicts them or a checkpoint comes; that is the **no-force** half of chapter 20's policy, and it is what makes commit cheap.

Two corollaries.

**A read-only transaction commits for free.** If nothing was logged there is nothing to flush; `COMMIT` answers at once. A transaction that wrote still appends `COMMIT` and flushes it, even if the pool had already forced all its other records out: the commit record is the thing that has to be durable.

**Group commit still works.** With `--group-commit-us`, the reply to `COMMIT` is held until the window's flush, just as in chapter 20. Statements inside a transaction have no commit in their path, so they are not held for a flush they do not need.

Commit is cheap and abort is expensive, and the asymmetry shapes the engine: the log is written for the commit path, and undo is an afterthought that runs rarely. PostgreSQL goes further and makes abort **free** by never overwriting data in place (chapter 26 returns to it).

### 8. A crash in the middle of a transaction

Now put a crash in. A transaction is open, three statements have run, the pool has stolen two of its dirty pages (written them to the data file before they were committed), and the process is killed. At the next start:

1. **Analysis** reads the log and finds, after the last `COMMIT` or `ABORT`, a run of records with no end: the unfinished transaction. This is the same analysis as chapter 21's. The transaction can be one statement or a thousand.
2. **Redo** repeats history from the last checkpoint: every record, the unfinished transaction's included. Pages that the pool had stolen already have some of its changes (the page-LSN test skips those) and pages that it had not have none (redo applies them).
3. **Undo** walks the unfinished records backwards, reverting each with a CLR, skipping the ones that earlier compensation records already reverted (the statement that failed halfway, in figure 24.4), and ends with `ABORT`.

Nothing in that is new, and that is the claim of the chapter: **the machinery of chapter 21 already handled transactions; it just had only ever been shown one-statement ones.** The harness's crash loops check this by killing the process at random points in randomly shaped transactions and comparing what is left with a model that knows only what was acknowledged.

What recovery must not do is to decide which statements of the transaction to keep. It keeps none. A transaction with fifty acknowledged statements and no `COMMIT` is gone entirely, and the client that saw fifty `OK`s learns what that meant only from not having seen the `OK` of `COMMIT`.

The **graceful** exit path does the same with less drama: end of input or `.exit` with a transaction open **rolls it back**, flushes and exits with code 0. A database does not commit work that was never committed because its client went away.

### 9. The neighbors

A transaction that spans many commands is a new thing for the parts of the engine that had been written around "a command". Three of them need a rule (the fourth, exit, is in section 8).

**Checkpoints.** Chapter 21's checkpoint writes every dirty page, logs its end, and **deletes the log before its beginning**. If a transaction with records is open, some of those records would be deleted and with them the before-images that its rollback needs. ByoDB's rule is blunt and correct: **no checkpoint while a transaction that has changed something is open.** `.checkpoint` answers `ERR txn`; the automatic checkpoint (chapter 21) waits and runs after the transaction ends. A fuzzy checkpoint that records its active transactions and keeps their log (ARIES does exactly this) is Going further. The blunt rule has a cost, quantified in Performance, section 3: a long transaction pins the log.

**Replicas.** A secondary applies a batch of records when it has received the record that ends it (chapter 22), and that rule needs no change. A transaction is a longer batch: its `BEGIN`, its page records and its `COMMIT` arrive over many flushes (the pool forces some), and the secondary stores them as they come but applies **none** until `COMMIT` (or `ABORT`, for a rollback, whose compensation records cancel the rest) has arrived.

![The primary's log with two flushes; the secondary receives in two steps but applies only at COMMIT; a rolled-back transaction applied at ABORT](figures/ch24-replica-batches.svg)

*Figure 24.7. A secondary applies a transaction when it ends. Reads on a secondary see whole transactions only.*

So replicas never show uncommitted data, by the same mechanism that kept them from showing half a statement. Two interactions need attention. **Synchronous commit** (chapter 23) waits for a secondary to apply what a command logged; inside a transaction, no secondary can apply it until the end, so the wait **moves to `COMMIT`** (and `ROLLBACK`): the statements of the transaction are answered without waiting, and the end waits for the secondary to apply the whole transaction. And a **base snapshot** (chapter 22) is a copy of the data file, which, because the pool steals, can hold pages of an open transaction. A primary therefore does not serve a snapshot while a transaction with records is open: the secondary that asked waits until the end, which costs it a little time and spares it a copy that contains changes that may be rolled back.

**The secondary itself** accepts `BEGIN`, `COMMIT` and `ROLLBACK` and the transaction it opens can read: a transaction on a secondary is a read-only transaction by construction, and the writes in it are refused as ever (`ERR readonly`).

### 10. What this chapter does not do, and what it sets up

**No nesting, no savepoints.** `BEGIN` inside a transaction is an error, not a nested transaction. The statement start used by partial rollback is what a savepoint would name (see Going further).

**No isolation.** There is one connection. Chapter 25 adds sessions that can interleave, and with them the problem that this chapter's rollback does not solve: **physical undo is only exact if nobody else changed the page**. A `PAGE` record's before-bytes are the page's bytes at the time, and restoring them is right when no other transaction wrote to that page in between. With one transaction at a time that is true by construction, and ByoDB takes advantage of it. When two transactions can change different rows of one page, restoring the page's before-image would erase the other's committed change, and rollback must instead be **logical**: undo the row insert by deleting that row, undo the delete by putting the row back. Every system with row-level concurrency does this for exactly this reason, and chapter 25 returns to what that means for the log. This chapter's undo is correct because of an assumption that chapter 25 **keeps true by a rule** (one session at a time may hold uncommitted changes, the `writer` lock) rather than removes: dropping the rule needs logical undo, which chapter 26 adds where it needs several writers.


## Performance

### 1. The cost of commit

Every statement of a transaction pays the log append, which is memory work, and the transaction pays **one flush** for its `COMMIT`. The log is also flushed for two other reasons, which do not go away: the WAL rule (a frame is evicted, and its page-LSN is beyond `flushed_lsn`) and, in ByoDB, page allocation and release (chapter 3's allocation writes the file at once, so the log is forced first). That gives a bound that the harness uses:

```
flushes(transaction) <= 1 + direct file writes (ALLOC, FREE, raw .page write) + dirty write-backs during it
```

For a transaction of `N` row inserts the right-hand side grows with the **number of pages touched**, not with `N`: a 4 KiB page holds on the order of a hundred small rows, so the bound is about `N / 100` plus the pages of each index. The same `N` inserts in autocommit cost `N` flushes.

| 10,000 one-row inserts, 20-byte rows with a primary key, 4 KiB pages, 1 ms `fsync` | Flushes | Time spent waiting for the disk |
|---|---|---|
| 10,000 autocommit statements | 10,000 | about 10 s |
| One transaction (ByoDB: allocations force the log) | about 1 + 110 | about 0.11 s |
| One transaction, allocation writes deferred (Going further) | about 1 | about 0.001 s |

The first row is the reason every bulk loader wraps its work in a transaction. The third is why real systems extend a relation by many pages at a time and write the new pages lazily (chapter 28).

**Group commit** is a different answer to the same cost: many *transactions* sharing a flush. It helps independent clients; a transaction helps one client. They compose: a client that wraps work in a transaction and a server that groups commits.

### 2. The cost of rollback

Commit is `O(1)` in the size of the transaction; **rollback is `O(work done)`**. Each page-changing record costs a CLR, a page access (probably a hit if the transaction is small and the pool large) and a write of the page's bytes back. A transaction that logged `R` page-changing records has `R` CLRs and one `ABORT` after it:

```
undo records       = R           (minus those already reverted by a partial rollback)
log records of the whole transaction = R + R + 2      (BEGIN, ABORT)
```

A CLR carries the bytes to restore but no before-image (a redo-only record needs none), plus 9 bytes for `undo_next` and its inner type. For a large change it is about half the record it reverts; for a change of a few bytes it is slightly larger (as in P.12, where CLR 38 is as big as PAGE 37). With records dominated by before- and after-bytes the whole log of a rolled-back transaction is about 1.5 to 2 times what its commit would have written. The log writes stay sequential; the reverts are not: they visit the transaction's pages again in the reverse of the order they were changed.

Page I/O during rollback is **at most one read per distinct page touched**, when those pages are not in the pool. A transaction that overflowed the pool (evicted its own dirty pages) pays reads to bring them back; a transaction that fit pays none, and its undo is a memory operation plus the log writes. A rollback on a cold pool and the same on a warm one differ by that factor; chapter 28 measures it.

The memory side: if you keep the undo list in memory, a transaction that logged `R` records holds `R` entries. Real systems read the undo records back from the log (or a dedicated undo segment) instead; a hundred-million-row `UPDATE` cannot keep its undo in memory. A rolled-back transaction also **rebuilds** the catalog and caches (Concepts, section 6), a one-time cost per rollback, not per record.

### 3. Long transactions

A transaction that stays open costs more than its own work.

- **Retained log.** Chapter 21's checkpoint deletes log before itself, and a checkpoint is refused while a transaction with records is open. So the log grows for as long as the transaction does: its own records, plus everything every other statement writes. The harness shows it directly: a transaction that writes several times `--checkpoint-bytes` sees no checkpoint until it ends, and one right after. ARIES keeps the log from the oldest active transaction's first record, which bounds the same thing from the other side.
- **Crash recovery time.** If the process dies with the transaction open, undo has `R` records to revert, and chapter 21 already said that "undo can outlast redo". A 100,000-row transaction killed at the end takes about as long to recover as it took to run, plus the redo.
- **Memory and pool pressure.** Dirty pages of an open transaction cannot be dropped, only **stolen**: written to the file before the transaction ends and undone later if needed. A transaction bigger than the pool turns the pool into a write-back queue and every page it re-reads into a second I/O.
- **Resources held in later chapters.** Under locking (chapter 25) the transaction holds its locks to the end, and under MVCC (chapter 26) it prevents garbage collection of the versions it might still need. These are the costs people mean by "long transactions are bad", and this chapter's costs are the first of the family.

The advice is the same in every system: keep transactions short, and batch large loads into transactions of thousands of rows, not millions.

### 4. What real systems do

**PostgreSQL has no undo log.** An update writes a new row version and leaves the old one in place (chapter 26). Abort is a bit in the commit-status table, `O(1)`; the dead versions are garbage that `VACUUM` collects later. Commit is a log record and a flush, like here. The trade is space and vacuuming for a free abort and no undo code at all. It is also why a PostgreSQL transaction can contain DDL, and roll it back.

**InnoDB** has an undo log, kept in pages of its own (rollback segments), holding **logical** inverses: "delete the row with this primary key" rather than "restore these bytes". The undo log doubles as the source of the old versions that consistent reads see. Rollback of a large transaction is famously slow, because it is `O(work done)` as above, and for the same reason a crash with a huge transaction open can make restart take a long time.

**SQLite** in its default mode keeps a **rollback journal**: before a page is first changed, the old image is copied to the journal; commit deletes (or truncates) the journal; rollback, and crash recovery, copy the images back. That is physical, page-granular undo, with one writer at a time, which is the model of this chapter. Its `SAVEPOINT` marks a position in the journal.

The common thread is that atomicity is a property of the log or the versions, and engines differ in whether abort is written (undo), recorded (a status bit) or avoided.

## Project

This section is normative. The harness checks exactly what is written here.

### P.1 What to build

1. `BEGIN`, `COMMIT` and `ROLLBACK` as SQL statements, with the error cases of P.2.
2. **Atomic commands:** a command that fails after changing pages is undone (P.4), inside a transaction or not.
3. **Rollback** by compensation records, reverting rows, indexes, the catalog and the page count (P.5).
4. The **`BEGIN` record**, a transaction id, and the commit rule for transactions (P.6).
5. **Crash and shutdown** behavior: an unfinished transaction is undone entirely (P.7).
6. Two new meta-commands: `.txn status` (P.8) and `.fail` (P.9).
7. The rules for checkpoints, replicas and `--sync-commit` (P.10).

No new flag, no new `.stats` key.

### P.2 `BEGIN`, `COMMIT`, `ROLLBACK`

1. Each is a whole statement, in any letter case, with an optional trailing `;` (chapter 13 parses them; nothing may follow; `BEGIN TRANSACTION` is `ERR syntax` there). Each answers a bare `OK` and no rows.
2. `BEGIN` opens a transaction. `BEGIN` while one is open is **`ERR txn`**, and the open transaction is unchanged: still open, nothing reverted.
3. `COMMIT` and `ROLLBACK` end the open transaction. With none open, each is **`ERR txn`**, and nothing changes.
4. There is one connection, so one transaction at a time; it belongs to the process. (Chapter 25 makes it belong to a session; `.txn status` then answers for the current session, with process-wide counters, and at most one session at a time has changes.)
5. With no transaction open, every command is its own transaction, exactly as chapter 20 says (**autocommit**). After `COMMIT` or `ROLLBACK`, autocommit resumes.
6. A secondary accepts all three (P.10.4).

### P.3 What belongs to a transaction

1. From the `OK` of `BEGIN` to the `OK` of `COMMIT` or `ROLLBACK`, **every command that changes a page belongs to the transaction**: `INSERT`, `UPDATE`, `DELETE`, `CREATE` and `DROP` of tables and indexes, `ANALYZE`, and every meta-command of chapters 3 to 11 that writes (`.page`, `.slot`, `.heap`, `.btree`, `.hash`, `.table`, `.index`, `.insert`, `.update`, `.delete`). None of them ends the transaction (no implicit commit).
2. Commands in the transaction see its earlier changes. Nobody else can see them yet.
3. Nothing of the transaction is promised durable before the `OK` of `COMMIT`. In particular the replies to its statements carry no durability promise, and the log is not flushed for them (`flushes` grows only for the reasons of Performance 1).
4. Reads, `.stats`, `.pool` and `.wal` commands work as ever. `.pool flush` and `.pool clear` write the transaction's dirty pages to the data file after flushing the log (the WAL rule); undo can still revert them.
5. **`.checkpoint` while a transaction that has logged any record is open is `ERR txn`**, and changes nothing. With an open transaction that has logged nothing it works as before. The **automatic** checkpoint (chapter 21, P.4.4) does not run while such a transaction is open; it runs as usual after the command that ends it.
6. `VACUUM` is not supported until chapter 26, and a command that is answered `ERR` for that reason changes nothing, in a transaction or not.

### P.4 Failed commands

1. A command that answers `ERR` leaves the database **as it was before the command**: rows, index entries, catalog, page count and free list. This holds whether or not the command logged records before failing; if it did, they are reverted with compensation records.
2. Inside a transaction, **only that command is reverted.** The transaction is still open, everything before the command is intact (and will commit or roll back with the rest), and a following `COMMIT` makes the earlier changes durable.
3. In autocommit, a command that failed after logging records ends its records with `ABORT`, **not** `COMMIT`; its `CLR`s come between. One that failed before logging anything logs nothing (chapter 20).
4. The reply is printed after the revert is complete. The reverted records stay in the log.
5. A failed `BEGIN`, `COMMIT` or `ROLLBACK` (P.2) changes nothing and reverts nothing.
6. Reverting a command uses the same code as reverting a transaction (P.5), stopping at the LSN where the command started.

### P.5 `ROLLBACK`

1. It reverts **every** change of the transaction that is not already reverted by an earlier partial rollback: tables, rows, indexes, catalog entries (a table or index created inside the transaction does not exist afterwards, one dropped inside it exists again with its rows), the free list and the page count. Afterwards `SELECT`, `.scan`, `.lookup`, `.table list`, `.table describe` and `.page count` answer what they answered at `BEGIN`.
2. For every page-changing record (`PAGE`, `ALLOC`, `FREE`) of the transaction that is not already reverted it appends **one `CLR`**, newest record first, and then one **`ABORT`**. `ABORT` is on disk (`flushed_lsn` at or above its LSN) when `OK` is printed.
3. A transaction that logged nothing appends nothing for its `ROLLBACK` and flushes nothing.
4. The reverts go through the buffer pool and respect the WAL rule. A rollback of a transaction larger than the pool succeeds (`ERR capacity` is not an acceptable answer: the undo of a page needs one frame, one at a time).
5. After it, whatever the engine cached about pages (catalog, free-space maps, index roots, statistics) describes the reverted state: a table dropped in the transaction is usable again, an index created in it is gone, `INSERT`s that are accepted afterwards use the restored free space.

### P.6 `COMMIT` and the log

1. `COMMIT` appends one `COMMIT` record, flushes the log through it, then prints `OK` (chapter 20's commit rule). A transaction that logged nothing appends nothing and flushes nothing: `lsn` and `flushes` of `.wal stats` do not move.
2. **`BEGIN` in the log.** `.wal dump` shows a record of type `BEGIN`, with `-` as its page, immediately before the first record of any type that the transaction appends (so before an `FPI` if one comes first). One `BEGIN` per transaction that logged anything; none for one that logged nothing; none in autocommit. Its payload is your transaction id.
3. The log of a committed transaction is therefore `BEGIN`, its records, `COMMIT`; of a rolled-back one, `BEGIN`, its records, one `CLR` per page-changing record that was not already reverted, `ABORT`. A partial rollback adds `CLR`s and no end record.
4. **Flush count.** Let `A` be the number of operations in which the disk manager writes the file directly (`ALLOC` and `FREE` records, and raw `.page write` commands, each of which forces the log first by chapter 20 P.3.4) and `W` the increase of `dirty_writes` during it. The number of log flushes of a transaction (counted from the `OK` of `BEGIN` through the `OK` of `COMMIT`) is at most `1 + A + W`. (Your own flushes for other reasons make the bound looser; the harness uses it with a margin of 2.)

### P.7 Crashes, restarts and exit

1. If the process is killed (SIGKILL, or a fault flag of chapter 21) while a transaction is open, **none of its changes survive the restart.** If it is killed after the `OK` of `COMMIT`, **all of them do.** If it is killed during `COMMIT`, all or none. This holds whatever the pool stole, with any pool size.
2. Recovery undoes the whole unfinished transaction, not a statement. `.recovery stats` `undo_records` counts the `PAGE`, `ALLOC` and `FREE` records it reverted; a transaction that was partly reverted before the crash is not reverted twice (chapter 21, P.6.2). The log ends with `ABORT` after recovery; a second recovery finds nothing to undo.
3. **Graceful exit** (end of input, `.exit`) with a transaction open rolls it back, flushes, and exits with code 0. After the restart nothing of it is present.

### P.8 `.txn status`

`.txn status` prints eight rows and then a bare `OK`. It reads and writes no page. Any other argument is `ERR syntax`.

```
| active=true|false
| txid=<n>
| first_lsn=<n>
| records=<n>
| commits=<n>
| rollbacks=<n>
| statement_undos=<n>
| undo_records=<n>
```

| Key | Meaning |
|---|---|
| `active` | `true` between a successful `BEGIN` and the `COMMIT` or `ROLLBACK` that ends it |
| `txid` | your id for the open transaction (positive, larger than every earlier one, also across restarts); `0` when none is open |
| `first_lsn` | LSN of the open transaction's `BEGIN` record; `0` if none is open or it has logged nothing |
| `records` | log records the open transaction has appended so far, `BEGIN` and `CLR`s included; `0` if none is open or it has logged nothing |
| `commits` | successful `COMMIT`s since the process started |
| `rollbacks` | successful `ROLLBACK`s since the process started |
| `statement_undos` | commands reverted at run time (P.4, in a transaction or in autocommit) since the process started; a command that logged nothing does not count |
| `undo_records` | page-changing records reverted at run time (commands and rollbacks) since the process started; recovery's are in `.recovery stats` |

The counters are not reset by `.stats reset` and are 0 after a restart.

### P.9 `.fail`: injected failures

A statement that fails in the middle of its page changes is rare by design, and the harness needs one on demand. `.fail` is to run-time failures what the flags of chapter 21 are to crashes.

- `.fail after <n>`, `n` a positive decimal integer: the **n-th page-changing record** (`PAGE`, `ALLOC` or `FREE`) that your log would append from now on is not appended; instead the command that needed it fails with **`ERR io`**. Records of the failing command that were appended before it (and any `FPI`) stay and are reverted by P.4. The failure happens **once**: afterwards nothing is armed.
- `.fail off` disarms.
- Both answer a bare `OK`. Anything else is `ERR syntax`. `.fail` itself appends nothing and works in any state. `CLR`s written by an undo are not counted (an undo cannot be made to fail).

`.fail after 1` followed by a command that changes a page therefore fails that command at its first change; `.fail after 3` fails it at its third. The count is **cumulative over commands**: every `PAGE`, `ALLOC` or `FREE` record appended after `.fail after n` counts, whichever command appends it, and the count does not restart at each command. With `.fail after 3`, a command that logs one record followed by a command that logs five fails the second command at its **second** record. A command that ends before the count reaches `n` is not affected, and the failure stays armed for the next one.

### P.10 Replicas and the rest

1. **Replicas** (chapters 22 and 23) apply a transaction only when its `COMMIT` or `ABORT` has arrived (P.3.2 of chapter 22 already said so for `COMMIT` and `ABORT`). While a transaction is open on the primary, a secondary shows none of it, even after the primary's log flushed some of its records; after `COMMIT` it shows all; after `ROLLBACK` its state is unchanged.
2. **`--sync-commit`.** A command inside a transaction does not wait for a secondary (nothing of it can be applied yet). `COMMIT` and `ROLLBACK` wait for the secondary's `applied_lsn` to reach the primary's last LSN, exactly as one autocommit command did in chapter 23 (P.3.2). A command that failed after logging, in autocommit, waits for its `ABORT` to be applied, as chapter 23 said.
3. **Snapshots.** While a transaction that has logged records is open, the primary starts no base snapshot: a secondary that needs one is served after the transaction ends. (Streaming the log to a secondary that needs no snapshot is unaffected.)
4. **Secondaries.** `BEGIN`, `COMMIT` and `ROLLBACK` are accepted on a secondary and change nothing in its data or log; writes inside the transaction are `ERR readonly`, as before.
5. **Fault flags.** The flags of chapter 21 count flushes, page writes and records from process start, as before; a transaction adds no events of its own to those counts.

### P.11 What changes in earlier chapters

1. **Chapter 15.** `BEGIN`, `COMMIT` and `ROLLBACK` no longer answer "not supported". Chapter 15's test of the later features sends all three after one another; `BEGIN` and `COMMIT` answer `OK`, and `ROLLBACK` with nothing open is `ERR txn`, which that test accepts.
2. **Chapter 20.** Autocommit is now what happens when no transaction is open. A command that changed pages and then failed is **not committed** (P.3.2 there, chapter 21 P.8.3): it is reverted and ends with `ABORT` (P.4.3). The log has one more record type, `BEGIN`; `.wal dump` accepts it, with `-` as its page.
3. **Chapter 21.** Recovery's unit is a transaction. ByoDB never needs the `prevLSN` chain that chapter 21 listed: chapter 25 keeps one writer, and chapter 26 undoes logically from an in-memory undo list and, at recovery, a table scan. The chain is an optional extension (Going further). `.checkpoint` can be `ERR txn` (P.3.5).
4. **Chapter 22.** A snapshot request may have to wait (P.10.3).
5. **Chapter 23.** The wait of `--sync-commit` moves to the `COMMIT` of a transaction (P.10.2).

### P.12 Example session

Run with `--page-size 1024 --pool-size 8`. The LSNs depend on your layout; the shape does not.

```
> CREATE TABLE accounts (id INTEGER PRIMARY KEY, owner TEXT, balance INTEGER)
OK
> INSERT INTO accounts VALUES (1, 'ann', 100), (2, 'bob', 50)
OK 2
> BEGIN
OK
> .txn status
| active=true
| txid=35
| first_lsn=0
| records=0
| commits=0
| rollbacks=0
| statement_undos=0
| undo_records=0
OK
> UPDATE accounts SET balance = balance - 30 WHERE id = 1
OK 1
> UPDATE accounts SET balance = balance + 30 WHERE id = 2
OK 1
> SELECT id, balance FROM accounts ORDER BY id
| 1|70
| 2|80
OK 2 rows
> BEGIN
ERR txn: a transaction is already open
> .checkpoint
ERR txn: a transaction with changes is open
> ROLLBACK
OK
> SELECT id, balance FROM accounts ORDER BY id
| 1|100
| 2|50
OK 2 rows
> COMMIT
ERR txn: no transaction is open
```

The log of the rolled-back transaction is the last six records of `.wal dump 12` (the first six end the `INSERT` and its `COMMIT`; sizes depend on your layout):

```
> .wal dump 12
| 29|PAGE|9|103
| 30|PAGE|1|37
| 31|PAGE|6|89
| 32|PAGE|9|105
| 33|PAGE|6|139
| 34|COMMIT|-|17
| 35|BEGIN|-|25
| 36|PAGE|9|37
| 37|PAGE|9|53
| 38|CLR|9|53
| 39|CLR|9|45
| 40|ABORT|-|17
OK 12 rows
```

`BEGIN` (LSN 35, which is also the transaction's id here), two `PAGE` records for the two updates, two `CLR`s in reverse order, then `ABORT`. The `SELECT` and the two refused commands wrote nothing. Now a failed statement inside a transaction, using the injected failure to make it happen in the middle of the statement:

```
> BEGIN
OK
> INSERT INTO accounts VALUES (3, 'cy', 10)
OK 1
> .fail after 2
OK
> INSERT INTO accounts VALUES (4, 'di', 20), (5, 'ed', 30), (6, 'flo', 40)
ERR io: injected failure
> SELECT id FROM accounts ORDER BY id
| 1
| 2
| 3
OK 3 rows
> .txn status
| active=true
| txid=41
| first_lsn=41
| records=6
| commits=0
| rollbacks=1
| statement_undos=1
| undo_records=3
OK
> COMMIT
OK
> SELECT id FROM accounts ORDER BY id
| 1
| 2
| 3
OK 3 rows
```

The row `3` was inserted by an earlier statement of the same transaction and survives; `4` to `6` are gone because their statement failed and was reverted; the transaction went on and committed.

The counters add up as follows. `records=6` is `BEGIN`, the three records of the one-row `INSERT` of row 3, the one record of the failed `INSERT` that was appended before the injected failure (`.fail after 2` lets the first record through), and the one `CLR` that reverted it. `undo_records=3` is the two records of the earlier `ROLLBACK` plus this one.

## Validation

```
python3 harness/run.py --cmd "<your launch command>" --chapter 24
python3 harness/run.py --cmd "<your launch command>" --through 24
```

The tests in `harness/chapters/ch24/`:

| Test | What it checks |
|---|---|
| `basic.dbt` | `BEGIN`, statements, `COMMIT`; replies; the transaction sees its own changes; a restart keeps committed work |
| `rollback.dbt` | `ROLLBACK` restores inserted, updated and deleted rows and their index entries; inserts and key checks after it see the restored state |
| `errors.dbt` | `ERR txn` for `COMMIT` or `ROLLBACK` with nothing open and for a nested `BEGIN` (which leaves the transaction open and usable); `.checkpoint` inside a transaction; autocommit resumes after the end; `BEGIN` forms |
| `ddl.dbt` | a created table or index disappears with `ROLLBACK`, a dropped one returns with its rows and index, committed DDL survives a restart and a crash |
| `statements.dbt` | commands refused by a check change nothing and keep the transaction open; multi-row statements that fail leave none of their rows; the meta-commands of chapters 7 and 10 (`.table create`, `.insert`, `.index create`) join the transaction and roll back or commit with it |
| `lifecycle.dbt` | an open transaction at a graceful restart is rolled back; at a crash it is gone; committed work survives a crash; work after `COMMIT` is autocommit again |
| `status.dbt` | the syntax of `.txn status` and `.fail`; an armed failure skips commands that change nothing, fires once, and is disarmed by `.fail off` |
| `test_log.py` | `.txn status` values (`active`, `txid` growing across restarts, `first_lsn`, `records`, the counters, which `.stats reset` keeps and a restart zeroes); `BEGIN` once and lazily; read-only transactions write and flush nothing; the commit rule (`COMMIT`'s LSN is flushed before `OK`); the log shape of commit and of rollback (one `CLR` per page record, then `ABORT`); the page count, the file length, `.lookup` and `.table list` after a rollback; the flush bound of P.6.4 on a 10,000-row transaction against the same work in autocommit |
| `test_statement_undo.py` | `.fail` at every position of multi-row `INSERT`, `UPDATE` and `DELETE` statements on a table with a secondary index and in a database with a tiny pool: the failed statement leaves no trace, earlier statements of the transaction are intact, the transaction commits; autocommit failures end with `ABORT`; failures in DDL; a failed statement followed by a rollback is not reverted twice |
| `test_rollback_big.py` | transactions that overflow a 4-frame pool, with allocation and freeing, roll back to the exact earlier state; `undo_records` equals the number of page-changing records; a rollback followed by new work is correct (derived state was rebuilt) |
| `test_crash.py` | seeded crash loops of random multi-statement transactions with fault flags, `.pool flush` before the crash (stolen pages), crashes in recovery; after each restart the table equals the model: committed work present, the open transaction absent entirely, a transaction killed in `COMMIT` all or nothing |
| `test_checkpoint.py` | `ERR txn` for `.checkpoint`; no automatic checkpoint while a large transaction is open, one soon after it ends; the retained log of a long transaction grows and shrinks after |
| `test_replication.py` | a secondary shows nothing of an open transaction even after the primary's log flushed part of it, all of it after `COMMIT`, nothing after `ROLLBACK`; with `--sync-commit` the statements inside a transaction answer at once and `COMMIT` returns with the data visible on the secondary; a snapshot is not sent during a transaction |

If a test fails, rerun it alone with `--test <name>`, add `--verbose` for the full transcript, `--seed N` to repeat a randomized run and `--keep-data` to keep the data directory. Three bugs account for most failures:

- **Stale caches after rollback.** A table that was rolled back still answers, or a new `INSERT` lands on a page that the undo released. If `SELECT` is right after `ROLLBACK` and wrong after the next `INSERT`, a cache that survives the undo is the suspect (section 6).
- **Undoing a record twice.** After a partial rollback, a full rollback must skip the compensated records. If `undo_records` exceeds the number of page records, or the table is wrong after `ROLLBACK`, the `undo_next` of a CLR is not followed, or it points at the wrong record (it names the record **before** the one reverted).
- **A flush per statement.** If `flushes` grows with the number of statements in a transaction, a `COMMIT` is being written per statement. The bound of P.6.4 catches it.

## Going further

- **Savepoints.** `SAVEPOINT s`, `ROLLBACK TO s` and `RELEASE s`: remember the LSN of the log's end under a name and run the partial rollback of section 4 to it. Statement atomicity is a savepoint taken for you before every command.
- **Logical undo.** Reverting `INSERT` by deleting the row, not by restoring bytes. Which B+tree changes are logical (an entry added) and which structural (a split), and why do real engines leave splits alone ("nested top actions" in ARIES)?
- **Fuzzy checkpoints with active transactions.** Record the transaction table in `CKPT_END` and keep the log from the oldest active transaction's first record. Redo can start later; undo can still reach what it needs.
- **Deferring allocation.** Make `ALLOC` not force a flush by delaying the page write until the log is flushed anyway (the third row of the table in Performance 1), and measure the effect on a 10,000-row transaction.
- **A `prevLSN` chain** and a table of active transactions rebuilt by analysis, so that undo can follow one transaction through an interleaved log (chapter 25's and chapter 26's Going further mention it).
- **Reading.** Mohan et al., *ARIES: A Transaction Recovery Method Supporting Fine-Granularity Locking and Partial Rollbacks Using Write-Ahead Logging* (1992), for the CLR and `undo_next` machinery and nested top actions; Gray and Reuter, *Transaction Processing: Concepts and Techniques* (1993); the SQLite documentation on atomic commit; and the PostgreSQL manual on transaction-id wraparound for the other side of "abort is free".
