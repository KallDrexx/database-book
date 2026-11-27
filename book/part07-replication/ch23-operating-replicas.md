# Chapter 23. Operating Replicas: Sync, Failover, and Read Scaling

## Where we are

![The ByoDB architecture with the replication layer highlighted](figures/ch23-architecture.svg)

*Figure 23.1. The ByoDB architecture. This chapter stays in the replication layer: it decides who may write, when a commit is allowed to answer, and what happens when the primary goes away.*

Chapter 22 gave the database a second process that follows the first one's log. That machinery has been passive so far. The secondary accepts whatever it is sent and takes whatever you type at it, including an `INSERT` that gives it a log record the primary has never seen. The primary answers a commit as soon as its own disk has the record, whether or not a secondary ever gets it. And when the primary dies, a secondary is a copy that nobody knows how to use.

This chapter turns the copy into something you can operate. Three questions, each with a mechanism:

- **Who may write?** Only the primary. A secondary refuses writes with `ERR readonly`, and a secondary can be **promoted** to become the primary.
- **When is a write safe?** An **asynchronous** commit is safe on one disk. A **synchronous** commit, `--sync-commit`, is safe on two: the primary does not answer until a secondary has applied the commit. You pay latency for a stronger promise.
- **Whose history is it?** Once two processes can both be the primary, "LSN 110" no longer names one record. **Timelines** give each history an identity, so that an old primary that comes back with writes nobody else has is recognised and **refused**, not quietly overwritten and not quietly believed.

Along the way the chapter looks at what secondaries are good for: reads, and the surprises that come with reading from something that is slightly behind.

## Goals

By the end of this chapter you will be able to:

- enforce read-only behavior on a secondary, in every command that can change data, and say why the check belongs in more than one layer;
- implement synchronous commit as a wait for a secondary's **applied** LSN, and describe exactly what it does and does not guarantee;
- promote a secondary: drop the unfinished statement, start a new timeline, accept writes and secondaries;
- record timelines in the log and in a small history that outlives the log, and use them to decide whether a returning node may follow, must be snapshotted, or is **diverged**;
- explain **read-your-writes**, stale reads and **split brain**, and which of them each mechanism of this chapter does and does not prevent;
- estimate commit latency, lost-write window and read capacity for a given number of secondaries.

## Concepts

### 1. Two promises a commit can make

When a commit returns `OK`, the client has been promised something. Chapter 20 chose the promise: *the commit record is on the primary's disk*. That is enough to survive a crash and a restart of the same machine. It is not enough to survive the loss of the machine, because the only copy is on its disk.

Replication offers a stronger promise, at a price, and the choice is a dial with positions. PostgreSQL names them with its `synchronous_commit` setting:

| Position | A commit answers when... | Survives |
|---|---|---|
| `off` | the record is in the primary's memory | a clean shutdown only (a crash can lose the last few hundred milliseconds of commits) |
| `local` | the record is on the primary's disk | a restart of the primary |
| `remote_write` | a standby has handed the record to its operating system | the loss of the primary machine; a crash of the standby's process, but not a power cut of both |
| `on` | a standby has flushed the record to its disk | the loss of the primary machine |
| `remote_apply` | a standby has **applied** the record | the same, and a read on that standby sees the row |

ByoDB's chapter 20 is `local`. This chapter adds the last row, **remote apply**. It is the strongest of the five, and the one that makes the standby's reads agree with the primary's answer (figure 23.2). A `--sync-commit` primary answers `OK` only after a secondary has done everything chapter 22's pipeline does with the commit: received it, flushed it into its own log, redone it on its pages, and said so in an acknowledgement.

![A timeline of one INSERT: the primary logs and flushes, sends, the secondary appends, flushes, redoes and acknowledges, and only then does a synchronous primary reply](figures/ch23-sync-commit.svg)

*Figure 23.2. Where the reply is released. An asynchronous commit replies after step 2. A synchronous commit replies after step 7, which waits for steps 3 to 6: a network trip, a log flush and a redo at the secondary, and a network trip back.*

The mechanism needs nothing new on the wire. Chapter 22's secondary already acknowledges `received_lsn` and `applied_lsn` after every batch, and its primary already keeps the latest pair for each connection. A synchronous primary uses them like this:

```
after a command finishes and its records are flushed:
    target = my last LSN
    if no records were appended by this command: reply now
    else:
        hold the reply
        repeat until some connected secondary's acknowledged applied_lsn >= target:
            serve the replication sockets: accept secondaries, send records, read acknowledgements
        release the reply
```

Three consequences:

**The wait is for one secondary, not all.** `applied_lsn >= target` for *any* connected secondary releases the commit. With two secondaries the faster one decides, so the commit latency is the minimum of the two, and one slow or dead secondary costs nothing as long as another is healthy. Waiting for *all* of them would make the commit as slow as the slowest and as available as the least available; waiting for a **quorum** of `k` out of `N` (the middle ground that Raft and most synchronous replication in practice use) is *Going further*.

**With nobody to wait for, the commit waits.** If the only synchronous secondary dies, the primary does not answer writes. It does not fall back to asynchronous, and it does not fail the commit. It waits, and answers when a secondary is back and has applied the record. The other choice is also legitimate: MySQL's semi-synchronous replication waits for a timeout and then degrades to asynchronous, which keeps the system writable and quietly removes the guarantee the client was told it had. ByoDB keeps the promise and gives up availability. The cost is real: **a primary with one synchronous secondary is available only when both are**.

**Waiting does not undo anything.** By the time the primary waits, the commit is already in its own log and its data file, exactly as in chapter 20. If the primary is killed while waiting, the client gets no reply, and the commit may be on the secondary (if the record was sent) or not. The rule for a client is the one from chapter 21: *no reply means unknown*. What a synchronous primary adds is the converse. **A reply that arrived means the commit is on at least two machines**, and so a failover to the secondary that acknowledged it loses nothing the client was told about.

One property is hidden by the single-threaded design. While the primary waits, only the primary has seen the commit, so a reader on the primary could see a row that a failover would still lose (MySQL's `AFTER_COMMIT` semi-sync allows this; PostgreSQL and MySQL's `AFTER_SYNC` keep the commit invisible to other sessions until the standby has answered). ByoDB reads no other command while it waits; chapter 25's concurrent sessions will have to decide.

