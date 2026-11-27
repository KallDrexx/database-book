# Chapter 16. Sorting and Aggregation

## Where we are

![The ByoDB architecture with the executor layer highlighted](figures/ch16-architecture.svg)

*Figure 16.1. The ByoDB architecture. The executor is still the layer under construction; this chapter adds the operators that cannot answer until they have seen all of their input.*

Chapter 15 gave the database an executor of operators that hold at most one row at a time. Much of SQL is not like that. `ORDER BY` cannot return its first row before it has seen every row. `GROUP BY` cannot print a total until the last row of the group has gone by. `DISTINCT` must remember what it has shown. These operators have to **hold data**, and the data may be bigger than memory.

This chapter shows how a database sorts a table that does not fit in memory, how it groups and counts without sorting, and how it keeps a fixed memory budget whatever the size of the input. The tool is the temporary file, a private storage area next to `db.byo` where operators put what does not fit. Their cost is measured in pages again, and a new counter, `temp_pages_written`, makes it visible to the harness.

## Goals

By the end of this chapter you will be able to:

- explain why `ORDER BY`, `GROUP BY` and `DISTINCT` **block** a pipeline, and what that does to `LIMIT`;
- implement an **external merge sort** with a memory budget measured in pages, and predict its number of runs, passes and temp pages from `N`, `B` and the fan-in;
- implement **top-N** with a bounded heap, so `ORDER BY ... LIMIT k` needs memory for `k` rows and no temp file;
- implement **hash aggregation** and **sort aggregation**, with SQL's rules for `NULL`, empty groups and the six aggregate functions, and choose between them;
- make hash aggregation and `DISTINCT` **spill** to temp files when the groups outgrow memory, and still return exact answers;
- predict the page I/O and temp I/O of a query with a sort or an aggregate.

## Concepts

### 1. Operators that must wait

Return to the pipeline of chapter 15. A `SeqScan` produces a row, `Filter` tests it, `Project` computes the select list, `Limit` counts. One row travels the whole chain before the next is requested, which is why `LIMIT 10` on a million-row table costs a page. The new operators break this property.

![A SELECT plan from scan to limit, with the operators that block marked](figures/ch16-plan-shape.svg)

*Figure 16.2. The stages a row passes through in a full `SELECT`. The two with a double border, aggregation and sorting, return nothing until their input is exhausted; `DISTINCT` is placed between them and can stream.*

An operator **blocks** (the textbook word is *pipeline breaker*) when its first output depends on all of its input. Sorting does: the first row of `ORDER BY x` is the smallest `x` in the table, and the only way to know that is to look at every row. Aggregation does: `SELECT count(*) FROM t` is wrong until the scan ends. `DISTINCT` does not have to: it can return a row the first time it sees it, so a `LIMIT 3` above it can still stop the scan early. A blocking operator **consumes** its input, keeping what it needs, and then **produces** its output row by row. The first call of `next` does all the consuming.

The cost consequence is easy to forget. `SELECT * FROM t ORDER BY x LIMIT 10` reads all of `t`, where `SELECT * FROM t LIMIT 10` reads a page. The `LIMIT` still helps, but differently: it lets the sort remember ten rows instead of all of them (section 5). An index read in key order could remove some sorts, but ByoDB's planner does not do that (chapter 18 explains why); only chapter 27's ordered cursors use index order, so in a query an `ORDER BY` sorts its whole input.

The second consequence is about memory. A pipelined operator needs memory for one row; a blocking one needs memory in proportion to its input or its number of groups, and a database does not have that to give: a server runs many queries, and a statement that allocates until the process dies is an outage. So every blocking operator gets a **memory budget**, `--work-mem` pages (default 64: 256 KiB with 4 KiB pages), and one plan for data that does not fit: write it to disk, in a form that can be read back efficiently.

### 2. The order of rows

Before the algorithms, the thing being sorted. `ORDER BY` takes a list of keys, each an expression with an optional direction, `ASC` (the default) or `DESC`. Two rows compare by their first key; if that is a tie, by the second, and so on. A few rules make this precise, and every one of them is a decision the harness tests.

**Values compare as they did in chapter 15.** INTEGERs and REALs numerically, TEXT by the bytes of its UTF-8, BOOLEAN with `false` before `true`. (Capital letters sort before lower case and `'é'` after `'z'`: this is byte order, not dictionary order. The collations of real systems are a topic for Going further.)

**NULL is the smallest value.** SQL leaves the position of NULL to the implementation, and ByoDB's choice is the one chapter 2 announced for index keys: NULLs come **first** in ascending order and, since `DESC` is the exact reverse of `ASC`, **last** in descending order. Two NULLs are a tie. (This is a statement about ordering, not about comparison: `NULL < 5` is still NULL in a `WHERE`.)

**Ties keep scan order.** Rows that compare equal on every key come out in the order the scan produced them (**stability**). No SQL standard requires this, but it makes `ORDER BY x LIMIT 5` deterministic: without it, which of ten rows with the same `x` is returned depends on how your sort moves equal elements, changes when the data spills, and cannot be tested. The price is one extra key, a row's arrival number, which the algorithms below carry anyway.

**Keys may be any expression, and need not be selected.** `ORDER BY age * 2, id` sorts by a computed value; `SELECT name FROM p ORDER BY age` sorts by a column the output does not contain. A bare name that matches an output alias is the aliased expression (chapter 14, P.5). A literal such as `ORDER BY 1` is a **constant**, not a column position: every row ties and the order stays that of the scan (some systems read an integer there as an ordinal, and ByoDB deliberately does not).

How does a sort compare two rows quickly? One way is a function that walks the keys and dispatches on type; it is correct and slow, and it runs `N log N` times. The other is the one chapter 2 built for indexes: turn each row's keys into a **byte string** whose plain byte order is the row order, and compare with `memcmp`.

![Sort key bytes for ascending and descending parts](figures/ch16-sort-key.svg)

*Figure 16.3. Key parts for a few values. The ascending part is chapter 2's key encoding (`00` for NULL, `01` and the value otherwise). A descending part is the same bytes with every bit inverted, which reverses the order of all values and turns NULL's `00` into `ff`: last. The 8-byte arrival number closes the key and makes equal rows keep scan order.*

