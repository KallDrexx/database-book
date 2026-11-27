# Chapter 17. Joins

## Where we are

![The ByoDB architecture with the executor layer highlighted](figures/ch17-architecture.svg)

*Figure 17.1. The ByoDB architecture. The executor is still the layer under construction; this chapter gives it the operators that combine two tables.*

Chapters 15 and 16 gave the executor operators that read one table: scan, filter, project, sort, group. Real data is not in one table. Orders refer to customers, employees to departments, and the interesting questions ("which departments have employees who earn more than their manager?") need rows from several tables side by side. SQL says this with a **join**, and the join is the most expensive operator in most plans. A bad one turns a query that should take thirty page reads into thirty thousand.

This chapter builds four ways to run a join, from the one a beginner would write to the one a production system prefers, and a switch, `.set join`, that lets the harness test each one before chapter 18's optimizer learns to choose. The method is the one of the last two chapters: understand the algorithm, count its page reads with a formula, and check the formula against the counters.

## Goals

By the end of this chapter you will be able to:

- explain what an **inner join** returns, how a join condition splits into a **key** part and a **residual** part, and why a `NULL` key never matches;
- run a multi-table `FROM` as a chain of two-input steps (a **left-deep** plan) in which every step has an **outer** input and one **inner** table;
- implement **nested loop**, **block nested loop**, **index nested loop** and **hash join** (with **Grace partitioning** when the build side does not fit in memory) as iterator operators;
- predict the page reads of each algorithm with `M + m·N`, `M + ⌈M/(B−2)⌉·N`, `M + m·(h + 1) + k` and `M + N` (or `3(M + N)` after a spill), and check them with `.stats`;
- say when each algorithm wins, and what a sort-merge join would add.

## Concepts

### 1. What a join returns

Take two tables.

```
emp:  id | name | dept        dept:  id | name
       1 | ann  |  1                   1 | eng
       2 | bob  |  1                   2 | ops
       3 | cy   |  2                   4 | void
       4 | di   | NULL
```

(The tables are shown with only the columns this paragraph needs. Examples below that mention `mgr`, `sal` or `boss` use the wider tables of the example session in P.9.)

The **Cartesian product** (or **cross product**) of two tables is every row of one paired with every row of the other: 4 × 3 = 12 combinations, each as wide as both rows together. A join is the product with a filter:

```
SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id
```

