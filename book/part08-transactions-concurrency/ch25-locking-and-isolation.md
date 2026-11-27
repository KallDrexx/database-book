# Chapter 25. Locking and Isolation

## Where we are

![The ByoDB architecture with the transaction manager highlighted](figures/ch25-architecture.svg)

*Figure 25.1. The ByoDB architecture. This chapter adds the lock manager to the transaction manager. Every statement now passes through it before it touches a row.*

Chapter 24 made a transaction atomic, and it did so under a comfortable assumption: there was one connection. Nobody else could look at the half-finished state, so nothing needed hiding. Real databases have many clients, and this is where the "I" of ACID stops being vacuous. Two clients that run at the same time must not be able to see, or disturb, each other's unfinished work.

This chapter adds **sessions**, the **lock manager** and a **deadlock detector**. A session is a logical connection with its own transaction; there are several in one process, and the harness switches between them with `.session`. The lock manager gives the isolation guarantee that most people mean by the word: the transactions that commit behave as if they had run **one after another**. The price is that a statement sometimes has to **wait** for another session, and the interesting engineering is in how little waiting suffices, how a wait ends, and what to do when two sessions wait for each other forever.

There is one deliberate limit. Chapter 24's rollback restores page bytes, which is only exact if nobody else wrote the page in between. ByoDB keeps that rule true by letting **one session at a time hold uncommitted changes**; other sessions can read and wait, not write. Section 10 explains the trade and what removing it would take.

## Goals

By the end of this chapter you will be able to:

- name the concurrency anomalies (dirty read, non-repeatable read, lost update, phantom) and say which lock rule prevents each;
- explain serializability, and why **strict two-phase locking** makes the order of commits a valid serial order;
- implement lock modes `IS`, `IX`, `S`, `SIX` and `X` with their compatibility matrix, locks on a hierarchy (catalog, table, row), queues and upgrades;
- run several sessions in one process, make a blocked statement answer `WAIT`, and complete it later with tagged output;
- detect a deadlock with a waits-for graph, choose a victim, and roll its transaction back;
- predict the cost of locking in lock-table entries, waits and lost concurrency, and choose a lock granularity.

## Concepts

### 1. What can go wrong

Take two sessions and one account table. Each anomaly below is a schedule (an interleaving of operations) that a database with no isolation allows, with the name people give it.

| Anomaly | What happens | Example |
|---|---|---|
| **Dirty write** | T2 overwrites a value T1 has written but not committed | Both set `v`; T1 rolls back and restores a value that erases T2's change |
| **Dirty read** | T2 reads what T1 wrote and then T1 rolls back | T2 sees a balance that never existed |
| **Non-repeatable read** | T1 reads a row twice and gets two values | T2 commits an update between the reads |
| **Phantom** | T1 runs the same range query twice and gets different **sets of rows** | T2 inserts a row into the range between the runs |
| **Lost update** | Both read `v = 10`, both write `v + 1`, the final value is 11, not 12 | Read-modify-write without a lock |
| **Write skew** | Each reads two rows, each writes a different one, and together they break a rule that each preserved alone | Two on-call doctors both go off call because each saw the other still on |

