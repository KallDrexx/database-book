# Chapter 22. Log Shipping: Primary and Secondary

## Where we are

![The ByoDB architecture with the replication layer highlighted](figures/ch22-architecture.svg)

*Figure 22.1. The ByoDB architecture. This chapter builds the replication layer: a second process that receives the first one's log over TCP and applies it.*

Chapters 20 and 21 gave the database a log with a promise attached: every record in it is enough to redo its change, and recovery is nothing more than reading that log and repeating it. The log has been a private matter of one process and one directory. This chapter makes it a **stream**. A second ByoDB process, the **secondary** (also called a **replica**), connects to the first, the **primary**, receives the records the primary's log makes durable, appends them to its own log, and applies them to its own data file by the same redo that chapter 21 wrote. A secondary is a recovery process that never finishes.

That one idea gives a lot. The secondary holds a copy of every table and index, and answers reads, so reads scale beyond one process. It is a standby: if the primary's disk dies, the copy is on another disk (chapter 23 turns it into a primary on purpose). It is an online backup that is seconds old. And it costs the primary almost nothing, because the log was being written anyway.

Three things have to be got right:

- **Order and position.** The secondary must apply exactly the records the primary wrote, in the order it wrote them, none twice and none missed, through disconnections, restarts of either side, and crashes. The LSN of chapter 20 is the position in that stream.
- **Consistency of what readers see.** The primary writes a statement's pages one record at a time, and between two records the pages can be in a state no reader should see. A secondary that serves reads while it applies has to show a statement all at once or not at all.
- **Starting.** A new secondary has no history to resume, and the primary's log does not go back to the beginning (chapter 21 deletes it at checkpoints). It must be able to start from a **base snapshot**, a copy of the data file, and join the log at the right place.

## Goals

By the end of this chapter you will be able to:

- explain what physical replication copies, how it differs from logical and statement replication, and what it costs you in return;
- stream a log from a primary to any number of secondaries over TCP, and describe each secondary's progress with three LSNs: **primary**, **received** and **applied**;
- apply a stream so that a secondary's tables, indexes, log and pages are the primary's, and so that reads on it never see half a statement;
- resume a secondary from its last applied LSN after either side stops, crashes or restarts;
- bootstrap a secondary from a **base snapshot** when the log cannot serve it, and say when that is cheaper than the log;
- measure replication lag and the volume of log and snapshot traffic with counters.

## Concepts

### 1. What to copy

There are three levels at which a database can be copied to another machine, and they are the same three levels at which chapter 20 chose how to log.

**Statement replication** sends the SQL text of each write: `UPDATE t SET v = v + 1 WHERE id < 10`. It is tiny, and fragile: the secondary must get the same result from the same statement, so nothing may depend on the time, on a random number, or on the order in which a plan happens to return rows (`LIMIT` without `ORDER BY` keeps different rows under different plans). Early MySQL replication was statement-based and spent years working around these.

**Logical replication** sends the *effect* in terms of rows: "insert row `(5, 'eve')` into `users`", "delete the row whose key is 3". It is independent of the physical layout, so the two sides may have different page sizes, different versions, different indexes, or only some of the tables. It must be decoded from the log by something that understands rows (PostgreSQL's logical decoding, MySQL's row-based binlog), and it is applied row by row on the other side: a key lookup, locks and index maintenance for every row, though no SQL planning. Primary keys are required to find a row again.

**Physical replication** sends the log that chapter 20 already writes: byte runs inside numbered pages. The secondary does not interpret them. It redoes them, as recovery does. It is the cheapest to produce (the log exists), the cheapest to apply (no parsing, planning or index search, only byte copies into pages), and the most faithful: the secondary's data file is the primary's data file, page for page. Everything that changes pages replicates for free, including DDL, statistics from `ANALYZE`, the catalog, and every index. The price is rigidity: the two sides must have the same page size and the same on-disk format; a secondary cannot have an extra index or hold a subset; and a bug that corrupts a page on the primary corrupts it on the secondary too.

ByoDB replicates **physically**. Chapter 20 settled that its log is physiological, byte runs inside numbered pages, with the before-bytes for undo; the stream sends those records exactly as they are written, framing and checksum included. When chapter 20's performance section said that "replication ships exactly these bytes", this is the sentence it meant. There is nothing to design in the log format here. The work is in the protocol around it.

### 2. A recovery that never finishes

Recall chapter 21's redo: for each record, read the page it names; if the page's page-LSN is at least the record's LSN, the page already has the change and the record is skipped; otherwise apply the runs and set the page-LSN. Redo is **idempotent**, which was needed to survive a crash in the middle of recovery, and it is also what makes a secondary simple: whenever a secondary is unsure what it has applied (it restarted, a message was delivered twice, a snapshot ended a little behind), applying a record again does no harm.

![One primary and two secondaries; the log flows over TCP, acknowledgements flow back](figures/ch22-topology.svg)

*Figure 22.2. The topology. The primary streams its log to each secondary; each secondary keeps its own copy of the log and data file and answers its own clients. A dashed arrow marks the base snapshot.*

The primary's side of the story is the log it already has. The only new component is a **replication server**: it listens on a TCP port, accepts connections from secondaries, and hands each of them the records that each log flush makes durable. Only **flushed** records are ever sent: a record that is not on disk at the primary could be lost in a primary crash, and a secondary that held it would then be *ahead* of the primary it follows. That is a form of the commit rule from chapter 20: the log is what the world may see, and the world is allowed to see only what is durable.

The secondary's side has three parts: a **receiver** that reads messages from the connection and appends their records to the secondary's own log; an **applier** that redoes records on the data file; and the **reader path**, the secondary's ordinary command loop, which serves clients. The three share the data file, so, as in chapter 6's pool and chapter 21's recovery, who touches a page when needs to be decided. Section 4 makes the decision.