### 2. Reading from a secondary

A secondary is a place to read from. It is also behind, even a little, and a client that writes on one process and reads on another can see the past (figure 23.3).

![A client writes at LSN 57 on the primary and reads a secondary that has applied only up to LSN 56; three remedies are drawn below](figures/ch23-read-your-writes.svg)

*Figure 23.3. Read-your-writes. The write is acknowledged at LSN 57; the secondary has applied 56, so the read does not find the row. Remedies: read from the primary, make the commit synchronous, or carry the LSN and wait for it.*

Three anomalies are named in the literature, in increasing subtlety:

- **Stale read.** The secondary is behind; any read can miss a recent commit. Unavoidable with asynchronous replication, and bounded by the lag of chapter 22.
- **Read-your-writes violation.** A client commits and then reads, and the read goes to a secondary that has not applied its own commit. It is the stale read that users notice, because it contradicts what they just did.
- **Non-monotonic reads.** A client reads a row on secondary A (which is current) and then on secondary B (which is behind). Time appears to go backwards.

There are three families of remedy, and every real system offers some of them:

1. **Send the read to the primary** when it follows a write by the same client. Simple, and gives up some of the scaling.
2. **Synchronous commit.** If the commit does not answer until a secondary has applied it, a read on *that* secondary sees it. Reads on the *other* secondary may still be stale, because only one had to acknowledge.
3. **Carry a position.** The write returns its LSN, the client remembers it, and a later read is allowed on a secondary only if its `applied_lsn` has reached that number (the client waits or goes elsewhere otherwise). PostgreSQL exposes the numbers (`pg_current_wal_lsn()` on the primary, `pg_last_wal_replay_lsn()` on the standby); MySQL has global transaction identifiers and `WAIT_FOR_EXECUTED_GTID_SET`. ByoDB exposes `.wal stats` (`lsn`) and `.replication status` (`applied_lsn`), which is enough for a client to do it by polling.

None of them removes the lag. They make it visible, or make a client's reads independent of it.

**Why a secondary refuses writes.** Everything chapter 22 built relies on the secondary's log being the primary's log, record for record, under the same LSNs. A write on a secondary would append a record the primary never wrote. The next record the primary sent would have an LSN the secondary already used, and the two logs would disagree for ever without anything noticing. A read-only secondary is therefore not a convenience, it is the invariant of the whole design.

That makes the enforcement worth doing in more than one place:

- **At the front, by the kind of command.** Parse the statement, see that it is an `INSERT`, and answer `ERR readonly` before any binding or planning. The category is the right one and nothing has been touched. This check needs a list, and the list must cover meta-commands as well as SQL: `.insert`, `.table create`, `.page write` and a dozen others change pages by routes that never see the SQL front end.
- **At the bottom, by the act.** The one place that appends a log record, and the one place that modifies a page in the pool, can refuse when the process is a secondary and the caller is not the applier. This is a backstop. It does not produce a good error message, but it catches the command you forgot to put on the list, and the read that creates a root page lazily (a hazard chapter 22 warned about). A secondary that ever reaches the bottom check is a bug in the front check; make it loud.

Reads are never refused: a secondary that refused them would be useless.

### 3. Failover

*Failover* is moving the role of primary from one process to another because the first has stopped or is unreachable. It has five steps, and only the middle one is a mechanism in this book; figure 23.4 shows the sequence up to the repoint, and the old primary's return. The others are policy that an operator, or a tool such as Patroni or a cloud's control plane, performs.

![Four panels: steady state, the primary killed, a secondary promoted, the other secondary repointed](figures/ch23-failover.svg)

*Figure 23.4. A failover in four steps. Each panel shows the primary P and two secondaries.*

1. **Detect.** Someone decides the primary is gone. A secondary sees the connection close (a crash, a kill) or sees nothing (a partition, a hung process). The two are indistinguishable from the outside, and *a slow primary and a dead one look the same*: every detector is a timeout, and a timeout that is too short fails over from a healthy primary. This book does not build it.
2. **Choose.** Among the secondaries, pick the one that has the most of the primary's history: the highest `applied_lsn` (or `received_lsn`: a secondary that has received more can apply it on promotion, though ByoDB drops the unfinished statement, see below). If the commits were synchronous, the secondary that acknowledged the last one has them all. If they were asynchronous, *whatever the chosen secondary lacks is lost*: that is the price of asynchrony, and it is paid at this moment.
3. **Promote.** Make that secondary the primary. It is the heart of this chapter and section 4 describes it.
4. **Repoint.** Tell the other secondaries to follow the new primary. In ByoDB that is a restart with a different `--replicate-from`, because the flag is read at start. Real systems change the source of a running standby.
5. **Fence.** Make sure the old primary cannot go on accepting writes (section 6).

**Promotion**, in order:

```
promote():
    refuse unless this process is a secondary that is not diverged
    if a listening port was given: bind it now   (if that fails, nothing has changed: report and stay a secondary)
    stop receiving: close the connection to the old primary, never reconnect
    cut the log after the last record that ends a batch       (the statement that was in progress was never applied)
    apply every complete batch still waiting, so applied_lsn = received_lsn
    append a TIMELINE record with the next timeline number; flush it
    record the new timeline in the history
    from now on: accept writes; accept secondaries on the port
```

The **cut** is chapter 22's rule for a restart, used again. A secondary may hold records of a statement whose `COMMIT` never arrived, because the primary died in the middle of it. They were never applied, and chapter 22 explained why a secondary does not undo: undo would write records of its own under LSNs the primary never wrote. A *promoted* secondary has the same problem, and the same answer: the statement did not finish, so the new history begins before it. The statement is lost, and it was never acknowledged, so nothing a client was told is lost with it.

Promotion does **not** write `CLR`s or undo anything (there is nothing to undo), does not take a checkpoint (PostgreSQL does; it is optional here) and changes no page. It appends one record, the subject of the next section.

### 4. Timelines

Suppose three processes share the history up to LSN 100: the primary P and two secondaries R1 and R2. P writes records 101 to 120, but R1 has received only up to 100 when P dies. R1 is promoted and writes its own record 101, then 102, and so on.