keeps only the combinations for which `e.dept = d.id` is **true**. The answer is `(ann, eng)`, `(bob, eng)` and `(cy, ops)`. Di has a `NULL` department; `NULL = 1` is unknown, not true (chapter 15), so di pairs with nothing. The dept `void` has no employees and does not appear. This is the **inner join**: a row that finds no partner vanishes. (Outer joins, which keep unmatched rows, are not in ByoDB's SQL.)

Three more facts follow from "a product with a filter", and the chapter's tests lean on them.

- **Duplicates multiply.** If two employees and three projects share a department, that department contributes 2 × 3 = 6 combinations. A join is a bag operation, not a set one.
- **`NULL` never matches `NULL`.** Two `NULL` keys compare as unknown, so `d.boss = e.mgr` pairs nothing when both are `NULL`. An engine that treats `NULL` as an ordinary hash key gets this wrong; the algorithms below must skip `NULL` keys explicitly.
- **Order is not promised.** A join returns the same *multiset* of rows however it is computed. Without `ORDER BY`, the order depends on the algorithm. A test that compares join results sorts them first (`@rowsort`).

`FROM a, b WHERE a.x = b.y` is the same join written the older way: a product of `a` and `b` with a filter. A database must treat the two spellings alike, because the second is the form many programs generate, and run it as a join and not as a product followed by a filter (the product of two 100,000-row tables has ten billion rows).

The definition is also the harness's model: loop over every table and keep the combinations that satisfy every condition. It examines `n₁ × n₂ × ...` combinations; the rest of the chapter reaches the same answer while examining far fewer.

### 2. Splitting the condition

Look at the condition of a realistic join:

```
FROM emp e JOIN dept d ON e.dept = d.id AND e.sal > d.boss * 30 AND d.name <> 'hr'
WHERE e.mgr = d.boss AND e.sal > 50
```

Split every condition at its top-level `AND`s into **conjuncts**. A row combination is in the answer only if *every* conjunct is true, so we may test the conjuncts in any order, or use one of them to avoid generating combinations that would fail it.

The conjuncts that help most are **equalities between two columns**, `e.dept = d.id`. Equality is special because it can be answered by *lookup*: given an employee's `dept`, a hash table or an index finds the departments with that id without looking at the others. An inequality such as `e.sal > d.boss * 30` has no such shortcut. ByoDB therefore sorts conjuncts into two classes (Figure 17.2).

![An ON condition and linking WHERE conjuncts split into key conjuncts and residual conditions](figures/ch17-key-conjuncts.svg)

*Figure 17.2. Key conjuncts (purple) drive lookups; residual conditions (olive) are tested on each candidate pair that the lookup produces.*

- A **key conjunct** is `x = y` where `x` and `y` are both plain column references (no arithmetic), one in the table being joined (the inner table of the step, Concepts 3) and the other in an earlier table of the `FROM`. The equality of `e.dept` and `d.id` is one. So is `e.mgr = d.boss` from the `WHERE`.
- Every other conjunct is a **residual** condition. It cannot be used for lookup, so it is evaluated on each candidate pair afterwards.

Conjuncts of the `WHERE` take part too. A `WHERE` conjunct of the form `column = column` that links two different tables belongs to the join step that brings in the later of the two: with `FROM a, b WHERE a.x = b.y`, the conjunct is the key of the step that joins `b`. For an inner join this changes nothing about the answer and everything about the cost. The remaining conjuncts of `WHERE` filter the result of the last step. (Chapter 18 pushes them further down, so that they remove rows before the join; for now they run after it.)

A join may have several key conjuncts, which together form a **composite key**: `e.dept = p.dept AND e.id = p.lead` pairs rows only when both match. A join may also have none. `ON e.sal > d.boss * 30` is a **theta join**; no lookup helps, and the only way to find the pairs is to try them.

Both sides of a key conjunct are compared as values: an INTEGER column against a REAL column is a legal equality (chapter 14 widens the INTEGER), and `3 = 3.0` is true. The algorithms must therefore treat `3` and `3.0` as the same key; Project P.3 says how.

### 3. Left-deep plans: one step at a time

A `FROM` with three or four tables does not need a three-input operator. Join the first two, then join that result with the third, and so on. The plan is a chain of two-input steps, and each step has a fixed shape:

- the **outer** input is a stream of rows: the first table, or the result of the previous step;
- the **inner** input is one base table.

The shape is called **left-deep** because drawn as a tree the stream runs up the left edge (Figure 17.3). A row at step *k* is the concatenation of one row from each of the first *k* + 1 tables, in `FROM` order: a row of `a`, then of `b`, then of `c`. Expressions in `ON`, `WHERE` and the select list see that concatenated row, and the binder's column references (chapter 14: range variable and position) index straight into it.

![A left-deep plan for FROM a JOIN b JOIN c, d](figures/ch17-left-deep-plan.svg)

*Figure 17.3. Three join steps. Every step reads the stream of the one before and probes one base table. The row grows by one table's columns at each step.*

A `FROM` list may mix joins and commas: `FROM a JOIN b ON ..., c`. The run order is the order of appearance: `a`, then `b`, then `c`. A comma item is a step with no condition of its own; its links, if any, come from the `WHERE` as described above, and with none the step is a true Cartesian product (legal, rarely wise).

Left-deep plans are not the only plans (a *bushy* plan joins `a ⋈ b` and `c ⋈ d` separately and then joins the results), but the inner side of a left-deep step is always a stored table, which the algorithms below need (an index, a scan), and the search space of chapter 19 is far smaller. The order of the tables is the order of the `FROM` list: choosing a better one is the optimizer's job (chapters 18 and 19), and a bad order can change a query's cost by factors of thousands. Here the order is yours.

Every step is an **iterator** (chapter 15). It `open`s its outer operator, and `next` returns joined rows one at a time. The outer is pulled only when the step needs another outer row, so a `LIMIT` above the join stops the whole chain early (Concepts 10).

### 4. Nested loop join

The definition, run as an algorithm, is the **nested loop join**:

```
for each row o of the outer input:
    for each row i of the inner table:
        if every condition of the step is true on (o, i):
            emit o + i
```

The inner table is scanned once for every outer row. If the outer input has `m` rows, the inner table is scanned `m` times. With `M` and `N` the pages of the outer and the inner table, the page reads are

```
M + m × N          (when the outer is a table: its pages once, the inner's pages m times)
```

The nested loop needs almost no memory (one outer row and one page of the inner table), works for **any** condition, theta joins included, and has no start-up cost: its first row appears after one outer row and a partial scan. Those are real virtues. The price is that `m × N` is the largest number in the chapter. With 120 outer rows and a 24-page inner table it is 2,880 reads for an answer of 240 rows.

The buffer pool does not rescue it. If the inner table fits in the pool, every scan after the first hits (and the cost falls to `M + N`); but "fits" means the *whole* inner table is cached, and a table slightly larger than the pool is the worst case for LRU and Clock: sequential scans evict the pages they will need next (chapter 6, sequential flooding). With a pool of `F` frames, each scan still reads at least `N − F` pages, because at most `F` of them can be resident when the scan starts. That is a *lower* bound, and it is how the harness tests that your `nested` really scans the inner table once per outer row.

### 5. Block nested loop join

The waste in the nested loop is that one outer row is compared with the inner table and then forgotten. Keep many outer rows in memory at once and one inner scan serves all of them. The **block nested loop join** reads the outer input in **blocks**: as many rows as fit in `B − 2` pages (the memory budget, `--work-mem`, minus a page for reading the inner table and one for output). For each block it scans the inner table once, and compares every inner row with every row of the block.

```
repeat until the outer input is exhausted:
    block = next rows of the outer, as many as fit in (B - 2) pages
    for each row i of the inner table:
        for each row o of block with a matching key (or all of them, if no key):
            if every condition is true on (o, i): emit o + i
```

The number of inner scans falls from `m` to the number of blocks, `⌈M / (B − 2)⌉` when the outer is a table of `M` pages, so

```
M + ⌈M / (B − 2)⌉ × N
```

(Figure 17.4). With a budget of 64 pages (the default), 62 pages of outer rows fit in a block, so any outer table up to 62 pages is joined with *one* scan of the inner table: `M + N`. The block join is the nested loop with the buffer-pool problem fixed by hand, and for theta joins with no key it is the best of the four.

![Nested loop and block nested loop compared](figures/ch17-nested-vs-block.svg)

*Figure 17.4. The nested loop scans the inner table once per outer row; the block variant scans it once per block of outer rows.*

Within a block, comparing every inner row with every outer row is `m_block × n` comparisons per scan, which costs CPU even when I/O is cheap. When the step has a key, the block can be put in a small hash table by key so each inner row looks up its partners. That is a CPU optimization only: the page reads are unchanged, and the algorithm is still "one inner scan per block". (It is also half of a hash join, which is the next idea in disguise.)

The size of a block is measured in **payload**, with the rule chapter 16 used for sort and aggregation: 8 bytes for an INTEGER or REAL, 1 for a BOOLEAN, the UTF-8 length for TEXT, 0 for NULL, summed over the whole outer row (all the columns of all the tables joined so far). A block always takes at least one row, however wide.

### 6. Index nested loop join

If the inner table has an index on its join column, the inner scan is unnecessary. For each outer row, ask the index: "which inner rows have key 7?". The **index nested loop join** replaces the inner loop by a probe:

```
for each row o of the outer input:
    key = the key-conjunct columns of o       (a NULL in the key: skip o)
    for each RID in index.lookup(key):
        i = heap.get(RID)
        if every condition of the step is true on (o, i): emit o + i
```

A probe of a B+tree of height `h` costs `h` page reads (chapter 8), plus perhaps one more when the matching entries spill into the next leaf, plus one heap read per match (chapter 10's `.lookup`). If the outer has `m` rows and the step produces `k` pairs, the total is

```
M + m × (h + 1) + k
```

(Figure 17.5). The inner table's size `N` does not appear. That is the point: a probe finds its rows without reading the others. Join a 120-row outer table to a 24-page inner table through an index of height 2 and the cost is 3 + 120 × 3 + 240 = 603 *at most*: a fifth of the nested loop's, and independent of the inner table: a table 100 times larger changes `h` by 1.

![An index nested loop join probes the inner table's index for each outer row](figures/ch17-index-join.svg)

*Figure 17.5. One probe per outer row: a descent of `h` pages, then a heap fetch for each RID.*

When does it lose? When `m` is large. Each probe is a *random* access, several pages away from the last, and `m` probes cost `m × (h + 1)`. If the outer has a million rows against a 1,000-page inner table, the million probes read three or four million pages, where a hash join reads the inner table's 1,000 pages once. The index join shines when the outer input is **small and selective** (a few rows after a `WHERE`) and the inner table is **large and indexed**: the pattern of "look up this customer's orders".

An index is usable for a step when:

- its leading columns are equated, by key conjuncts, to columns of the outer rows: an index on `(a, b)` serves `a = ..` and `a = .. AND b = ..`, never `b = ..` alone (the leftmost-prefix rule of chapter 10);
- the compared columns have the **same type** on both sides. The key bytes of an INTEGER and of a REAL differ (chapter 2), so an index on an INTEGER column cannot be probed with a REAL value; such a step falls back to another algorithm;
- for a **hash** index (chapter 11), *every* column of the index is equated, since a hash index answers only complete keys.

Several indexes may qualify; the one that uses the most key conjuncts is the best, because it returns the fewest rows to check. Residual conditions, and any key conjuncts the index did not use, are tested on the rows fetched.

### 7. Hash join

Neither earlier algorithm exploits the one thing a key conjunct gives us: equality can be answered by *hashing*. A **hash join** does it in two phases (Figure 17.6).

1. **Build.** Scan the inner table once. For each row, compute its key (the inner columns of the key conjuncts) and insert the row into an in-memory hash table keyed by it. A row with a `NULL` key component is not inserted: it can never match.
2. **Probe.** Stream the outer input. For each outer row compute its key, look it up in the hash table, and for each row found test the residual conditions and emit the pair.

```
table = empty hash table
for each row i of the inner table:
    if no NULL in key(i): table[key(i)].append(i)
for each row o of the outer input:                 (streamed: nothing kept)
    if no NULL in key(o):
        for each i in table[key(o)]:
            if the residual conditions hold on (o, i): emit o + i
```

![Build and probe phases of a hash join](figures/ch17-hash-join.svg)

*Figure 17.6. The inner table builds the hash table; the outer rows stream past it. Each table is read once.*

Each table is read exactly once: `M + N`, the cost of looking at the data and nothing more. It does not matter how many rows `m` the outer has, or how the keys are distributed. When the build side fits in memory the hash join is the fastest of the four for almost every equality join, and it is why modern engines use it by default (Performance 2).

Two details matter for correctness.

- **Equal keys must hash equally.** For a composite key the hash is over the tuple of values. For a key whose two sides have different numeric types (an INTEGER against a REAL) both sides are converted to REAL *before* hashing, because `3` and `3.0` are the same key but have different encodings. When both sides are INTEGER, compare the integers exactly: two different 64-bit integers can become the same REAL, and joining them would be wrong.
- **The build side stays in memory only while it fits.** Which side is built is a choice: the build table must fit in the budget, so the smaller input should be built. In ByoDB the inner table is always the build side (it is the only side that is a base table); chapter 19's join ordering will put the smaller table last when it can.

The hash join has a start-up cost: the probe cannot start until the whole inner table has been read and hashed. That is the opposite of the nested loops, and the reason `LIMIT 1` on a hash join still reads all of the inner table.

### 8. When the build side does not fit

The budget `--work-mem` is a limit, not a hint: with 64 pages of 4 KiB, a hash table of a million rows is not allowed. A hash join over a large inner table has to spill, and the classic way is **Grace hash join**, named after the Japanese GRACE database machine (Figure 17.7).

1. **Partition.** Choose a number of partitions `p` (the fan-out; `B − 1` would fit, since the output buffers are the partition pages themselves and one page reads the input, but ByoDB's bounds assume at most `B − 2`, which leaves a spare page). Scan the inner table and write each row with a NULL-free key to partition file `h(key) mod p`. Then stream the outer input and write its rows to the matching *probe* files.
2. **Join the pairs.** The rows with equal keys have equal hashes, so they are in the *same numbered* pair of files. For each pair, load the build file into a hash table (it is about `1/p` of the build side, so it fits if the whole was at most `p` times the budget), then stream the probe file through it.

![Grace partitioning of both inputs and the join of each pair](figures/ch17-grace-partitioning.svg)

*Figure 17.7. Both inputs are split with the same hash function; the join of each pair of partitions fits in memory.*

The cost counts every row of both inputs three times: once read from its table, once written to a temp file, once read back: `3 (M + N)` page I/Os instead of `M + N`. Only the first read is a **table** read, and ByoDB counts it in `disk_reads` as before; the writes go to `temp_pages_written`, and temp reads are not counted (as in chapter 16).

If a build partition is still larger than the budget (too many rows, or a skewed distribution), split it again with a *different* hash function, and so on until it fits. If it never fits because every row has the **same key**, no hash can split it; the partition's rows are all joined with each of its probe rows, one row at a time or block by block. The join must be correct and terminate, not fast: a build side of 400 identical keys joined to 400 more gives 160,000 pairs, and no algorithm gets that for free. Real engines use **hybrid hash join**, which keeps the first partition in memory instead of writing it, saving one write and read of `1/p` of the data. The book mentions it and does not require it.

A spilling hash join must still clean up. Its partition files live in `DATA_DIR/tmp/`, and they are deleted when the statement ends, normally, by error, or because a `LIMIT` stopped it early.

### 9. Sort-merge join, in concept

There is a fifth classic algorithm. Sort both inputs by the join key, then walk the two sorted streams together like the merge of a merge sort: advance whichever side has the smaller key, and when the keys are equal, emit the cross product of the two runs of equal keys. The cost is the cost of two sorts plus one pass over each input, `2 (M + N) × (passes)` plus `M + N`, which for large inputs is close to the Grace hash join's `3 (M + N)`.

A **sort-merge join** wins when an input is *already sorted* by the key (read through a B+tree on the key, or the output of an earlier step), so its sort is free, or when the query asks for output *ordered* by the join key. It is not built in this chapter; chapter 16's external sort is all the machinery it needs, and "Going further" asks for it.

### 10. Joins in a pipeline

A step's behaviour as an iterator decides what a `LIMIT` above it can save.

- **Nested loop, block, index**: *streaming* on the outer side. They can return their first rows after reading a part of the outer input and of the inner table. A `LIMIT 3` on an index join stops after the outer rows needed for three matches: a handful of page reads, however large the tables.
- **Hash join**: it must build before it probes, so its first row costs a scan of the inner table; after that it streams the outer side. A `LIMIT` above a hash join saves the probe, not the build.
- **Spilled hash join**: *blocking*. Both inputs are partitioned before any pair is joined, so the first row costs a full read of both tables.

Operators above a join treat its output like any other stream. `ORDER BY`, `DISTINCT`, `GROUP BY` and the aggregates of chapter 16 receive the concatenated rows; the *answer* of such a query does not depend on the join algorithm (Project P.2.4), though `ORDER BY` ties that chapter 16 broke by scan order are unspecified in a join, since a join has no scan order to keep.

A step's memory budget is its own: a plan with a hash join under a sort holds two budgets at once, as chapter 16 allowed.

### 11. How the executor chooses

For now the user chooses: the meta-command `.set join nested|block|index|hash|auto` fixes the algorithm of **every** step of every join that follows. A step where the choice is impossible falls back to block nested loop, which works for any condition: `hash` for a step with no key conjunct, `index` for a step with no usable index.

`auto` is yours to define. A sensible rule for this chapter is "hash if the step has a key conjunct, block nested loop otherwise". Chapters 18 and 19 replace it with a planner that looks at indexes and statistics: an index join when the outer input is a handful of rows, a hash join for an equality join between big inputs, a block nested loop for a theta join. `auto` has one promise to keep: it never reads more pages than the block nested loop would (Project P.7).

## Performance

### 1. The formulas

Let `M` and `N` be the pages of the outer and inner tables (when the outer is a table), `m` the number of outer rows, `B` the work-mem in pages, `h` the height of an index, and `k` the number of pairs the step produces.

| Algorithm | Page reads of tables and indexes | Temp pages written | Memory |
|---|---|---|---|
| Nested loop | `M + m·N` | 0 | one page per input |
| Block nested loop | `M + ⌈M / (B − 2)⌉·N` | 0 | `B − 2` pages of outer rows |
| Index nested loop | `M + m·(h + 1) + k` | 0 | one page per input and index path |
| Hash join, build side fits | `M + N` | 0 | the inner table |
| Hash join, one-level spill | `M + N` | about `M + N` (and as many read back) | `B` pages |
| Sort-merge (concept) | `M + N` plus sorting | about the sort's | `B` pages |

Figure 17.8 shows the first four for one query. The reads are the `disk_reads` the harness measures after `.pool clear` and `.stats reset`.

![Page reads of four join algorithms for the same query](figures/ch17-cost-bars.svg)

*Figure 17.8. 120 outer rows (3 pages) joined with a 24-page inner table through an equality: 240 pairs. Nested loop 2,762 reads, block nested loop with `--work-mem 3` (a one-page block) 48, index nested loop 48, hash join (build side in memory) 25. Measured with `--pool-size 8`.*

The pool usually beats the upper bounds: the measured index join (48) is far below its bound (603) because the upper index levels and hot heap pages stay cached. The hash join reads nothing twice, so it stays at or just under `M + N` (separate cold scans of the two tables each pay for a few pages that the join reads only once). The tables hold 27 pages in all, and the nested loop reads a hundred times that.

### 2. Which one wins

- **Hash join** wins most equality joins between large inputs: `M + N` is a lower bound on any join that reads both tables. It loses when the build side does not fit in memory (it then costs `3 (M + N)`, which can still beat an index join) and when it is wasteful to read the inner table at all, which is the next case.
- **Index nested loop** wins when the outer input is small relative to the inner table: `m (h + 1) + k` against `N` is "a hundred probes against a ten-thousand-page scan". It loses when `m` is large, because every probe is random I/O. The break-even is about `m ≈ N / (h + 1)` (for a 1,000-page inner table and `h = 3`, a few hundred outer rows).
- **Block nested loop** wins when there is no equality to hash or probe (theta joins) and when both inputs are small enough that the overhead of building a hash table is pointless.
- **Nested loop** wins nowhere on I/O. It is the baseline, and the fallback of last resort when an operator cannot buffer rows (a streaming join of an unindexed table with a very tight memory budget).

For the *shape* of a plan, the order matters even more than the algorithm. A three-way join `a ⋈ b ⋈ c` where `a` has 100 rows, `b` 10 million, `c` 100 million and the keys are selective costs far less if the 100-row table comes first, because the intermediate result is small. A left-deep plan with the wrong first table can cost a million times the right one with the same algorithms. Chapter 19 is about finding the order.

### 3. Memory and the buffer pool

The budget has two jobs. For block nested loop it is the block size (`B − 2` pages); doubling it halves the number of inner scans. For hash join it is the largest build side that avoids a spill; a build side of `n_b` pages needs `⌈log_{B−2}(n_b / B)⌉` levels of partitioning, which is one for any `n_b` up to about `B²` (with `B = 64`, 4,000 pages or 16 MB).

The **pool** is separate. It does not count against `--work-mem`: the work budget is for rows an operator keeps, the pool for the pages it reads. A join needs few frames: one data page per input, plus the pages of one index descent. The harness runs the cost tests with `--pool-size 8` to check that.

### 4. What real systems do

- **PostgreSQL** has nested loop (with an index on the inner side), hash join and merge join. Its hash join splits into **batches** (a power of two) when the table exceeds `work_mem`, and can grow the number of batches while building: Grace with hybrid keeping of batch 0. The planner picks by cost. Block nested loop does not exist; a plain nested loop reads the inner side through the buffer cache and relies on the planner to avoid it for big inputs.
- **MySQL/InnoDB** historically had only nested loop variants: the index nested loop, a **block nested loop** with a `join_buffer_size` buffer, and **batched key access** (built on multi-range read), which sorts the RIDs of a batch of probes to read heap pages in order. A **hash join** arrived in 8.0.18 and, from 8.0.20, replaced the block nested loop.
- **SQLite** has only nested loops. For an inner table with no index it creates a temporary **automatic index** for the duration of the query, which turns a nested loop into an index nested loop at the price of building the index: the same idea as a hash join, using a B-tree.
- **Oracle, SQL Server and Db2** have all three, plus star-join variants; Oracle and SQL Server also have **adaptive** joins that switch algorithm at run time when the real cardinality differs from the estimate.

Production hash joins add what the book leaves out: **bloom filters** that discard probe rows early, **skew handling** that keeps the most frequent keys in memory, and **parallel** and **vectorized** probing.

### 5. What the harness measures

The checks use the counters of earlier chapters, `disk_reads` and `temp_pages_written`, against the bounds of Project P.7, which are the formulas above with room for any reasonable implementation. The harness finds `M` and `N` by scanning each table cold, so it needs no knowledge of your page layout. Nested and block loops are bounded from below as well as above, so a nested loop that caches its inner table, or a block of one row, fails.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. **Joins in `SELECT`.** `FROM` lists with more than one table: `t JOIN u ON c`, `t INNER JOIN u ON c`, `t, u`, and any mix, as chapters 13 and 14 allow, run as a left-deep chain.
2. **Four algorithms**: nested loop, block nested loop, index nested loop and hash join (with partitioning when the build side exceeds its budget), each usable for every step it can handle.
3. **The meta-command** `.set join nested|block|index|hash|auto`.

Everything the operators of chapters 15 and 16 do (`WHERE`, `ORDER BY`, `DISTINCT`, `GROUP BY`, aggregates, `LIMIT`) works on joined rows. There are no new flags and no new `.stats` keys: `--work-mem`, `--pool-size`, `disk_reads`, `temp_pages_written` are the ones that already exist. Everything in chapters 1 to 16 keeps working. `UPDATE` and `DELETE` are still over one table.

### P.2 What a join returns

1. **Definition.** For `FROM r₀, r₁, ..., rₙ` (the range variables in order of appearance; a `JOIN` chain and comma items together), the answer is the multiset of rows made of one row from each range variable, in that order, for which **every** `ON` condition and the `WHERE` condition are **true** (false and unknown reject). Each `ON` condition belongs to the join it follows.
2. **Row shape.** The columns of a row are those of `r₀` in table order, then `r₁`, and so on. `*` expands to all of them in that order; `t.*` to the columns of one range variable. A table may appear several times under different aliases (a self-join).
3. **Order.** Without `ORDER BY` the order of the rows is yours and may differ between algorithms. With `ORDER BY`, rows are ordered by the keys as chapter 16 says; rows that tie on every key may come in any order (chapter 16's "ties keep scan order" holds only for queries over one table).
4. **The answer does not depend on** `.set join`, `--work-mem`, `--page-size`, `--pool-size`, the indexes that exist, or whether anything spilled. A query over one table must not change behaviour or cost.
5. **Empty inputs.** A join with an empty table returns no rows. An aggregate over it is as in chapter 16 (`SELECT count(*) ...` returns one row).
6. **Errors.** Name and type errors are the binder's (chapter 14), reported before anything runs. A run-time error (chapter 15: division by zero, overflow) in the select list, in a sort key or in an aggregate argument, for a row of the answer, is `ERR type` and the whole answer, as before. Whether an error in an `ON` or `WHERE` expression is reported when it occurs only for combinations that the algorithm happens not to examine is not specified; the harness uses no such expression.

### P.3 Join conditions and steps

1. **Steps.** The plan is a left-deep chain: step *k* (for *k* ≥ 1) joins the stream of rows of `r₀..rₖ₋₁` (the **outer**) with the base table of `rₖ` (the **inner**). An outer row is the concatenation of *whole* rows (all the columns) of the earlier tables.
2. **Conditions of a step.** The conjuncts of its `ON` (split at top-level `AND`s; none for a comma item), plus every conjunct of the `WHERE` of the form `column = column` whose two columns belong to different range variables, if `rₖ` is the later one. The `WHERE` conjuncts promoted this way need not be tested again. All other `WHERE` conjuncts filter the output of the last step.
3. **Key conjuncts.** A condition of a step is a **key conjunct** if it is `x = y` with `x` and `y` plain column references (qualified or not), one belonging to `rₖ` and the other to an earlier range variable. A column compared with an expression (`e.dept + 0 = d.id`) is not a key conjunct. All other conditions of the step are **residual**: tested on each pair the algorithm produces, in any order, a pair being kept only if all are true.
4. **Key values.** A key is the tuple of the columns of the key conjuncts. A key with a `NULL` component matches nothing. Two key values match when each pair of components is equal by chapter 15's comparison: for an INTEGER against a REAL, numerically after widening; for two INTEGERs, exactly.
5. **A step with no key conjunct** can be run only by a nested loop or a block nested loop.

### P.4 The meta-command `.set join`

1. `.set join nested`, `.set join block`, `.set join index`, `.set join hash` and `.set join auto` answer `OK` and set the algorithm of every step of every join from now on. The setting lasts until the process exits; a new process starts in `auto`.
2. Any other arguments (`.set join`, `.set join fast`, `.set join hash block`, `.set join HASH`) answer `ERR syntax` and change nothing. Chapter 16's `.set agg` is unchanged, and independent.
3. **Fallbacks.** In `.set join hash` a step with no key conjunct runs as a block nested loop. In `.set join index` a step with no usable index (P.5.3) runs as a block nested loop. Neither is an error.
4. `.set join` reads and writes no page.

### P.5 The algorithms

1. **Nested loop.** For each outer row, scan the whole inner table, test the conditions, and emit the pairs. No temp page. The inner table is rescanned for every outer row, including an outer row whose key is `NULL`.
2. **Block nested loop.** Take outer rows in blocks. A block holds outer rows until adding the next one would take its payload (P.6.1) above `(B − 2) × page_size` bytes, where `B` is `--work-mem` (at least 3); a block always holds at least one row. Scan the inner table once per block. No temp page.
3. **Index nested loop.** An index **qualifies** for a step if the **leading columns** of the index are each equated, by a key conjunct, to an outer column of the **same type**, and (for a hash index) all columns of the index are. The step uses the qualifying index that covers the most columns, the smaller name breaking ties, and probes it with the outer row's key values for those columns, fetching each matching row from the heap by RID; the other conditions are tested on the fetched row. An outer row with a `NULL` in the probe key is skipped. If no index qualifies, P.4.3. No temp page.
4. **Hash join.** Scan the inner table once; the rows whose key has no `NULL` form the **build side**. Then stream the outer rows and probe. The **build side payload** is the P.6.1 payload of its rows, whole inner rows. While it stays within the budget `W = B × page_size` bytes the join runs in memory. Above it, the join **partitions** as P.6.3 says.
5. **`auto`.** Your choice per step. It must never cost more than P.7 allows for a block nested loop with the same `--work-mem`.
6. **Pipelining.** A join step asks its outer operator for a row only when it needs one, and stops asking when the operator above stops. A statement with `LIMIT` over a join may therefore read less than the whole join (P.7).

### P.6 Memory and temp pages

1. **Payload** is as in chapter 16 P.2.2: the sum over a row's cells of 8 for INTEGER and REAL, 1 for BOOLEAN, the UTF-8 length for TEXT, 0 for NULL. A row of a block or of a build side is the concatenated row of the step (outer) or the whole inner row.
2. **Budget guarantees.**
   - A block nested loop and an index nested loop write no temp page. A nested loop does not either.
   - A hash join whose build side payload is at most `W / 2` writes no temp page. One whose build side payload exceeds `2W` writes at least `⌈payload / page_size⌉ − 2B` temp pages. Between the two, you decide.
   - A hash join never holds more than `2W` of build payload in memory, apart from a single key's rows that no partitioning can split.
   - A row, a key's worth of rows, or a build side larger than the whole budget is **not an error**.
3. **Partitioning.** A spilling hash join writes rows of the build side and of the outer stream to temp files by a hash of the key and joins the files pairwise. It may use any fan-out up to `B − 2` (at least 2) and any number of levels. A pair of files whose build side exceeds the budget may be partitioned again, with a different hash. Each table is still read **once**: partitions are written from the table scan, and temp reads are not counted.
4. **Temp pages** are counted as in chapter 16 P.2.4: everything written to `DATA_DIR/tmp/`, in whole pages per file, in `temp_pages_written`. Temp I/O does not touch `disk_reads`, `disk_writes` or the pool counters. The harness tolerates a temp encoding of up to twice the payload, and its lower bounds assume one at least as large (data made of TEXT and INTEGERs of magnitude at least 2^50).
5. **Cleanup.** When the statement ends, whether it ended normally, by an error, or because a `LIMIT` stopped it, `DATA_DIR/tmp/` contains no file made by it.
6. **Pool.** A join pins at most one page per input at a time, plus the pages of one index descent. The harness runs with `--pool-size 8` and joins of up to three tables.

### P.7 Costs

Measured after `.pool clear` and `.stats reset`, with the catalog warm. The outer is a table of `M` pages with `m` rows (`M`, `N` are the `disk_reads` of a cold full scan of each table), `B` is `--work-mem`, `F` is `--pool-size`, `h` the height of the index (`height=` in `.index stats`), `k` the number of rows the join returns, `P` the total payload of the outer rows, `W = B × page_size` the budget in bytes, and, for a hash join, `n_b` and `n_o` the pages of payload (`⌈payload / page_size⌉`) of the build and probe rows with non-NULL keys, `p = max(2, B − 2)` partitions and `L = max(1, ⌈log_p(n_b / B)⌉)` levels.

| Statement (an equality join of two tables) | `disk_reads` | `disk_writes` | `temp_pages_written` |
|---|---|---|---|
| `.set join nested` | at most `M + m·N`; at least `m·(N − F)` | 0 | 0 |
| `.set join block` | at least `M + N`; at most `M + b·N`, with `b = ⌈2P / ((B − 2)·page_size)⌉ + 1` | 0 | 0 |
| `.set join index`, index on the inner key | at most `M + m·(h + 1) + k` | 0 | 0 |
| the same with `LIMIT 3`, every outer row matching | at most `10 + 3·(h + 2) + 3` | 0 | 0 |
| `.set join hash`, build side payload at most `W / 2` | from `0.9 (M + N)` to `M + N` (both tables non-empty); with `LIMIT 1`, the first outer row matching, from `N` to `N + 6`: the whole inner table is read | 0 | 0 |
| `.set join hash`, build side payload over `2W` | at most `M + N` | 0 | at least `n_b − 2B`; at most `2 (n_b + n_o)·L + 4 p L + 4` |
| `.set join auto` | at most the block bound | 0 | within the hash row, if it hashes |
| index join with no qualifying index | at most the block bound | 0 | 0 |

The upper bounds leave room for a one-page-per-input design, an encoding of twice the payload, whole-page rounding per partition file, and a few pages of other use. The `LIMIT` rows allow up to 10 pages of the outer table and of other use, plus, per probe, a descent, one more leaf and the heap page (`h + 2`), and one heap read per row returned; a hash join with `LIMIT 1` reads the whole inner table (the build) and a few pages of the outer one.

### P.8 Interaction with earlier chapters

- **Chapter 14.** `.bind` is unchanged; every `SELECT` it accepts now runs.
- **Chapters 15 and 16.** Statements over one table behave and cost exactly as before. The error order of chapter 15 P.8 stands. `ORDER BY`, `DISTINCT`, `GROUP BY`, `HAVING`, aggregates and `LIMIT` run over the rows of the join.
- **Chapter 16** P.3.3 (ties in scan order) applies to queries over one table; chapter 16 P.8.4 and P.11 refer to this chapter's `.set join` and to joins, which now exist.
- **Meta-commands.** `.scan`, `.lookup` and the rest see the same tables.
- **Chapter 18** adds `EXPLAIN` and `.set opt on|off`. With the optimizer off the plans are exactly this chapter's. With it on (the default), a condition on one table moves below the join, `auto` follows chapter 18's rule (its P.6.3), and a condition `col = literal` may read a table through an index; a step's rows are the same. The order of the joins is the order of the `FROM` list until chapter 19.

### P.9 Example session

Lines starting with `#` are annotations.

```
> CREATE TABLE dept (id INTEGER PRIMARY KEY, name TEXT, boss INTEGER)
OK
> CREATE TABLE emp (id INTEGER PRIMARY KEY, name TEXT, dept INTEGER, sal REAL, mgr INTEGER)
OK
> INSERT INTO dept VALUES (1, 'eng', 3), (2, 'ops', NULL), (3, 'hr', 1), (4, 'void', NULL)
OK 4
> INSERT INTO emp VALUES (1, 'ann', 1, 120.0, NULL), (2, 'bob', 1, 90.5, 1), (3, 'cy', 2, 70.0, 1), (4, 'di', NULL, 60.0, 2), (5, 'ed', 3, 1.0, 3)
OK 5
# the order of the rows is not promised; ORDER BY fixes it. Di has no department, void has no employee.
> SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id ORDER BY e.id
| ann|eng
| bob|eng
| cy|ops
| ed|hr
OK 4 rows
# the same join written with a comma: the WHERE conjunct is the key
> SELECT e.name, d.name FROM emp e, dept d WHERE e.dept = d.id AND d.name <> 'hr' ORDER BY e.id
| ann|eng
| bob|eng
| cy|ops
OK 3 rows
# every algorithm returns the same rows
> .set join nested
OK
> SELECT count(*) FROM emp e JOIN dept d ON e.dept = d.id
| 4
OK 1 rows
> .set join hash
OK
> SELECT count(*) FROM emp e JOIN dept d ON e.dept = d.id
| 4
OK 1 rows
# an INTEGER key against a REAL key: ed's 1.0 equals hr's boss 1; nobody earns 3.0, so eng finds no partner
> SELECT e.name, d.name FROM emp e JOIN dept d ON e.sal = d.boss
| ed|hr
OK 1 rows
# NULL = NULL is unknown: the NULL bosses of ops and void pair with nothing, not even with ann's NULL manager
> SELECT d.name, e.name FROM dept d JOIN emp e ON d.boss = e.mgr ORDER BY d.id, e.id
| eng|ed
| hr|bob
| hr|cy
OK 3 rows
# a self-join: employees and their managers
> SELECT w.name, m.name FROM emp w JOIN emp m ON w.mgr = m.id ORDER BY w.id
| bob|ann
| cy|ann
| di|bob
| ed|cy
OK 4 rows
# the operators of chapter 16 work above a join
> SELECT d.name, count(*) FROM dept d JOIN emp e ON e.dept = d.id GROUP BY d.name ORDER BY d.name
| eng|2
| hr|1
| ops|1
OK 3 rows
> .set join fast
ERR syntax: usage: .set agg hash|sort|auto | .set join nested|block|index|hash|auto
```

### P.10 What you must keep working

Everything chapters 1 to 16 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 17` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 17
```

Use `--through 17` to include chapters 1 to 16. The tests are in `harness/chapters/ch17/`: five `.dbt` scripts and three Python files. The randomized tests are seeded (`--seed N` replays a run); their expected answers come from `dbtest/joinmodel.py`, a brute-force nested loop over the cross product of the `FROM` list that shares no algorithm with yours.

| Test | What it checks |
|---|---|
| `basic` | 28 queries over small tables, each under the five settings: one and several equalities, residual conditions, theta joins, REAL against INTEGER keys, `NULL` keys, duplicates, a chain of two joins, commas with links in `WHERE`, a `JOIN` chain followed by a comma item, self-joins, `*` and `t.*`, empty tables, a cross product, expressions as keys. |
| `keys` | INTEGER keys compared exactly (2^53 + 1 against 2^53), an INTEGER against a REAL widened, REAL against INTEGER, composite keys of both kinds, `NULL` keys, with an index that a REAL probe cannot use. |
| `above` | `ORDER BY`, `LIMIT`, `OFFSET`, `DISTINCT`, `GROUP BY`, `HAVING`, aggregates above joins, with empty joins. |
| `errors` | Name and type errors from the binder; run-time `ERR type` in a select item, a sort key and an aggregate argument; the data and the process unchanged. |
| `setjoin` | The five forms; every malformed form is `ERR syntax`; `.set agg` unaffected; `.set join` reads and writes no page; a join after a restart. |
| `test_model` (3 tests) | 40 random queries of two to four range variables, plus a third as many `GROUP BY`, `count(*)` and `ORDER BY ... LIMIT` variants over the same joins, five settings each, without indexes and with random B+tree, composite and hash indexes; then 24 with `--work-mem 3 --page-size 1024`, so block joins run many blocks and hash joins may partition (that run leaves out the nested loop, which is slow at this scale and differs from the block join only in cost), and a build side over twice the budget that must. |
| `test_semantics` (6 tests) | Many-to-many joins, and 160,000 pairs from one key; rows of 3,000 bytes against a 3 KiB budget; errors and `LIMIT` after a spill (and the files left in `tmp`); a three-way join that spills at both steps; indexes kept in sync by `UPDATE`, `DELETE`, `INSERT` and `DROP INDEX`; joins with 8 frames. |
| `test_costs` (7 tests) | `disk_reads` of each algorithm against P.7, a bigger `--work-mem` for block nested loop, `LIMIT` on an index join and on a hash join, `temp_pages_written` of a spilling hash join, `auto`, and a `WHERE` equality between two tables used as the join key. |

### Debugging tips

- **A join returns too many rows.** A `NULL` key was inserted in the hash table or looked up in the index: skip `NULL` keys before they reach either. Or the same outer row is emitted twice because it is in two blocks: a carried-over row must start the *next* block, not stay in the old one.
- **A join returns too few rows.** `3` and `3.0` hash differently: convert both sides of an INTEGER-against-REAL key to REAL, but only for that pair. Or an index probe uses a REAL key against an INTEGER index; fall back to another algorithm for that step.
- **Results differ under `.set join hash` for a theta join.** The step has no key conjunct; it must fall back to block nested loop, not build a hash table over nothing.
- **A WHERE equality between two tables never becomes a key.** In `FROM a, b WHERE a.x = b.y` the conjunct is in the `WHERE`; promote it to the step of the later table. Remember that it must then *not* also be tested on the result (harmless, but the other conjuncts must still be).
- **Nested loop reads the inner table once.** Your pool caches it (the harness's inner table is bigger than 8 pages), or you buffered the whole inner table in memory. A nested loop must rescan.
- **Block nested loop reads `m·N`.** Your block is one row. Measure the block in payload, not rows, and start the next block with the row that did not fit.
- **An index join reads `N` pages.** You scan the inner table instead of probing, or the step found no qualifying index (the types of the two columns differ, or the index is on a different column) and fell back to a block nested loop. Check `.index stats` for the height and count one descent per outer row.
- **`temp_pages_written` is zero for a big hash join.** The build side stayed in memory. Count payload, not entries, and spill above the budget.
- **A hash join never ends.** All rows share one key and every repartition puts them in the same file. Stop splitting when the hash does not reduce the partition, and join it in blocks.
- **Files in `tmp`.** A `LIMIT` (or an error) closed the join before the partitions were read; delete the files in the close path, whichever way the statement ends.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Hybrid hash join.** Keep partition 0 of the build side in memory and probe it while the outer stream passes, writing only the other `p − 1` partitions. How many page I/Os does it save, as a fraction of `3 (M + N)`?
- **Build the smaller side.** When the outer is a table smaller than the inner, build on the outer and stream the inner. What breaks in the output order and in `LIMIT`?
- **Sort-merge join.** Use chapter 16's external sort on both inputs and merge. Count the page I/Os and find a query where it beats the hash join (ordered output; an already-ordered index scan).
- **Index-only probes.** When the index covers every column the query needs from the inner table, skip the heap fetch. What does that do to `k` in `M + m (h + 1) + k`?
- **Sorting the RIDs of a batch of probes** to fetch heap pages in order (MySQL's batched key access).
- **Bloom filters.** Build a bit array of the build side's keys; probe rows that miss it are dropped before being partitioned. When does it pay?
- **Reading.** Shapiro, *Join Processing in Database Systems with Large Main Memories* (1986); Kitsuregawa, Tanaka and Moto-oka, *Application of Hash to Data Base Machine and Its Architecture* (1983, the Grace join); DeWitt et al., *Implementation Techniques for Main Memory Database Systems* (1984, hybrid hash); Graefe, *Query Evaluation Techniques for Large Databases* (1993); Blanas et al., *Design and Evaluation of Main Memory Hash Join Algorithms for Multi-core CPUs* (2011); PostgreSQL's `nodeHashjoin.c` and `nodeHash.c`.