Chapter 2's encoding already orders every type, puts NULL first, and is self-delimiting, so the parts of several keys can be concatenated. The new idea is the **direction**. Inverting every byte of a part reverses the order of all values, including a value and its prefix (`'ab'` ends in `00 00`, which becomes `ff ff`, higher than any inverted continuation byte). The arrival number closes the key, so rows equal on every part keep arrival order. Each pair of rows is then compared with one `memcmp` and no knowledge of types. A comparison function is easier to read and also acceptable; key bytes are faster, especially in the merge phase, where one key is compared against many.

### 3. Sorting in memory

When the rows fit in the budget the algorithm is the one from any first course: collect the rows, sort the array with any stable `O(N log N)` sort (or include the arrival number in the key), hand the rows out one by one. Two database-specific points remain.

**Accounting.** The budget is in pages, so memory must be measured the same way every time. ByoDB defines a row's **payload** as the sum of its cells: 8 bytes for an INTEGER or a REAL, 1 for a BOOLEAN, the UTF-8 length for TEXT, nothing for NULL. The budget `M` is `work_mem × page_size` bytes of payload. This is deliberately simple: your language's real memory use is higher, and a production system counts true allocations, but a fixed definition lets the book promise something checkable: **a sort whose total payload is at most `M/2` never writes a temp page, and one whose payload exceeds `2M` always does.** Between the two, your overhead decides.

**Timing.** The sort is blocking, so it happens inside the first `next`; `open` only prepares. If the parent never asks (a `LIMIT 0` above it) the input is never read.

### 4. External merge sort

Now the input does not fit. The classical answer is **external merge sort**, and it has two phases.

**Phase 1: run generation.** Read rows into memory until the budget is full. Sort what is in memory. Write it to a temp file as one **run**: a sorted sequence of rows. Empty memory and repeat. With `N` pages of data and `B` pages of memory, this yields `R = ⌈N / B⌉` runs, each `B` pages long (the last one shorter), and has written `N` pages.

**Phase 2: merge.** Merging sorted sequences is cheap: keep one *current* row from each run, repeatedly output the smallest (a small heap, or a tournament, finds it in `O(log k)` comparisons for `k` runs) and replace it from that run. To read a run sequentially one page of memory is enough, plus one page for the output. So with `B` pages of memory, **`B − 1` runs can be merged at once**: the **fan-in** is `B − 1`. If there are more runs than that, a merge **pass** merges groups of `B − 1` runs into longer runs, written back to temp, and further passes repeat until at most `B − 1` runs remain. The last merge does not write anywhere: it hands rows straight to the parent. Figure 16.4 shows the whole thing for `N = 24` and `B = 4`.

![External merge sort with 24 pages of input and a four page budget](figures/ch16-external-sort.svg)

*Figure 16.4. Run generation cuts 24 pages into six sorted runs of four pages. The first merge pass (fan-in three) turns them into two runs of twelve pages; the final merge streams the sorted result to the client. Temp pages written: 24 in the first phase, 24 in the first merge pass, none in the last.*

The pseudocode is short, and the interesting part is what it does not say: it never holds more than the budget.

```
function external_sort(input, key, B):
    runs = []
    buffer = []
    for row in input:
        add row to buffer
        if payload(buffer) >= M:                      # M = B * page_size
            sort buffer by key; runs.append(write_run(buffer)); buffer = []
    if runs is empty:                                  # it all fit
        sort buffer by key; return rows of buffer
    if buffer is not empty:
        sort buffer by key; runs.append(write_run(buffer))
    while length(runs) > B - 1:                        # a merge pass
        next = []
        for group in chunks of runs, B - 1 at a time:
            next.append(write_run(merge(group, key)))
            delete the runs of group
        runs = next
    return merge(runs, key)                            # streamed to the parent
```

The number of passes follows from the fan-in. After run generation there are `R` runs; each pass divides the count by `B − 1`, rounding up; the last merge is the pass that brings the count to one. The number of merge passes is therefore

> **m = ⌈ log₍B−1₎ R ⌉**, with R = ⌈N / B⌉ (and m = 0 if R = 1, in which case there is no temp I/O at all).

Run generation writes `N` pages and every merge pass but the last writes `N` more, so **temp pages written = N × m**; every merge pass reads `N`, so temp pages read are `N × m` too. (The classical textbook formula counts the input and the sorted output too, `2N (1 + ⌈log₍B−1₎ ⌈N/B⌉⌉)`: with the table as input and the client as output, the two ends are not temp I/O.)

The numbers are small, which is the whole appeal. With the default budget (`B = 64`, fan-in 63) one merge pass sorts up to `64 × 63 = 4,032` pages (16 MiB), two passes reach about 254,000 pages (1 GiB), three reach 64 GiB. Few sorts need more than two. The harness uses tiny budgets (`--work-mem 3` has fan-in 2) to make the passes visible.

A refinement: **replacement selection** produces runs of about twice the memory size on random input, by letting a new row join the run being written if it is not smaller than the last row written. PostgreSQL dropped it because sorting a buffer with a cache-friendly algorithm is faster on modern hardware. This book builds the simpler scheme.

Every temp file is **private to the statement**: created when a run is written, deleted as soon as its last row has been merged, and in any case when the statement ends, normally or with an error. The harness checks that `DATA_DIR/tmp/` is empty after every statement, and that files a crash left behind are removed at startup. Temp pages do not go through the buffer pool: a run is written once and read once, in order, the one access pattern for which a pool is no help, and which would flush the cache of every other query.

### 5. Top-N: ORDER BY with LIMIT

A very common query is `ORDER BY x LIMIT 10`: the ten best rows of a million. Sorting a million rows to keep ten is wasteful, and it is avoidable. Keep a **bounded heap**: a max-heap, ordered by the sort key, holding at most `k` rows, where `k = LIMIT + OFFSET` (the rows skipped by `OFFSET` still have to be known). The root is the largest row kept, which is the one to beat.

![A heap of three rows as five keys arrive](figures/ch16-topn-heap.svg)

*Figure 16.5. Keeping the 3 smallest keys. Until the heap holds `k` rows every row is added. After that a new row is compared with the root only: it replaces the root if it is smaller, and is dropped otherwise. At the end the heap's rows are sorted and returned.*