**The secondary's log is the primary's log.** The secondary does not number records itself: record 4,017 on the primary is record 4,017 on the secondary, with the same type, the same payload and the same checksum. This has three consequences, all of them wanted:

1. **LSNs mean the same thing on both sides.** "The secondary has applied up to 4,017" is a complete description of its state, and a pair of LSNs describes the lag.
2. **The page-LSN rule works unchanged.** A page on the secondary carries the LSN of the last record applied to it, which is the LSN of the last record that names it on the primary. Compare the two data files page by page and the page-LSNs agree.
3. **Restart is chapter 21's restart.** The secondary's log is a log like any other; a crashed secondary runs analysis, redo and (as section 6 explains) no undo, and finds itself at the position its log ends.

### 3. Three positions

A primary has one position, its last LSN. A secondary has three, and the differences between them are the interesting part.

![A row of records with the three LSNs marked](figures/ch22-positions.svg)

*Figure 22.3. Three positions in the same log. The secondary has applied up to a COMMIT at 45, has received 46 to 49 (a statement still in progress), and the primary has written 50 to 52 that have not arrived.*

| LSN | Where it is measured | Meaning |
|---|---|---|
| `primary_lsn` | the primary's last record, as last reported to the secondary | how far the primary has got |
| `received_lsn` | the secondary's log | the last record that is in the secondary's own log, durable |
| `applied_lsn` | the secondary's data file | the last record whose effect readers can see |

They are ordered: **`applied_lsn <= received_lsn <= primary_lsn`**. The gap `primary_lsn - received_lsn` is *network lag*: records that exist and have not arrived. The gap `received_lsn - applied_lsn` is *apply lag*: records that have arrived and are waiting, either because the applier has not got to them or because the statement they belong to is not finished (section 4). Which of the two is large tells you where to look. A slow link makes the first large; a slow disk, or a long statement, makes the second.

A secondary tells the primary where it is by **acknowledging**: after each batch of records it sends back its received and applied LSNs. The primary keeps the latest pair for each connected secondary. In this chapter nobody waits for an acknowledgement (that is **asynchronous** replication: a commit on the primary returns as soon as its own log is flushed). The acknowledgement is how the primary reports the progress of its secondaries, and chapter 23 builds on it to let a commit wait.

### 4. A statement appears whole

The most important rule of this chapter is easy to state and easy to break: **a secondary applies a statement's records only when it has the statement's end**, the `COMMIT` or `ABORT` record that closes it.

Why? Think about what a reader sees if records are applied as they arrive. A statement that inserts a row into an indexed table writes a heap page, then a B+tree leaf, and a leaf split writes the new sibling, then the old leaf, then the parent. Between two of those records the tree is half-split: a key can be in neither the old leaf nor the parent's range, a leaf can point to a sibling that has not been written yet. The primary never lets a reader see that, because it is single-threaded: reads run between statements. A secondary that interleaves redo with reads has no such luck. A scan can miss a row, return it twice, follow a pointer to a page of zeros, or loop. Page-level atomicity is not enough: a **statement** is the unit that is consistent.

The rule has a price and a benefit.

The price is **buffering**. Records of a statement in progress have arrived and been appended to the secondary's own log (so they are not lost if the connection drops) but have not been applied. A statement that inserts 100,000 rows has a log of megabytes, and all of it waits at the secondary until the `COMMIT` arrives. A secondary that keeps those records in memory needs memory in proportion to the largest statement; one that leaves them in its log and re-reads them at the end needs none, at the cost of reading them again.

The benefit is **no undo on the secondary**. The primary can fail in the middle of a statement; recovery on the primary undoes it with compensation records and an `ABORT` (chapter 21), and those records travel to the secondaries like any others. A secondary sees the statement, its `CLR`s and the `ABORT`, applies all of them (it repeats history, including the statement that was thrown away), and ends where the primary ended. It never decides to undo anything, and so never needs before-images, never writes a record of its own, and never numbers one. A secondary that wrote its own `CLR`s would give them LSNs the primary does not have, and the two logs would diverge for ever.

Applying the group of records that ends at a `COMMIT` or `ABORT` is one **batch**: redo each record by chapter 21's rule, write the pages it changed (the secondary's own log is already flushed, so the WAL rule holds), and set `applied_lsn` to the LSN of the record that closed the batch. Between batches a reader sees the state at a statement boundary. `CKPT_BEGIN` and `CKPT_END` change no page; they also end a batch, because a checkpoint only ever starts and ends between statements.

![Six steps from a message to an acknowledgement](figures/ch22-apply-pipeline.svg)

*Figure 22.4. What a secondary does with a message of records: append to its own log and flush, hold back an unfinished statement, redo a finished one, forget what readers had cached, acknowledge.*

A secondary may also collect several finished statements that are already waiting and apply them together: one write per dirty page instead of one per statement.

### 5. The page that changed under you

Chapters 6 and 7 gave the database caches that the secondary's applier does not know about. The buffer pool holds frames of pages. The catalog holds parsed table definitions. The heap keeps a free-space map. The B+tree layer keeps the root page of each tree. All of them are correct because only the process itself changes pages, and changes them through those layers. A secondary changes pages *underneath* them.

There are two ways to keep the caches right:

- **Go through the layers.** The applier asks the pool for page 17, pins it, applies the runs, sets the page-LSN, and unpins it dirty. The pool's contents are then always current, and the secondary's cache is *warm*: the pages the primary is working on are the pages the secondary has in memory. But the higher caches (catalog, free-space map) are not updated by a byte-run applied to a page; they must be told. A secondary that replicates `CREATE TABLE` must notice that the catalog's pages changed and reload. Dirty frames are not yet in the data file, so before the secondary deletes log segments at a `CKPT_END` (P.3.6) it must flush the pool.
- **Go around them and invalidate.** The applier works on the data file directly, as recovery does, then tells the pool to forget the frames of the pages it changed, and tells every higher cache to start afresh. It is simple and hard to get wrong, at the cost of a cold start for every page the primary touched.

