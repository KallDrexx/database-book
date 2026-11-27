# Chapter 26. MVCC and Snapshot Isolation

## Where we are

![The ByoDB architecture with the transaction manager highlighted](figures/ch26-architecture.svg)

*Figure 26.1. The ByoDB architecture. This chapter changes what the transaction manager does for readers and writers, and what the access methods store: a row becomes a chain of versions.*

Chapter 25 made concurrent transactions safe with locks, and it paid for the safety in two ways that every user of a locking database knows. A reader waits for a writer, and a writer waits for readers, so a long report makes the updates behind it queue. And only **one session at a time** may have uncommitted changes, because chapter 24's rollback restores page bytes, which is only exact when nobody else has written the page (chapter 25, section 10). Both limits come from the same choice: there is one copy of each row, so everybody who wants it has to take turns.

This chapter gives up the single copy. Under **multi-version concurrency control** (MVCC) an update does not overwrite a row; it writes a **new version** and leaves the old one in place, marked as replaced. A transaction reads from a **snapshot**, a fixed picture of which transactions had finished when it began, and every version tells it whether it belongs to that picture. A reader never waits, because the version it needs is never being overwritten. Two writers can have uncommitted changes at the same time, because each one's changes are separate versions that can be removed one by one. In exchange the database must **find a first updater** when two transactions touch the same row, **clean up** versions nobody needs any more (`VACUUM`), and put up with a weaker isolation level than chapter 25's: **snapshot isolation**, which allows an anomaly called write skew.

The chapter is behind a flag: `--concurrency mvcc` selects it, and `locking` (chapter 25) remains the default, so everything before this chapter keeps working unchanged.

## Goals

By the end of this chapter you will be able to:

- store rows as versions with a creator and a deleter, and explain what an `UPDATE`, a `DELETE` and a `ROLLBACK` do to them;
- define a snapshot, and decide for any version whether a given transaction sees it;
- detect write-write conflicts with the first-updater-wins rule, and make unique keys work when several versions of a key exist;
- explain which anomalies snapshot isolation prevents, which it allows, and show write skew with two sessions;
- undo a transaction without restoring page bytes, recover from a crash with several transactions in flight, and keep a secondary's snapshots consistent;
- write `VACUUM`, say what holds it back, and predict the space and I/O cost of versions.

## Concepts

### 1. Why keep old versions

Chapter 25's locks answer "who may touch this row now?" with "one transaction, and the others wait". A reader that wants the balance from before a transfer started does not need the transfer's lock; it needs the old balance, and the old balance can be kept. If the database keeps it, a reader reads the versions that were committed when it started and never meets a lock; a writer writes a new version and never disturbs a reader; and the only remaining conflict is **two writers of the same row**, which is resolved by letting one of them fail instead of wait.

The price is storage and bookkeeping: old versions use pages, index entries and I/O until they are removed, and a version may go only when no transaction can want it again. The chapter answers three questions: which versions does a transaction see (sections 3 and 4), what happens with two writers (section 5), and when may old versions be thrown away (section 8).

### 2. Row versions

In `--concurrency mvcc` every row of a user table is stored as a **version**: the chapter 2 row encoding, preceded by a 16-byte header of two unsigned 64-bit little-endian integers.

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 8 | `xmin` | the id of the transaction that **created** the version |
| 8 | 8 | `xmax` | the id of the transaction that **deleted or replaced** it; 0 while nobody has |
| 16 | n | row | the chapter 2 row encoding |

The version is an ordinary heap record (chapter 5), so it has a RID, and everything the heap does (slots, overflow chains for large rows, free-space map) still applies. The three statements become:

- **`INSERT`** stores a new version with `xmin` = the inserting transaction and `xmax` = 0.
- **`DELETE`** sets `xmax` of the version it found to its own id. Nothing else changes: the version stays, with its data.
- **`UPDATE`** is a delete followed by an insert: it sets `xmax` on the old version and stores a new version, with the new values, at a **new RID**.

![A heap page with two versions of one row and an index leaf with an entry for each](figures/ch26-version-chain.svg)

*Figure 26.2. After `UPDATE ... SET v = 11 WHERE id = 1` by transaction 40. The old version keeps its bytes and gains an `xmax`; the new version is a new record; the index has an entry for each version.*

The two marks are small in-place writes (the `xmax` of a version is overwritten with a value of the same size, so the record does not move and its RID stays valid, as chapter 5 promised for same-size updates). The data of the old version is never touched.