Each row costs one comparison with the root, and only a row that beats the root costs a heap update of `O(log k)`, so the work is `O(N log k)` with memory for `k` rows. For `k = 10` the heap lives in a handful of cache lines and the sort never touches a temp file, however large the table. This is the single biggest saving in the chapter, and one of the cheapest to build.

Two points of care. First, **stability**: a new row that ties with the root must lose, because it arrived later (this is the arrival number again). Second, `k` may be large. `LIMIT 1000000` over a table of two million rows asks for a heap that is not smaller than the sort it was meant to avoid. The operator therefore watches its own payload: if the heap grows beyond the budget `M`, it **changes strategy** and becomes a full external sort, handing its heap contents to the sorter and sending all further rows there. Nothing is lost, because a row that the heap discarded was already beaten by `k` rows and cannot be in the answer. The harness checks both: a top-300 of a 41,000-row table writes no temp page at `--work-mem 8`, and a `LIMIT 5000` that exceeds the budget still returns the right 5,000 rows.

`LIMIT 0` is the degenerate case, and it should cost nothing: no heap, no scan. A `Limit` that never asks its child for a row never starts the sort, which is one more reason for doing the work in `next`, not `open`.

### 6. Aggregate functions

An **aggregate** reduces a set of values to one. ByoDB has six, in two groups: `COUNT(*)` counts rows, and five functions of one expression take its non-NULL values.

| Function | Result | Over no values | Notes |
|---|---|---|---|
| `COUNT(*)` | INTEGER | 0 | counts rows, NULLs or not |
| `COUNT(e)` | INTEGER | 0 | counts rows where `e` is not NULL |
| `SUM(e)` | type of `e` | NULL | INTEGER or REAL only |
| `MIN(e)`, `MAX(e)` | type of `e` | NULL | any type, by the ordering of section 2 |
| `AVG(e)` | REAL | NULL | INTEGER or REAL; `SUM / COUNT` computed in REAL |

Three rules are worth stating, each a source of bugs.

**NULL is ignored, except by `COUNT(*)`.** Over `3, NULL, 4`, `SUM(x)` is 7, `AVG(x)` is 3.5 (the NULL is not in the count), `COUNT(x)` is 2 and `COUNT(*)` is 3.

**No values gives NULL, except for counts.** `SUM(x)` over no rows, or over rows where `x` is always NULL, is NULL ("there was nothing to add"), not 0. `COUNT` is 0 either way.

**`SUM` of INTEGERs is exact.** The mathematical sum of 64-bit integers can exceed 64 bits, and ByoDB reports `ERR type` only when the **final** result does not fit, not when a partial sum does. The distinction matters: `9223372036854775807 + 1 + (-1)` has the answer `9223372036854775807`, and a sum that checks every addition would reject it in one order of rows and accept it in another. Keep the running sum wider than 64 bits (a 128-bit integer, or a pair of 64-bit words) and check once at the end. A REAL sum is a floating-point sum: add the values in any order you like (tests avoid cancellations that would expose the order), and a result that is infinite is `ERR type`, as in chapter 15. `AVG` of INTEGERs divides the exact sum, converted to REAL, by the count.

Aggregates combine with ordinary expressions: `SUM(price * qty)` aggregates a computed value, evaluated for each row that `WHERE` kept; `SUM(x) + 1` and `COUNT(*) * 10` are computed once per group, after aggregation.

### 7. Groups

`GROUP BY e1, ..., en` splits the rows into **groups** of rows that agree on every `ei`. There is one result row per group, and in it the aggregates describe the group's rows. Chapter 14 already checked that a select item is either a group expression, an aggregate, or built from those; this chapter makes it run.