ByoDB's book design does not prescribe one, since both are invisible through the protocol. What is prescribed is the **contract**: after a batch is applied, a read on the secondary sees the new pages, through every layer, including the catalog (a table created by the batch is there, a table dropped is gone), the free-space map and the B+tree roots. The most common bug in this chapter is a stale cache: the table is on the secondary's disk and a `SELECT` says `ERR name`. The harness catches it by creating and dropping tables and indexes while a secondary is connected.

Reads change nothing, and a secondary must not write: no log record, no page, no checkpoint. A `SELECT` that wrote a page would write an LSN that the primary does not have, and make the data file differ from the primary's. (Review any layer that creates a root page lazily, on first use: creating state on a read is the one thing a secondary cannot do.)

### 6. Connecting, and where to resume

A secondary starts by connecting. The primary may not be up yet; the secondary answers its clients regardless (an empty database, `connected=false`) and retries until a connection is made. Then it says what it has. The message is a **HELLO** with two numbers: the last LSN in its log (`received_lsn`, the position to resume from) and its page size. The reply decides everything.

![The primary's decision after a HELLO](figures/ch22-handshake.svg)

*Figure 22.5. The decision. A different page size is refused. A secondary that is exactly up to date gets nothing and starts streaming. One whose next record is still in the primary's log is sent the records from there. Anything else is sent a snapshot.*

The decision in pseudocode, on the primary, for a secondary that reports `have` and `page_size`:

```
if page_size != my page size:      refuse (the secondary retries; it will not succeed)
flush my log
last   = my last LSN
oldest = the LSN of the first record my log still holds
if have == last:                    send nothing now; stream what follows
elif have > last:                   snapshot      (the secondary is ahead of me: not my history)
elif have + 1 >= oldest:            send the records have+1 .. last, then stream
else:                               snapshot      (the records it needs are gone)
```

Three details are worth a paragraph.

**Page sizes.** The log's records name page offsets; a secondary with a different page size would apply them to pages of the wrong shape. A mismatch is not something to try to work around: refuse it, say why on stderr, and keep retrying slowly (the operator will fix the flag and restart). The secondary reports `connected=false` throughout.

**Why `have` is the *received* LSN.** The secondary asks to resume after the last record it has *received*, not applied, because a statement in progress is already in its log. If it asked from `applied_lsn` the primary would send those records again; the secondary would drop the duplicates (it knows the LSNs), but would have spent bytes on them. Both are correct. The harness allows a slack of 64 records.

**`have > last`.** A secondary whose LSN is *greater* than the primary's has seen a history this primary does not have. How can it happen? The primary was restored from an older backup. Or the secondary was pointed at a different primary. Or the primary lost its log. The primary of this chapter treats it as "not my history, start over" and sends a snapshot, which replaces whatever the secondary has. That is the safe thing for a secondary and a dangerous thing for a database: it silently overwrites. Nothing in this chapter can tell "ahead by mistake" from "ahead because I was the primary until a minute ago", and **chapter 23's timelines** give each history an identity precisely so that the second case can be told from the first.

### 7. Base snapshots

A snapshot is a copy of the primary's data file at one LSN.

The log can serve a secondary only if it still holds the secondary's next record. The primary deletes log segments at checkpoints (chapter 21's rule: segments older than the last `CKPT_BEGIN`), and a graceful shutdown retires the log altogether (chapter 20). A new secondary starts with LSN 0 and a primary whose log starts at 3,000 cannot serve it. A secondary that was down for an hour while the primary checkpointed ten times cannot be served either. In both cases the answer is the same: copy the data file, and join the log after it.

![Taking a snapshot on the primary and installing it on the secondary](figures/ch22-snapshot.svg)

*Figure 22.6. A snapshot. The primary makes its data file current as of LSN L and sends it; the secondary replaces its own data file and its log and continues from L + 1.*

**Taking it.** The copy must be a data file as of one LSN `L`, containing every change up to `L` and none after. The primary of this book has the easy case: it runs one statement at a time, so between two commands it is at a clean point. It flushes its log (so every record up to its last LSN, `L`, is durable), writes every dirty frame of the buffer pool (the WAL rule, so all of that is in the file), and reads the file, page 0 to the last page. Pages now have page-LSNs of at most `L`, and every record up to `L` has been applied to them. It then sends the file, and **queues the records after `L` behind it**, so the secondary joins the log at `L + 1` with nothing missing. A database that keeps running while it is copied (the usual case) copies the file *while* changes go on, a fuzzy mixture of pages from different times, records the LSN where the copy began, and relies on redo from there on the secondary to make the mixture consistent. That is chapter 21's fuzzy checkpoint again, and how PostgreSQL's `pg_basebackup` works; full-page images repair a page copied half-written.

**Installing it.** The secondary writes the incoming bytes to a temporary file, never to its live data file. When the whole file has arrived it makes the change in an order that survives a crash at any step:

1. Put `L` where the log numbering floor lives (chapter 21: page 0 remembers how far the log had numbered), so the secondary's next record is `L + 1` even though its log is about to be empty. Write it into page 0 of the **temporary file**, and `fsync` that file. Never touch page 0 of the live file: a floor of `L` over the old pages would, after a crash, make the secondary claim `L` while its pages hold something older, and nothing would notice. With the floor in the temporary file, floor and pages change together, at step 3.
2. Delete the old log. It describes another file, and replaying it over the new one would corrupt the pages. (A crash here leaves the old data file with its own, older floor, and no log. That is consistent: at restart the secondary says it has the old floor, the primary streams from there and the page-LSN rule skips every record the old pages already hold, or, if the primary no longer has those records, it sends a snapshot again.)
3. Replace `db.byo` by the new file: a rename, which is atomic.
4. Reopen the data file, forget every cached frame and every layer's cache, and set `applied_lsn = received_lsn = L`.