The SQL standard defines four **isolation levels** by which of these they forbid: `READ UNCOMMITTED`, `READ COMMITTED`, `REPEATABLE READ` and `SERIALIZABLE`. The names are older than the implementations, and the implementations disagree (PostgreSQL's `REPEATABLE READ` is snapshot isolation, which still allows write skew). ByoDB offers one level, the top one, so that this chapter can concentrate on how it is achieved. Chapter 26 adds snapshot isolation, which is weaker and cheaper for readers, and the write skew in the table is its signature anomaly.

### 2. Serializability

The gold standard is **serializability**: a concurrent execution is correct if its result is the same as some serial execution of the same transactions, one after another, in some order. The application can then reason about one transaction at a time.

A schedule is a list of operations of several transactions, in the order the database ran them. Two operations **conflict** if they belong to different transactions, touch the same item, and at least one is a write. Swapping two adjacent non-conflicting operations changes nothing; swapping conflicting ones can change what a transaction reads. A schedule is **conflict-serializable** if repeated swaps of adjacent non-conflicting operations of different transactions turn it into a serial one. There is a mechanical test. Draw the **precedence graph**: a node per transaction, an edge from T1 to T2 whenever an operation of T1 conflicts with a later operation of T2. The schedule is conflict-serializable if and only if the graph has no cycle, and any topological order of the graph is an equivalent serial order.

Two things follow. First, the test tells what a lock manager has to guarantee: if every conflict is **ordered by who got the lock first**, and a transaction never lets go of a lock before it is done, the edges all point forward in time and the graph cannot have a cycle. Second, serializability constrains the **committed** transactions. What an aborted one saw does not matter for the final state, though a good system will also not show it nonsense.

### 3. Two-phase locking

The classic protocol is two lines long. A transaction must hold a **shared** lock to read an item and an **exclusive** lock to write it, and it is **two-phase**: it never acquires a lock after it has released one. The transaction therefore has a **growing phase** and a **shrinking phase**, with a single instant, the **lock point**, between them. Two-phase locking (2PL) produces only conflict-serializable schedules: order the transactions by their lock points and every conflict edge agrees with that order.

![Locks held over time: plain 2PL shrinks gradually, strict 2PL drops to zero at commit](figures/ch25-two-phase.svg)

*Figure 25.2. Two-phase locking and its strict form. In strict 2PL (here: every lock, shared ones too, held to the end) the shrinking phase is one step, at COMMIT or ROLLBACK.*

Plain 2PL still has a flaw. If T1 releases its exclusive lock on a row before it ends, T2 can read the new value; if T1 then aborts, T2 has read data that never existed (a dirty read), and T2 must abort too, and so on in a cascade. The cure is **strict 2PL**: hold **every** lock until the transaction ends, at `COMMIT` or `ROLLBACK`. ByoDB does exactly that. (Some texts call this *rigorous* or *strong strict* 2PL and reserve *strict* for holding only exclusive locks to the end; holding the shared locks too is what makes commit order a serial order.)

Strict 2PL has two pleasant consequences, both used by the test harness. Nobody ever reads uncommitted data, because the writer's exclusive lock outlives the data's uncommitted state; and no lock is released before the end, so every conflict is ordered the same way as the commits: **the order in which transactions commit is a serial order**. To check a concurrent run, replay the committed transactions one by one in commit order on a trivial model, and every answer they received must match. That is exactly what this chapter's randomized test does.

### 4. Lock modes

A **lock** is a permission on a **resource**, in a **mode**, held by a **transaction** (in ByoDB, by a session's transaction). Two modes carry the read/write idea:

- **S** (shared): the holder reads the resource. Any number of transactions may hold S together.
- **X** (exclusive): the holder reads and writes it. Nobody else may hold any lock on it.

The rest of the matrix comes from the next section. The table of which modes can be held **together** by different transactions is the **compatibility matrix**.

![The 5 by 5 compatibility matrix](figures/ch25-compatibility.svg)

*Figure 25.3. Compatibility of lock modes. A request is granted when it is compatible with every mode that other transactions hold on the resource and nobody is queued ahead of it.*

A transaction can ask for a lock it already holds in a weaker mode. This is an **upgrade**: from S to X, say, which succeeds only if no other transaction holds S on the same resource. The mode the holder ends up with is the weakest mode that covers both what it had and what it asked for, the **least upper bound**. The modes are ordered `IS < IX < SIX < X` and `IS < S < SIX`; `S` and `IX` are incomparable, and their least upper bound is `SIX`. Upgrades are where deadlocks like to start (section 8).

### 5. Granularity and intention locks

What is the resource? One extreme is the whole database: simple, and everything is serial. The other is every row, or even every value: maximal concurrency, and a lock table that can be larger than the data. The standard answer is a **hierarchy** of resources, locked at the level that fits the statement: a point lookup locks a row, a scan locks the table.

The trouble is how a transaction that wants the whole table (S, to scan it) learns that someone else holds an X lock on a row inside it. Checking every row would defeat the purpose. **Multi-granularity locking** solves it with **intention locks**. Before it locks a row, a transaction first locks every ancestor of that row in an intention mode:

- **IS** ("intention shared"): I will lock some rows below in S.
- **IX** ("intention exclusive"): I will lock some rows below in X (or S).
- **SIX**: I hold S on the whole resource and I will lock some rows below in X. This is what a scan that changes a few of the rows wants.

The matrix in Figure 25.3 is designed so that a coarse lock conflicts with exactly the intention that would announce a conflicting fine lock: a table-level S is incompatible with IX (someone is writing a row inside), but compatible with IS (someone is reading rows inside, which is harmless). A check at the table is therefore enough, and the fine locks only matter between transactions that touch the **same row**.

![Which locks a statement takes: a table with one line per kind of statement](figures/ch25-statement-locks.svg)

*Figure 25.4. The locks of each kind of statement (the normative table is P.4). Point accesses go through intention locks on the table; scans take the table itself.*

ByoDB's hierarchy has two levels, table and row, and two special resources, the catalog and the writer. The catalog is **not** an ancestor in the intention-lock sense: the rule "lock every ancestor in an intention mode before a row" applies to the table above the row. `IS` on the catalog means "I use the definitions, and they must not change"; it announces nothing about locks below it.

- the **catalog** (the set of table and index definitions): every statement takes `IS`, and a change of the schema takes `X`, so a `CREATE` or `DROP` waits for every open transaction and every transaction waits for it;
- a **table**;
- a **row**, named by its table and RID (chapter 5);
- the **writer** (section 10), a resource that exists only to be held by whoever has uncommitted changes.

### 6. Phantoms

Row locks protect the rows that exist. A range query also depends on the rows that **do not** exist: `SELECT ... WHERE id BETWEEN 15 AND 25` returns nothing for 22 because there is no row 22, and a concurrent `INSERT` of row 22 changes the answer. There is no row to lock, so row locks alone cannot prevent this **phantom**. The standard remedies, from precise to blunt:

- **Predicate locks.** Lock the condition `id BETWEEN 15 AND 25` itself. A writer whose new or old row satisfies a lock's predicate waits. This is exactly right and awful to implement: deciding whether two predicates overlap is hard in general, and every write must be tested against every predicate.
- **Key-range (next-key) locks.** A B+tree index has an order, so the "range" can be a set of **gaps** between adjacent keys. An index scan locks the keys it reads and the gaps between them, and an insert into a locked gap waits. InnoDB does this. It is precise for indexed predicates and still needs a fallback for scans that use no index.
- **Table locks.** A scan locks the whole table in S. An insert needs IX on the table, which conflicts. It prevents every phantom, including those of non-indexed predicates, and it also blocks inserts outside the range.

ByoDB takes the third: **a statement that is not a point access locks the table**. It is conservative (an insert of key 90 waits for a scan of 15 to 25) and trivial to get right, which makes it the right first implementation. One subtlety belongs to every scheme. **A point lookup that finds no row also depends on the absence**: if it took only a row lock it would find nothing to lock, and a later insert of that key would be a phantom. ByoDB's rule is that a point lookup that finds nothing locks the table in S (or SIX for a statement that would have changed the row). Predicate and key-range locks are in Going further.

### 7. The lock manager

The **lock manager** is a table from resource to two lists: the **holders** (transaction and mode) and a **queue** of waiting requests. It has three operations.

**Acquire(transaction, resource, mode).** Compute the target mode as the upgrade of whatever the transaction holds. If it equals what it holds, return. If the target is compatible with every **other** holder, and either the transaction is already a holder (an upgrade) or the queue is empty, grant it. Otherwise append the request to the queue (an upgrade goes ahead of the requests of non-holders, because the holder blocks them anyway), and the transaction waits.

**Release-all(transaction).** At the end of a transaction, remove every lock it holds and then, for every resource it touched, **promote**: take requests off the head of the queue in order and grant each one as long as it is compatible with the holders, stopping at the first that is not. The strict first-in-first-out order is **fair**: a stream of readers cannot starve a waiting writer, because a new reader queues behind the writer even though it would be compatible with the current readers. The cost is some concurrency.

**Wait-for bookkeeping.** For deadlock detection (next section) the manager must answer "whom does this waiting request wait for?": every other holder with an incompatible mode, and every earlier queued request with an incompatible mode.

![Life of a statement: locks, queue, waits-for search, WAIT, and the later wake-up](figures/ch25-wait-flow.svg)

*Figure 25.5. From request to wake-up. A statement that cannot get a lock waits with the locks it has; when a COMMIT or ROLLBACK releases locks, it is granted, runs again, and answers with a session tag.*

### 8. Deadlocks

If T1 waits for a lock that T2 holds and T2 waits for one that T1 holds, nobody will ever move. This is a **deadlock**, and any locking scheme that lets transactions take locks in different orders can produce one. The classic recipe is two sessions that each read a row and then both try to write it (Figure 25.6, the **lost update** of section 1, which locking turns into a deadlock), or two sessions that write two items in opposite order.

![Timeline of two sessions that read a row and then both update it](figures/ch25-lost-update.svg)

*Figure 25.6. A lost update becomes a deadlock. Both sessions hold S on the row; each wants X; each waits for the other's S.*

There are three ways to deal with a deadlock.

**Prevention** orders the transactions by age and decides on conflict who may wait. *Wait-die*: an older transaction may wait for a younger one, a younger one that would wait for an older one **dies** (aborts and restarts). *Wound-wait*: an older transaction **wounds** (aborts) a younger lock holder, a younger one may wait. Neither can form a cycle, and both abort transactions that were never in a deadlock.

**Timeouts.** Give up after a while. Simple, and the standard for distributed systems, but every long wait looks like a deadlock and every real deadlock burns the whole timeout.

**Detection.** Maintain a **waits-for graph**: a node per transaction, an edge from a waiter to each transaction it waits for. A cycle is a deadlock. Break it by choosing a **victim** to abort.

![Locks held and awaited, and the waits-for graph they give](figures/ch25-waits-for.svg)

*Figure 25.7. Two sessions deadlocked on two rows (left) and the waits-for graph with its cycle (right).*

ByoDB detects, at the one moment it can matter. A cycle can only appear when a **new waiting edge** appears, which happens when a request has to wait. So when a request is queued, search the waits-for graph from the requesting transaction: follow edges from it, and if the search returns to it, there is a cycle through it. Each search is a depth-first traversal of the waiting transactions, so a deadlock is found the moment it forms, and a system without deadlocks pays almost nothing, because only requests that wait pay the search.

The **victim** policy decides who loses the cycle. Real systems prefer the transaction that is cheapest to lose: the youngest, the one with the fewest locks, or, in InnoDB, the one that changed the fewest rows. ByoDB takes the simplest rule that is deterministic for a script: **the requester whose request closed the cycle is the victim**. That is the session whose command is being answered, so it gets `ERR deadlock`; its transaction is rolled back with chapter 24's rollback (every change undone, every lock released), and the others carry on. A cycle of three or more sessions works the same way. The victim's statement is **not** retried by the database: the application must start the transaction again, as with any error that rolled the transaction back.

### 9. Sessions and waiting in one process

A real server uses a thread or process per connection, and a blocked statement blocks its thread. ByoDB has a single loop that reads one command at a time (chapter 1), and the harness sends **every session's commands over the same stdin**. A session therefore cannot block in the usual sense. If it did, no later command would ever arrive to unblock it. The protocol (Appendix E.5) turns the wait into a state:

- the blocked statement answers with the status line **`WAIT`**, and the session is **waiting**: it holds the locks it already had, and any further command to it is `ERR txn: session busy`;
- the harness moves on to commands for other sessions, so the interleaving is deterministic;
- when a command ends a transaction and releases locks, the database grants the queue and **completes the waiting statements**. Their output is printed **after** the command's own reply, every line prefixed with `[s<n>] `.

How does a statement "complete later"? The simplest correct design, and ByoDB's, rests on one rule: **a statement takes every lock it needs before it changes anything**. A statement that cannot get a lock has changed nothing, so it can be abandoned, and when the lock is granted the database **runs the statement again from its start**: parse, bind, plan, lock, execute. Locks already granted are granted again at no cost (the transaction holds them), and the second run sees the database as it is now, which is what the statement should see. A reader that was blocked behind a writer sees the writer's committed values; a row that vanished in the meantime is simply not found. Real systems suspend the statement's execution instead of restarting it, and need locks acquired in the middle of execution; for a statement that reads before it writes (every `UPDATE` finds its rows first, chapter 15) the restart is just as correct and a lot simpler.

### 10. The one-writer rule

Chapter 24 undid a transaction by restoring bytes: a `PAGE` record holds the page's bytes before and after, and rollback writes the old bytes back. That is exact only if **no one else changed the page after the record**. Suppose T1 updates row 1 and T2 updates row 2 on the same page, and T1 rolls back. Restoring T1's before-bytes would restore row 2 to its old value and silently erase T2's change, even if T2 has committed. The bytes of the slot directory and the page header are shared by every row of the page, so the problem is not confined to rows that happen to be adjacent.

Every system with row-level concurrency therefore undoes **logically**. The undo of "insert row r" is "delete row r", the undo of "update row r" is "put the old value of r back", each performed as a new, logged operation on whatever the page looks like now. That needs a log record per row operation with enough information to invert it. A real system also adds a **prevLSN** chain linking one transaction's records through a log in which many transactions interleave, and an analysis phase that rebuilds the table of active transactions after a crash (chapter 24's Going further lists them; ByoDB itself gets by without them, see chapter 26). Index changes undo logically too, while B+tree splits stay done ("nested top actions").

ByoDB avoids the whole apparatus with a **rule**: at most one session has uncommitted changes at a time. A transaction takes the special resource **`writer`** in mode X before its first change and holds it to its end, like every lock. A second session that wants to change anything waits for the writer lock, even for a row the first session never touched. Everything chapter 24 built stays exactly true: the log of an open transaction is contiguous (nothing else writes it), its undo list is a plain list, recovery has at most one loser, and a crash or a replica sees the same record sequences as before.

What the rule costs is **write concurrency**. Writers run one after another; what still runs in parallel are readers, with each other and with the writer, whenever they touch other rows. The lock manager's row and table locks therefore still do real work between a reader and the writer, and between readers that later want to write (the deadlocks of Section 8). Chapter 26 lifts the rule: snapshot isolation resolves a write-write conflict by letting the second updater fail instead of wait, which needs two writers in flight, so that chapter adds the logical undo described above. Real single-writer systems exist and are successful. SQLite is one, and so is any database during a bulk load; what they show is that a short writer queue is cheaper than the machinery of concurrent writers, for workloads with few writers.

### 11. What a session sees: summary

Put together, here is what ByoDB's sessions promise. A session reads only committed data and its own changes. Whatever a transaction has read or written cannot be changed by another until the transaction ends, so repeating a read returns the same answer, a scan returns the same set of rows, and no update is lost. The committed transactions are equivalent to a serial run in the order of their commits. Transactions that would deadlock are resolved by rolling one back. Nothing in this is configurable: there is a single isolation level and it is the strictest.

## Performance

### 1. The cost of a lock

A lock is a **table entry**: a resource key, a holder record with a mode, and, if the request waits, a queue node. In a typical implementation that is on the order of 100 bytes, and acquiring one is a hash lookup plus a compatibility test, a few hundred nanoseconds in a compiled language. The cost that matters is the **number** of locks a statement takes, and it follows from the table of P.4:

| Statement | Locks taken | Example (`n` rows) |
|---|---|---|
| point `SELECT` that finds the row | 3 (catalog, table, row) | 3 |
| point `SELECT` that finds nothing, any scan `SELECT` | 2 (catalog, table), per table | 2 for any size of table |
| point `UPDATE` or `DELETE` that finds the row | 4 (catalog, table, row, writer) | 4 |
| scan `UPDATE` or `DELETE` that changes `k` rows | 3 + `k` | 23 for k = 20 |
| `INSERT` of `n` rows | 3 + `n` | 1,003 for n = 1,000 |
| an `INSERT`, `UPDATE` or `DELETE` above the escalation threshold | 3 held (catalog, table `X`, writer) | 3 |

A scan `SELECT` of a million rows takes two locks, because it locks the table; a scan `UPDATE` of a million rows takes a million and three, which is why systems **escalate**. The harness measures the first five rows exactly with `lock_grants` (P.9), which counts an upgrade as one more grant, and checks escalation with `.locks`.

### 2. Granularity against concurrency

Coarse locks are cheap and block a lot; fine locks block little and cost memory and time. ByoDB's mix is typical: table locks for scans (one lock, whole-table effect), row locks for point accesses and for the rows a statement changes. The **escalation threshold** (`--lock-escalation`, default 1,000) is the point at which a statement trades its row locks for one X lock on the table: `k + m > N` where `k` row X locks are already held on the table in this transaction and the statement needs `m` more. Escalation bounds the lock table's size per transaction at the price of blocking every reader of the table. SQL Server escalates at about 5,000 locks, InnoDB never does (it keeps row locks in compact bitmaps per page, which is cheap enough), and PostgreSQL has no lock table entries for rows at all: it writes the lock into the row's header and relies on the heap, an idea that only works with MVCC (chapter 26).

### 3. Contention

Throughput as a function of the number of concurrent transactions rises, flattens and then **falls**. Past the knee, adding transactions adds waiting, and waiting transactions hold locks, which makes more waiting: this is **lock thrashing**. Two things push the knee left. Long transactions (a lock held for seconds blocks everything that wants it) and **hot rows** (a counter row that every transaction updates serializes them all, no matter the granularity). The remedies are shorter transactions, taking locks in a **consistent order** (writing `a` then `b` everywhere cannot deadlock), and not reading a row first just to update it: an `UPDATE ... SET v = v + 1` takes X at once, where `SELECT` followed by `UPDATE` takes S and then upgrades, the pattern that deadlocks in Figure 25.6. SQL's `SELECT ... FOR UPDATE` exists for this (Going further).

### 4. The cost of the writer lock

With one writer at a time, ByoDB's commit rate is bounded by the sequence "take the writer lock, change, flush the log, release", and a transaction that is idle between statements **blocks every other writer for the whole think time**. The only mitigation inside the model is the one chapter 24 already gave: keep transactions short and group commit (chapter 20) so that the flush is shared. This is the main reason chapter 26 and real engines exist; the measurements of chapter 28 will show the effect.

### 5. The cost of deadlock detection

A search starts only when a request has to wait, and visits only waiting transactions, so with `w` waiting sessions it is O(w) per wait with a small constant. InnoDB, like ByoDB, searches at every wait; PostgreSQL first waits one second (`deadlock_timeout`), because most waits end on their own and never pay for a search. The cost of a **deadlock** is a rolled-back transaction: its work, plus the rollback itself (chapter 24, Performance 2), plus the application's retry. A system that sees deadlocks every second wants a different lock order, not a faster detector.

### 6. What real systems do

- **PostgreSQL** uses MVCC for reads (no read locks at all), keeps row locks in the tuple header, uses a lock table for tables and other objects, and detects deadlocks after a timeout. Its `SERIALIZABLE` is serializable snapshot isolation with **predicate locks** that are only used to detect dangerous patterns, not to block.
- **InnoDB** (MySQL) uses MVCC for plain reads and locking for `SELECT ... FOR UPDATE` and writes: row locks on index records, **gap and next-key locks** against phantoms, intention locks on tables, a waits-for graph checked at each wait, and the victim with the fewest changed rows.
- **SQL Server** is a locking engine by default with row, page and table locks, and escalation. Snapshot isolation is optional.
- **SQLite** locks the **whole database file**: many readers or one writer. In its WAL mode (new page versions are appended to a log and readers keep reading the old ones, a form of the versioning of chapter 26) readers do not block the writer. It is the existence proof that the one-writer rule of section 10 is a sound design.

## Project

This section is normative. The harness checks exactly what is written here, in the order a test would meet it.

### P.1 What to build

1. **Sessions** and `.session <n>` (P.2): several transactions in one process, one current session.
2. A **lock manager** with the five modes, the three resource kinds and `writer` (P.3), and the rules of which statement takes which lock (P.4).
3. **Waiting** (`WAIT`, `[s<n>]` output, `session busy`; P.5) and **deadlock detection** (P.6).
4. The **writer lock** (P.7) and **escalation** with `--lock-escalation` (P.8).
5. The meta-command `.locks` and three `.stats` keys (P.9).
6. The rules for meta-commands, `.txn status`, checkpoints, exit and crashes (P.10).

New flag: `--lock-escalation N`. New meta-commands: `.session`, `.locks`. New `.stats` keys: `lock_grants`, `lock_waits`, `deadlocks`. No new log record type and no change to the file formats.

### P.2 Sessions

1. A new process starts with one session, number 1, and it is the current session.
2. `.session <n>` with `n` a positive decimal integer makes session `n` current, creating it on first use, and answers `OK`. Any other argument, or none, is `ERR syntax`. It works whether or not the current or the target session is waiting.
3. Every other command is executed **by the current session**. Each session has its own **transaction state** (chapter 24's: open or not, its id, its changes, its locks) and its own waiting state. The database, the log, the buffer pool, the settings of `.set`, and the counters are shared.
4. A session with no open transaction is in **autocommit**: each of its statements is its own transaction, with its locks released at its end.
5. A session whose statement is waiting (P.5) answers every command except `.session` with **`ERR txn: session busy`** and changes nothing.
6. Closing stdin or `.exit` with sessions open rolls back every open transaction before exit code 0. A restart or a crash forgets all sessions: the process starts again with session 1 only.

### P.3 Locks

1. **Resources.** The catalog; a table (by name); a row (by table and RID); and the writer. In `.locks` their names are `catalog`, `table:<name>`, `row:<table>:<page>:<slot>` and `writer`.
2. **Modes** `IS`, `IX`, `S`, `SIX`, `X`. Two modes are **compatible** when Figure 25.3 says `yes`: `IS` with everything but `X`; `IX` with `IS` and `IX`; `S` with `IS` and `S`; `SIX` with `IS`; `X` with nothing. Row locks use only `S` and `X`; the catalog `IS` and `X`; the writer `X`.
3. **Upgrade.** A session that holds mode `c` on a resource and requests `m` obtains `lub(c, m)`: the weakest of `IS < IX < SIX < X` and `IS < S < SIX` that covers both, so `S + IX` is `SIX`. It holds one lock per resource.
4. **Grant rule.** A request (or upgrade) is **granted at once** if the resulting mode is compatible with every mode held by **other** sessions, and either it is an upgrade or the resource's queue is empty. Otherwise it **waits** in a first-in-first-out queue per resource, an upgrade ahead of every non-upgrade request. A session waits for one request at a time.
5. **Release.** All locks of a session are released together, when its transaction ends by `COMMIT`, `ROLLBACK`, a deadlock or the end of an autocommit statement. Nothing is released earlier (strict two-phase locking). After a release, each resource's queue is served from its head until a request that is not compatible, and the sessions whose request was granted run their statement again (P.5).

### P.4 The locks of each statement

Figure 25.4 is the table. A **point access** is a statement on a single table whose plan reads it with an `IndexScan` of a unique or primary key index with an equality condition on **every** column of that index: at most one row. The plan is the one `EXPLAIN` shows (chapters 18 and 19; with `.set opt off` no statement is a point access).

Every statement except `EXPLAIN`, `BEGIN`, `COMMIT` and `ROLLBACK` first takes a lock on the catalog: `X` for a statement that changes the schema (`CREATE` and `DROP` of tables and indexes, `ANALYZE`), which then takes the writer lock (P.7) and nothing else; `IS` for every other. Then:

1. **`SELECT`.** A point access that **finds a row**: `IS` on the table and `S` on the row. Any other `SELECT`, including a point access that finds nothing: `S` on every table of its `FROM`.
2. **`UPDATE` and `DELETE`.** A point access takes `IX` on the table, then `X` on the row it found. If it finds nothing, it upgrades the table to `SIX`. A statement that is not a point access takes `SIX` on the table **before it reads**, then `X` on each row it found. When rows were found, the writer lock is taken **after** the row locks. A statement that finds no row never takes the writer lock.
3. **`INSERT`.** `IX` on the table, the writer lock, and `X` on each new row as it is created. These row locks are the only ones taken after a change, and they never wait: no other session can hold a lock on a row that did not exist.
4. **Failed uniqueness.** An `INSERT` or `UPDATE` that fails a unique or primary key check (`ERR constraint`) keeps `S` on the row it collided with, so the fact it depends on cannot change.
5. **Rows found** are the rows the `WHERE` selects, locked even if the new value equals the old.
6. Apart from the new rows of an `INSERT`, locks are taken **before the statement changes anything**. A statement that has to wait has changed nothing.

### P.5 Waiting

1. A request that cannot be granted makes the statement answer the status line **`WAIT`** (no row lines). The session keeps the locks it has and is **waiting** (P.2.5); its transaction, if open, stays open.
2. When a command releases locks and a waiting session's request is granted, the database **runs that session's statement again from its start**, in that session, before reading the next request line. Its complete output (row lines, then the status line) is printed **after the complete reply of the command that released the lock**, each line prefixed `[s<n>] ` with the session number and a space.
3. If several sessions are granted, their statements run in the order of the grants. A statement may complete, end an autocommit transaction, and so release locks that wake others. All of it is printed before the next request is read.
4. A statement run again that has to wait again prints **nothing new** and the session stays waiting (there is one `WAIT` per statement). If it now closes a deadlock cycle, it ends as in P.6, with the line prefixed.
5. The second run sees the database as it is then: a statement that read a row can now answer `ERR name` if its table was dropped, or no row if the row was deleted.

### P.6 Deadlocks

1. Every time a request has to wait, the database searches the **waits-for graph** from the requesting session: an edge from a waiting session to each **other** session that holds an incompatible mode on the resource it waits for, or waits ahead of it in the queue with an incompatible mode.
2. If the search comes back to the requester, it is the **victim**. The victim's request is removed. Its open transaction is **rolled back** as by `ROLLBACK` (chapter 24 P.5), all of its locks are released, and the command answers **`ERR deadlock`**. In autocommit the statement fails and changes nothing.
3. After the victim's reply, the sessions its release unblocked run as in P.5.
4. A `COMMIT` or `ROLLBACK` after the victim's error is `ERR txn` (no transaction is open). A victim with an open transaction adds 1 to `rollbacks` in `.txn status`; a victim in autocommit adds nothing (it had changed nothing).
5. A statement that ends in `ERR deadlock` changed nothing of its own; the transaction it belonged to is gone.

### P.7 The writer lock

1. A statement that is going to change the database takes `X` on `writer` after its other locks and before its first change: every `INSERT`, every `UPDATE` or `DELETE` that found at least one row, every schema change, and every meta-command that writes (P.10.2). The lock is held to the end of the transaction.
2. **At most one session holds `writer`.** A statement that needs it while another session holds it **waits**, even if it would touch a different row or table. Once a session holds it, its own later statements do not wait for it.
3. It follows that at most one transaction has uncommitted changes, so a transaction's log records are contiguous in the log, and chapter 24's undo and recovery are unchanged.

### P.8 `--lock-escalation N`

`--lock-escalation N` (default 1000; 0 turns escalation off; anything else that is not a non-negative integer is refused at startup, as every flag is). When an `INSERT` of `m` rows, or an `UPDATE` or `DELETE` that found `m` rows, would take row `X` locks while its transaction already holds `k` row `X` locks on that table, and `N > 0` and `k + m > N`, the statement takes **`X` on the table** instead of row locks (an upgrade of the table lock it has) and takes no row lock on that table. A table lock of mode `X` already held makes row locks of that table unnecessary.

### P.9 `.locks` and `.stats`

1. `.locks` takes no argument (`ERR syntax` otherwise) and reads no page. It answers one row line per lock **held or requested** by any session, in any order, then `OK`:

```
| <session> <resource> <mode> <state>
```

   `state` is `granted` or `waiting`; for a waiting request `mode` is the mode requested (after the upgrade). A session that waits appears with its granted locks and one `waiting` line. With nothing locked the reply is a bare `OK`.
2. `.stats` gains three keys, printed after `flushes` and zeroed by `.stats reset`: `lock_grants` (locks first taken or upgraded, immediately or after a wait; a lock a session already holds in a sufficient mode counts nothing), `lock_waits` (requests that had to wait) and `deadlocks` (victims).

### P.10 Interplay with the rest

1. **`.txn status`** (chapter 24) answers for the current session: `active`, `txid`, `first_lsn` and `records` are its own; `commits`, `rollbacks`, `statement_undos` and `undo_records` count the whole process.
2. The meta-commands that write (chapters 3 to 11, and `.insert`, `.update`, `.delete`) take **no catalog, table or row lock**. If another session holds `writer`, such a command answers **`ERR txn`** and changes nothing; otherwise it takes `writer` (so it shows in `.locks`) and belongs to the current session's transaction, as in chapter 24. Meta-commands that only read take nothing.
3. **`.checkpoint`** is `ERR txn` while **any** session has an open transaction with changes (chapter 24 P.3.5).
4. **Chapter 24's failed-command rule** (P.4) holds as before: a statement that fails after a wait reverts its own changes only.
5. **Exit and crash.** A graceful exit rolls back every open transaction (P.2.6). After a crash, recovery undoes the unfinished transaction (there is at most one that has records) and the restarted process has one session.
6. **Secondaries.** Sessions work on a secondary, which refuses writes (chapter 23). Locks there arbitrate only among local readers: replication applies a primary's transaction between commands without locks, so a read-only transaction on a secondary is not repeatable. Repeatable reads on a replica come with snapshots (chapter 26).
7. **Logging.** A transaction's `BEGIN` record is written lazily, just before its first record, as in chapter 24; no new record type appears.

### P.11 What changes in earlier chapters

- Chapter 24, P.2.4 and Concepts 10: the open transaction belongs to a **session**, and the rule of section 10 here (one writer) is what keeps physical undo exact.
- Chapter 24, `.txn status`: per-session `active`, `txid`, `first_lsn`, `records`; process-wide counters (P.10.1).
- Appendix D (`.stats` keys, `.locks`) and Appendix E (the flag, E.5) are updated with this chapter.

### P.12 Example session

Session 1 reads a row; session 2 tries to change it, waits, and is released at the end of session 1's transaction. Then a deadlock between two writers over two tables.

```
> CREATE TABLE a (id INTEGER PRIMARY KEY, v INTEGER)
OK
> CREATE TABLE b (id INTEGER PRIMARY KEY, v INTEGER)
OK
> INSERT INTO a VALUES (1, 0)
OK 1
> INSERT INTO b VALUES (1, 0)
OK 1
> BEGIN
OK
> SELECT v FROM a WHERE id = 1
| 0
OK 1 rows
> .locks
| 1 catalog IS granted
| 1 row:a:4:0 S granted
| 1 table:a IS granted
OK
> .session 2
OK
> UPDATE a SET v = 5 WHERE id = 1
WAIT
> SELECT v FROM a WHERE id = 1
ERR txn: session busy
> .session 1
OK
> COMMIT
OK
[s2] OK 1
```

Now session 1 holds the writer and a row of `a`, and session 2 reads `b`; each then wants what the other has.

```
> BEGIN
OK
> UPDATE a SET v = 1 WHERE id = 1
OK 1
> .session 2
OK
> BEGIN
OK
> SELECT v FROM b WHERE id = 1
| 0
OK 1 rows
> .session 1
OK
> UPDATE b SET v = 1 WHERE id = 1
WAIT
> .session 2
OK
> UPDATE a SET v = 2 WHERE id = 1
ERR deadlock: deadlock detected: this transaction was chosen as the victim and rolled back
[s1] OK 1
> COMMIT
ERR txn: no transaction is open
```

## Validation

```
python3 harness/run.py --cmd "<your launch command>" --chapter 25
python3 harness/run.py --cmd "<your launch command>" --through 25
```

`--chapter 25` runs scripted scenarios (`.dbt`) and Python tests, and `--through 25` runs every earlier chapter again: the one-session behavior of chapters 1 to 24 must be unchanged.

**Scripted scenarios** (one anomaly each, deterministic because every command travels over one stdin):

- `sessions`: `.session` argument errors, per-session `BEGIN`/`COMMIT` errors, a session created by first use, a schema change waiting for an open transaction, and a restart with an open session.
- `dirty_read`: a reader of a changed row, and a scan, wait for the writer; a reader of another row does not; commit and rollback both deliver the right values; deleted and inserted rows are not visible early.
- `granularity`: a point reader and a writer of the same row conflict, of different rows do not; a scan never conflicts with readers.
- `repeatable`: a scan keeps returning the same answer until the reader commits; a waiting session answers `ERR txn: session busy` to anything.
- `phantom`: an insert into a scanned range waits; the second scan returns the same rows; a point lookup that found nothing guards the absent key.
- `lost_update` and `deadlock`: the two classic cycles and one through three sessions, with `ERR deadlock` in exactly one session, that session's transaction gone, and the others' deferred `[s<n>]` output.
- `writer`: a second writer waits even for another row; waiting writers go in order; a rollback releases them.
- `ddl`: a schema change waits for every open transaction and then every statement waits for it; a rolled-back `CREATE TABLE` leaves nothing.
- `meta`: the commands of Parts I to III refuse while another session has changes, and a writing one takes the writer lock itself.
- `crash`: a crash with several sessions open, uncommitted changes, and sessions waiting.

**Python tests:**

- `test_locks`: `.locks` after each kind of statement against Figure 25.4, upgrades, the lock taken by a failed uniqueness check, waiting requests, `lock_grants` of scans (2), point selects (3), point updates (4) and scan updates (3 + rows), `lock_waits` and `deadlocks`, escalation with `--lock-escalation` 5, 1000 and 0, and refusal of bad values; `.locks` with an argument; `.txn status` per session, with the victim counted as a rollback.
- `test_serial`: seeded random transactions over 3 or 4 sessions, interleaved one command at a time, with `--page-size 1024 --pool-size 8` and `--lock-escalation 3` as well. The committed transactions, replayed on a dictionary in the order their `COMMIT`s were acknowledged, must have received the same answers and leave the same final table, before and after a restart. Transactions that rolled back or were deadlock victims are not checked.

**Tips.** `--verbose` prints every command with the `[s<n>]` lines; `--seed` reproduces a random run. If `test_serial` reports a mismatch, the message names the transaction's position in commit order and the statement; the usual causes are a lock taken after the first change (a retried statement then changes things twice), a lock released at the end of a statement instead of the end of the transaction, a point lookup that finds nothing without locking the table, and a wake-up that is lost (the test then fails with "every session with work left is waiting"). If a deadlock test hangs, check that the search follows queue order as well as holders.

## Going further

- **Logical undo and several writers.** Remove the writer lock: log an inverse for each row operation, add a `prevLSN` to every record, rebuild the table of active transactions in analysis, and undo by performing inverse operations as new logged changes. Which of chapter 24's tests change?
- **Key-range locks.** Lock the gaps of a B+tree scan instead of the table. Which inserts stop waiting?
- **Victim policies.** Abort the transaction with the fewest log records, or the youngest. What does a script need to stay deterministic?
- **`SELECT ... FOR UPDATE`** and update locks (`U`): take X at the read, and avoid the upgrade deadlock of Figure 25.6.
- **Lock timeouts** and the `deadlock_timeout` idea: search only after a wait of a second.
- **Other isolation levels.** Read committed (release S locks at the end of the statement) and its anomalies; chapter 26 gives snapshot isolation.
- Reading: Gray and Reuter, *Transaction Processing*, chapters 7 and 8 (locking and multi-granularity); Berenson et al., *A Critique of ANSI SQL Isolation Levels* (1995); the InnoDB documentation on locking and the PostgreSQL manual on explicit locking.