Rows **agree** when each pair of values is equal, and for grouping **NULL equals NULL**: all rows with a NULL key form one group, and `SELECT age, count(*) FROM p GROUP BY age` has a row for `NULL`. (`INTEGER` and `REAL` keys group by numeric equality, so `0.0` and `-0.0` are one group; which of the equal values the group's key cell prints is unspecified, and the harness uses no data where they print differently, here and for `DISTINCT`.)

Without a `GROUP BY` but with an aggregate in the select list or `HAVING`, the whole table is **one group**, with a famous edge case. `SELECT count(*), sum(x) FROM t WHERE false` returns **one** row, `0` and NULL: the empty set is still a group. With a `GROUP BY` the same empty input returns **no** rows, since there is no group to describe. A reader who builds a hash table and prints its contents gets the second behaviour for both, and the harness tests the first.

`HAVING cond` is `WHERE` for groups. It is evaluated after aggregation, may use aggregates the select list does not show, and keeps a group only if the condition is **true** (false and NULL both drop it, as in chapter 15). `HAVING` is why aggregation produces the group's aggregates before anything else is evaluated: the select list, `HAVING` and `ORDER BY` of an aggregating query are all expressions over the **group row**, whose cells are the group's key values followed by the values of the aggregate calls found anywhere in those three places. To evaluate them, *rewrite* each expression once, before execution: replace every sub-expression equal to a group expression, and every aggregate call, by a reference to its cell in the group row, and compile what remains as an ordinary expression. `SELECT age / 10 + 1, count(*) FROM p GROUP BY age / 10` works because `age / 10` is replaced by a cell and `+ 1` is applied to it. Equality of expressions is the one used by the binder (chapter 14): after names are resolved, structurally.

### 8. Two ways to group

There are two classical ways to find the groups, and this chapter builds both.

![Hash aggregation and sort aggregation side by side](figures/ch16-hash-vs-sort-agg.svg)

*Figure 16.6. The same query two ways. The hash table on the left keeps one state per group and sees the rows in any order. The sorted input on the right makes each group a consecutive run, so only one state exists at a time.*

**Hash aggregation** keeps a table from group key to **state**: the running values of the group's aggregates. For each input row, compute its key and the arguments of the aggregates, find the state (creating it if the key is new), and fold the arguments in. The states are small: `COUNT` is one integer, `SUM` one number, `AVG` a sum and a count, `MIN` and `MAX` one value. When the input ends, the table holds the answer. Memory is proportional to the number of **groups**, not the number of rows, so `SELECT g, sum(v) FROM t GROUP BY g` with ten values of `g` uses ten states whatever the size of `t`. The input is read once and never stored. The output order is whatever the table gives, which is nothing in particular; without an `ORDER BY` the order of groups is yours to choose.

**Sort aggregation** sorts the input rows by the group key (with the external sort of section 4) and then walks through the sorted rows: a group is a run of consecutive equal keys, so one state is enough, and it is emitted when the key changes. Memory for the aggregation itself is a single state, and the cost is the sort of the whole input, which is a lot more than a hash table of ten entries. What it buys is a byproduct: the output is **ordered by the group key**, which may be exactly what an `ORDER BY` above it, or a merge join (chapter 17), needs. A planner could exploit that to skip a later sort; ByoDB's does not, and this chapter only builds the operator and a switch to choose it.

The input rows of both operators have one shape, which the harness relies on: the **group key cells**, followed by one cell for the argument of each distinct aggregate call that has one (`COUNT(*)` has none). Sort aggregation sorts those rows. Hash aggregation reads those rows.

Which one wins? With few groups, hash wins by a factor that grows with the data: ten states versus sorting every row. When almost every row is its own group both handle all `N` rows and both spill. When the next operator wants ordered input, sort wins. A production optimizer estimates the number of groups and picks (chapter 19); here a setting does, `.set agg hash|sort|auto`, so each can be tested and measured.

### 9. When the groups do not fit

Hash aggregation's promise, memory proportional to groups, fails when there are a lot of groups. `GROUP BY id` on a million-row table needs a million states. A system that cannot spill crashes or refuses; ByoDB spills, by a method called **hybrid** hashing, in its simplest form.

![Hash aggregation spilling rows of new groups to partitions](figures/ch16-hash-spill.svg)

*Figure 16.7. Groups already in the table keep being updated in memory. A row whose group is new, arriving after the table is full, is written to the partition its key hashes to. After the input ends the table is emitted and freed and each partition is processed in turn by the same procedure, with a different hash.*

The rule is: **a group in the table keeps being aggregated in memory; once the table has reached its budget, a row of a group that is not in the table goes to a temp partition chosen by `hash(key) mod F`.** Here `F` is the number of partitions, each with one output page in memory beside the input page (P.10's bounds assume `F = max(2, B − 2)`). No group is ever split: it is in the table from its first row on, or it never gets in at this level and all its rows go to the same partition. When the input is finished, emit the table, free it, and run the same procedure on each partition, which holds about `1/F` of the spilled groups and is more likely to fit. Each level must hash differently (include the level number), or a partition would be sent whole into one partition forever.

```
function hash_aggregate(rows, level):
    table = {}; parts = none
    for row in rows:
        key = key cells of row
        if key in table:   fold row into table[key]
        elif table is empty or payload(table) + size(key) <= M:
                           table[key] = new state; fold row into it
        else:              create F partition files if not yet; append row to file[hash(level, key) mod F]
    emit every (key, finished state) of table
    free table
    for each partition file p that has rows:
        hash_aggregate(rows of p, level + 1); delete p
```

(The condition `table is empty` guarantees progress: at least one group is always in memory, even if it alone exceeds the budget; a group key larger than the whole budget is slow but not an error.)

Memory use is `M` for the table plus `F` output pages, one per partition (the allowance P.2.3's `2M` ceiling covers), and the partitions are written once and read once per level. If the states of all groups total `S` pages and the budget is `B`, about `⌈log_F(S / B)⌉` levels are needed, each writing at most the pages of rows that reached it: usually one or two. A row whose group was in memory costs no I/O at all, so the algorithm degrades gracefully: with a table twice the budget, about half the rows are spilled, not all.

Many systems prefer to sort-aggregate under pressure instead, reducing each run to one row per group as it is written; that is an exercise in Going further.

### 10. DISTINCT

`SELECT DISTINCT` returns each different row once. Rows are the same if every cell is equal, NULL equal to NULL, as in grouping. It is `GROUP BY` of the whole row with no aggregates, and can be implemented that way, but a stronger design is available because nothing has to be computed for a group.

The **hash distinct** keeps the set of rows seen. A new row is **returned immediately**, the first time it is seen, and added to the set; a repeat is dropped. That streams, so `SELECT DISTINCT g FROM t LIMIT 3` can stop as soon as three different values have gone by, often on the first page. The same hybrid trick handles a set that outgrows memory: once the set is at the budget, a row not in it is written to a partition instead of being returned, and the partitions are deduplicated afterwards as in section 9. Rows seen in memory were already returned; rows in partitions were not, so nothing is returned twice or lost.

`DISTINCT` and `ORDER BY` compose by evaluation order: duplicates are removed first, then the smaller set is sorted. Chapter 14's binder enforces that with `DISTINCT` every sort key is a selected expression, so no hidden column can disagree about the order.

### 11. Putting the plan together

A `SELECT` with every clause runs through these stages, in this order (Figure 16.2):

1. `FROM` and `WHERE`: scan and filter (chapter 15).
2. If the query aggregates: compute the **aggregation input row** (group key cells, then aggregate arguments), run the aggregation operator (hash or sort), then `HAVING` on the group rows.
3. Compute the select list, plus a **hidden cell** for each `ORDER BY` key that is not already a select item. (With `DISTINCT` there are none.)
4. `DISTINCT`.
5. `ORDER BY`: a `Sort`, or a `TopN` if there is a `LIMIT` (with `k = LIMIT + OFFSET`), then drop the hidden cells.
6. `LIMIT` and `OFFSET`: the `Limit` of chapter 15, unchanged.

Each stage is optional. The operators of this chapter plug into the iterator interface of chapter 15 without changing it: they differ only in that their `next` can do a great deal of work the first time it is called. That is why `open` should stay cheap: `open` of a sort allocates, and the consuming starts at the first `next`.

One more consequence of the order, which the Project makes normative: **errors are not lazy**. A division by zero in the sort key of the last row is found, because the sort needs every key; the answer is the `ERR` and no rows, and its temp files are deleted. The same holds for any aggregate argument and for `HAVING` over any group. The one exception is `LIMIT 0` over a sort, where nothing is evaluated because nothing is read.

## Performance

### 1. The cost of a sort

A sort of a table of `P` pages reads the table once (`P` reads, no more) and writes nothing to the data file. When it fits in memory that is the whole cost. When it does not, it adds temp I/O: with `N` pages of payload in the sort rows (not the same as `P`, since the sort rows can be narrower or wider than the table's rows: they contain the select list and the hidden keys), `B` pages of budget and fan-in `B − 1`,

| Quantity | Formula |
|---|---|
| runs after phase 1 | `R = ⌈N / B⌉` |
| merge passes | `m = ⌈log₍B−1₎ R⌉` (0 if `R ≤ 1`) |
| temp pages written | `N × m` (run generation is the first write of `N`; the last merge writes nothing) |
| temp pages read | `N × m` |

Taking `N = 400` pages and `B = 8`: `R = 50`, fan-in 7, `m = ⌈log₇ 50⌉ = 3`, so 1,200 pages written and 1,200 read, three times the data in each direction. With `B = 16`, `R = 25`, fan-in 15, `m = 2`. With `B = 64`, `R = 7`, `m = 1`: the data is written once. This is why the memory budget is the most valuable setting a database has: doubling `B` halves `R` and raises the base of the logarithm (the fan-in `B − 1`), and the number of passes falls in steps. The step positions are where `R` crosses a power of `B − 1`.

Temp I/O is **sequential**: runs are written and read in order, and a merge reads `B − 1` runs in turn, so real systems give each run input a buffer of several pages, trading fan-in for sequentiality. It also competes with the buffer pool and the log for the same device. Real systems therefore try hard to avoid the first spill, and the most effective way is the next section.

### 2. Top-N and the cost of LIMIT

`ORDER BY ... LIMIT k` costs `P` reads, `O(N log k)` comparisons, memory for `k` rows and no temp I/O when `k` rows fit in the budget; sorting first and limiting after costs the passes of section 1. The heap does not make the scan cheaper (any row might be among the best); it removes everything after it. `OFFSET` counts in `k`: `LIMIT 10 OFFSET 1000000` needs a heap of a million and ten rows, a sort in disguise, which is why paging through large offsets is expensive in every database. An index that delivers rows in key order would make the best case free, letting `ORDER BY x LIMIT k` read `k` entries and stop; ByoDB's planner does not use it that way (chapter 18), and only chapter 27's ordered cursors do.

### 3. The cost of grouping

Hash aggregation reads its input once and needs memory `S` pages for the states of its `G` groups. If `S ≤ B` there is no temp I/O whatever the size of the input. If not, spill: the hybrid scheme writes at most the rows of groups that did not fit, once per level, and the number of levels is `⌈log_F (S / B)⌉` for `F` partitions. The upper bound on temp pages is `N_in × ⌈log_F (S / B)⌉`, where `N_in` is the pages of aggregation input rows (key and argument cells). Because rows of groups already in memory are never written, the true cost is below it, often much below.

Sort aggregation costs the sort of its whole input, whatever the number of groups: `N_in × m` temp pages when `N_in > B`, even for ten groups. That is the price of ordered output, and the harness measures it: with `.set agg sort` ten groups over 41,000 rows write hundreds of temp pages, where `.set agg hash` writes none.

| | few groups (`S ≤ B`) | groups ≈ rows (`S ≫ B`) |
|---|---|---|
| hash | one scan, no temp | one scan plus `≤ N_in × levels` temp pages |
| sort | one scan plus `N_in × m` temp pages | one scan plus `N_in × m` temp pages; output ordered |

DISTINCT behaves like hash aggregation without aggregates, with one difference worth a line: it is **streaming** while it fits, so `DISTINCT ... LIMIT k` reads about as many pages as it takes to see `k` different rows, where `GROUP BY` must read the whole table.

### 4. What real systems do

- **PostgreSQL** gives each sort or hash its own `work_mem` (default 4 MB), quicksorts in memory, spills sorted runs merged k-way, and uses a bounded heap for `ORDER BY ... LIMIT`. Hash aggregation spilled to disk only from version 13; before that a plan that would exceed `work_mem` simply used more memory, which is why the planner chose sort-based `GroupAggregate` when it expected many groups.
- **SQLite** sorts with a merge of "PMAs" (sorted runs) in a temp file, and avoids the sort whenever an index supplies the order. It has no hash aggregation: `GROUP BY` sorts or uses an index.
- **MySQL/InnoDB** has a `filesort` that can use a priority queue for small limits, and temporary tables (in memory, then on disk) for `GROUP BY` and `DISTINCT`.
- **DuckDB and column stores** use the same ideas on vectors of rows, with radix sorting of byte-string keys and partitioned parallel hash aggregation.

The most common difference is **parallelism**: workers aggregate partitions of the input and the partial states are combined. A state that can absorb a row and a state that can absorb another state are what parallel and spilling aggregation both need.

### 5. What the harness measures

All costs are deterministic counts, taken after `.pool clear` and `.stats reset`. A sort, aggregate or `DISTINCT` reads each table page at most once and writes no page of `db.byo`; `temp_pages_written` is 0 when the data fits in half the budget and positive when it exceeds twice the budget; an external sort stays within the pass-count bound of section 1 (with room for your encoding and a page or two of other use); a top-N whose rows fit writes nothing; hash aggregation of few groups writes nothing however large the table, while sort aggregation of the same input writes about as much as a sort. P.10 gives the exact bounds.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. **`ORDER BY`**: an external merge sort, a top-N operator, and the memory budget that governs them.
2. **Aggregation**: the six aggregate functions, `GROUP BY` and `HAVING`, as hash aggregation and as sort aggregation, both able to spill.
3. **`DISTINCT`**, as a streaming hash operator that can spill.
4. **Temp storage**: files in `DATA_DIR/tmp/`, counted in a new `.stats` key.
5. The flag **`--work-mem`**, the meta-command **`.set agg`**, and the `.stats` key **`temp_pages_written`**.

Chapter 15's statements and the clauses `ORDER BY`, `DISTINCT`, `GROUP BY`, `HAVING` and the aggregates now run in `SELECT` over **one table**; joins are chapter 17's. Everything in chapters 1 to 15 keeps working.

### P.2 Memory budget and temp pages

1. **`--work-mem N`** is the budget of one sort, one aggregation or one `DISTINCT`, in pages: `M = N × page_size` bytes. The default is 64. A value below 3 is treated as 3 (a merge needs two inputs and an output). A statement with several such operators may give each its own budget.
2. **Payload.** The size of a row for the budget is the sum over its cells of: 8 for INTEGER and REAL, 1 for BOOLEAN, the UTF-8 length for TEXT, 0 for NULL. The budget is compared with payload, never with your language's memory use.
   - The **sort row** of `ORDER BY` is the select list's cells followed by one cell for each key that is not a select item (none with `DISTINCT`).
   - The **sort row** of sort aggregation is the group key cells followed by one cell for the argument of each distinct aggregate call that has one.
   - The size of a **group** in hash aggregation is the payload of its key cells plus 8 for each distinct aggregate call. A hash `DISTINCT` counts the payload of each distinct row.
3. **What the budget guarantees.**
   - A sort whose total sort-row payload is at most `M / 2` writes no temp page. One whose payload exceeds `2M` writes at least one.
   - A top-N whose `LIMIT + OFFSET` rows have a payload of at most `M / 2` writes no temp page, whatever the size of the input.
   - A hash aggregation or `DISTINCT` whose groups (or distinct rows) have a total size at most `M / 2` writes none; one whose total exceeds `2M` writes at least one.
   - Between the two, you decide. A row or a group larger than the whole budget is not an error.
   - An operator never holds more than `2M` of payload in memory, apart from a single row or group that is larger than that by itself. (A sort that spills therefore writes all but at most `2M` of its rows; P.10's lower bounds rest on this.)
4. **Temp pages.** Everything an operator writes to `DATA_DIR/tmp/` counts. `temp_pages_written` grows by the number of pages of `page_size` bytes written, each file counted in whole pages (a file of 5,000 bytes on 4 KiB pages is 2). Reading temp pages is not counted, and temp I/O does not touch `disk_reads`, `disk_writes` or any buffer pool counter: temp pages do not go through the pool.
5. **Size of your encoding.** The harness tolerates a temp encoding of up to twice the payload (tags, lengths, an arrival number). The lower bounds of P.10 assume an encoding at least as large as the payload, so the harness checks them only on data for which every encoding is: TEXT and INTEGERs of magnitude at least 2^50 (which chapter 2's zigzag varint also stores in 8 bytes).
6. **Cleanup.** When a statement ends, whether it succeeded or failed, `DATA_DIR/tmp/` contains no file made by it. At startup, anything in `DATA_DIR/tmp/` is deleted (it was left by a crash), and the directory is created if it is missing.

### P.3 ORDER BY

1. **Keys.** `ORDER BY k1 [ASC|DESC], k2 ...`. A key is any expression allowed by chapter 14 (including aggregates in an aggregating query). Chapter 14's alias rule applies. A literal is a constant: it ties for every row, whatever its value.
2. **Order.** Rows compare by the first key, then the second, and so on. Values compare as chapter 15 P.4.4 says: numerically, TEXT by UTF-8 bytes, `false < true`. **NULL is smaller than every value**, so NULLs are first in `ASC` and last in `DESC`; two NULLs tie. `DESC` reverses `ASC` exactly.
3. **Ties keep scan order**: in a query over one table, rows equal on every key appear in the order the same `SELECT` without its `ORDER BY` would return them (chapter 15, P.6.2; chapter 18 lets that order depend on the access path). This holds with `LIMIT` and `OFFSET`, with a top-N and with an external sort. (A join has no scan order: chapter 17 leaves the order of tied rows open.)
4. **`LIMIT` and `OFFSET`** apply after the sort, as in chapter 15 (`LIMIT 0`, an `OFFSET` beyond the end: `OK 0 rows`).
5. **Evaluation.** The select list and every key are evaluated for every row that `WHERE` keeps, before the first row is returned. An error in any of them is `ERR type` and the whole answer. When the statement has `LIMIT 0`, nothing is read or evaluated.
6. **Cost.** The table is read once and nothing is written to `db.byo`. P.2 governs the temp pages.

### P.4 Aggregates

1. **Calls.** `COUNT(*)`, `COUNT(e)`, `SUM(e)`, `MIN(e)`, `MAX(e)` and `AVG(e)`, in the select list, `HAVING` and `ORDER BY`, within the types chapter 14 allows (`SUM` and `AVG` of INTEGER and REAL, `MIN` and `MAX` of any type, `COUNT` of any). There is no `DISTINCT` inside a call.
2. **Values.** As the table of Concepts 6: `COUNT(*)` counts the rows of the group, `COUNT(e)` those where `e` is not NULL; the others ignore NULL arguments, and are NULL over no values. `COUNT` is INTEGER, `AVG` REAL, `SUM`, `MIN`, `MAX` the type of their argument.
3. **SUM.** `SUM` of INTEGER is the exact sum and is `ERR type` only if the final result is outside the 64-bit range (whatever the order of the rows). `SUM` of REAL is computed in any order and is `ERR type` if the result is infinite or NaN. `AVG` is the sum (exact for INTEGER) converted to REAL and divided by the count of non-NULL values.
4. **MIN and MAX** use the ordering of P.3.2 (without NULL, which is ignored).
5. **Arguments** are evaluated for each row that `WHERE` keeps; an error is `ERR type` and the whole answer. Rows that `WHERE` rejects are never evaluated.
6. **Around aggregates.** Arithmetic, comparisons and other expressions may combine aggregates, group keys and literals (`SUM(a) + 1`, `MAX(a) - MIN(a)`, `COUNT(*) * 10`); they are computed once per group, after the aggregation, in the evaluation order of chapter 15 P.4.1.

### P.5 GROUP BY and HAVING

1. **Groups.** Rows that agree on every `GROUP BY` expression form a group; NULLs agree with NULLs; INTEGER and REAL keys agree if numerically equal. A group key is any expression; select items, `HAVING` and `ORDER BY` may contain a sub-expression equal (chapter 14, P.5.5) to a group expression, which then stands for the group's value.
2. **One group, no key.** An aggregating query without `GROUP BY` has exactly one group, even when no row passes `WHERE`: it returns **one** row. With a `GROUP BY` and no row passing `WHERE`, the answer is `OK 0 rows`.
3. **HAVING.** Keeps the groups for which the condition is true. It is evaluated after the aggregates it uses; it may use aggregates not in the select list.
4. **Order.** Without `ORDER BY`, the order of the groups is yours (and need not be the same for two statements). With `ORDER BY`, P.3 applies to the group rows; when groups tie on every key the order among them is unspecified.
5. **Errors.** A run-time error in any group's expressions (`ERR type`) is the whole answer.

### P.6 DISTINCT

1. `SELECT DISTINCT items` returns one row for each set of equal rows; rows are equal when every pair of cells is equal, NULL equal to NULL.
2. With `ORDER BY` (whose keys are select items, by chapter 14) the distinct rows are then sorted; with `LIMIT`, then limited. Without `ORDER BY` the order of the rows is yours.
3. **Streaming.** Without `ORDER BY`, a row is returned the first time it is seen, as long as the distinct rows seen so far are within the budget (P.2.3). `SELECT DISTINCT g FROM t LIMIT 3` must therefore stop reading the table once three rows have been produced, which for a table whose first rows hold three different values costs a few pages.
4. `DISTINCT` may be combined with `GROUP BY` and aggregates (`SELECT DISTINCT count(*) FROM t GROUP BY g`).

### P.7 The statement as a whole

1. Stages run in the order of Concepts 11. Rows travel as in chapter 15.
2. **Complete or nothing**: a statement with an error returns only the `ERR` line, with no row lines, changes nothing and leaves no temp file.
3. A statement that does not fit its budget must not fail. In particular, a sort, an aggregation or a `DISTINCT` with a **single row (or group) larger than the whole budget** works.
4. The answer must not depend on `--work-mem`, `--page-size`, `--pool-size` or `.set agg` (except where P.5.4 and P.6.2 leave the order open, and for the order of REAL sums).

### P.8 The meta-command .set agg

1. `.set agg hash`, `.set agg sort`, `.set agg auto` answer `OK` and choose how aggregating queries (those with `GROUP BY` or an aggregate) find their groups from now on:
   - `hash`: hash aggregation, with the spilling of Concepts 9;
   - `sort`: sort aggregation. Without a group key there is nothing to sort and the operator may simply fold;
   - `auto`: your choice.
2. The setting changes cost, not answers (P.7.4). It lasts until the process exits; a new process starts in `auto`. `DISTINCT` is not affected.
3. Any other arguments (`.set`, `.set agg`, `.set agg fast`, `.set agg hash sort`, `.set nothing hash`) answer `ERR syntax`, change nothing and read nothing.
4. (Chapter 17 adds `.set join`, independent of `.set agg`. Until a chapter adds a name, it is `ERR syntax`, like every other unknown name.)

### P.9 The `.stats` key

`.stats` prints `temp_pages_written=<n>` as a new row line after `heap_reads` (the earlier keys are unchanged and keep their order). It starts at 0 when the process starts and is zeroed by `.stats reset`. Statements that fail before they run (chapters 12 to 14), statements that do not spill, and every statement of chapters 1 to 15 leave it unchanged.

### P.10 Costs

Measured after `.pool clear` and `.stats reset`, with the catalog warm. `P` is the number of pages the table owns, `B` is `--work-mem` (at least 3). For a statement with an operator of this chapter:

| Statement | `disk_reads` | `disk_writes` | `temp_pages_written` |
|---|---|---|---|
| any sort, aggregation or `DISTINCT` over a table | at most `P` | 0 | P.2.3 |
| a sort of `N` pages of payload (`N` is the payload divided by the page size, rounded up) | at most `P` | 0 | at most `2N m + R + 2`, with `R = ⌈2N / (B − 2)⌉`, `F = max(2, B − 2)` and `m = max(1, ⌈log_F R⌉)` |
| a sort of more than `2M` bytes of payload | at most `P` | 0 | at least `N − 2B` |
| top-N with `LIMIT + OFFSET` rows of payload at most `M / 2` | at most `P` | 0 | 0 |
| `ORDER BY ... LIMIT 0` | at most 2 | 0 | 0 |
| hash aggregation, groups of total size at most `M / 2` | at most `P` | 0 | 0 |
| hash aggregation or `DISTINCT`, input `N_in` pages, group state `S` pages, total size over `2M` | at most `P` | 0 | at most `2 N_in L + 2 F L + 4`, with `F = max(2, B − 2)` and `L = max(1, ⌈log_F (S / B)⌉)`; at least `⌈N_in / 2⌉` when `S ≥ 10 B` and every group has the same number of rows |
| sort aggregation with a group key | at most `P` | 0 | as a sort of the aggregation input rows |
| `DISTINCT ... LIMIT k` (no `ORDER BY`) whose first `r` rows contain `k` different rows | at most `⌈r / rows per page⌉ + 6` | 0 | 0 |

The upper bounds are Performance 1's `N × m` with room for any reasonable design: an encoding of twice the payload (`2N`), runs as short as `(B − 2) / 2` pages of payload, a fan-in of `B − 2`, and a few pages of other use. The lower bounds follow from P.2.3's `2M` limit.

### P.11 Interaction with earlier chapters

- **Chapter 14.** `.bind` is unchanged; every statement the binder accepted now runs.
- **Chapter 15.** Statements without the new clauses behave exactly as before, and chapter 15's costs hold. The error order of chapter 15 P.8 stands, with run-time `ERR type` from the new operators in the same place as from expressions.
- **Chapter 17** adds joins. A chapter-16-only database refuses a `FROM` with more than one table or a `JOIN`, as in chapter 15 (`ERR syntax` is the natural answer); from chapter 17 the operators of this chapter run over the rows of a join.
- **Meta-commands.** `.scan`, `.lookup` and the rest see the same tables.

### P.12 Example session

Lines starting with `#` are annotations.

```
> CREATE TABLE sales (id INTEGER PRIMARY KEY, region TEXT, item TEXT, qty INTEGER, price REAL)
OK
> INSERT INTO sales VALUES (1, 'east', 'pen', 10, 1.5), (2, 'west', 'pen', 4, 1.5), (3, 'east', 'ink', NULL, 9.0), (4, 'north', 'pen', 7, 1.25), (5, 'west', 'ink', 2, 9.0), (6, 'east', 'pen', 3, 1.5), (7, NULL, 'cap', 1, 4.0)
OK 7
# NULL is the smallest: first in region (ascending), last in qty (descending)
> SELECT region, qty FROM sales ORDER BY region, qty DESC
| \N|1
| east|10
| east|3
| east|\N
| north|7
| west|4
| west|2
OK 7 rows
> SELECT id FROM sales ORDER BY qty DESC LIMIT 3
| 1
| 4
| 2
OK 3 rows
# COUNT(*) counts rows, COUNT(qty) and SUM ignore NULL; the NULL region is a group of its own
> SELECT region, count(*), count(qty), sum(qty), avg(qty), max(price) FROM sales GROUP BY region ORDER BY region
| \N|1|1|1|1.0|4.0
| east|3|2|13|6.5|9.0
| north|1|1|7|7.0|1.25
| west|2|2|6|3.0|9.0
OK 4 rows
# an alias in ORDER BY, an aggregate in HAVING; the ink revenue ignores the NULL quantity
> SELECT item, sum(qty * price) AS revenue FROM sales GROUP BY item HAVING count(*) > 1 ORDER BY revenue DESC
| pen|34.25
| ink|18.0
OK 2 rows
# no group key and no rows: still one row
> SELECT count(*), sum(qty), min(item), max(item) FROM sales WHERE id > 100
| 0|\N|\N|\N
OK 1 rows
> SELECT DISTINCT item FROM sales ORDER BY item DESC
| pen
| ink
| cap
OK 3 rows
# the group-by algorithm is a cost decision; the answer is the same
> .set agg sort
OK
> SELECT item, count(*) FROM sales GROUP BY item ORDER BY item
| cap|1
| ink|2
| pen|4
OK 3 rows
# this table fits in the budget, so nothing was spilled (the other keys vary)
> .stats
...
| temp_pages_written=0
OK
```

### P.13 What you must keep working

Everything chapters 1 to 15 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 16` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 16
```

Use `--through 16` to include chapters 1 to 15. The tests are in `harness/chapters/ch16/`: four `.dbt` scripts with 112 requests, and three Python files with 16 tests. The randomized tests are seeded (`--seed N` replays a run) and their expected answers come from `dbtest/aggmodel.py`, a model of exactly the rules of P.3 to P.6; each generated query knows both its SQL text and its result. The chapter takes about half a minute; the spill tests load tables of 16,000 to 41,000 rows.

| Test | What it checks |
|---|---|
| `orderby` | Keys of every type; ascending and descending; NULL position; text in byte order; expression and alias keys; keys not in the select list; `LIMIT`, `OFFSET`; a constant key; INTEGER extremes. |
| `aggregates`, `distinct` | The six functions over rows, over nothing and over NULLs; one row for an empty group-less aggregate, none with `GROUP BY`; expression group keys; `HAVING`; ordering by an aggregate; `DISTINCT` of columns, expressions and whole rows with NULLs. |
| `runtime` | Errors in a sort key, select item, aggregate argument and `HAVING`; exact `SUM` in any order; `.set agg` and its errors; the `.stats` key. |
| `test_model` (3 tests) | Up to 155 random queries against the model, each aggregating query in `auto`, `hash` and `sort` mode, with the default budget and with budgets of 6 KiB and 3 KiB that force every operator to spill. |
| `test_semantics` (6 tests) | Ties in scan order (in memory, top-N, spilled runs); equal answers under three budgets and a 4-frame pool; 150 KB values larger than the budget; 30 keys, 40 aggregates, 25 group keys; the `.stats` key. |
| `test_spill` (7 tests) | A sort of 50 times the budget; merge passes at `--work-mem 32` and `3`; top-N without temp pages; a sort that fits; hash aggregation of 10 and 41,000 groups, and sort aggregation of the same; `DISTINCT` that streams, then spills; temp files removed after errors and at startup. |

### Debugging tips

- **Use the transcript.** A failing randomized test prints the statement and the expected and actual rows. Run it by hand with `--work-mem 3 --page-size 1024` and with the defaults: a difference between them is a spilling bug.
- **Wrong NULL position.** `DESC` must reverse everything, NULL included: invert the key bytes, or negate the whole comparison.
- **Ties in the wrong order after a spill.** The arrival number is part of the key and is stored in the run. A merge that breaks ties by run number is not stable.
- **A top-N returns the wrong tie.** A new row must lose to a row it ties with: test `<`, not `<=`.
- **`SUM` fails on rows that cancel.** You check overflow after each addition. Sum in a wider type and check once.
- **`SELECT count(*) FROM t WHERE false` returns no row.** A global aggregate always has one group; emit its empty state, but only without `GROUP BY`.
- **A group is split.** In the spilling hash aggregation, look in the table first and spill only rows whose key is not in it.
- **A spill never ends.** Put the level in the hash, and always admit at least one group to the table, however large.
- **`temp_pages_written` is huge.** Count pages, not rows or bytes: a sort of 400 pages with `B = 8` writes about 1,200.
- **Files left in `tmp`.** Delete them in a `finally` (or its equivalent) so that errors and `LIMIT`'s early stop clean up, and empty the directory at startup.
- **`DISTINCT ... LIMIT 3` reads the table.** Your `DISTINCT` collects, then returns. Return a new row at once.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Replacement selection.** Produce runs of about twice the budget on random input and measure the passes saved.
- **Bigger input buffers.** Give each run in a merge several pages of read-ahead at the price of a smaller fan-in, and find the best size for your device with a "seeks plus transfers" model.
- **Sort the key bytes.** Compare a comparison-function sort with a sort over the concatenated key bytes (Figure 16.3), and with an MSD radix sort on them.
- **Partial aggregation in the sort.** When a run is written, merge rows with equal group keys into one state, so runs shrink toward the number of groups.
- **Skip the sort.** If the input arrives ordered by the sort or group key (a planner can do this with an index: chapter 18 discusses why its planner does not, and chapter 27's ordered cursors do), no sort is needed.
- **Parallelism.** Aggregate two halves of the table separately and combine the states. What must a state support for that to work? (Think about `AVG`.)
- **`COUNT(DISTINCT x)`.** A set inside each state, and what happens when it spills.
- **Collations.** Make `ORDER BY` case-insensitive by sorting on a transformed key, while the output shows the original text.
- **Reading.** Graefe, *Implementing Sorting in Database Systems* (2006) and *Query Evaluation Techniques for Large Databases* (1993); Knuth, *The Art of Computer Programming*, volume 3, sections 5.2.3 and 5.4 (heaps, replacement selection, merge patterns); Bitton and DeWitt, *Duplicate Record Elimination in Large Data Files* (1983); the PostgreSQL source `tuplesort.c`, `nodeAgg.c` and its hash aggregation spill design notes; SQLite's `vdbesort.c`.