From then on the secondary is an ordinary streaming secondary; its log starts at `L + 1`.

A transferred database that is large is a long operation, during which the primary goes on committing. The records after `L` pile up on the connection. In the book's design they are held in the connection's output queue; a real system must ensure that the log it needs for the catch-up stays on disk for as long as the transfer takes, which is the reason PostgreSQL has **replication slots** and `wal_keep_size`. ByoDB has neither: it is possible, for a snapshot of a large database over a slow link, that by the time it arrives, the log after `L` has also been deleted and a second snapshot is needed. Performance section 3 shows how to estimate when.

### 8. The secondary's own log

A secondary has a log, and chapter 21's rules for logs still apply to it. Three situations need a rule of their own.

**Restart with half a statement.** A secondary dies after receiving the first half of a statement. Its log ends in the middle of one. Chapter 21's recovery would conclude that this statement was running at the crash, undo it, and append `CLR` records. The secondary must not: those records would have LSNs the primary never wrote. The rule: **when a secondary starts, it cuts its log back to the last record that ends a batch** (a `COMMIT`, `ABORT`, `CKPT_BEGIN` or `CKPT_END`), then runs recovery, which finds no unfinished statement. Its `received_lsn` is then equal to its `applied_lsn`, and the HELLO it sends asks for everything after. The primary sends the statement again, this time to the end.

