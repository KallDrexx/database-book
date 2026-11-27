# Chapter 27. Cursors

## Where we are

![The ByoDB architecture with the executor and the transaction manager highlighted](figures/ch27-architecture.svg)

*Figure 27.1. The ByoDB architecture. A cursor lives in the executor (an operator tree that is paused instead of drained) and in the session state that the transaction manager owns (the cursor table, which a transaction's end empties).*

Every `SELECT` so far has been a single round trip: the database runs the whole plan, writes every row to the client, and ends with `OK <n> rows`. That is fine for a dozen rows and wrong for ten million. A client may want a page of a report, the first matches of a search, or a batch job that processes rows as it reads them; the database should not hold or send a result nobody has asked for, and a client that stops after a hundred rows should not have paid for the other nine million.

A **cursor** is the answer. `DECLARE` plans a query and gives it a name; `FETCH n` pulls the next `n` rows through the plan and **pauses** it; `CLOSE` throws it away. Between two `FETCH` commands the query is suspended: its operators remember where they are, and the session can run any other statements. The idea is small, because chapter 15 built the executor as a pull model: an operator produces a row only when its parent calls `next`. A `SELECT` is a loop that calls `next` on the root until it returns nothing; a cursor is the same loop with the client holding the counter. The work of the chapter is in what the pause costs and risks: the pages, locks, snapshot and temp files a suspended query holds, and what the cursor shows when the table changes under it.

## Goals

By the end of this chapter you will be able to:

- explain a cursor as a suspended iterator tree, and say which operators stream rows and which have to finish their work before the first row is returned;
- suspend a scan without holding a pinned page, and resume a B+tree scan after the tree has been changed, split or vacuumed in the meantime;
- give a cursor a lifetime tied to its transaction, and release its tree, locks and temp files at `CLOSE`, at the transaction's end and after an error;
- say what a cursor returns when other sessions (or its own session) change the table, and enforce that answer with locks in the default mode and with the snapshot under `--concurrency mvcc`;
- plan a query for its first rows instead of its last, and use an ordered index scan to avoid a sort that would spill;
- predict what a cursor costs in page reads, pins, locks, memory and temp pages, and compare it with paging by `LIMIT` and `OFFSET`.

## Concepts

### 1. A query you can walk away from

Chapter 15 introduced the iterator interface: `open`, `next`, `close`. The executor calls `open` on the root, then `next` until it answers "no more rows", then `close`. Each call to `next` on the root calls `next` on its children, and so on down to the scans; one row travels up the tree for each call. The calling loop is the only thing that decides **when** a row is produced.

A cursor hands that loop to the client. The three statements are:

```
DECLARE name CURSOR FOR <select>
FETCH [n] FROM name           -- n rows, default 1
CLOSE name
```

`DECLARE` parses, binds and plans the `SELECT` exactly as a plain `SELECT` would be (chapters 14 to 19), and stores the plan under the name in the session. `FETCH n` builds the operator tree from that plan the first time, calls `next` on the root up to `n` times, prints what came back, and returns. If fewer than `n` rows came back, the tree is exhausted. `CLOSE` calls `close` on the tree and forgets the name.

The slices of a cursor together are the rows of the query. That is the whole contract of `FETCH`, and the rest of the chapter is about keeping it true cheaply and safely:

```
DECLARE c CURSOR FOR SELECT id, name FROM users ORDER BY id
FETCH 3 FROM c        -- rows 1 to 3
FETCH 3 FROM c        -- rows 4 to 6
FETCH 3 FROM c        -- rows 7 to 9, or fewer when the table ends
```

Why not `LIMIT` and `OFFSET`? Paging with `LIMIT n OFFSET m` is a new query each time, and the database cannot skip `m` rows without producing them, so page `j` costs `j` times page 1 and the whole sequence costs the square of the table. A cursor resumes where it stopped (Performance, section 3 has numbers), and all its slices come from **one** consistent result (section 5), where separate queries can see different tables.

### 2. The suspended iterator tree

What is a paused query? It is the operator tree together with each operator's private state, which is exactly what `next` needs in order to continue. Figure 27.2 shows a simple one.

![A session holding a cursor whose operator tree is Project, Filter and SeqScan, with the state that is kept between commands](figures/ch27-suspended-tree.svg)

*Figure 27.2. A cursor and its tree. `FETCH 3` calls `next` three times on the root and stops. What the tree keeps is the position of the scan, a copy of the rows of one page and the next slot to deliver: no frame is pinned.*

The state that a tree keeps is different for every operator, and it determines what the cursor costs:

| Operator | State kept between two `FETCH`es |
|---|---|
| `SeqScan` | the page it is on (the rows of that page, already decoded) and the next slot; the list of pages to come |
| `IndexScan` | the last key it returned (section 3) |
| `Filter`, `Project`, `Limit` | nothing, or a counter (`Limit`) |
| `IndexNestedLoop` join | the outer row it is working on; the probe is made again for each outer row |
| `HashJoin` | the whole hash table of the build side, and the position in the probe side |
| `Sort` | all the input, in memory or in sorted runs on disk, and the position in the output |
| `HashAggregate`, `SortAggregate`, `HashDistinct` | all the groups, in memory or spilled |

The table has two kinds of rows, and the difference is the most important fact about cursors. Operators in the top half are **streaming**: they need one row of input to make one row of output, so their state is a position and the cursor is cheap. Operators in the bottom half are **blocking**: they cannot return their first row before they have consumed all of their input (a sort cannot know the smallest row until it has seen every row; a `GROUP BY` cannot complete a group until the input ends). A tree with a blocking operator does all of that work during the **first** `FETCH`, however few rows it asks for, and then keeps the result, in memory or in temp files, for the later ones. `FETCH 1` on a cursor over `ORDER BY k` of a large table is as expensive as the full sort, and that is no flaw of the implementation: it is what the plan says. Section 6 shows how to make a cursor stream when the ORDER BY allows it.

When does the work happen: at `DECLARE` or at the first `FETCH`? ByoDB **builds and opens the tree at the first `FETCH`**. `DECLARE` does the parts that can fail and that the client wants to learn at once (parsing, name resolution, type checking, planning, and the locks of section 5), and reads no row. A cursor that is declared and never fetched, or fetched after a long pause, should not have sorted anything yet, or hold memory and temp files for nothing. (Some systems start the query at `DECLARE`; the difference is when the cost is paid.)

#### What `FETCH` does

The whole of `FETCH` is a short loop; the care is in what happens at its edges.

```
FETCH n FROM c:
    find c in the session's cursors, else ERR name
    if c has no tree: build it from the plan; open it
    else: repoint the tree at the current catalog and index objects     (section 3)
    rows = []
    while len(rows) < n:
        row = next(root)
        if row is nothing: c.exhausted = true; break
        rows.append(row)
    suspend every scan in the tree                                      (section 3)
    c.fetched += len(rows)
    print rows; print "OK " + len(rows) + " rows"
```

Three edges deserve a sentence each. **A short slice means the end**: if `len(rows) < n` the tree has run out, and every later `FETCH` answers `OK 0 rows`; the cursor stays open (and keeps its locks, section 5) until `CLOSE` or the end of the transaction. **`FETCH 0`** is allowed and returns no rows without touching the tree. **A runtime error** in the middle of a slice (division by zero in the ninth row) cannot be reported half-way: the slice is not printed, the answer is the error, and the cursor is closed, because a pull operator that has thrown an exception has no state worth resuming. The transaction is unharmed, as with any failed statement (chapter 24). This is the "error in the middle of a stream" that chapter 15 left for this chapter: the rows of earlier slices have been delivered, and the slice that fails reports the error alone.

### 3. Suspending without holding pages

The first design that comes to mind for a paused scan is the obvious one: keep the page the scan is on **pinned** (chapter 6) so that it is still in the buffer pool when the cursor is fetched again, and keep a pointer into it. It is simple, and wrong for a small pool. A pinned frame cannot be evicted, so every open cursor takes a frame (a join takes two or three) from everybody else for as long as the client leaves it open, which may be minutes. With `--pool-size 16`, seventeen cursors would exhaust the pool and the next `FETCH` would answer `ERR capacity` on an idle database. A resource that clients hold for unbounded time must not be the scarcest one the database has.

ByoDB's rule is therefore: **between two commands a cursor holds no pinned frame.** The scan remembers a *position*, not a *page*, and finds the page again when it resumes. How it finds its place differs by access path.

**Heap scans.** The scan reads one heap page at a time and decodes the rows of that page (chapter 5's `scan` does this already). A cursor over a `SeqScan` keeps those rows and the slot number of the next one, and the list of heap pages still to visit. Nothing refers to a frame. When the rows of the page run out the scan reads the next page, through the pool, as usual. A `FETCH` that ends in the middle of a page leaves the page's rows in the cursor, so resuming costs **no** page read at all.

The copy is safe because of what the layers below guarantee. Under locking the cursor's table lock (a scanning cursor holds `S` on the table) means nobody else changes the table; under MVCC the copy may be stale (another session may have set `xmax` after the page was read), but visibility is decided by the snapshot, which already says such changes are invisible. In both modes the copy is as good as the page.

**Index scans.** Here the obvious position, "the leaf I was on and the next slot in it", is the wrong one. Figure 27.3 shows why.

![An index scan suspended in leaf B while VACUUM merges leaves B and C; the saved leaf pointer is dangling, the saved key still works](figures/ch27-resume.svg)

*Figure 27.3. Why an index scan remembers a key and not a leaf. While the cursor is suspended after key 60, the last entry of leaf B, another session's `VACUUM` removes entries, the tree merges two leaves and frees one. A pointer saved by the cursor now names a free page. The key 60 names a place in the tree that always exists.*

A B+tree scan walks the leaf chain through sibling pointers (chapter 9). If it saves the sibling pointer and the tree changes before it resumes, the pointer can name a leaf that was merged into its neighbour and freed, perhaps reused as another page. Under locking a scanning cursor holds `S` on the table, so nobody else changes it (a point-lookup cursor holds only its row, but it returns at most one row and resumes by key like any index scan); under MVCC other sessions change tables and indexes all the time, and `VACUUM` removes entries and merges leaves. The cursor must tolerate that.

The robust position is **the last key returned**. B+tree keys are unique (chapter 10 appends the RID to every entry), ordered, and always meaningful, so "continue with the first key greater than `k`" is a question the tree can answer whatever has happened to its shape. Resuming therefore starts with a normal descent from the root:

```
IndexScan resume:
    descend from the root to the leaf that would hold last_key
    skip entries with key <= last_key
    continue along the leaves as before
```

The cost is one descent per `FETCH` (the tree's height), mostly pool hits because the top levels are hot (Performance, section 2). In exchange the scan holds nothing between commands, and the tree may be split, merged or vacuumed freely. The same idea, "remember a key and search again", is how a client does *keyset pagination* (`WHERE id > last_seen ORDER BY id LIMIT n`) without a cursor.

A hash-index scan answers one equality key (chapter 11) and so has a short list of RIDs; it keeps the list, which is safe for the reasons that make a heap page copy safe.

**Stale handles.** One more thing is easy to forget. The layers above the pool (the catalog, the table objects with their cached free-space maps, the index objects with their cached roots) are discarded and rebuilt after the undo of a failed statement or a rollback (chapter 24, section 6), because the pages beneath them changed. A tree that was built a while ago holds the old objects. A B+tree root that has split since is the typical casualty: the old object still names the old root, so the descent would start from the wrong page. ByoDB's cursor therefore **re-resolves every table and index by name before each resume**, and an operator never uses a handle that it was given before the pause. This is a general rule for anything that lives across commands.

### 4. Lifetime: a cursor belongs to a transaction

What bounds the life of a cursor? There are three natural choices, and real systems offer all of them.

1. **Until `CLOSE`**, like a file handle. The cursor then outlives its transaction, and so must the locks or snapshot it depends on: a forgotten cursor holds them forever.
2. **Until the end of the transaction**, closed or not. This is the SQL standard's default and PostgreSQL's. The cursor's resources are the transaction's, which releases them all at once.
3. **Across transactions** (`WITH HOLD`): at `COMMIT` the database **materializes** the rest of the result into a temporary store, so that it depends on no lock or snapshot, and the cursor lives on. Right for a long batch job, and a more expensive feature: the whole cost of the result is paid at `COMMIT`.

ByoDB implements the second. Figure 27.4 shows what each command does along a transaction.

![A timeline of BEGIN, DECLARE, FETCH, FETCH, CLOSE and COMMIT with what each does, costs and holds](figures/ch27-lifetime.svg)

*Figure 27.4. One transaction. `DECLARE` plans and takes locks, the first `FETCH` starts the tree and does any blocking work, later `FETCH`es pay for the rows they return, `CLOSE` frees the tree, `COMMIT` frees everything else. The locks of the default mode last to the end of the transaction, whatever `CLOSE` did.*

Concretely:

- **`DECLARE` needs an open transaction.** In autocommit every statement is its own transaction, which would end, and close the cursor, before the first `FETCH`. Rather than a cursor that silently dies, ByoDB answers `ERR txn`, as PostgreSQL does.
- **`COMMIT`, `ROLLBACK`, a deadlock rollback and the end of the process close every cursor** of the session. A cursor is private to its session: another session's `FETCH c` is `ERR name`, and two sessions can each have a cursor called `c`.
- **`CLOSE` releases the tree and its temp files**, and nothing that belongs to the transaction. In particular it does **not** release the locks the cursor's `SELECT` took. That is chapter 25's strict two-phase locking, not an oversight: a lock released before the transaction ends can let another transaction change what this one has read.
- **A failed statement leaves the cursors open**; only a `FETCH` that fails at run time closes its own cursor (section 2).
- **A cursor writes nothing.** No log record, no dirty page, no transaction id under MVCC; a transaction that only reads through cursors commits without a flush, and a crash loses the cursors with the rest of the process's memory.

A transaction can hold many cursors, several on the same table, each with its own position.

### 5. Stability: what does a cursor see when the table changes?

Suppose a cursor has returned 1,000 rows of a 10,000-row table and a transaction commits a change. What are rows 1,001 and later? SQL names the options: **insensitive** (the result as it was when the cursor was opened), **sensitive** (the table as it is when each row is fetched, so a row that moves can be seen twice or never) and **asensitive** (unspecified, whatever is cheapest). Only an insensitive cursor is one a client can reason about, and it is what the contract of section 1 requires: **the slices together are the rows the same `SELECT` would have returned at `DECLARE`, in the same transaction.** How to provide it depends on the concurrency control the database runs, and ByoDB has two (Figure 27.5).

![Two columns: with locking, a cursor holds a table lock and the writer waits; with MVCC, the cursor reads its snapshot and the writer does not wait](figures/ch27-stability.svg)

*Figure 27.5. Two ways to a stable cursor. Locking keeps the table from changing, at the cost of making writers wait for the end of the reader's transaction. MVCC lets the table change and keeps the cursor on its snapshot, at the cost of the versions the snapshot holds back.*

**Under locking (the default).** `DECLARE` takes **exactly the locks the same `SELECT` would take** (chapter 25, P.4: a shared lock on each table it scans, or a lock on the row of a point lookup through a unique index, plus the intention locks), and those locks last to the end of the transaction. While they last, no other session can change what the cursor reads, so the cursor is insensitive without copying anything. Two consequences follow, both of strict 2PL and not of cursors. A writer of a table that a cursor reads **waits for the end of the cursor's transaction**, not for `CLOSE`: a cursor fetched once a minute for an hour holds the table against writers for the hour. And `DECLARE` itself can **wait**: if another session has uncommitted changes to a table the cursor needs, `DECLARE` answers `WAIT` and completes when the lock is granted. `FETCH` never waits, because every lock was taken at `DECLARE`.

A cursor over a point lookup (`WHERE id = 7` through the primary key) holds one row lock and a table intention lock, so other sessions can change the rest of the table. The lock follows the plan's shape, as in chapter 25.

**Under MVCC.** Nothing is locked and nothing waits. The cursor reads through **its transaction's snapshot**, the one taken at `BEGIN` (chapter 26, section 3), with the visibility rule of section 4 of that chapter in every scan it runs. Other sessions can update, delete, insert, roll back and run `VACUUM` between two `FETCH`es: whatever they do is a newer version or an ended deleter that the snapshot says to ignore. The cursor therefore returns what its transaction saw. Rows that other sessions committed between `BEGIN` and `DECLARE` are not returned either: they are after the transaction's snapshot, and the cursor takes no snapshot of its own. A `SELECT` and a cursor in one transaction therefore always agree.

The price is the one chapter 26 charged every long transaction: `VACUUM` cannot remove any version the snapshot can see, so a cursor open for an hour pins an hour of garbage (Performance, section 4). Under locking writers pay, under MVCC space pays; the cursor is the same.

#### Changing the table you are reading

One case involves no other session. A transaction opens a cursor on `t`, fetches a few rows, then runs `UPDATE t SET ...` itself. Under locking the session upgrades its own lock; under MVCC the new versions belong to its own transaction, which the visibility rule always shows to it. In both modes **the cursor could see the session's own change**: rows it has not fetched may have been updated, rows may have been added ahead of it, and an `UPDATE` that moves a row to a key the cursor has not reached makes it return the row twice. This is the cursor form of chapter 15's Halloween problem.

There are three answers, and a real system picks one:

1. **Let the cursor see the change.** Cheap, and the results are unpredictable.
2. **Make the cursor ignore it**: stamp every version with the number of the statement that wrote it and let the cursor see only versions older than its `DECLARE`. This is PostgreSQL's *command id*, and ByoDB's version header has no such field.
3. **Refuse.** A session may not change a table that one of its own open cursors reads.

ByoDB takes the third: `INSERT`, `UPDATE`, `DELETE` and the drop of the table or one of its indexes, by SQL or by the row commands of chapters 7 and 10, answer **`ERR txn`** while the session has an open cursor that reads the table, and change nothing. The cursor's `SELECT` may name many tables; all of them are protected. Other tables are free, `CLOSE` lifts the ban, and so does the end of the transaction. It is a deliberate restriction that gives both modes the same simple answer (the second option is an exercise), and it applies to the cursor's **own session** only: other sessions are governed by locks or the snapshot.

### 6. Planning for the first rows

The optimizer of chapters 18 and 19 minimizes the cost of producing **all** the rows of a query, because that is what a `SELECT` does. A cursor is different: a client may fetch ten rows and close it, or fetch a hundred at a time over an hour. For such a client the cost that matters is the cost of the **first** rows, and the two costs can prefer different plans.

The standard example is `ORDER BY`. Take a table of 100,000 rows, an index on `id`, and the query `SELECT * FROM t ORDER BY id`. The plan the optimizer chooses for a `SELECT` is a sequential scan and a sort (a table scan is `P` sequential page reads; reading 100,000 rows through the index is up to 100,000 random heap reads). The sort is blocking and, with a small `--work-mem`, spills: every row is written to a temp file and read back (chapter 16). If the client wants 20 rows, the alternative is wildly better: walk the index from its smallest key, which returns rows in `id` order, one heap read each, and stop after 20. Figure 27.6 compares the two.

![Left: Sort over SeqScan; right: IndexScan alone. Below, pages read against rows returned: a flat line for the sort and a rising line for the index](figures/ch27-first-rows.svg)

*Figure 27.6. A blocking plan pays everything up front; a streaming plan pays per row. The lines cross at about as many rows as the table has pages: a cursor that will not read that many rows, or that wants its first row early, should stream.*

PostgreSQL plans a cursor as if only a tenth of its rows will be fetched (`cursor_tuple_fraction`, default 0.1). ByoDB uses a simpler, deterministic rule instead of a cost estimate. **When a cursor's `SELECT` has an `ORDER BY` that an index can deliver, the cursor reads the table through the index and does not sort.** The conditions are all structural:

1. the `SELECT` reads **one table** (no join), has no `GROUP BY`, no aggregate and no `DISTINCT`;
2. every `ORDER BY` item is a plain column of the table (after resolving aliases), **ascending**;
3. the items, in order, are the leading columns of some **B+tree** index of the table (the index may have more columns; a hash index has no order);
4. the plan the optimizer chose for the table would be a **sequential scan** (with or without a filter above it). If a `WHERE` already picked an index for its own condition, the rows do not come in the order of another index and the `Sort` stays.

When they hold, `SeqScan(t)` is replaced by a scan of the whole index key range, `IndexScan(t.idx)`, and the `Sort` (or `TopN`) disappears; a `Limit` above stays. If several indexes qualify, the one with the fewest columns, then the smallest name, wins, so that the choice is the same in every implementation. With no index of that kind the plan is the optimizer's, and the cursor sorts, in its first `FETCH`.

Two details make the replacement correct. **NULLs:** the order of chapter 16 puts NULL first in ascending order, and the order-preserving key encoding of chapter 2 sorts NULL first too, so the index order is the `ORDER BY` order. **Versions:** under MVCC the index has an entry for every version, and the scan's visibility test skips the entries whose versions the snapshot does not see, so the rows that come out are the visible ones, in key order.

The rule applies **only to cursors**. A plain `SELECT` keeps chapter 18's plan, and `EXPLAIN` of the same text still shows `Sort` over `SeqScan`: nothing earlier changes. `.set opt off` (chapter 18) disables the rewrites, and this one with them.

`ORDER BY a` on a non-unique `a` has no specified order among equal keys, in a `Sort` or an index scan (which orders them by RID), so tests compare sequences only for unique or fully ordered keys.

### 7. Cursors and the layers below

A cursor touches the lower layers only by reading. **Pages:** reads go through the pool as for any query; nothing stays pinned (section 3). **Log and recovery:** a cursor writes no record and takes no transaction id; a crash discards cursors with the rest of the process's memory. **Replicas:** a secondary applies the log by physical redo (chapter 22), so a cursor on it would read pages that change underneath it; chapter 26's secondary snapshot and the resume-by-key of section 3 are the pieces that would make it stable. ByoDB does not specify cursors on secondaries and the harness does not test them.

## Performance

### 1. Memory: streaming and blocking

A streaming cursor holds a constant amount of server memory however large the result: one page of decoded rows per scan, the current outer row of a join, and a few counters. That is the **constant memory for arbitrarily large results** that makes cursors worth having, and it holds for any plan made of scans, filters, projections, limits and index nested-loop joins. A blocking operator replaces the constant by its own state:

| Plan has | Memory a suspended cursor holds | Temp pages |
|---|---|---|
| scans, filters, projections, `Limit`, index nested-loop joins | a page of rows per scan | 0 |
| `Sort` (or `SortAggregate`) | up to `--work-mem` pages in memory; the rest in sorted runs | `N × passes` (chapter 16) |
| `TopN` (`ORDER BY ... LIMIT k`) | a heap of `k` rows | 0 (more than the budget: falls back to a sort) |
| `HashAggregate`, `HashDistinct`, `HashJoin` build side | the groups or the build rows, up to the budget | spilled partitions beyond it |

The budget is **per operator and per cursor**: forty open cursors that each sort may hold forty budgets, and a server that sizes `--work-mem` for one query at a time can be run out of memory by a client with forty cursors. ByoDB does not cap the total.

### 2. Page reads

The numbers below are the bounds the harness checks, with `r` rows per heap page, `P` pages in the table, `h` the height of the index and `c` its leaf capacity (chapter 8's `c`; a leaf is at least half full).

```
FETCH of k rows, streaming scan of one table      ≤ ⌈k / r⌉ + 4        (the first FETCH of a cursor: ⌈k / r⌉ + 6)
the whole table through F FETCH commands          ≤ P + F              (as one SELECT of the table, plus one page per FETCH)
FETCH of k rows, ordered index scan, any FETCH    ≤ h + 1 + ⌈k / ⌊c/2⌋⌉ + k
FETCH of a cursor that has sorted                 0 table pages, 0 temp pages written     (everything happened in the first FETCH)
FETCH n, or CLOSE, on an exhausted cursor         0
```

The first line says that **pages read are proportional to rows fetched**, which is the whole point: `FETCH 10` on a 100,000-row table reads one or two heap pages, not the table. The constant is slack for the pages around the rows that a cold pool must also read (catalog, free-space map, the scan's start); the harness also requires the first `FETCH 10` to read under 1% of the table. The `+ F` in the second line is the allowance for resuming: an implementation that re-reads the page it paused on pays one page per `FETCH`; ByoDB's heap scan keeps the page's rows and pays nothing. An index scan pays **one descent per `FETCH`** (the `h`): the cost of holding no leaf between commands. With the top of the tree hot it is pool hits, not reads; the bound is for a cold pool. The `k` heap reads are the price of reading rows in index order when the table is not stored in that order: one distinct heap page per row in a table loaded in random key order.

Compare the third line with a sort. Reading `k` rows through the index costs about `k` pages; reading and sorting the table costs `P` pages for the read plus `N × passes` temp pages written (and read back) for the sort (chapter 16, with `N` here the pages of sort input), and all of it before the first row. The ordered scan wins for the first `k` rows whenever `k` is below the number of pages of the table, and loses beyond: **to read the whole table in order, the sort is cheaper**, which is why the rule of section 6 is for cursors (whose first rows matter) and not for plain `SELECT`s.

### 3. Cursors and `LIMIT ... OFFSET` paging

A client that wants a table in pages of `n` rows can use a cursor (`FETCH n` repeatedly) or repeated queries (`LIMIT n OFFSET m` with growing `m`). With `N` rows and `r` rows per page:

```
cursor        N / r pages                         once through the table
OFFSET paging Σ over pages j of ⌈(j × n + n) / r⌉  ≈ N² / (2 × n × r) pages
```

For `N = 100,000`, `n = 100`, `r = 100` the cursor reads 1,000 pages and the paging about 500,000: the ratio is `N / (2n)`. With an index and `WHERE id > last LIMIT n` the repeated query is cheap again (the keyset method of section 3). A cursor wins most when no such key exists (a join, a filtered scan): there it is the only way to resume without redoing work.

### 4. What a suspended cursor holds

A paused cursor is cheap in memory and pages. It is not cheap in the things it holds for the transaction.

- **Pins: none.** A design choice (section 3) that makes the number of open cursors independent of the pool; the harness opens forty over 16 frames.
- **Locks (default mode): from `DECLARE` to the end of the transaction**, not to `CLOSE`. A reader that thinks for a minute between `FETCH`es makes every writer of the table wait that minute. Chapter 25's performance section described contention; a cursor makes the reader's *think time* part of the writers' latency.
- **The snapshot (mvcc): from `BEGIN` to the end of the transaction.** `VACUUM` cannot remove any version the snapshot sees, so a cursor held open across a heavy update workload pins its garbage (chapter 26, Performance 4). Oracle names the failure from the other side: if the undo it needs to rebuild a cursor's old rows has been reused, the cursor fails with "snapshot too old". ByoDB never fails the cursor; it keeps the versions.
- **Temp files:** a spilled sort or aggregate keeps its runs until `CLOSE` or the end of the transaction. `DATA_DIR/tmp/` is empty after both, and a cursor that is exhausted but not closed has already released its runs (the sort's generator finished).

The rule of thumb: **declare late, fetch promptly, close early, end the transaction soon.**

### 5. Round trips

Every `FETCH` is a round trip. For a client reading a million rows, `FETCH 1` is a million of them and `FETCH 1000000` is one that buffers the whole result in the client. Drivers expose the knob as a *fetch size* (JDBC `setFetchSize`, `psycopg2`'s `itersize`), and the right value is in the hundreds to thousands: large enough that the round trip is small against the work, small enough to fit in memory. The harness fetches slices of 1 to 5,000 rows.

### 6. What real systems do

- **PostgreSQL** calls a running query a *portal*. `DECLARE ... CURSOR` makes one inside a transaction (without `WITH HOLD`, as ByoDB does) and `FETCH`/`MOVE` read it, backward too for `SCROLL` cursors. A cursor reads the snapshot of its `DECLARE` and ignores later changes, its own transaction's included (the command id of section 5); it is planned with `cursor_tuple_fraction`; `WITH HOLD` materializes the result into a *tuplestore* at `COMMIT`; `WHERE CURRENT OF` updates the row the cursor is on.
- **MySQL (InnoDB)** has server-side cursors in stored programs (read-only, forward-only, "asensitive": the server may copy the result to a temporary table) and for prepared statements in the binary protocol (`COM_STMT_FETCH`); most clients read the whole result into memory instead.
- **SQLite** has no `DECLARE`: a prepared statement **is** a cursor, advanced one row at a time by `sqlite3_step`, and it holds a read transaction from the first step until it is reset, the same cost as ByoDB's locks to the end of the transaction. Changing the table through another statement of the connection while stepping is allowed, with results the documentation calls undefined.
- **Oracle** gives every cursor *statement-level read consistency*: the data as of the moment it was opened, rebuilt from undo, with the "snapshot too old" failure of section 4. **SQL Server** offers the menu as options: `STATIC` (a copy in `tempdb`), `KEYSET` (the keys are copied, the rows read when fetched), `DYNAMIC` (sensitive) and `FAST_FORWARD`.

The common thread is the one this chapter built: a cursor is a query that keeps going, and its costs are the resources it keeps while it waits.

## Project

This section is normative. The harness checks exactly what is written here. Everything about locks applies to the default mode, everything about snapshots to `--concurrency mvcc`, and the rest to both.

### P.1 What to build

1. The statements **`DECLARE name CURSOR FOR <select>`**, **`FETCH [n] FROM name`** and **`CLOSE name`** (P.2 to P.4). Chapter 13's parser already accepts them (Appendix B: `(declare c SELECT)`, `(fetch c [N])`, `(close c)`) and chapter 14's binder checks the `SELECT` of a `DECLARE`; before this chapter the executor refused them.
2. A **cursor table** in every session and the rules of its **lifetime** (P.5).
3. **Stability** by locks or by the snapshot, and the refusal of a session's own writes to a table its cursors read (P.6).
4. The **first-rows rule** for `ORDER BY` and the meta-command **`.cursor plan <name>`** (P.7).
5. The meta-command **`.cursors`** and three new `.stats` keys (P.8).
6. **No pinned frames** between commands, and the cleanup of temp files (P.9).

No new flag. New statements: `DECLARE`, `FETCH`, `CLOSE`. New meta-commands: `.cursors`, `.cursor plan`. New `.stats` keys: `cursors_open`, `cursor_rows`, `pinned_frames`. New error answers: none (the categories are `syntax`, `name`, `type`, `txn`, `deadlock`, `capacity` as before).

### P.2 `DECLARE`

1. `DECLARE c CURSOR FOR SELECT ...` answers a bare **`OK`** and creates the cursor `c` in the current session. The name is an identifier (chapter 12: unquoted names are folded to lower case, so `C` and `c` are the same).
2. It requires an open transaction: outside one it answers **`ERR txn`** and creates nothing.
3. If the session already has an **open** cursor with that name: **`ERR name`**. A closed cursor's name is free.
4. The `SELECT` is parsed, bound and planned as a plain `SELECT` would be, with the rule of P.7. Its errors are the `SELECT`'s (`ERR syntax`, `ERR name`, `ERR type`) and a failed `DECLARE` creates nothing. A statement other than a `SELECT` after `FOR` is `ERR syntax`.
5. **Locks (default mode).** `DECLARE` takes exactly the locks that the same `SELECT` would take in the same transaction (chapter 25), and they last to the end of the transaction. If a lock cannot be granted the answer is **`WAIT`**, and the `DECLARE` completes, as chapter 25 P.5 describes for any statement, when the lock is granted (`[s<n>] OK`). A `DECLARE` that is chosen as a deadlock victim answers `ERR deadlock` and the transaction, with all its cursors, is rolled back.
6. **Under mvcc** nothing is locked and nothing waits (P.6.2).
7. `DECLARE` **reads no row** of the tables in the query (it may read the catalog, and in the default mode the row a point lookup locks). The operators are built and opened by the first `FETCH`.
8. `DECLARE` writes no log record and no page, and takes no transaction id with mvcc.

### P.3 `FETCH`

1. `FETCH n FROM c` (`n` an integer literal, default 1 in `FETCH FROM c`) prints up to `n` rows, in the format of `SELECT` rows, then **`OK <k> rows`** where `k` is the number of rows printed. `k < n` only when the cursor has run out of rows. A negative or non-numeric `n` is `ERR syntax`.
2. Consecutive `FETCH`es return consecutive slices of one sequence. Concatenated until `OK 0 rows`, they equal the result of the same `SELECT` run in the same transaction at the time of the `DECLARE`: the same rows, and the same order when the `SELECT` has an `ORDER BY` that orders its rows totally. (A `SELECT` without `ORDER BY`, or with ties, gives its rows in some order that the cursor may or may not repeat; the harness compares such results as multisets.)
3. `FETCH 0 FROM c` answers `OK 0 rows`, returns nothing and leaves the cursor where it was.
4. After the last row, every `FETCH` answers **`OK 0 rows`**; the cursor stays open until `CLOSE` or the end of the transaction.
5. An unknown or closed cursor is **`ERR name`**. Cursors are private to their session.
6. A **runtime error** while producing a row (for example division by zero in an expression) answers the error that the `SELECT` would have answered (`ERR type` for a division by zero), prints **no row** of that `FETCH`, and **closes the cursor** (a later `FETCH` is `ERR name`). The transaction stays open.
7. The cost bounds of P.9 hold for every `FETCH`.

### P.4 `CLOSE`

1. `CLOSE c` answers a bare **`OK`**, releases the cursor's operator tree and its temp files, and forgets the name. An unknown or closed cursor is **`ERR name`**.
2. It releases **no lock** (default mode) and ends no snapshot (mvcc): both belong to the transaction.

### P.5 Lifetime

1. A cursor belongs to the session and the transaction that declared it. **`COMMIT`, `ROLLBACK`, a rollback by deadlock, and the end of the process (graceful exit or crash)** close every cursor of the session; afterwards `FETCH` and `CLOSE` on those names are `ERR name`, and the names can be declared again in the next transaction.
2. A statement that fails inside the transaction (constraint violation, unknown table, a refused write of P.6.3) leaves the transaction and every cursor as they were.
3. Cursors of different sessions are independent. `.session <n>` switches between them as before; one session's `COMMIT` closes only its own cursors.
4. After `CLOSE`, after the end of the transaction, and after a restart, `DATA_DIR/tmp/` contains no file of a cursor.
5. Cursors are not stored in the database: a restart or a crash leaves none, and nothing about them is logged.

### P.6 Stability

1. **Default mode.** The locks of P.2.5 keep every table a cursor reads from being changed by other sessions: a statement of another session that needs a conflicting lock answers `WAIT` and completes after the cursor's transaction ends, **not** after `CLOSE`. `.locks` shows the cursor's locks as it shows those of a `SELECT`. A cursor over a point lookup holds the row, not the table (chapter 25), so other rows of the table can be changed. Readers of the table are not blocked.
2. **mvcc.** A cursor reads through its transaction's snapshot (chapter 26 P.3, P.4): it never waits and never blocks, and returns the rows that snapshot shows, whatever other sessions commit, roll back or vacuum while it is open. Rows committed after `BEGIN` are not in it, even if they were committed before the `DECLARE`. A cursor takes no snapshot of its own.
3. **Own writes.** While the session has an open cursor that reads table `t` (any table of its `FROM`), these answer **`ERR txn`**, change nothing and write no log: `INSERT`, `UPDATE` and `DELETE` of `t`; `DROP TABLE t`; `DROP INDEX` of an index of `t`; and the meta-commands `.insert`, `.update` and `.delete` on `t`, `.table drop t` and `.index drop` of an index of `t`. The refusal depends only on the table: it comes before the command's own checks of its arguments (a RID that does not exist, a value of the wrong type, a constraint). Everything else is allowed, including writes to other tables, reads of `t`, and, after the cursor is closed (or the transaction ends), writes to `t`. Other sessions are not affected by this rule.

### P.7 Planning for the first rows

1. The `SELECT` of a `DECLARE` is planned as chapters 18 and 19 plan any `SELECT`, with **one addition**, applied when all of these hold: the query reads one table (no join, no comma list); has no `GROUP BY`, aggregate or `DISTINCT`; every `ORDER BY` item is a plain column of the table (after alias resolution), ascending; those columns, in that order, are the leading columns of a **B+tree** index of the table (a primary key's index counts); and the plan for the table is a sequential scan, with or without a `Filter` above it. Then the sequential scan is replaced by a scan of the whole key range of that index, shown as `IndexScan(<table>.<index>)` with no condition note, and **no `Sort` or `TopN` is planned**: the rows come out in key order (NULLs first). A `Limit`, if any, stays above. If several indexes qualify, the one with the fewest columns, then the smallest name, is used.
2. If any condition fails (a `DESC`, an expression, a column that is no index prefix, a hash index, a `WHERE` that already uses an index, a join, `.set opt off`), the plan is the optimizer's, with its `Sort` or `TopN`.
3. The rule does **not** apply to a plain `SELECT` or to `EXPLAIN`: their plans are those of chapters 15 to 19.
4. **`.cursor plan <name>`** answers one row per line of the cursor's plan, indented as `EXPLAIN` prints it (Appendix D), then `OK`: for example `| Project(id, a)`, `|   IndexScan(t.t_pk)`. An unknown cursor is `ERR name`; a missing name or extra arguments are `ERR syntax`.
5. A cursor whose plan has no blocking operator **streams**: nothing is read for a row before it is fetched. A cursor with a blocking operator does its work in the first `FETCH` (never in `DECLARE`).

### P.8 `.cursors` and `.stats`

1. **`.cursors`** lists the open cursors of the current session, one row per cursor, sorted by name: **`| <name>|<fetched>|<exhausted>`**, where `fetched` is the number of rows the cursor has returned so far and `exhausted` is `true` once a `FETCH` with n > 0 has returned fewer than n rows (`FETCH 0` never changes it), else `false`. Then `OK`. No cursors: a bare `OK`.
2. **`.stats`** prints three more rows after `deadlocks`, in this order: **`cursors_open`** (the number of open cursors in all sessions; not zeroed by `.stats reset`), **`cursor_rows`** (rows returned by `FETCH` since the last `.stats reset`; `FETCH 0` and failed `FETCH`es add nothing), and **`pinned_frames`** (the number of buffer-pool frames with a pin count above 0 at this moment; not zeroed).

### P.9 Resources and costs

1. **No pins between commands.** Unless a `.pool pin` has left a frame pinned, `pinned_frames` is 0 after every command, however many cursors are open. The harness has forty cursors open in a pool of 16 frames and fetches from each.
2. **Page reads** (cold pool, catalog warm; `r` rows per page, `P` pages, `h` and `c` as in Performance 2): the first `FETCH 10` of `DECLARE c CURSOR FOR SELECT * FROM big` on a 100,000-row table costs at most `⌈10 / r⌉ + 6` reads and less than 1% of the table; `FETCH k` on a streaming plan reads at most `⌈k / r⌉ + 4` more; the table through `F` `FETCH`es reads at most as many pages as one `SELECT` of it plus `F`. A `FETCH` through the ordered index scan reads at most `h + 1 + ⌈k / ⌊c/2⌋⌉ + k` pages. No `FETCH` writes a page.
3. **Sort and temp pages.** A cursor that sorts writes its temp pages in its first `FETCH`, within chapter 16's bounds; a later `FETCH` on it reads no table page and writes no temp page. An ordered index cursor and `ORDER BY ... LIMIT` cursors write none, even at `--work-mem 8`.
4. `DECLARE`, `FETCH` and `CLOSE` write **no log record** and no data page (`disk_writes`, `dirty_writes`, `flushes` and `.wal stats` `records` do not change), and with mvcc a transaction that only reads through cursors has `txid=0` and `records=0` in `.txn status`.

### P.10 What stays as before

`SELECT`, `EXPLAIN` and every statement and meta-command of chapters 1 to 26 behave as they did, in both modes; no cursor exists unless declared. `DECLARE`, `FETCH` and `CLOSE` were refused before this chapter and now work as above. The `--through 26` tests run unchanged.

### P.11 Example session

A cursor streams through an index, a second session waits behind it, `CLOSE` does not release the lock, and the end of the transaction does.

```
> CREATE TABLE emp (id INTEGER PRIMARY KEY, name TEXT, pay INTEGER)
OK
> INSERT INTO emp VALUES (1,'ann',90), (2,'bob',50), (3,'cy',70), (4,'dee',60)
OK 4
> DECLARE c CURSOR FOR SELECT id, name FROM emp ORDER BY id
ERR txn: a cursor needs an open transaction: BEGIN first
> BEGIN
OK
> DECLARE c CURSOR FOR SELECT id, name FROM emp ORDER BY id
OK
> .cursor plan c
| Project(id, name)
|   IndexScan(emp.emp_pk)
OK
> FETCH 2 FROM c
| 1|ann
| 2|bob
OK 2 rows
> .session 2
OK
> UPDATE emp SET pay = pay + 1 WHERE id = 4
WAIT
> .session 1
OK
> UPDATE emp SET pay = 0
ERR txn: table emp is read by the open cursor c
> FETCH 5 FROM c
| 3|cy
| 4|dee
OK 2 rows
> CLOSE c
OK
> COMMIT
OK
[s2] OK 1
> FETCH FROM c
ERR name: no open cursor named c
```

(The `[s2] OK 1` line is printed after the `OK` of `COMMIT`, as chapter 25 P.5 specifies. The `.stats` of this session would show `cursors_open=0` at the end.)

## Validation

```
python3 harness/run.py --cmd "<your launch command>" --chapter 27
python3 harness/run.py --cmd "<your launch command>" --through 27
```

`--chapter 27` runs the scripts and tests below; `--through 27` runs chapters 1 to 26 again, which must be unchanged. `test_cost` builds a 100,000-row table once and copies it for each of its four tests.

**Scripted scenarios** (`.dbt`; deterministic):

- `basic`: `DECLARE`, `FETCH` (default size, `FETCH 0`, short slice, past the end, one huge slice), `CLOSE`; `ERR name` for unknown and closed cursors and duplicate names; case folding; every way a `DECLARE` can fail (`ERR name`, `ERR type`, `ERR syntax`) creating nothing; `DECLARE` outside a transaction.
- `shapes`: cursors over a join, `GROUP BY` and `HAVING`, a global aggregate, `ORDER BY` with NULLs, `DISTINCT`, `LIMIT` and `OFFSET`, expressions and aliases, several open at once, and `.cursors`.
- `lifetime`: a statement that fails leaves cursors open; `COMMIT` and `ROLLBACK` close them; names can be reused; cursors are private to their session; a runtime error in `FETCH` closes the cursor and only the cursor.
- `own_writes`: every statement and meta-command of P.6.3 is refused while a cursor reads the table, nothing is changed, other tables are free, and `CLOSE` and the end of the transaction lift the ban.
- `plan`: `.cursor plan` for each branch of the rule of P.7 (a primary key, a composite index prefix, a filter, `LIMIT`; and `DESC`, a non-prefix column, a hash index, a second sort column, a `WHERE` that uses an index, `.set opt off`), the choice among several qualifying indexes, `ERR syntax` for a missing or extra argument, and `EXPLAIN` of the same text unchanged.
- `locking`: a writer waits behind a cursor until `COMMIT`, not `CLOSE` (`.locks`); readers do not wait; `DECLARE` waits for an uncommitted writer and then sees what it committed; a point-lookup cursor locks one row; a deadlock closes the victim's cursors.
- `mvcc`: a cursor keeps its snapshot through another session's updates, a delete, an insert, a rollback and a `VACUUM` (which removes nothing it can see); a new transaction sees the new state; nothing waits (`.locks` is empty).

**Python tests:**

- `test_slices`: sixteen kinds of query, run in the default mode and under mvcc with `--page-size 1024 --pool-size 8`: several cursors are open at once and fetched in a random order and with random sizes; every slice has the size asked for until the cursor runs out; the concatenation equals the `SELECT` run in the same transaction (the same sequence when the query has a total order, otherwise the same multiset); `.cursors` agrees on the counts; a restart or a crash leaves no cursor and an intact table.
- `test_stable`: under mvcc, three rounds in which another session updates, deletes, inserts, rolls back and vacuums after every `FETCH` of eight cursors (sequential scans, ordered index scans, index ranges, joins); each cursor still returns exactly its snapshot. A second test stops an ordered index scan in the middle, deletes and vacuums everything around its position and inserts keys on both sides, and checks that the scan continues correctly; the dead versions go after the cursor's transaction ends.
- `test_cost`: on 100,000 rows with `--pool-size 16`, the bounds of P.9: the first `FETCH 10`, 200 `FETCH 1`s, one `FETCH 5000`, and the whole table in slices of 500; an ordered index cursor against `h + 1 + ⌈k / ⌊c/2⌋⌉ + k` for six slice sizes, with `temp_pages_written = 0` and the same `ORDER BY` as a `SELECT` spilling; a sorting cursor that pays in its first `FETCH` (chapter 16's temp-page bounds) and in no later one, and whose temp files are gone after `CLOSE` and after `COMMIT`; `ORDER BY ... LIMIT 10` spilling nothing; forty cursors over sixteen frames, with `pinned_frames = 0` after every round.
- `test_log`: `DECLARE`, `FETCH`, `CLOSE` and refused own writes leave `.wal stats` and the data file untouched, in both modes, and a read-only mvcc transaction has no id; the three counters of `.stats` (their order, gauges and counter, `.stats reset`, several sessions); a graceful exit with cursors open leaves no temp file.

**Tips.** `--verbose` prints every command and answer, `--seed` reproduces a random run, `--keep-data` keeps the data directory. If `test_stable` fails it names the query and the first differing row; the usual causes are a scan that saved a leaf pointer instead of a key, a scan that kept the catalog or index object it was built with, and, under mvcc, a visibility check that uses the wrong session's snapshot. If `test_cost` reports `pinned_frames` above 0, a scan kept a frame across the end of a command; if the first `FETCH` reads about the whole table, the tree was drained at `DECLARE` or an ordered query still has its `Sort`. If `locking` shows a writer proceeding at `CLOSE`, locks were released with the cursor.

## Going further

- **Cursors that ignore their own writes.** Add a *command id* to the version header (chapter 26) and let a session change a table its own cursor reads, the cursor seeing only versions older than its `DECLARE`. Remove the `ERR txn` of P.6.3 under mvcc and keep it under locking.
- **`WHERE CURRENT OF`.** Let `UPDATE t SET ... WHERE CURRENT OF c` and `DELETE FROM t WHERE CURRENT OF c` change the row the cursor last returned. What does the cursor need to remember about it, and what does it return afterwards?
- **Scrollable cursors.** `FETCH PRIOR`, `FETCH ABSOLUTE n`, `MOVE`. Which operators can run backwards (a scan can; a hash aggregate cannot), and where must the plan materialize?
- **Cursors `WITH HOLD`.** At `COMMIT`, run the rest of the cursor into a temp file and let the cursor survive the transaction. What snapshot do its rows come from, and when does the file go?
- **A cost-based first-rows rule.** Replace the structural rule of P.7 by a choice between the cheapest plan for all rows and for the first tenth, as PostgreSQL does; add `DESC` by scanning the leaves backwards.
- **Cursors on secondaries.** Make a cursor on a secondary read with chapter 26's replica snapshot while the log is applied beneath it.
- Reading: the PostgreSQL manual pages for `DECLARE` and `FETCH` and the setting `cursor_tuple_fraction`; the SQLite documentation on `sqlite3_step`; Berenson et al., *A Critique of ANSI SQL Isolation Levels* (1995), for cursor stability; Hellerstein, Stonebraker and Hamilton, *Architecture of a Database System* (2007), on the iterator model.