**Indexes get one entry per version.** An index entry is `(key, RID)` (chapter 10), and each version has its own RID, so the entries of two versions of the same row never collide even when their keys are equal. The new version needs entries in **every** index of the table, including indexes whose key columns did not change, because the entry names a RID and the RID is new. (PostgreSQL's "heap-only tuple" optimization avoids this when the new version fits on the same page and no indexed column changed. It is in Going further.) An index scan therefore finds entries for versions it must not return, and has to check each one against the heap (section 4). This also ends chapter 10's "covering index" shortcut: an index-only lookup cannot see a version's header, so under MVCC it fetches the version like any other lookup.

**Unique indexes.** A unique index forbids two entries with equal key columns, and now an update that keeps the key makes two entries (old and new version) with the same key for a while. Chapter 10 enforced uniqueness by looking for an existing entry; this chapter enforces it by looking at the **versions** the entries point to (section 5.3). The B+tree and hash structures need no change.

### 3. Transaction ids and snapshots

Every version names two transactions, so transactions need **ids**. ByoDB uses a convention that costs nothing: **a transaction's id is the LSN of its `BEGIN` record** (chapter 24), and the record is written **just before the transaction's first row change**. A transaction that has only read has no id and no log record. A statement in autocommit gets an id the same way, when it first changes a row.

Three things follow. Ids are unique and increase in the order in which transactions first write, with no counter to persist, because the log's LSN already is one. An id, being an LSN, is a position in the log: the id `40` is a promise that no transaction that starts writing later gets a smaller one. And a replica can compute everything a snapshot needs from its `applied_lsn` (section 9).

A **snapshot** is the answer to "which transactions had finished when I started?" It has two parts:

- a **horizon**: the last LSN written, plus one. Every transaction that has an id has an id below the horizon, and every transaction that gets one later gets an id at or above it. Transactions that start writing after the snapshot are therefore invisible for free.
- the set of ids that were **in progress**: transactions that had an id, and had not yet committed or rolled back.

A transaction `t` **ended before the snapshot** if `t` is below the horizon and not in the in-progress set. Such a transaction has **committed**: a transaction that rolled back removed its versions (section 7), so no version names it. The snapshot never has to ask whether an id committed, only whether it ended in time.

![A snapshot taken while one transaction runs: only the transaction that ended before it is visible](figures/ch26-snapshot.svg)

*Figure 26.3. A snapshot. Transaction 10 ended before it was taken. Transaction 20 was running, so it is in the set, and it stays invisible to this reader even after it commits. Transaction 50 starts writing later, so its id is above the horizon.*

**When is a snapshot taken?** A transaction takes one at its `BEGIN` and keeps it until it ends. That is the isolation guarantee: every statement of the transaction sees the same database, whatever commits meanwhile. A statement in autocommit takes a fresh snapshot at its start, which makes it read the latest committed data, like a read of chapter 25's but without locks. (Real systems often offer a faster-moving snapshot, one per statement, as the default level `READ COMMITTED`. ByoDB has only the stable one.)

### 4. Visibility

The rule for one version is short, and it is the heart of the chapter. A version is **visible** to a transaction `me` with a snapshot `S` when its creator counts and its deleter does not:

```
function ended_before(x, S):
    return x < S.horizon and x not in S.in_progress

function visible(v, me, S):
    if v.xmin != me and not ended_before(v.xmin, S):
        return false                        # created by someone whose work I must not see
    if v.xmax == 0:
        return true                         # nobody has deleted it
    if v.xmax == me:
        return false                        # I deleted it myself
    return not ended_before(v.xmax, S)      # visible unless the deletion is in my snapshot
```

![The visibility rule as a chain of three questions](figures/ch26-visibility.svg)

*Figure 26.4. The visibility rule. A version is invisible if its creator is a stranger to the snapshot, or if a deleter belongs to it.*

A transaction sees its own changes (`xmin == me`) and does not see the rows it has deleted (`xmax == me`). It does not see a version created by a transaction in progress or by a later one, and it does see a version deleted by one of those: the deletion has not happened, as far as the snapshot is concerned.

Look at what the rule does to an `UPDATE` by transaction 40 (Figure 26.2). The old version has `xmax = 40` and the new one has `xmin = 40`. A reader whose snapshot includes 40 (40 ended before it) sees the new one and not the old one; any other reader sees the old one and not the new one. **Exactly one of the two is visible to every transaction.** The same holds for the chain of versions of a row that has been updated many times: at most one is visible to a given snapshot, and that is how a scan returns each row once.

Every read path applies the rule: a table scan tests each version it reads, and an index scan or lookup fetches the version for each entry it finds and tests it (an entry for an invisible version is skipped). The test needs only the header of the version and the snapshot; it reads no other page.

### 5. Writing

#### 5.1 What a writer may do

Readers need nothing but the visibility rule. Writers need one more: they must not stack their changes on a row that another transaction has already changed. Consider two transactions that both read `v = 10` and both run `UPDATE ... SET v = v + 1`. Without a rule each creates a new version from the old one, and one increment is lost (chapter 25's lost update). The rule that prevents it is **first updater wins**: when a statement finds a row it wants to change (that is, a version visible to it), and that version already has an `xmax`, the statement fails with `ERR conflict`.

The `xmax` may belong to:

- a transaction **in progress**: the other writer has not finished. A locking engine would wait here. ByoDB **does not wait**: a wait needs a lock and a waits-for graph, and this chapter has neither. The second writer fails at once;
- a transaction that **ended after my snapshot**: the row has changed since my snapshot, and changing it now would apply my update to values I never read.

In both cases the version is visible to me (its deleter is not, or the version would be invisible), and in both cases the statement fails with the same answer. It leaves no trace: the conflict is detected **before** the statement changes anything, for all rows it found, so a statement that finds ten rows and conflicts on the ninth has changed none of them. The transaction is **not** aborted: it can go on (reading, or changing other rows) or roll back. Repeating the statement cannot help, because the snapshot is unchanged and the conflict is still there. Applications are expected to `ROLLBACK` and run the whole transaction again, the same pattern as a deadlock victim in chapter 25.

A statement in autocommit has a snapshot taken at its own start, and nothing can commit while it runs (the process executes one command at a time), so it can only conflict with a transaction that is still in progress.

#### 5.2 Statements

An `UPDATE` or `DELETE` runs in four steps, the first three of which change nothing:

```
found = rows visible to me that satisfy WHERE          # drain the scan first (Halloween, chapter 15)
for each version in found:
    if version.xmax != 0:  fail with conflict
check unique keys for the new versions                  # section 5.3
if I have no id yet: log BEGIN; my id = its LSN         # before any new version, whose xmin is my id
for each version in found:
    (UPDATE) store a new version, add its index entries
    set version.xmax = my id
```

An `INSERT` of several rows checks all keys first, then stores the versions.

Because no statement changes anything before its checks have passed, an error in a statement leaves the database as it was before the statement. The chapter 24 rule that a failed statement inside a transaction undoes only itself still holds, and still works the same way (section 7): the statement's records are the tail of the log, so they are undone physically and exactly.

#### 5.3 Unique keys with versions

When a statement creates a version whose unique key has no `NULL` in it, the database looks at **every stored version** that has this key, through the index, and decides what each means for the writer. The rows the statement itself replaces are skipped. For each other version:

| The version has | Meaning for the writer |
|---|---|
| a deleter that is **me** | ignore: I deleted it, the key is free for me |
| a deleter **in progress** (another transaction) | `ERR conflict`: the key may come free, but it is not free yet |
| a deleter that **ended**, and my snapshot **still shows** the version | `ERR conflict`: the key was freed after my snapshot; I still see the row and may not recreate it |
| a deleter that **ended**, and my snapshot does not show the version | ignore: it is gone, and I never saw it |
| no deleter, created by **me or by an ended transaction** | `ERR constraint`: the key is taken |
| no deleter, created by a transaction **in progress** | `ERR conflict`: whether the key is taken depends on its outcome |

The first line of the "ended" rows is the one that surprises: why may a transaction not reuse a key whose row was deleted, committed, by somebody else? Because its snapshot still contains the old row, and a transaction that sees both the old row and a new one under the same primary key has a table in which the key is not unique. The rule keeps the invariant that **every snapshot sees each unique key at most once**, at the price of one extra `ERR conflict` for a transaction that has to start again.

A primary key or unique index that is violated in a way that could change when another transaction ends answers `conflict`, and one that cannot answers `constraint`. The distinction lets an application tell "you must fix your data" from "try again".

### 6. What snapshot isolation guarantees

Chapter 25's table of anomalies, read against snapshot isolation (SI):

| Anomaly | Under SI |
|---|---|
| Dirty write, dirty read | impossible: uncommitted versions are invisible to others, and a second writer of a row fails |
| Non-repeatable read | impossible: the snapshot does not change |
| Phantom (a range query returns different rows the second time) | impossible **for reads**: the snapshot contains the same set of versions. A transaction may still insert into a range another transaction read, which is the way write skew arises |
| Lost update | impossible: the second updater of a row fails |
| **Write skew** | **possible** |

In **write skew** (Figure 26.5) each of two transactions reads a set of rows, then changes a **different** row on the strength of what it read, and together the changes break a rule that each transaction preserved on its own. The textbook case is two doctors on call: the rule says "at least one is on call"; each checks that the other is, and each goes off call. The rows written are different, so first-updater-wins finds no conflict, and both commit.

![Two transactions read the same state, write different rows, and break a rule together](figures/ch26-write-skew.svg)

*Figure 26.5. Write skew. Each snapshot was taken before the other commit, each update touches its own row, and the final state, zero doctors on call, is the result of no serial order.*

Snapshot isolation is therefore **not serializable**, although it is often called "repeatable read" or even "serializable" (Oracle's `SERIALIZABLE` is snapshot isolation). It matters only when a transaction's decision depends on rows it does not write. The remedies are to make the dependence a conflict (every transaction that relies on the rule also updates a shared "guard" row, or reads with `SELECT ... FOR UPDATE`) or to detect the dangerous pattern, as PostgreSQL's serializable mode does. ByoDB takes neither; the harness documents the anomaly with a script.

### 7. Undo without the writer lock

Chapter 25 admitted one writer at a time because rollback restored page bytes. With many writers whose records interleave in the log, restoring the old bytes of one transaction would undo the work that others did on the same pages. Three things replace it.

**Rollback is logical.** Every row change a transaction makes goes on its **undo list**: "I created the version at RID r of table t" or "I set `xmax` on the version at RID r". `ROLLBACK` walks the list backwards and applies the inverse, using the ordinary heap and index operations, which are logged like any other change: a version it created is deleted from the heap and from every index, and an `xmax` it set is cleared. The page changes are **new** records and nothing is restored from before-images; the pages may have changed arbitrarily since, and that does not matter, because the undo works on versions, not on bytes. Then `ABORT` (with the transaction's id) is logged. After it, the transaction has left no trace, which is exactly why "ended and not in progress" means "committed" in section 3.

This is what chapter 25 called logical undo. It costs a write for every change of the transaction, and is why rolling back is as expensive as the work was. PostgreSQL avoids that cost by leaving the dead versions in place and recording that the transaction aborted (its commit log): rollback is instant and the removal is `VACUUM`'s problem. ByoDB's choice keeps the visibility test free of a status lookup.

**A failed statement is still undone physically.** The statement's changes are the tail of the log, because the process runs one command at a time and nothing interleaves with it, so chapter 24's page-level undo of "the records since this statement began" is exact. This is a property of ByoDB's single-threaded design. A multi-threaded engine has to treat a statement as a sub-transaction with its own undo list. ByoDB also drops the statement's entries from the transaction's undo list.

**Log units.** Chapter 21's recovery undoes "the records after the last `COMMIT` or `ABORT`". Under MVCC a `COMMIT` of one transaction does not delimit another's work, so every **statement** that changed something ends with an **end marker**. An autocommit statement ends with its `COMMIT`; an explicit transaction's statement ends with a new record, `STMT`; `COMMIT` and `ABORT` end the unit that contains them. **Recovery** now works like this:

1. **Analysis.** Find the checkpoint and the **unfinished statement**: the records after the last end marker. Also find the **open transactions**: ids that have a `BEGIN` record and no `COMMIT` or `ABORT` with their id.
2. **Redo.** As before: repeat history from the checkpoint.
3. **Undo of the unfinished statement.** As before, physically with before-images and compensation records. This is the tail of the log, so nothing was written after it.
4. **Rollback of the open transactions.** When the engine is up, scan every table. A version whose `xmin` is the id of an open transaction is deleted (with its index entries); an `xmax` that names one is cleared. Log an `ABORT` for each id and flush.

![A log with two transactions interleaved, a crash in the middle of a statement, and the two kinds of undo that follow](figures/ch26-log-units.svg)

*Figure 26.6. Statement units in the log. The unfinished statement at the tail is undone physically; the transaction it belonged to, still open, is rolled back logically by a scan.*

The scan of step 4 reads every page of every table, which is slower than chapter 21's undo of a bounded tail. A real engine pays for this with a per-transaction chain of log records and undoes only what the transaction changed. The scan is simple and correct, and for a database that rarely crashes, adequate. A crash **during** step 4 is harmless: its records are an unfinished unit that the next start undoes physically, and the transaction is still open in the log, so the scan runs again.

**Checkpoints.** A checkpoint truncates the log. To keep "open transactions" recoverable from the log, a checkpoint is refused (`ERR txn`) while any transaction has made changes and not ended, and the automatic checkpoint waits. This is chapter 24's rule, widened from "one open writer" to "any".

### 8. VACUUM

Dead versions are garbage. A version is **dead** when its deleter has ended: no new transaction will see it. It may still be visible to an **old snapshot**, one taken before the deleter ended. A dead version can be removed only when **no open snapshot sees it**, which is the case when every open snapshot agrees that its deleter ended before the snapshot:

![Five versions and two open snapshots: which are removed, kept, or live](figures/ch26-vacuum.svg)

*Figure 26.7. What `VACUUM` may remove. A version is removed when its deleter ended before every open snapshot. A deleter that is in progress, or newer than the oldest snapshot's horizon, keeps the version.*

```
VACUUM(table):
    snapshots = the snapshots of the open transactions, and my own
    for each stored version v of the table:
        if v.xmax != 0 and v.xmax is not in progress
           and ended_before(v.xmax, S) for every S in snapshots:
            delete v's index entries, then delete v from the heap
```

The index entries must go first. An index entry that outlived its version would point to a RID that the heap may reuse for a different row. `VACUUM` is a statement, with `VACUUM <table>` for one table; it answers `OK <n>` with the number of versions removed. It runs outside a transaction (inside one, its own snapshot would hold back the versions it is trying to remove). It frees the space inside the pages. The pages themselves stay in the table (ByoDB's heap never gives a page back while the table exists), so a scan still reads them, and the space is reused by later versions: the file stops growing, it does not shrink. Real systems give back empty pages at the end of a table, and rewrite a table to compact it (`VACUUM FULL`, `CLUSTER`).

**The oldest snapshot decides.** An open transaction keeps every version it can see. A report that runs for an hour stops `VACUUM` from removing anything deleted during the hour, and every table that is updated meanwhile grows. This is the **long-running transaction problem**, the best-known operational weakness of MVCC databases, and the reason monitoring systems alert on "oldest transaction age".

### 9. Schema changes, indexes and replicas

**Schema changes.** `CREATE` and `DROP` of tables and indexes change structures that other transactions' snapshots refer to. ByoDB runs them **alone**: outside a transaction (`ERR txn` inside one), and only when no other session has an open transaction (otherwise `ERR conflict`; nothing waits). `ANALYZE` and `VACUUM` also run outside a transaction but do not need the others to end. Chapter 25's `catalog` lock did this job with a wait; the new rule is a refusal. Because no old snapshot can exist when a schema change runs, a new index covers just the versions that have no deleter.

**Replicas.** A secondary applies the primary's log (chapter 22) and has no sessions that write, but it has readers, and a reader needs a snapshot. A secondary builds one from what it knows: its horizon is its `applied_lsn` plus one (every record applied so far has an LSN at or below it, so every id it knows is below the horizon), and the in-progress set is the transactions of the primary that have a `BEGIN` record in the applied log and no `COMMIT` or `ABORT`. Two consequences. A secondary applies a statement's records when the statement's end marker arrives (chapter 22's rule, with `STMT` as an end marker in mvcc mode, P.12.1), so it may hold versions of transactions that are still open on the primary, and it does not show them. And **a read-only transaction on a secondary is repeatable**: it takes a snapshot at `BEGIN`, and commits that arrive later are not in it. (Chapter 25 could not offer this.) A secondary that is **promoted** (chapter 23) rolls back the transactions that were in progress on the old primary by the scan of section 7; a transaction that never finished before a failover does not commit by accident.

One limit is inherited: a primary starts no **base snapshot** while a transaction with an id is open (chapter 24), since a snapshot of the data file would contain that transaction's versions with no way to say they are not committed. A secondary that needs a snapshot is served when the transaction ends; streaming the log to a secondary that needs no snapshot, such as a reconnecting one, continues as before, and the secondary hides the open transaction's versions by visibility.

A second limit is real and not handled. A replica applies the primary's `VACUUM` like any other change. If the primary removes a version that a read-only transaction on a replica still needs, the replica's snapshot loses data. PostgreSQL calls it a "recovery conflict" and offers a choice between delaying the replay and cancelling the query (`hot_standby_feedback`, `max_standby_streaming_delay`). ByoDB does neither; its replicas must not hold a transaction open across a `VACUUM` of the primary.

## Performance

### 1. The cost of a version

A version is the row plus 16 bytes of header, plus the slot entry (chapter 4's eight bytes). For a 40-byte row the slotted page uses 48 bytes without MVCC and 64 with it, so a 4096-byte page holds `floor(4032 / 48) = 84` rows and `floor(4032 / 64) = 63` versions: a quarter fewer rows per page, and a table a third larger. The wider the rows, the smaller the relative cost. Real systems pay the same: PostgreSQL's tuple header is 23 bytes, and InnoDB keeps a 6-byte transaction id and a 7-byte rollback pointer in every row.

The second cost is the update itself. ByoDB writes the new version as a whole new record and an entry in **every** index; the only in-place write is the old version's `xmax`. An update costs about **two heap writes plus one write per index**, against chapter 25's one heap write plus index writes only for changed keys. (PostgreSQL's heap-only tuples and InnoDB's in-place update both exist to avoid the index writes.)

### 2. Version bloat

Without `VACUUM`, a table that has had `R` rounds of "update every row" holds `R + 1` versions per row. A full scan reads every heap page, so its cost grows with `R`:

```
heap pages        ≈ (R + 1) × P0           P0 = pages of the table with no dead versions
scan reads        ≈ (R + 1) × P0           every page, dead versions included
index entries     =  (R + 1) × N            one per version, N rows
```

The harness checks these numbers: after four rounds over a table of 240 rows a cold scan reads between 0.85 and 1.25 times `5 × P0` pages, and the primary-key index holds exactly `5 × 240` entries. `.stats table` shows the versions directly: `live_versions` = 240, `dead_versions` = `R × 240`.

With `VACUUM` after each round the space of the dead versions is reused by the next round's new ones. The table settles at about `P0 × (1 + u)` pages, where `u` is the fraction of rows updated between two vacuums (all of them here, so about two times `P0`); the file stops growing after the first rounds, which is what the harness asserts. Without `VACUUM` the file grows by about `P0` pages per round for as long as the updates continue. `VACUUM` removes versions and index entries, but **it does not shrink the file or make a scan cheaper** (the scan still reads the pages); only the next update benefits. The cost of the vacuum itself is a read of the whole table and the writes of everything it removes: about `P` page reads plus one write per page that had a removed version, plus the index changes (each removed entry is a B+tree delete, chapter 9).

How often to vacuum is a trade. Rarely: the table and its indexes are bigger than they need be, scans are slower, and each vacuum has more to do. Often: every vacuum reads the whole table to find a few dead versions (PostgreSQL's *visibility map* records which pages have none, and `VACUUM` skips them; ByoDB has no map).

### 3. Lookups with dead versions

An index lookup of a key reads the entries of **all** its versions, which are adjacent in the leaf chain (usually one leaf, but a run of entries can straddle a leaf boundary), and fetches each version to test it. For a key with `d` dead versions, on a cold pool:

```
reads  ≤  height + (d + 2)               index path, one more leaf if the run straddles a boundary,
                                         plus one heap page per version
```

The per-version term is a worst case: versions on the same page cost one read between them. The harness measures it with a key updated 12 times: at most `height + 14` reads before `VACUUM` and at most `height + 2` after it. Every update of a hot row adds to the price of every later read of it until `VACUUM` runs. A workload that updates a few rows very often (a counter, a queue head) is the worst case for MVCC, and the standard remedies are to vacuum those tables often, or to keep the counter somewhere else.

### 4. Long transactions and the horizon

The oldest open transaction defines a horizon behind which `VACUUM` removes nothing: the garbage that cannot be collected is **everything deleted since it began**. A report that runs for ten minutes on a table updated a thousand times a minute pins ten thousand dead versions, plus their index entries. The harness opens a transaction, runs three rounds of updates with `VACUUM` after each, checks that nothing is removed (`OK 0` each time) and that everything goes at once when the transaction ends. Real systems report the age of the oldest transaction, and some cancel it (`idle_in_transaction_session_timeout` in PostgreSQL).

### 5. What nothing waiting buys, and what it costs

In the locking engine a reader of a row under a writer waits for the whole transaction. Under MVCC **no read ever waits**, and no write waits for a read. Two writers of the same row do not wait either: one of them fails, and the work it did is lost. If two concurrent transactions each update `m` of `K` rows at random, the probability that they collide is about `m² / K`. For a large table and short transactions that is negligible, and MVCC wins by the whole cost of waiting. For a small table of hot rows (an account counter) every transaction conflicts with the one before it and the retry rate dominates; locking handles that case better, because a waiter at least does not redo its work.

### 6. What real systems do

- **PostgreSQL** stores versions in the heap like ByoDB, with `xmin` and `xmax` in the tuple header and a **commit log** (`pg_xact`) that records whether each transaction committed. Rollback is therefore instant (the transaction is marked aborted and its versions are dead on sight), and every visibility test may look up a transaction's status (cached by "hint bits" set in the tuple). Heap-only tuples avoid index writes for updates that do not touch indexed columns, `autovacuum` runs `VACUUM` in the background, and a 32-bit transaction id needs periodic **freezing** to avoid wraparound. Its `REPEATABLE READ` is snapshot isolation, and `SERIALIZABLE` adds predicate-lock tracking that aborts transactions in a dangerous pattern.
- **InnoDB** (MySQL) updates the row **in place** and keeps the old value in the **undo log**; a reader that needs an old version rebuilds it by following the row's rollback pointer. Dead versions are old undo records, removed by the **purge** thread. The table does not grow, the undo log does, and reading an old version costs a walk through the chain.
- **Oracle** works like InnoDB, with undo segments and "snapshot too old" errors when the undo a long query needs has been reused. **SQL Server** is a locking engine by default and offers snapshot isolation through a **version store** in `tempdb`. **SQLite** in WAL mode gives each reader a snapshot as of its start (the WAL position is its horizon) with a single writer.

## Project

This section is normative. The harness checks exactly what is written here, in the order a test would meet it. Everything is about `--concurrency mvcc`; P.11 states what stays as before.

### P.1 What to build

1. The flag **`--concurrency locking|mvcc`** (P.2).
2. **Versions** with a creator and a deleter, **transaction ids** and **snapshots** (P.3), and the **visibility rule** in every read path (P.4).
3. **Write conflicts** and unique keys over versions (P.5).
4. **Rollback by undo list**, statement atomicity, `.txn status` (P.6).
5. The rules for **schema changes and the other writing commands** (P.7).
6. **`VACUUM`** (P.8) and the version counts in `.stats table` (P.9).
7. **Recovery** with open transactions, new record types, checkpoints (P.10), and **replicas** (P.12).

New flag value: `mvcc` (the flag existed since chapter 1). New SQL statement behavior: `VACUUM [t]`. New `.stats table` keys: `live_versions`, `dead_versions` (mvcc only). New log record type: `STMT`. New answer: `ERR conflict`.

### P.2 The mode

1. `--concurrency` is `locking` (the default) or `mvcc`. Any other value, including an empty one, is refused at startup (a message on stderr, exit code non-zero), as every flag is.
2. A database must always be opened with the mode it was used with: the row formats differ. ByoDB does not record the mode; the harness never mixes them.
3. With `mvcc` **nothing is locked and nothing waits**: no statement answers `WAIT`, no command answers `ERR txn: session busy`, `.locks` answers a bare `OK`, and `lock_grants`, `lock_waits`, `deadlocks` in `.stats` stay 0. There is no `writer` lock: any number of sessions may have uncommitted changes. Chapter 25's sessions (`.session`) work as before.

### P.3 Versions, ids and snapshots

1. The rows of user tables (and only those; the catalog, the indexes and the statistics are stored as before) are versions with the 16-byte header of Concepts 2. The layout is recommended, not tested.
2. A transaction's **id** is the LSN of its `BEGIN` record, which is written (as in chapter 24, with the id as its `u64` payload) just before the transaction's **first row change**: the first `INSERT`, `UPDATE` or `DELETE` that finds or makes a row to change. A transaction that has only read, or whose statements all failed before changing a row, has no id and writes no record. An autocommit statement that changes rows gets an id the same way.
3. A **snapshot** is a horizon (the last LSN, plus one, when it is taken) and the set of ids of the transactions of the other sessions that have an id and have not ended. `BEGIN` takes the snapshot of the transaction; a statement outside a transaction takes one at its start.
4. A transaction **ended before** a snapshot if its id is below the horizon and not in the set. Every transaction that has ended and is not in progress has committed (P.6.3).

### P.4 Visibility

1. A version is visible to a transaction with id `me` (0 if it has none) and snapshot `S` exactly by the rule of Concepts 4: its `xmin` is `me` or ended before `S`, **and** its `xmax` is 0, or is not `me` and has not ended before `S`.
2. Every read applies it: `SELECT` through a table scan or an index scan, joins (including the index nested-loop join), `UPDATE` and `DELETE` (to find their rows), `ANALYZE` (which counts visible rows), `.scan`, `.lookup`, and the checks of `.update` and `.delete`.
3. An index scan returns a row only through an entry whose version is visible; a key whose versions are all invisible returns no row. A **range or equality** query gives the same answer as a table scan with the same condition, for every snapshot.
4. `.lookup` fetches every version (the covering-index shortcut of chapter 10 is not taken, so `heap_reads` counts one per entry examined, visible or not).
5. A transaction sees its own changes: rows it inserted, its new versions of rows it updated, and not the rows it deleted.
6. A snapshot never changes while its transaction is open: repeating a statement returns the same rows, **except** for the transaction's own changes.

### P.5 Writes and conflicts

1. **Finding rows.** `UPDATE` and `DELETE` find their rows through a snapshot as in P.4, reading everything before changing anything. If any of the rows found has a non-zero `xmax` (whoever's it is, in progress or ended), the statement answers **`ERR conflict`** and changes nothing, **before** the unique-key checks of 3. Zero rows found is `OK 0`.
2. **Changing rows.** `DELETE` sets `xmax` to the id of the transaction (taking an id first if it has none). `UPDATE` stores a new version with the new values, adds an entry for it in **every** index of the table, and sets `xmax` on the old version. An `UPDATE` stores a new version for every row it finds, even one whose values do not change.
3. **Unique keys.** An `INSERT`, or an `UPDATE` that creates a version with a key (primary key or unique index, no `NULL` in it) that differs from the old version's, is checked against **every stored version** with that key, not counting the rows the statement replaces, by the table of Concepts 5.3: a version deleted by the writer: ignore; deleted by a transaction in progress, or by one that ended while the writer's snapshot still shows the version: `ERR conflict`; deleted by one that ended, and invisible to the writer: ignore; not deleted, created by the writer or an ended transaction: `ERR constraint`; not deleted and created by a transaction in progress: `ERR conflict`. A key that occurs twice in one statement is `ERR constraint`. A primary key column that is `NULL` is `ERR constraint` as before.
4. **Atomicity.** A statement that answers an error changes nothing, as in chapter 24: the transaction stays open, and the statement's own changes, if any were made before the failure, are undone (and removed from the undo list, P.6.2). In autocommit the failed statement is its own aborted transaction.
5. **Write skew is allowed.** Two transactions that read the same rows and write different rows both commit, whatever each of them read (Concepts 6; the harness documents it with a script).
6. `INSERT` never conflicts with a row of another key, and a statement never waits.

### P.6 Transactions

1. `BEGIN` takes the snapshot (P.3.3) and writes no record. `COMMIT` of a transaction that has an id appends `COMMIT` with that id, flushed before the reply (P.10); of one that has none it appends nothing. `COMMIT`, `ROLLBACK` and nested `BEGIN` errors are as in chapter 24 (`ERR txn`).
2. Each session keeps an **undo list**: one entry per version it created, and one per `xmax` it set (so an `UPDATE` of one row adds two). A failed statement removes its own entries.
3. **`ROLLBACK`** performs the inverse of every entry, newest first, as ordinary logged changes (delete the version and its entries in every index; clear the `xmax`), then appends `ABORT` with the transaction's id (if it had one). Afterwards the transaction has left nothing: no version it created, no `xmax` it set. A transaction that is not in progress has therefore committed. Leaving the process with a transaction open (`.exit`, end of input) rolls it back.
4. **`.txn status`** answers for the current session, with the same eight keys as chapter 24: `active`; `txid` and `first_lsn`, both **the transaction's id** (0 if it has none yet); `records`, the **length of the undo list**; and, for the whole process, `commits`, `rollbacks`, `statement_undos` (failed statements that had changes to undo) and `undo_records` (changes undone, by rollback and by statement failure).
5. Chapter 24's `ERR txn` for `.checkpoint` while a transaction with changes is open now applies to **any** session (P.10.4).

### P.7 Schema changes and the other writing commands

1. **Schema changes** (`CREATE TABLE`, `DROP TABLE`, `CREATE INDEX`, `DROP INDEX`, and `.table create|drop`, `.index create|drop`): inside a transaction, `ERR txn`; outside one, if any **other** session has a transaction open (with or without changes), `ERR conflict`; otherwise they run as chapter 24 describes, as their own transaction. A new index contains an entry for every version that has no deleter.
2. **`ANALYZE`** and **`VACUUM`**: inside a transaction, `ERR txn`. Otherwise they run, whatever the other sessions are doing.
3. The row commands of chapters 7 and 10 (`.insert`, `.update`, `.delete`) follow the rules of this chapter: `.insert` is an `INSERT` (it prints the RID of the new version), `.delete` and `.update` take a RID of a version visible to the session (otherwise `ERR name`) and follow P.5.1 to P.5.4 (`.update` stores a new version at a new RID and prints a bare `OK`).
4. The other commands that write (`.page`, `.slot`, `.heap`, `.btree`, `.hash`: those with a writing subcommand) answer `ERR txn` inside a transaction, and otherwise run as their own transaction.
5. A command that is refused changes nothing and writes nothing to the log.

### P.8 `VACUUM`

1. `VACUUM` and `VACUUM <table>` (an unknown table is `ERR name`) answer **`OK <n>`**: `n` is the number of versions removed. It runs outside a transaction (P.7.2).
2. It removes a version if the version's `xmax` is not 0, is not the id of a transaction in progress, and **ended before the snapshot of every open transaction and of the `VACUUM` itself**. Each removed version's entries in every index go with it. It removes nothing else.
3. After a `VACUUM` with no other transaction open, a table has no dead version (P.9), and its index entries number exactly its live versions.
4. The space freed is used by later versions: a loop of "update every row; `VACUUM`" does not grow the file. The file does not shrink.
5. Visible answers do not change: a `SELECT` before and after returns the same rows.

### P.9 `.stats table`

In mvcc mode `.stats table <t>` (chapter 19) gains two rows, printed **after** the rows it printed before (after `analyzed=false` alone if the table has no statistics, otherwise after the column rows):

```
| live_versions=<n>
| dead_versions=<n>
```

`dead_versions` is the number of stored versions whose `xmax` is not 0 and not the id of a transaction in progress; `live_versions` is every other stored version (including those deleted by a transaction in progress). The command reads the table. In locking mode these two keys do not appear. The sum is the number of stored versions.

### P.10 Log, recovery and checkpoints

1. The log gains **`STMT`** (type 13, empty, `-` as its page in `.wal dump`): written at the end of a statement of an open transaction that changed pages. `COMMIT` and `ABORT` of an mvcc transaction carry the transaction's **id** as a `u64` payload. A `COMMIT` or `ABORT` without a payload ends the unit of a command that is not a transaction (a `.heap insert`, say). The harness reads these records only through `.wal dump` (type names, `BEGIN`'s LSN equal to the transaction's id).
2. An autocommit statement ends with `COMMIT` (with its id, if it made one) flushed before the reply; a failed one, with `ABORT`.
3. **Recovery** (Concepts 7): analysis finds the unfinished statement (the page-changing records after the last `COMMIT`, `ABORT`, `STMT` or `TIMELINE`) and the open transactions (a `BEGIN` id with no `COMMIT` or `ABORT` of that id); redo as in chapter 21; the unfinished statement is undone physically; then every open transaction is rolled back logically by a scan of every table, and its `ABORT` is logged and flushed before the first command is read.
4. **Checkpoints** (`.checkpoint` and the automatic one) are refused (`ERR txn`) and skipped while **any** session has a transaction with an id that has not ended.
5. After a crash only committed transactions exist: a transaction that had not committed leaves **no version, no index entry and no `xmax`**, and its unique keys can be used again. A transaction whose `COMMIT` was acknowledged is complete.
6. **Fault flags.** The fault-injection flags of chapter 21 work as before and count the same events. A crash between a statement's last record and its `STMT` or `COMMIT` marker leaves an unfinished unit, which recovery undoes physically (P.10.3).

### P.11 What stays as before

In the default mode, chapters 1 to 25 hold unchanged (a secondary's batch rule changes only in mvcc mode, P.12.1), with two exceptions: `VACUUM` and `VACUUM <table>` are accepted (an unknown table is `ERR name`), remove nothing and answer **`OK 0`** (chapter 15 left their answer open); and `--concurrency` rejects every value but its two. The `.stats table` keys of P.9 are not printed.

### P.12 Replicas

1. A secondary of an mvcc primary (both started with `--concurrency mvcc`) applies the log as chapter 22 says, with one change: in mvcc mode `STMT` ends a batch like `COMMIT` and `ABORT` do (chapter 22 P.3.2, and the start-up cut of P.3.5), so a secondary applies every record up to the last end marker it has received; visibility, not delayed apply, hides open transactions (chapter 24 P.10.1, which applies a transaction at its `COMMIT` or `ABORT`, is the rule of the default mode only). It also keeps the set of ids of the primary's transactions that have a `BEGIN` and no end in what it has applied (restored from its log after a restart).
2. A session on a secondary takes its snapshot as in P.3.3 with the horizon `applied_lsn + 1` and that set. A statement on a secondary therefore never shows a version of a transaction that has not committed on the primary, and a transaction opened with `BEGIN` on a secondary reads one snapshot: later commits of the primary, applied meanwhile, are invisible to it and visible to a statement outside a transaction.
3. **`.promote`** (chapter 23) rolls back the transactions in the set as in P.10.3, and appends their `ABORT` records; afterwards the new primary holds only committed versions and accepts writes to the keys those transactions had touched.
4. Chapter 24's rule holds unchanged: the primary starts no base snapshot while any transaction with an id is open; log streaming to a secondary that needs no snapshot continues. A secondary restarted meanwhile still hides the open transaction's versions.

### P.13 Example session

A reader keeps its snapshot while a writer commits; a second writer loses; a rolled-back transaction leaves nothing; `VACUUM` removes what is dead.

```
> CREATE TABLE acct (id INTEGER PRIMARY KEY, bal INTEGER)
OK
> INSERT INTO acct VALUES (1, 100), (2, 200)
OK 2
> BEGIN
OK
> SELECT bal FROM acct WHERE id = 1
| 100
OK 1 rows
> .session 2
OK
> BEGIN
OK
> UPDATE acct SET bal = 150 WHERE id = 1
OK 1
> .session 3
OK
> UPDATE acct SET bal = 175 WHERE id = 1
ERR conflict: row 9:0 of acct was changed by another transaction
> .session 2
OK
> COMMIT
OK
> .session 1
OK
> SELECT bal FROM acct WHERE id = 1
| 100
OK 1 rows
> UPDATE acct SET bal = bal + 1 WHERE id = 1
ERR conflict: row 9:0 of acct was changed by another transaction
> ROLLBACK
OK
> SELECT bal FROM acct WHERE id = 1
| 150
OK 1 rows
> .stats table acct
| analyzed=false
| live_versions=2
| dead_versions=1
OK
> VACUUM
OK 1
```

## Validation

```
python3 harness/run.py --cmd "<your launch command>" --chapter 26
python3 harness/run.py --cmd "<your launch command>" --through 26
```

`--chapter 26` runs the scripts and tests below, all with `--concurrency mvcc` except the two that say otherwise; `--through 26` runs chapters 1 to 25 again, which must be unchanged.

**Scripted scenarios** (`.dbt`; deterministic, because every command travels over one stdin):

- `snapshot`: a reader keeps its snapshot through another session's insert, update, delete and commit; uncommitted and rolled-back changes are never seen by others; nothing waits and `.locks` is empty.
- `conflict` and `unique`: first updater wins for `UPDATE` and `DELETE`, in progress or committed since the snapshot, and a conflicting statement changes none of its rows; the table of Concepts 5.3 for primary keys and a unique index.
- `writeskew`: the two doctors both commit, and the same schedule over one row conflicts.
- `rollback` and `indexes`: `ROLLBACK` leaves tables and indexes as before (`.lookup`); a failing statement undoes only itself; a transaction open at a graceful restart is rolled back; index scans, `EXPLAIN` and `.lookup` return the rows the snapshot shows, under the keys it had then.
- `vacuum`: `live_versions`, `dead_versions` and the answers of `VACUUM` after each step; an open snapshot, or a deleter in progress, holds versions back.
- `ddl` and `meta`: schema changes refused inside a transaction and while another session has one open; a new index without the dead versions; the row commands under snapshots; `.btree`, `.heap`, `.page`, `.hash` and `.checkpoint` refused as P.7 and P.10 say.
- `crash`: a crash with three sessions, two in the middle of a transaction; afterwards only the committed state exists (rows, index entries, version counts) and the aborted transactions' keys are free.

**Python tests:**

- `test_si`: a **model of snapshot isolation** (the rules of this chapter restated over explicit versions) is run beside the database. Three or four sessions run random transactions (point reads, sums, updates of one row or a group, inserts, deletes; explicit and autocommit; committing and rolling back), interleaved at random, with `--page-size 1024 --pool-size 8` and a secondary index in one configuration. Every answer, including every `ERR conflict` and `ERR constraint`, must equal the model's; at the end the table and the numbers of live and dead versions must equal the model's; `VACUUM` must remove exactly the dead versions; and all of it again after a restart. A second test runs the same workloads with three SIGKILLs in the middle of them: after each, the table equals the model with every open transaction rolled back.
- `test_versions`: the Performance numbers: after rounds of updates the version counts, the scan cost (`0.85 × (R + 1) × P0` to `1.25 × (R + 1) × P0` reads), the index entries; the cold-lookup bound `height + d + 2` for a key with `d` dead versions and `height + 2` after `VACUUM`; page counts that grow without `VACUUM` and plateau with it; an old snapshot that holds back every `VACUUM` and releases all at once.
- `test_replica`: a primary and a secondary; the secondary shows only committed transactions, whatever the log it has applied holds; a read-only transaction on the secondary is repeatable; `.promote` rolls back the primary's open transactions; a restarted secondary still hides an open transaction.
- `test_log`: the records of P.10 in `.wal dump` (no record for a transaction that only reads or whose statements failed early; `BEGIN` at the id, `STMT` after each statement, `COMMIT` or `ABORT` at the end); a new version for every row an `UPDATE` finds; `.lookup` fetching every version (`heap_reads`); `.update` and `.delete` refusing a replaced version.
- `test_modes`: the flag's values; the default mode's behavior (a reader waits, `VACUUM` answers `OK 0`, no version keys); no locks in mvcc; `.txn status`.

**Tips.** `--verbose` prints every command and answer, `--seed` reproduces a random run, `--keep-data` keeps the data directory. If `test_si` reports a mismatch it names the session, the statement and both answers. The usual causes: a visibility test that treats a transaction's own `xmax` as a stranger's; a conflict check made after the first row was changed; an `UPDATE` that stores no new version when the values are equal; a unique check that looks at the index entries and not at the versions; a rollback that restores bytes. A mismatch after the crash is almost always a version of an open transaction that recovery missed (its index entry, or an `xmax`), and `.stats table` (`live_versions`, `dead_versions`) shows it.

## Going further

- **Heap-only tuples.** When an update keeps every indexed column and the new version fits on the same page, chain the new version from the old one and add no index entry; scans follow the chain from the index's entry. What must `VACUUM` do to keep the chain?
- **A commit log.** Record in a small persistent table whether each transaction committed, and make rollback instant by leaving versions in place. What does the visibility test now cost, and when can the table be truncated? (PostgreSQL's *freezing*.)
- **Serializable snapshot isolation.** Track read-write dependencies between concurrent transactions and abort one when two consecutive dependencies form a cycle (Cahill et al.; PostgreSQL). Make `writeskew` fail.
- **`SELECT ... FOR UPDATE`** as a read that sets `xmax`-like marks, the standard repair of write skew by materializing the conflict.
- **A visibility map.** One bit per heap page: "every version on this page is live for everybody". Let `VACUUM` skip such pages and an index-only scan skip the heap fetch. Which operation clears the bit?
- **Waiting writers.** Replace the immediate `ERR conflict` for an in-progress `xmax` by a wait for the other transaction to end, then fail only if it committed. What do you need from chapter 25?
- **A transaction chain in the log.** Give every record a `prevLSN` and undo a transaction by following it, so that recovery does not scan the tables. Which of this chapter's tests have to change?
- **Returning pages.** Let `VACUUM` free the empty pages at the end of a table, and compare scans before and after.
- Reading: Bernstein and Goodman, *Concurrency Control in Distributed Database Systems* (1981), on multiversion concurrency control; Berenson et al., *A Critique of ANSI SQL Isolation Levels* (1995), on snapshot isolation and write skew; Cahill, Röhm and Fekete, *Serializable Isolation for Snapshot Databases* (2008); the PostgreSQL manual chapters "Concurrency Control" and "Routine Vacuuming"; Bruce Momjian's *MVCC Unmasked*.