![A secondary's log cut at its last COMMIT, then the statement resent](figures/ch22-restart-tail.svg)

*Figure 22.7. A restart with an unfinished statement. The secondary's log is cut at 45; the primary resends 46 and on.*

The same rule applies to a graceful shutdown: records of a statement that has not finished are dropped from the log before it is retired, so that the LSN floor written to the file header is the last *applied* LSN, not the last received one. Forget this, and the secondary resumes believing it holds a statement that it never applied: the hardest kind of bug, a missing statement and nothing to show it.

**Truncation.** Left alone, a secondary's log would grow for ever; it never takes a checkpoint of its own (a checkpoint writes `CKPT_BEGIN`, which would need an LSN). Instead it follows the primary's: when it has applied a `CKPT_END`, which names its `CKPT_BEGIN`, the data file has every change before that `CKPT_BEGIN`, and the segments the primary would have deleted are deleted. PostgreSQL calls this a **restartpoint**. The bound of chapter 21 then holds on the secondary as well: at most one segment plus the log since the primary's last checkpoint. The secondary's automatic checkpoint (`--checkpoint-bytes`) is off: it writes nothing of its own.

**Numbering.** As on a primary, a graceful shutdown leaves the secondary's numbering in page 0 (which is also why the snapshot install sets the floor first), so a secondary restarted after a graceful stop resumes from its true last LSN with an empty log and needs no snapshot.

### 9. What can go wrong

| Event | What happens |
|---|---|
| The secondary's process is killed | Its log is whole up to the last flush; at restart it cuts the unfinished statement and asks from the last COMMIT. No snapshot, if the primary has kept those records. |
| The secondary stops for an hour | The same, and if the primary checkpointed in between and deleted the records it needs, a snapshot. |
| The connection drops | Both sides notice (end of stream or a write error). The primary forgets the secondary; the secondary retries after a short pause and sends a new HELLO. |
| The primary is killed | The secondaries see the connection close and report `connected=false`; they go on answering reads with what they have. The primary recovers (chapter 21) before it listens again, so the records it resends are consistent, and undo of its unfinished statement arrives as `CLR`s and `ABORT`. |
| The primary stops gracefully | Its log is retired. Before it exits it should give connected secondaries the bytes already queued for them; a secondary that has received everything resumes without a snapshot. |
| A message is truncated or damaged | The records carry the checksums of chapter 20; a secondary that finds a bad one closes the connection and starts again from its last good LSN. |
| A secondary is slow | Bytes queue on the primary's connection. A primary with a limit on that queue drops the secondary when it is exceeded, and the secondary reconnects and catches up from the log or a snapshot. |

Notice what is *not* in the list: a secondary that writes. Until chapter 23 enforces `ERR readonly`, the way to stay safe is not to send it writes.

## Performance

### 1. What replication costs the primary

Not much, by design. The log is already written. The primary pays three small costs:

- **Network volume.** Each secondary receives every byte of the log: `bytes_per_secondary = log bytes`. With chapter 20's figure of about 350 bytes of log for one 50-byte insert (more with full-page images: 4,096 bytes for the first change to each page after a checkpoint), a primary that commits 10,000 single-row inserts a second produces 3.5 MB/s of log, about 28 Mbit/s per secondary. A gigabit link carries thirty secondaries' worth; the primary's CPU gets there sooner. The fan-out is linear in the number of secondaries, which is why large deployments **cascade**: a secondary streams to further secondaries (see *Going further*).
- **Sending.** Records go out as they are flushed, as one message per flush. With **group commit** (chapter 20) a flush carries many commits and a message carries many records, which is better for the network too: the per-message cost (a system call, a TCP segment) is amortized. The harness counts `records_sent` and `bytes_sent`: for a secondary that never falls out, every record is sent once and `bytes_sent` equals the total of the record sizes that `.wal dump` shows.
- **Waiting for nothing.** An asynchronous primary does not wait: a slow or dead secondary costs it only the memory of its queue, which is why that queue needs a limit.

### 2. Lag and the four delays

![Four delays between a commit and its visibility on a secondary](figures/ch22-lag.svg)

*Figure 22.8. From a commit to a read on a secondary. Four delays stand between a commit and a read on a secondary that sees it: a flush at the primary (after which an asynchronous commit replies), the network, a flush at the secondary, and redo. The last three are the replication lag.*

After a commit returns on the primary, the row is not yet on the secondary. It must be **sent** (the network, tens of microseconds to a millisecond on a LAN, milliseconds on a WAN), **appended and flushed** in the secondary's log (an `fsync`, the same cost as at the primary), and **applied** (redo, mostly random page reads and writes). The sum is the **replication lag**, typically a few milliseconds under light load and unbounded under heavy load. The unbounded case is the one to understand. The secondary's applier is **single-threaded**: one process redoes records in LSN order, and it must, since page-LSNs impose an order on each page. The primary may be running statements in parallel on many cores (chapter 25 will add sessions). Whenever the arrival rate of log exceeds the applier's rate, the apply lag grows without bound. For a workload with arrival rate `a` records per second and apply rate `r`, a burst of `n` records arriving at rate `a > r` leaves a backlog of about `n(1 - r/a)`; if the steady rate afterwards is `a0 < r`, the backlog drains at `r - a0` records per second and takes `backlog / (r - a0)` seconds to disappear. Real systems fight this with parallel redo (MySQL's multi-threaded replicas apply independent transactions in parallel), by prefetching the pages the log is about to touch (PostgreSQL's `recovery_prefetch`), and by cheaper log records.

The batching of Concepts section 4 is the other lever. If the applier applies a statement at a time, each costs its own page writes; applying everything that has arrived writes each page once, however many records changed it. **A secondary that is behind catches up faster than one that is current runs**, because its batches are larger.

### 3. Log catch-up versus snapshot

When a secondary resumes it can be served from the log or from a snapshot. If it missed `m` bytes of log and the data file is `D = page_count x P` bytes, the log costs `m` bytes of network and `m` bytes of redo; the snapshot costs `D` bytes of network and a write of the whole data file, then the log written since. So the log is cheaper as long as it is available and `m < D`, which is the usual case. It is *not* cheaper if the secondary missed more log than the database is big: a database of 50 MB that has been rewritten twenty times has a log of 1 GB, and a snapshot of 50 MB is better. PostgreSQL's `max_slot_wal_keep_size` and MySQL's binlog expiry are policies for exactly that trade: how much log to retain for the sake of secondaries that may come back.

ByoDB's policy is the simplest one: retain what chapter 21 retains and nothing more. A secondary that was away for longer than a checkpoint plus a segment gets a snapshot. The benefits: the primary's disk use does not depend on the state of any secondary (a dead secondary cannot fill it), and nothing needs to be configured. The cost: a secondary that restarts after a checkpoint pays a full copy. The harness checks both sides: a secondary resumed before the log was deleted installs no snapshot, and one resumed after does.

The time to install is `D / min(network, disk write rate)`, plus the time to apply the log that accumulated meanwhile. For a 1 GB database over a 100 MB/s link it is ten seconds; for 1 TB it is three hours, during which the primary has produced 3 hours of log that has to be somewhere. A snapshot is only useful if the log from its LSN to the present is still available when it ends. This is the rule behind `pg_basebackup` taking a base backup together with the log produced during it.

The primary also pays on its side: flushing the pool writes every dirty page (a burst of `dirty_writes`), and reading the whole data file competes with queries for the disk. The harness counts `snapshots_sent` and `snapshot_pages_sent`; the second equals the page count of the file at the time.

### 4. Replica cache warmth

A secondary that serves reads wants its buffer pool to hold the pages its readers use. A secondary that applies through the pool caches the pages the primary *writes*, which are not necessarily its readers' working set; one that invalidates changed frames keeps the readers' working set except for the pages that changed. After a snapshot install the pool is empty and every read misses until it warms. Chapter 6's counters show which you have: on a secondary that invalidates, the next read of a page a batch changed is one `pool_miss`, and of an unchanged cached page none.

### 5. What real systems do

- **PostgreSQL** streaming replication is this chapter, grown up. A `walsender` process on the primary streams WAL; a `walreceiver` on the standby writes it to its own WAL and a startup process replays it. *Replication slots* record how far each standby has got so that the primary retains the WAL it needs. A standby with `hot_standby` serves read-only queries during replay; it keeps statements consistent with MVCC (chapter 26) and with *recovery conflicts*, which cancel a query that needs a row version replay wants to remove. Standbys are initialised with `pg_basebackup`. It can cascade, and can be synchronous (chapter 23).
- **MySQL/InnoDB** replicates a **binary log** of logical, row-based changes, separate from InnoDB's redo log. A replica re-executes them, in parallel by transaction group. It is flexible (different versions, filtering) and heavy (the primary writes two logs, the replica looks up and rewrites each row).
- **SQLite** has no server; tools such as Litestream ship WAL frames to an object store and restore by snapshot plus frames. **Redis** sends a full snapshot, then a command stream from a bounded in-memory backlog; a replica that falls behind the backlog gets a full resync, which is this chapter's rule with a memory buffer for a log.
- **Raft** and similar consensus logs also replicate an ordered log, and add what ours lacks: agreement on who is the leader and on which records are committed, so that no acknowledged write is lost when a primary dies. That is the subject of chapter 23's failover discussion.

## Project

This section is normative: the harness tests exactly what is written here. Nothing about the *wire format* between your primary and secondary is specified, because both ends are yours; the harness never sees the bytes.

### P.1 What to build

1. **Flags** `--listen PORT` and `--replicate-from HOST:PORT` (P.2).
2. **A replication server** in a process started with `--listen`: it accepts connections from secondaries and streams its log to them (P.4).
3. **A secondary** in a process started with `--replicate-from`: it receives, logs and applies the primary's records, and serves reads (P.3, P.4).
4. **Base snapshots** (P.5).
5. **`.replication status`** and **`.replication stats`** (P.6, P.7).

Everything from chapters 1 to 21 keeps working, with the changes P.8 lists.

### P.2 Flags

| Flag | Meaning |
|---|---|
| `--listen PORT` | The process is a **primary** that accepts secondaries on TCP port `PORT` of the loopback interface (127.0.0.1). `PORT` is a decimal number from 0 to 65535 (`0` means "do not listen": chapter 1's test passes it, and the harness never needs a port chosen by the database). |
| `--replicate-from HOST:PORT` | The process is a **secondary** of the primary at that address. `PORT` is a decimal number from 1 to 65535; `HOST` is non-empty. |

A value that is not of the form given (a letter, a negative number, a port out of range, a missing part) is refused at start, like chapter 21's flag values: a message on stderr, nothing on stdout, a non-zero exit. So is a `--listen` port that cannot be bound (in use).

A process without `--replicate-from` is a primary, whether or not it listens; with it, a secondary. A secondary ignores `--listen` in this chapter (chapter 23 uses it after a promotion). `--sync-commit` is still ignored. The harness gives secondaries a `--listen` too.

A secondary starts and answers requests whether or not its primary is reachable. It tries to connect at once and, while it is not connected, at least once a second. Primary and secondary must use the **same page size** (P.4.2).

A secondary starts from an empty data directory, or from the directory of an earlier run of a secondary of the same primary. (A directory with another history is chapter 23's problem.) The harness never writes to a secondary: what a secondary does with an `INSERT` is unspecified here and `ERR readonly` in chapter 23.

### P.3 What a secondary holds

1. **The same log.** The records a secondary receives are appended to its own log in order, with the same LSNs, types and payloads, and flushed (so they are durable) before they are applied. `.wal stats` and `.wal dump` on a secondary describe that log; its `lsn` is its `received_lsn`. A secondary's log holds what the primary's held from the first record both have retained: where both retain a record, `.wal dump` shows the same `<lsn>|<TYPE>|<page>|<size>`.
2. **Statements are applied whole.** A statement's records are applied when the record that ends it has arrived: `COMMIT` or `ABORT`. Until then none of them is visible. `CKPT_BEGIN` and `CKPT_END` end a batch too. Applying means chapter 21's redo (the page-LSN rule), including `ALLOC`, `FREE` and `CLR` records, and nothing else: a secondary does not undo. A read on a secondary sees the state after some batch, and only that. `applied_lsn` is always the LSN of a `COMMIT`, `ABORT`, `CKPT_BEGIN` or `CKPT_END` record, of an installed snapshot, or 0.
3. **Same pages.** After a secondary has applied the primary's last LSN, it holds the same page count and, in every page but page 0, the same page-LSN: `.page count` and `.page lsn <id>` answer as on the primary. Tables, indexes (`.lookup` returns the same RIDs), statistics and plans (`EXPLAIN`) are the primary's, DDL included: a table or index created or dropped on the primary is created or dropped on the secondary, with no restart.
4. **Reads only; the caches follow.** Every command of earlier chapters that reads works on a secondary: `SELECT`, `EXPLAIN`, `.scan`, `.lookup`, `.table list|describe`, `.stats table`, `.wal`, `.page count|lsn`, `.replication`. They must see what applied batches changed (a table the batch created, rows it added, a root it moved). They write no page and no log record.
5. **Start.** At start a secondary reads its log, **cuts it after the last record that ends a batch** (the last `COMMIT`, `ABORT`, `CKPT_BEGIN` or `CKPT_END`; if there is none, it cuts all), then runs chapter 21's recovery as usual, which has nothing to undo. (Chapter 23, P.5.6, adds one case: a data directory whose last run was a primary is not cut but recovered in full.) After it, `received_lsn = applied_lsn = lsn` of `.wal stats`. A secondary that is shut down gracefully does the same cut before it retires its log, and keeps its LSN numbering (the next start continues at `lsn + 1`, as for a primary).
6. **Truncation.** When a secondary has applied a `CKPT_END`, and every page changed by the records before that `CKPT_BEGIN` is in the data file (flush the buffer pool first if you apply through it), it deletes the log segments that a checkpoint on the primary would have deleted (chapter 21, P.4.3: those whose successor starts at or before the `CKPT_BEGIN` that the `CKPT_END` names). It takes no checkpoint of its own: no `.checkpoint` is sent to it, and its automatic checkpoint is off. After the primary's checkpoint the secondary's retained log is at most about two segments (the harness allows two segments and 200 KiB).

### P.4 The connection

1. **HELLO.** A secondary that has no connection opens one to the primary and says where it is: the LSN of the last record in its log, and its page size. If the connection breaks, or is refused, it tries again after a short pause (at most one second) and says again. The text it sends is your design.
2. **The primary's answer** is the decision of Figure 22.5:
   - page size different: refuse. The secondary does not connect (`connected=false` on both) and says why on stderr;
   - the secondary's LSN equals the primary's last LSN: nothing to send;
   - the secondary's LSN is below the primary's last LSN and the record after it is still in the primary's log: send the records from there;
   - otherwise (the record is gone, or the secondary's LSN is above the primary's last): send a **snapshot** (P.5).
3. **Streaming.** From then on, every record that a log flush of the primary makes durable is sent to every connected secondary, in LSN order, none skipped, none sent twice (except as P.4.5 allows). Only flushed records are sent. Whether a long statement's records are sent as they are flushed or held until its `COMMIT` is yours to decide: a secondary behaves the same.
4. **Acknowledgements.** After each batch of records the secondary tells the primary its `received_lsn` and `applied_lsn`. The primary uses them for `.replication status` (P.6). Nothing waits for them in this chapter.
5. **Resuming.** A secondary that reconnects (after a broken connection, a restart of either process, a start before the primary is up) sends the HELLO of P.4.1 and continues. The primary may send up to 64 records the secondary already has; a secondary ignores records it has.
6. **A primary that stops** gracefully tries, for a short while (a couple of seconds), to deliver the records already queued for its connected secondaries before it retires its log. A secondary that has everything resumes without a snapshot when the primary comes back. A primary that is killed delivers what it delivered.
7. **A secondary never changes the primary.** A secondary that disconnects, is killed, or sends nonsense does not affect the primary's clients.

### P.5 Snapshots

1. The **content** of a snapshot is the primary's data file as of an LSN `L`: every page `0 .. page count - 1`, each whole, containing every record up to `L` and none after, with `L` a point between statements. The records after `L` follow in the same order on the same connection (or the next).
2. The **install** on the secondary replaces its data file and its log with the snapshot and an empty log whose next record will be `L + 1`; it sets `received_lsn = applied_lsn = L`, discards every cached frame and cache of the old file, and then streams as usual. The old data file and old log must not be used after it. A crash during the install must leave a database that starts (it may start with the old data file or the new, and it asks again).
3. The secondary's log after a snapshot holds only records with LSN greater than `L`.
4. `snapshots_sent` counts the snapshots the primary sent and `snapshot_pages_sent` the pages in them (P.7); on the secondary `snapshots_installed` counts the installs. A snapshot is never sent to a secondary the log can serve.

### P.6 `.replication status`

`.replication status` prints five row lines, in this order, then a plain `OK`; it reads and writes no page. Later chapters may add rows after these five.

```
| role=primary|secondary
| connected=true|false
| primary_lsn=<n>
| received_lsn=<n>
| applied_lsn=<n>
```

| Key | On a primary | On a secondary |
|---|---|---|
| `role` | `primary` | `secondary` |
| `connected` | `true` if at least one secondary has completed its handshake and its connection is up | `true` while the connection to the primary is up and the primary has accepted the HELLO |
| `primary_lsn` | the process's own last LSN (`lsn` of `.wal stats`) | the highest last LSN the primary has told it; never below `received_lsn` |
| `received_lsn` | the smallest `received_lsn` acknowledged by any connected secondary; its own `primary_lsn` if none is connected | the last LSN in its own log (`lsn` of `.wal stats`) |
| `applied_lsn` | the smallest `applied_lsn` acknowledged by any connected secondary; its own `primary_lsn` if none is connected | the last LSN applied (P.3.2) |

On a secondary `applied_lsn <= received_lsn <= primary_lsn` at all times. After the primary writes, a connected secondary that keeps up reaches an `applied_lsn` at least the primary's `primary_lsn` within the harness's timeout (up to 30 seconds), and a little later the primary's own `applied_lsn` shows it. A process that has neither flag reports `role=primary`, `connected=false` and its own LSN three times (an empty database reports 0). Any argument other than `status` or `stats` (below), no argument, extra arguments, different letter case: `ERR syntax`.

### P.7 `.replication stats`

`.replication stats` prints six row lines, in this order, then a plain `OK` (chapter 23 adds a seventh counter after them); no page is read or written. The counters start at 0 when the process starts and count from then; `.stats reset` does not zero them, and they are not `.stats` keys (`.stats` is unchanged by this chapter). A process that has neither flag, or a primary with no secondary that ever connected, prints zeros.

| Key | Meaning |
|---|---|
| `records_sent` | log records the primary has sent, summed over secondaries and connections (a record sent to two secondaries counts twice; records inside a snapshot do not count) |
| `bytes_sent` | the sizes of those records, as `.wal dump` shows sizes (frame included); message headers are not counted |
| `snapshots_sent` | snapshots the primary has sent |
| `snapshot_pages_sent` | pages in those snapshots (the page count of the data file at each) |
| `records_applied` | records a secondary has applied (every type; a record counts once, when its batch is applied; a snapshot's install counts none) |
| `snapshots_installed` | snapshots a secondary has installed |

### P.8 What changes in earlier chapters

1. **Chapter 1.** `--listen` and `--replicate-from` have an effect. The chapter 1 test that passes `--listen 0` still passes (P.2).
2. **Chapter 20 and 21.** A secondary never writes a log record of its own, never takes a checkpoint, and its recovery at start is preceded by the cut of P.3.5. `.checkpoint` on a secondary is not tested. A primary's graceful shutdown retires its log as before, after the delivery of P.4.6.
3. **Chapter 3 and 20.** `.page lsn` and `.wal` work on a secondary and describe its own file and log.
4. **Later.** Chapter 23 refuses writes on a secondary and adds the rows of `.replication status` it needs.

### P.9 Example session

Two processes in two terminals. The first, a primary, with a database of one table; then the second, a secondary, started afterwards.

```
$ byodb --data-dir /tmp/p --listen 7001            $ byodb --data-dir /tmp/s --replicate-from 127.0.0.1:7001
> CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)
OK
> INSERT INTO users VALUES (1, 'ann'), (2, 'bob')
OK 2
> .replication status
| role=primary
| connected=false
| primary_lsn=32
| received_lsn=32
| applied_lsn=32
OK
                                                   > .replication status
                                                   | role=secondary
                                                   | connected=true
                                                   | primary_lsn=32
                                                   | received_lsn=32
                                                   | applied_lsn=32
                                                   OK
                                                   > SELECT id, name FROM users
                                                   | 1|ann
                                                   | 2|bob
                                                   OK 2 rows
> INSERT INTO users VALUES (3, 'cy')
OK 1
                                                   > SELECT COUNT(*) FROM users
                                                   | 3
                                                   OK 1 rows
                                                   > .replication stats
                                                   | records_sent=0
                                                   | bytes_sent=0
                                                   | snapshots_sent=0
                                                   | snapshot_pages_sent=0
                                                   | records_applied=35
                                                   | snapshots_installed=0
                                                   OK
> .replication stats
| records_sent=35
| bytes_sent=6104
| snapshots_sent=0
| snapshot_pages_sent=0
| records_applied=0
| snapshots_installed=0
OK
```

The secondary started while the primary's log still began at record 1, so it was fed the whole log (35 records, 6,104 bytes) and needed no snapshot. The `COUNT(*)` was read after the secondary had applied LSN 35; read sooner, it could still say 2, since a read on a secondary sees the state at its `applied_lsn`. The numbers (32, 35, 6,104) depend on your record layout and will differ.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 22
```

Use `--through 22` to include chapters 1 to 21. The tests are in `harness/chapters/ch22/`: one `.dbt` script and four Python files with 19 tests, plus a helper, `dbtest/replmodel.py`, and the `Cluster` of `dbtest/cluster.py`, which starts a primary and secondaries on free loopback ports and gives each its own data directory. The randomized tests are seeded (`--seed N` replays a run) and use chapter 20's model (a table with a primary key and a secondary index, random inserts, updates and deletes). They need a machine that lets processes connect to each other on 127.0.0.1.

| Test | What it checks |
|---|---|
| `status_syntax` | A script: every wrong form of `.replication` is `ERR syntax`. |
| `test_flags` (8 tests) | On a database with neither flag, `.replication status` starts with `role=primary`, `connected=false` and the process's own LSN three times (0 when empty), and `stats` starts with six zeros (rows and counters after these, such as chapter 23's, are accepted); bad flag values and a port that is in use are refused at start; a primary that listens is an ordinary database with `connected=false`; a secondary with no primary answers, is empty, reports `connected=false` and writes no log; a secondary started before its primary connects when the primary comes up; a secondary with another page size is refused and stays `connected=false`; a connection that sends garbage, and one that says nothing, disturb neither the primary nor a real secondary (P.4.7). |
| `test_stream` (5 tests) | Two secondaries and a primary through four rounds of random statements: tables, index lookups and `EXPLAIN` equal; applied <= received <= primary; the primary's own `applied_lsn` follows; `.wal dump`, `.page count`, `.page lsn` and `.lookup` RIDs equal; DDL, `ANALYZE` and `DROP` replicate; `records_sent` equals the LSN, `bytes_sent` the log's size, `records_applied` the LSN; a 1,500-row `INSERT` run with a pool of 4 frames (many flushes before its `COMMIT`) is polled on the secondary the whole time and the count is only the old one or the new one. |
| `test_resume` (4 tests) | A secondary killed, and one stopped, while the primary goes on writing, resumes after a restart with no snapshot and about the missed records; the primary, stopped and killed in turn, comes back and the secondaries reconnect by themselves (and read in the meantime); the primary is killed in the middle of a big statement (`--crash-after-wal-flushes`) and no secondary ever shows any of it, one of them is killed and restarted without keeping it in its log, and after the primary's recovery all three agree. |
| `test_snapshot` (2 tests) | After a graceful primary restart (its log is gone) a new secondary gets one snapshot of `page count` pages, its log starts after the snapshot, and it follows from there, also through its own restart; with segments deleted by checkpoints, a new secondary and a long-away one get snapshots and a slightly late one does not, all agree with the primary, and the secondaries' logs stay bounded after the primary's checkpoint. |

If a test fails:

- **`--verbose` and `.replication status` on both sides.** `connected=false` that never turns true: the port, the page size, or a HELLO that never gets an answer. Stderr of both processes is shown for each failure.
- **Row counts differ by a whole statement.** The secondary applied before the `COMMIT`, or its restart kept a half statement. Compare `received_lsn` with `applied_lsn` during the statement: the first should run ahead.
- **A table is `ERR name` on the secondary, or a lookup finds nothing, although `.page lsn` agrees.** A stale cache above the pool (catalog, free-space map, tree roots): P.3.4.
- **`.wal dump` differs.** The secondary gave its records numbers of its own (an `ABORT` or `CLR` after a restart: the cut of P.3.5 is missing) or re-framed records differently.
- **A second snapshot after a restart.** The numbering floor: a graceful stop must leave the last *applied* LSN where chapter 21 puts it.
- **A secondary stuck far behind.** An apply loop that waits for a new message before it applies what it has, or acknowledgements that are never read (the primary's queue grows).
- **`--seed N`** replays a random run; **`--keep-data`** keeps every data directory, `wal/` included.

## Going further

These are optional and untested.

- **Cascading.** Let a secondary accept `--listen` and stream what it receives to a third process. Which LSN may it send: received or applied? Why does it have to be applied-or-received but only up to the last batch boundary?
- **Identity.** Give each database a random 64-bit identifier in page 0 when it is created, put it in the HELLO, and have the primary refuse a mismatch. Which of this chapter's silent overwrites does it prevent? Which does it not (hint: a restored backup)?
- **Slots.** Let the primary remember the LSN each named secondary needs and refuse to delete segments past the smallest. What happens when a secondary is gone for a month?
- **Parallel redo.** Records for different pages commute. Partition by page id and apply on several threads, keeping order per page, and use a barrier at each `COMMIT`. Measure the apply rate against the single-threaded one.
- **Applying through the pool.** Replace the invalidation of section 5 by an applier that pins pages in the buffer pool and updates the caches above it. Count `pool_misses` on the secondary's reads before and after.
- **A fuzzy snapshot.** Copy the file while the primary keeps running, record the LSN where the copy began, and let the secondary make it consistent by redo from there. What does a full-page image do for a page copied while it is written?
- **Authentication.** The replication port accepts anyone who can connect, and sends them the whole database. Add a shared secret to the HELLO, or a client certificate, and describe what an attacker on the network could do without it.
- **Reading.** The PostgreSQL manual on log shipping and streaming replication, hot standby and recovery conflicts; *The Internals of PostgreSQL*, chapter 11; the MySQL manual on the binary log and replication formats; Abadi's article on the PACELC trade-off; the Redis documentation on replication (partial resynchronization and the backlog).