Now LSN 110 names two different records. One is on P's disk, the other on R1's. **An LSN identifies a record only within one history.** In chapter 22 that was never a problem, since there was one history. Now a process that comes back and says "I have everything up to 110" says nothing a primary can check.

The remedy is to name the histories (figure 23.5). A **timeline** is one unbroken run of the log, with a number. A database starts on timeline 1. A promotion starts the next one, and the new primary writes a `TIMELINE` record as the first record of the new history. The records up to the **fork point**, the LSN just before that record, belong to the old timeline; the `TIMELINE` record and everything after belong to the new.

![An LSN axis: timeline 1 runs to 120, timeline 2 forks at 100; the old primary's records 101 to 120 exist only on timeline 1](figures/ch23-timelines.svg)

*Figure 23.5. One history, two branches. Records 1 to 100 are shared. Records 101 to 120 exist only on the old primary. Timeline 2 begins with a `TIMELINE` record at 101.*

Every process keeps a short **history**: the list of timelines it knows, each with the LSN of its `TIMELINE` record. It answers one question: **which timeline does the record with this LSN belong to?** `timeline_of(lsn)` is the last entry whose start is at or below the LSN (timeline 1, with no entry, for anything before the first). With the history in the figure, `timeline_of(90)` is 1, `timeline_of(100)` is 1, `timeline_of(101)` is 2 and `timeline_of(120)` is 2.

A secondary's **HELLO** now says two things about its last record: its LSN (`have`), and the timeline that record belongs to according to the secondary's own history (`tl`). The primary compares (figure 23.6): *is the record at `have` on `tl` in my history too?*

- If the secondary says `(90, timeline 1)` and the primary's `timeline_of(90)` is 1: the secondary's history is a prefix of the primary's. It may follow. (Chapter 22 decides whether the log can serve it or a snapshot is needed.)
- If the secondary says `(120, timeline 1)` and the primary's `timeline_of(120)` is 2: the secondary's last record is not in the primary's history. It has **diverged**.

![A flowchart: page size, have beyond my last LSN, timeline equal, record retained, with outcomes refuse, snapshot, diverged and stream](figures/ch23-hello-decision.svg)

*Figure 23.6. The primary's decision after a HELLO. It is figure 22.5 with one new test and one new outcome.*

The decision as a table:

| The secondary says | The primary's view | Outcome |
|---|---|---|
| a different page size | | refuse (chapter 22) |
| `have` beyond my last LSN, `tl` equal to the timeline of my last LSN | it is ahead of me on my own history | snapshot (chapter 22: the primary may have been restored from an older backup) |
| `have` beyond my last LSN, any other `tl` | it is ahead of me on a history I do not have | **diverged** |
| `have` at or below my last LSN, `tl` not equal to `timeline_of(have)` | its last record is not mine | **diverged** |
| `have` at or below my last LSN, `tl` equal to `timeline_of(have)` | its history is a prefix of mine | stream from `have + 1`, or snapshot if those records are gone (chapter 22) |

The second row is chapter 22's silent overwrite, kept as it was; timelines distinguish failover from it, and nothing distinguishes it from a restore. Row 3 and row 4 are new. They are what an old primary with unshipped writes runs into, and what a secondary that received *more* than the promoted one did (it is "ahead" of the new primary on the old timeline).

An old primary killed in the middle of a statement belongs here too, even if that statement was never acknowledged. Chapter 22's cut at start is safe only for a process that never applied the unfinished statement; a primary may already have written its pages to the data file (steal), so cutting the records would leave their bytes behind. A directory last run as a primary is therefore recovered in full when it starts as a secondary (P.5.6): the undo appends `CLR`s and an `ABORT` past the fork, and the primary calls it diverged, which is conservative and correct.

**What diverged means for the process** (figure 23.7). The primary sends a refusal, a different one from the page-size refusal because this one is permanent: retrying will not change either history. The secondary goes into a state of its own. It does not connect, it does not retry, and it writes nothing: its data file, its log and its history stay exactly as they were, even across a graceful stop (which does not retire the log of a diverged process), because they are the only copy of what the old primary acknowledged and the operator may want them. It answers `.ping`, `.echo`, `.exit`, `.replication`, `.wal` and `.recovery`, which tell the operator what happened, and every other command with `ERR replication: diverged`. A diverged process is not a half-working replica: reading from it would show a history that the rest of the cluster has abandoned. The operator then chooses:

- **Discard it.** Delete its data directory and start it again. It joins as a new secondary and is sent the log or a snapshot. The writes it alone had are gone.
- **Rewind it.** Find the fork point from the histories, undo what the node did after it, and let it follow. PostgreSQL's `pg_rewind` does this, copying only the pages that changed since the fork. ByoDB's records carry the before-images it needs; *Going further* sketches it.
- **Rescue the writes.** The records after the fork point are acknowledged writes of an asynchronous primary that the new primary never had. Someone may want to read them out of the diverged node and apply them to the new primary by hand. That is a business decision, and the reason the process does not throw them away on its own.

![A state diagram: secondary, primary and diverged secondary, with the transitions between them](figures/ch23-roles.svg)

*Figure 23.7. The three roles of a process. Solid arrows are decisions the process makes; dashed arrows are restarts by an operator.*

**Where the timeline lives.** The `TIMELINE` record is authoritative: it travels in the log, so every secondary learns about the new timeline in the ordinary way, as one more record that ends a batch. But the log is trimmed (chapter 21 deletes segments at checkpoints, and a graceful shutdown retires the whole log), and a timeline number must outlive its record. So each process also keeps its history in a small file of its own, one line per timeline after the first, replaced atomically. PostgreSQL does the same with its `<id>.history` files. Two details keep the file and the log in step:

1. **Order.** On promotion, append the record to the log and flush, and only then write the file. A crash between the two leaves a log with a `TIMELINE` record that the file lacks. At start, add to the history every `TIMELINE` record the retained log holds. The reverse order would leave a history with a timeline whose record does not exist.
2. **Snapshots carry the history.** A secondary that joins by snapshot never sees the old `TIMELINE` records, because they were in the part of the log the snapshot replaces. If it did not receive the primary's history with the snapshot, it would think its history was a single timeline, and a later promotion on it would pick a number that is already used. The snapshot message therefore carries the history.

The next timeline number is *one more than the greatest the process knows*. It is not "my timeline plus one", because a secondary may have heard of timelines newer than the one its last record is on.

**Two promotions at once.** Nothing prevents an operator from promoting R1 and R2 independently. Both create "timeline 2", with different fork points and different histories, and the numbers now name two things. A node that follows one can be sent records by the other and not notice. Timelines catch divergence between a node and the history it follows, *given that there is one new primary*. They are not an election; they assume exactly one process is promoted per failure. Section 6 comes back to this.

### 5. Read scaling and what it costs

The reason many deployments have more than one secondary is not safety. It is reads: spread them over several processes and the read capacity grows. There is a ceiling, and it is easy to see once you note what each node must do.

Every secondary applies **every** write. Redo is cheaper than executing the statement (no parse, no plan, no index search: byte copies into pages), but not free. If one write costs the primary `W` units of work (executing it, logging it, flushing) and costs each secondary `a` units to apply (`a < W`, typically between a tenth and a half of it), and a read costs `r`, then for a node of capacity `C` units per second serving `λ_w` writes per second of the whole system:

```
primary:   λ_w · W  + (reads it serves) · r  <=  C
secondary: λ_w · a  + (reads it serves) · r  <=  C
```

so each secondary can serve `(C - λ_w · a) / r` reads per second and the primary `(C - λ_w · W) / r`. With `N` secondaries the system's read capacity is the sum. Two things follow:

- **Reads scale almost linearly with secondaries, until the writes eat the secondaries.** A system that writes at `λ_w = C / (2a)` has secondaries that are half busy applying and half free for reads. At `λ_w = C / a` they have nothing left, and adding another secondary does not help. A read-heavy workload (ten reads per write) scales well; a write-heavy one does not scale by replication at all.
- **Writes do not scale.** Every secondary applies every record, so adding secondaries never raises the write capacity, and each one adds the log rate to the primary's network cost (chapter 22). Scaling writes needs partitioning, which this book does not do.

### 6. Split brain and fencing

The nightmare of failover is **split brain**: two processes that both believe they are the primary and both accept writes. It happens when the old primary is *not dead*, just unreachable (a network partition, a long pause), a secondary is promoted, and clients are partly still talking to the old one. Both accept writes; the histories diverge for real, and both sets of writes were acknowledged.

ByoDB's timelines do not prevent it. They *detect* it afterwards, when the old primary tries to follow the new one, and the cost of detection is exactly the divergent writes. Prevention needs **fencing**: making the old primary unable to acknowledge writes before the new one starts.

The methods are well known, and the book discusses them without building them:

- **Power fencing (STONITH, "shoot the other node in the head").** Cut the old primary's power or kill its VM before promoting. Brutal and reliable.
- **Leases.** The primary may act only while it holds a lease that expires; the new primary waits for the old lease to expire before it accepts writes. Needs bounded clock drift.
- **Fencing tokens.** Every promotion gets a number (the timeline is one) and the storage or the clients refuse requests that carry an older number. This is how a distributed lock service protects a shared resource.
- **A quorum.** Make a majority of nodes agree on who the primary is and on which records are committed, so that the partitioned minority *cannot* acknowledge anything. This is what Raft and Paxos are. A Raft **term** is exactly a timeline with an election attached: a candidate needs a majority to start a new term, and a leader that hears of a higher term steps down.

A **synchronous commit is a partial fence for writes.** A synchronous primary cannot answer a write unless a secondary applies it. If all its secondaries have left to follow the new primary, the old primary's writes block: nothing is acknowledged, so nothing divergent is promised to a client. Reads on the old primary are still stale, and sync commit with one standby is not consensus. But it turns "the client was told OK and the data is lost" into "the client is waiting", which is much easier to live with.

## Performance

### 1. The price of a synchronous commit

Let `t_f` be the cost of a log flush (an `fsync`: 0.1 to 1 ms on SSD, 5 to 10 ms on a spinning disk), `t_n` the one-way network delay (0.05 to 0.5 ms on a LAN, tens of milliseconds between regions) and `t_r` the time to redo one commit's records. For a single client with no batching:

```
asynchronous commit:    t_f
synchronous (remote apply):  t_f + t_n  +  t_f + t_r  +  t_n       (steps 2 to 7 of figure 23.2)
                           = 2·t_f + t_r + 2·t_n
```

The synchronous commit costs at least twice the asynchronous one, and a little over twice only when the flush dominates the network (`t_f` much larger than `t_n`). With `t_f` = 1 ms and `t_n` = `t_r` = 0.1 ms it is 1 ms against 2.3 ms; with a fast SSD (`t_f` = `t_r` = 0.1 ms) and `t_n` = 0.1 to 0.5 ms it is five to thirteen times. Across regions `t_n` dominates and a commit costs a round trip, which is why geographic synchronous replication is rarely used for the primary workload, and why systems that need it (consensus-based databases such as CockroachDB or Spanner) batch hard and use many concurrent transactions to hide the latency.

Three optimisations bring the cost down, and a real engine has all of them. It sends the record to the secondary **while it flushes locally**, so the local flush and the trip overlap. It acknowledges at `remote_write` or `on` instead of `remote_apply` (the secondary replies after it has flushed, before it has redone: the cost drops `t_r`, but a read on the secondary may not see the row yet). And it lets many clients' commits share one round trip: **group commit**, already in chapter 20, helps twice here, because a batch of commits is one flush on each side and one acknowledgement. The throughput of a synchronous primary with `c` concurrent committers is `c` commits per (`2·t_f + t_r + 2·t_n`) as long as `c` is small, and flattens when the secondary's applier saturates.

**Which secondary decides.** Waiting for one of `N` secondaries costs the *minimum* of their acknowledgement times, which shrinks as `N` grows: with three healthy candidates the median commit is faster than with one. Waiting for all costs the *maximum*, which grows. A quorum of `k` costs the `k`-th smallest, and is why consensus protocols put up with majorities: the tail of one slow node never shows.

### 2. Availability and the lost-write window

Write down what each mode costs and buys:

| | Asynchronous | Synchronous, one secondary | Synchronous, quorum `k` of `N` |
|---|---|---|---|
| Writes available when | the primary is up | the primary **and** its secondary are up | the primary and at least `k` secondaries are up |
| Acknowledged writes lost if the primary's machine is destroyed | up to `lag` records (every record the best secondary lacks) | none | none, if a secondary from the quorum is promoted |
| Commit latency | `t_f` | `2·t_f + t_r + 2·t_n` | the `k`-th smallest of `N` such times |

The lost-write window of asynchronous replication is the **recovery point objective**, RPO. It is not zero. At a steady 3.5 MB/s of log (chapter 22's figure) and a replication lag of 20 ms, about 70 KB of log, perhaps two hundred small commits, are on the primary's disk and not on any other. An RPO in milliseconds is typical and an RPO of zero is a design decision, paid for with sync commit.

The time to recover service is the **recovery time objective**, RTO: detection (a timeout, seconds to tens of seconds, usually the largest part), the choice, the promotion (a cut, one record and a flush: milliseconds), and repointing the clients and the other secondaries. A secondary that applied through the pool (chapter 22, section 5) promotes with a warm cache; one that invalidated frames starts cold, and the first queries after a failover are the slow ones.

### 3. Reading from a secondary: what lag does to read scaling

Chapter 22's lag formula applies to reads: a read is as stale as the backlog. The new quantity in this chapter is how much a client has to wait to get fresh data from a secondary: the *position wait*, until the secondary's `applied_lsn` reaches the LSN of the client's last write. In the steady state it is the time of steps 3 to 5 of figure 23.2 (send, append and flush, redo) plus queueing, so a few milliseconds; under a write burst it is the drain time of the backlog, `backlog / (apply rate - arrival rate)` (chapter 22, Performance section 2). Past some lag the primary is the cheaper place for a read that must be fresh, and a router should switch.

### 4. What real systems do

- **PostgreSQL** has all five `synchronous_commit` positions, named standbys (`synchronous_standby_names`, including `FIRST k (...)` and `ANY k (...)` quorums), `pg_promote()` and `pg_ctl promote`, timelines recorded in `<id>.history` files exactly as here, and `pg_rewind` to repair a diverged old primary. `hot_standby_feedback` and recovery conflicts let a standby serve long queries while it replays.
- **MySQL** replicates a logical binary log. Its semi-synchronous replication has two modes (`AFTER_COMMIT`, where the primary commits locally before it waits, and `AFTER_SYNC`, "lossless", where it waits before the commit is visible) and a timeout that falls back to asynchronous. Group Replication and InnoDB Cluster add consensus.
- **Raft and Paxos systems** (etcd, Consul, CockroachDB, TiDB, Spanner) replace "one primary, promoted by a human" with an elected leader and a majority commit. Their *term* is our timeline; their *log matching* property is the check of figure 23.6 done on every append; their commit needs a majority of all `N + 1` nodes, that is the leader plus `k = ⌈N/2⌉` of its `N` followers.
- **Redis** replicates asynchronously, with a `WAIT n timeout` command that blocks until `n` replicas have acknowledged the write, which is a per-command synchronous commit with a timeout and no promise on failure.

## Project

This section is normative: the harness tests exactly what is written here. As in chapter 22, the **wire format** between your primary and secondary is yours. You must extend it, because the HELLO now carries a timeline and the primary must be able to say "diverged"; the harness never sees the bytes.

### P.1 What to build

1. **Read-only secondaries**: `ERR readonly` for every command that changes the database, on a process started with `--replicate-from` (P.2).
2. **`--sync-commit`**: a primary that does not reply to a command that logged records until a secondary has applied them (P.3).
3. **`.promote`**: a secondary becomes a primary on a new timeline (P.4).
4. **Timelines**: the `TIMELINE` log record, a history that outlives the log, the timeline in the HELLO, and **divergence** detection (P.5).
5. **More of `.replication status` and `.replication stats`** (P.6).

Everything from chapters 1 to 22 keeps working, with the changes P.7 lists.

### P.2 Read-only secondaries

A process started with `--replicate-from` is a **secondary** until it is promoted (P.4). A secondary answers the following with `ERR readonly: <message>` and changes nothing: no page, no log record, no allocation, no cache of any layer that a later read could see.

| Kind | Refused on a secondary |
|---|---|
| SQL | `INSERT`, `UPDATE`, `DELETE`, `CREATE TABLE`, `CREATE [UNIQUE] INDEX`, `DROP TABLE`, `DROP INDEX`, `ANALYZE` (with or without a table), `VACUUM` |
| Tables, from chapters 7 and 10 | `.table create`, `.table drop`, `.insert`, `.update`, `.delete`, `.index create`, `.index drop` |
| Trees and hashes, from chapters 8, 9 and 11 | `.btree create`, `.btree insert`, `.btree delete`, `.btree bulkload`, `.hash create`, `.hash insert`, `.hash delete` |
| Pages and heaps, from chapters 3 to 5 | `.heap insert`, `.heap update`, `.heap delete`, `.page alloc`, `.page free`, `.page write`, `.slot init`, `.slot insert`, `.slot update`, `.slot delete`, `.slot compact` |
| Durability, from chapter 21 | `.checkpoint` |

Everything else works on a secondary exactly as on a primary: `SELECT`, `EXPLAIN`, `.scan`, `.lookup`, `.table list`, `.table describe`, `.stats`, `.stats table`, `.wal`, `.page count|lsn|read`, `.pool` (`.pool unpin <id> dirty` is accepted, and the identical page may be rewritten by a later flush or eviction; that is not a change), `.replication`, `.recovery` and the pure commands of chapters 1, 2 and 12 to 14. They see what the applied batches changed (chapter 22, P.3.4).

The refusal comes **before** names and types are looked at: a well-formed write naming a table that does not exist is `ERR readonly`, not `ERR name`. (A statement that does not parse is `ERR syntax`; how a malformed meta-command is classified is yours.) A refused command prints no rows.

### P.3 `--sync-commit`

1. **Which process.** `--sync-commit` has an effect only on a **primary that listens**: a process without `--replicate-from` that was started with `--listen PORT`, `PORT` from 1 to 65535. A process with the flag and no `--listen`, or with `--listen 0`, behaves as if the flag was absent (nobody could ever connect to it).
2. **What waits.** A command that appended at least one log record does not answer until some **connected** secondary has acknowledged an `applied_lsn` at or above the primary's last LSN at the moment the command finished. This covers `OK` and `ERR` replies alike (a statement that fails after logging is undone and logged as such, and the secondary must apply the undo before the reply), and `.checkpoint`. A command that appended no record (a read, a refused command, `.replication`, a statement that failed before it logged anything) answers at once and never waits. The automatic checkpoint is not a command and does not wait; its records are covered by the next command's wait.
3. **How long.** Without a limit. If no secondary is connected, or none acknowledges, the reply is simply not sent, and it is sent when a secondary connects (or reconnects), catches up and acknowledges. The primary must go on serving its replication connections while it waits: accepting secondaries, sending records, reading acknowledgements, noticing closed connections. It reads no further command from its client until the reply has been sent.
4. **Which secondary.** Any one. The reply is released by the first acknowledgement that reaches the target, from whichever secondary.
5. **Secondaries and promotion.** The flag is ignored while the process is a secondary. If a process started with `--sync-commit` and `--listen PORT` is promoted, it becomes a synchronous primary from then on (P.4.5): its first write waits for a secondary.
6. **The counter.** `.replication stats` has a seventh counter, `sync_waits`: the number of commands whose reply had to wait for a secondary. A command counts once however long it waits. Over a run of commands on a synchronous primary it grows by at least the number of them that changed a row, a table or an index, and by at most the number that appended log records. It is 0 on a process that never waited.

A client that wants to know whether a reply is being held reads the socket with a timeout. The harness's **probe window** is **1.5 seconds**: a reply that does not arrive within it is a held reply, and a held reply must arrive, once a secondary is back, within the harness's timeout (up to 30 seconds).

### P.4 `.promote`

`.promote` takes no argument (anything after it is `ERR syntax`).

1. **On a secondary that is not diverged**, in this order:
   1. If the process was started with `--listen PORT` (1 to 65535), bind that port. If it cannot, the answer is `ERR replication: <message>`, and the process is still a secondary and has changed nothing.
   2. Stop following: close the connection to the primary and do not reconnect.
   3. Cut the log after the last record that ends a batch (`COMMIT`, `ABORT`, `CKPT_BEGIN`, `CKPT_END` or `TIMELINE`), exactly as chapter 22's start does (P.3.5 there). The old primary's unfinished statement is gone from the log and was never applied.
   4. Apply every complete batch that is received but not yet applied, so that `received_lsn = applied_lsn` before any write is accepted.
   5. Append one `TIMELINE` record with the next timeline number (P.5.2) as the next LSN, and flush it. It ends a batch.
   6. Become a primary: accept writes and, if it is listening, secondaries.
   7. Answer a bare `OK`.
2. **After it**, `.replication status` reports `role=primary`, `connected=false` until a secondary connects, `timeline` one higher than before, and `primary_lsn = received_lsn = applied_lsn` equal to the LSN of the `TIMELINE` record, which is the LSN after the last batch-ending record the secondary had received (its `applied_lsn + 1` once any complete batch still waiting has been applied). Every table, index and page is what the secondary had applied; the only change to the log is the new record.
3. **Errors, all `ERR replication`**: a process that is not a secondary (a primary of any kind, including a promoted one); a diverged secondary (P.5.5).
4. **Memory.** The new role and timeline survive a graceful restart and a crash of the promoted process. Restarted **without** `--replicate-from` it is a primary, on the timeline it had, with every row it had. (A restart *with* `--replicate-from` makes it a secondary again, of whichever primary the flag names: P.5.)
5. **Flags after a promotion.** `--sync-commit` takes effect as P.3.5 says. `--listen PORT` is bound as P.4.1.1 says; a process started without `--listen` never accepts secondaries.

### P.5 Timelines and divergence

1. **The `TIMELINE` record.** `.wal dump` shows it as `<lsn>|TIMELINE|-|<size>` (no page). Its payload is yours; it must name the timeline it starts. It ends a batch for a secondary (chapter 22, P.3.2): a secondary that receives it appends it to its log, applies it (it changes no page) and sets `applied_lsn` to its LSN. Appendix D lists it among the log's types.
2. **Numbers.** A database starts on timeline 1 and has no `TIMELINE` record. A promotion starts the timeline one greater than the greatest timeline the process has ever heard of: from its own log, from the `TIMELINE` records it received, or from a snapshot. Numbers are never reused and never skipped.
3. **The history outlives the log.** The timeline numbers and the LSN each began at survive a graceful restart (which retires the log), a crash, a checkpoint that deletes the segments that held the `TIMELINE` record, and the install of a snapshot: **a snapshot carries the primary's history to the secondary that installs it**. `.replication status` reports `timeline` as the timeline of the process's last log record (`received_lsn`).
4. **The HELLO** names the timeline of the secondary's last record (as its own history knows it), next to its last LSN and its page size. The primary decides as follows, extending chapter 22's P.4.2 (the table of section 4):
   - page size different: refuse, as before;
   - `have` beyond the primary's last LSN: if the HELLO's timeline equals the timeline of the primary's last record, send a snapshot (chapter 22); otherwise **diverged**;
   - `have` at or below the primary's last LSN: if the HELLO's timeline does not equal the timeline the primary's history puts `have` on, **diverged**; otherwise stream or snapshot exactly as chapter 22 says.
5. **Diverged.** When the primary decides *diverged*, it sends no record and no snapshot and keeps no state for that connection; its `secondaries` and its counters do not change. The secondary:
   - reports `diverged=true`, `connected=false`, `role=secondary` in `.replication status`, and keeps doing so;
   - writes nothing while it runs diverged: no page, no log record, no history entry (what it holds is the only copy of what the old primary acknowledged). Its graceful shutdown is therefore not chapter 21's: it flushes nothing, writes no floor and does **not** retire the log, so `wal/` and the data file stay as they were when it was refused, and the records after the fork survive a `.exit`;
   - does not connect again until it is restarted (a restart with the same data directory and the same flag makes the same decision);
   - answers `.ping`, `.echo`, `.exit`, `.replication` and `.wal` and `.recovery` as usual, and **every other command** with `ERR replication: diverged`, reads and writes alike, including `.promote`;
   - says why on stderr.

   A diverged process started again on an **empty data directory** is a new secondary and follows (chapter 22).
6. **Followers.** A secondary whose history is a prefix of the new primary's, restarted with `--replicate-from` pointing at it, is not diverged and installs no snapshot if the log serves it: it receives the `TIMELINE` record and reports the new timeline. An old primary that comes back as a secondary with nothing the new primary lacks is such a follower.

   **A directory last run as a primary is recovered, not cut** (Concepts section 4 says why). A process that runs as a primary (started without `--replicate-from`, or promoted) keeps a mark of its own: a small file in the data directory, written when it starts or becomes a primary. A start with `--replicate-from` on a directory carrying the mark runs chapter 21's **full recovery** (analysis, redo, undo with `CLR`s and `ABORT`) instead of the cut, then removes the mark. If an unfinished statement was undone, the new records put its last LSN past the fork and it is reported *diverged*; otherwise its tip is unchanged and it follows as above.

### P.6 `.replication status` and `.replication stats`, extended

`.replication status` now prints **ten** rows, in this order, then `OK` (chapter 22 defined the first five and left room for more):

```
| role=primary|secondary
| connected=true|false
| primary_lsn=<n>
| received_lsn=<n>
| applied_lsn=<n>
| timeline=<n>
| lag=<n>
| secondaries=<n>
| sync_commit=on|off
| diverged=true|false
```

| Key | Meaning |
|---|---|
| `timeline` | the timeline of the process's last log record (1 for a database that never saw a `TIMELINE` record) |
| `lag` | `primary_lsn - applied_lsn`, in records; on a primary it is the distance to its slowest connected secondary, 0 if none is connected |
| `secondaries` | on a primary, the number of secondaries whose handshake completed and whose connection is up; 0 on a secondary |
| `sync_commit` | `on` on a primary for which `--sync-commit` has effect (P.3.1) including a promoted one; `off` otherwise, a secondary included |
| `diverged` | `true` only on a secondary in the diverged state (P.5.5) |

`.replication stats` prints **seven** counters, in the order of chapter 22 followed by `sync_waits` (P.3.6). Any other argument is `ERR syntax`; both commands read and write no page. A process with neither flag prints `timeline=1`, `lag=0`, `secondaries=0`, `sync_commit=off`, `diverged=false` and, for the counters, zeros.

### P.7 What changes in earlier chapters

1. **Chapter 22.** The five status rows are followed by five more; the six counters by a seventh; the HELLO carries a timeline; P.4.2's decision has the new outcome *diverged*. `.checkpoint` on a secondary is `ERR readonly` (chapter 22 left it untested). The batch-ending record types now include `TIMELINE`, in the secondary's cut at start and in its apply.
2. **Chapters 20 and 21.** The log has one more record type, `TIMELINE`. Recovery treats it as a record that ends a statement and changes no page. `.wal dump` accepts it as a type.
3. **Chapter 1.** `--sync-commit` has an effect (P.3.1); the chapter 1 test that passes it together with `--listen 0` still passes.
4. **Chapter 24 onwards.** `BEGIN`/`COMMIT` decide what "a command" means for the wait of P.3.2: inside a transaction nothing can be applied before the end, so the statements do not wait and the wait is the `COMMIT`'s (or the `ROLLBACK`'s), as chapter 24 (P.10.2) says.

### P.8 Example session

Three processes: a synchronous primary `P` and two secondaries `R1` and `R2` (started in that order, so that `P` has somebody to wait for). Prompts show the process; the numbers depend on your record layout and will differ.

```
P  > CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)
OK
P  > INSERT INTO users VALUES (1, 'ann'), (2, 'bob')
OK 2
P  > INSERT INTO users VALUES (3, 'cy')
OK 1
R1 > SELECT id, name FROM users                    # at once: the reply above waited for a secondary to apply
| 1|ann
| 2|bob
| 3|cy
OK 3 rows
R1 > INSERT INTO users VALUES (4, 'di')
ERR readonly: this process is a secondary
P  > .replication status
| role=primary
| connected=true
| primary_lsn=35
| received_lsn=35
| applied_lsn=35
| timeline=1
| lag=0
| secondaries=2
| sync_commit=on
| diverged=false
OK
P  > .replication stats
| records_sent=70
| bytes_sent=12208
| snapshots_sent=0
| snapshot_pages_sent=0
| records_applied=0
| snapshots_installed=0
| sync_waits=3
OK
```

Now `P` is killed (`kill -9`). On `R1`:

```
R1 > .replication status                           # the connection closed; R1 goes on answering reads
| role=secondary
| connected=false
...
| timeline=1
...
OK
R1 > .promote
OK
R1 > .replication status
| role=primary
| connected=false
| primary_lsn=36
| received_lsn=36
| applied_lsn=36
| timeline=2
| lag=0
| secondaries=0
| sync_commit=on                                   # R1 was started with --sync-commit and --listen
| diverged=false
OK
R1 > .wal dump 3
| 34|PAGE|6|189
| 35|COMMIT|-|17
| 36|TIMELINE|-|21
OK 3 rows
```

`R2` is stopped and started again with `--replicate-from` pointing at `R1`:

```
R2 > .replication status
| role=secondary
| connected=true
| primary_lsn=36
| received_lsn=36
| applied_lsn=36
| timeline=2
| lag=0
| secondaries=0
| sync_commit=off
| diverged=false
OK
R1 > INSERT INTO users VALUES (4, 'di')            # waits for R2 (sync_commit=on), then:
OK 1
```

Had `P` come back instead, with a write the secondaries never received (say its record 36), its HELLO would have been `(36, timeline 1)`; `R1`'s history puts LSN 36 on timeline 2; and `P` would have answered `ERR replication: diverged` to everything but `.ping` and the commands that describe it.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 23
```

Use `--through 23` to include chapters 1 to 22. The tests are in `harness/chapters/ch23/`: two `.dbt` scripts and three Python files with 19 tests, plus a helper, `dbtest/failover.py`, which checks the ten rows of `.replication status` and the seven counters, starts a command whose reply must not come yet, and pauses a process with `SIGSTOP`. The `Cluster` of chapter 22 gained `reconfigure`, which restarts a node that is down with another role, keeping its data directory and its port. The randomized tests are seeded (`--seed N` replays a run) and use the model of chapter 20. They need a machine that lets processes connect to each other on 127.0.0.1.

| Test | What it checks |
|---|---|
| `promote_syntax` | A script on a process with neither flag: the ten status rows and seven counters (all zero, `timeline=1`), `.promote` on a primary is `ERR replication`, every malformed form is `ERR syntax`, and the failed promotion changed nothing. |
| `readonly_without_primary` | A script on a secondary whose primary is not there: writes of every kind are `ERR readonly` (before `ERR name`), reads work, `.wal stats` shows no log; `.promote` answers `OK`, the status says `role=primary`, `timeline=2`, `primary_lsn=1`, and the same statements now work. |
| `test_readonly` (3 tests) | Every write of P.2's table, SQL (`VACUUM` included) and meta, is `ERR readonly` on a secondary with data, and afterwards its log, page count, page-LSNs and tables are untouched and it keeps following; every read of P.2 works; a refused write does not depend on the operands. |
| `test_sync` (6 tests) | With `--sync-commit` and one secondary, a read on the secondary right after every `OK` of a random workload shows the state just acknowledged, and `sync_waits` counts the waits; without the flag a paused secondary delays nothing and `sync_waits` is 0; with the only secondary killed a write is not answered within 1.5 s, is answered once the secondary is back and has the row, while reads and `.replication status` still answer; with one of two secondaries paused, commits are answered; `--sync-commit` without `--listen` is ignored; after 40 acknowledged writes the primary is killed, the most advanced secondary promoted, and every acknowledged row is there. |
| `test_failover` (10 tests) | `.promote` after the primary's death: `role=primary`, `timeline=2`, exactly one `TIMELINE` record at `applied_lsn + 1`, the old table, writes accepted, a second `.promote` is `ERR replication`; with its `--listen` port taken, `.promote` is `ERR replication` and changes nothing, and succeeds once the port is free; timeline and rows survive a graceful restart and a crash; the other secondary, restarted at the new primary, follows with no snapshot and equal rows, pages and log; an old primary with nothing unshipped follows too; the **divergence test**: an old primary with writes that never left it, and a secondary ahead of the promoted one, are refused (`diverged=true`, `ERR replication`, their logs unchanged, nothing sent, the new primary untouched), still refused after a restart (a graceful stop left the log as it was), and follow from an emptied directory; timeline numbers across three promotions, a log retirement and a snapshot joiner (promoted to timeline 3, not 2); a promoted `--sync-commit` process waits for a secondary; a stopped secondary makes the primary's `lag` grow and it is 0 after it resumes; promotion drops a half-finished statement and its follower is not called diverged. |

If a test fails:

- **`ERR name` or `ERR syntax` instead of `ERR readonly`.** The front check comes after parsing names or arity: put it first (P.2). A write that is *not* refused usually has a meta-command route you forgot: compare your list with the table of P.2.
- **A secondary's `.wal stats` `lsn` grew after a refused write.** Something wrote on the way to refusing. Check for a lazily created root page or catalog entry on a read path, and add the bottom check of Concepts section 2 so that it fails loudly.
- **A sync commit returns at once.** The wait is before the flush, or reads `received_lsn` where it should read `applied_lsn`, or releases on the *last* acknowledgement seen, not one that reaches the target. **A sync commit never returns after the secondary came back:** the secondary acknowledges only when it receives a message; a secondary that is exactly caught up must still acknowledge after the HELLO.
- **The primary is blocked and cannot accept the secondary.** Your wait loop does not serve the listening socket.
- **`.promote` leaves the old LSN numbering.** The `TIMELINE` record must be the *next* LSN after the cut, and `applied_lsn` must be set to it.
- **The second promotion is on timeline 2 again.** The history was not saved before the log was retired, or did not travel with a snapshot (P.5.3).
- **A follower is called diverged although nothing was lost.** Its HELLO sent the timeline of the *old primary's current tip* instead of the timeline of its own last record; or the secondary did not cut its half statement at start, so its last LSN is beyond the fork.
- **A diverged process answers `OK` to `SELECT`.** The state is not checked before dispatch. **It follows after a restart with the same flags:** the timeline was not sent in the HELLO, so the primary took chapter 22's snapshot row.
- **`--seed N`** replays a random run; **`--keep-data`** keeps every data directory, `wal/` and your history file included.

## Going further

These are optional and untested.

- **Quorum synchronous commit.** Let `--sync-commit K` wait for `K` secondaries. What happens to availability with `K = 2` and two secondaries? Show with the formulas of Performance section 2 when `K = ⌈N/2⌉` (a majority of the `N + 1` nodes, leader included) is the right choice.
- **A timeout.** Add `--sync-timeout-ms N` that makes a waiting commit answer anyway, and count it. What guarantee have you given up, and who should be told?
- **Wait for a position.** Add `.wait_lsn <n> [ms]` that blocks until the process's `applied_lsn` reaches `n`. Use it from a client to make reads on any secondary read-your-writes, and measure the price.
- **Rewind.** Implement `pg_rewind` for ByoDB: from two histories find the fork point; for every record the old primary wrote after it, restore the before-image on the old primary (a log you already know how to undo, in chapter 21), and let it follow. Which pages must it re-fetch because their before-images are not in the log?
- **Fencing token.** Give every promotion a random 64-bit identity as well as a number, carry the pair in the HELLO and the `TIMELINE` record, and refuse a mismatch. It closes the two-promotions-at-once hole of section 4. What does it still not prevent?
- **Automatic failover.** Add a monitor that promotes the most advanced secondary after three missed pings. Break it with a `SIGSTOP` on the primary: when does it cause the split brain it was meant to prevent?
- **Reading.** The PostgreSQL manual on high availability, in particular synchronous replication, the `recovery_target_timeline` setting and `pg_rewind`; Ongaro and Ousterhout, *In Search of an Understandable Consensus Algorithm* (Raft), for terms and log matching; Abadi, *Consistency Tradeoffs in Modern Distributed Database System Design* (PACELC); the MySQL manual on semisynchronous replication; Kleppmann, *Designing Data-Intensive Applications*, chapter 5.
