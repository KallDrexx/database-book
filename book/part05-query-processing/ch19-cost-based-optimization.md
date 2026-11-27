# Chapter 19. Cost-Based Optimization

## Where we are

![The ByoDB architecture with the planner and optimizer layer highlighted](figures/ch19-architecture.svg)

*Figure 19.1. The ByoDB architecture. The planner is still the layer under construction: chapter 18 gave it rules, this chapter gives it numbers.*

Chapter 18 ended by naming what a rule-based planner cannot know. It uses an index whenever a condition is sargable, so `grp >= 0 AND grp < 30` on a table of 30,000 rows reads 899 pages through the index where one scan of the table's 299 pages would do (chapter 18's own copy of the table, with different random data, gave 909 and 292). It joins tables in the order they were written, so a query that lists the two big tables first and the one-row table last reads the big tables whole. It cannot say which side of a hash join is the small one. Every one of these decisions is a question about *how many rows*, and a rule cannot answer it because the answer is in the data.

This chapter puts the data in front of the planner. It builds `ANALYZE`, which reads a table once and stores **statistics**; an **estimator**, which turns statistics and a condition into a number of rows; a **cost model**, which turns a number of rows into a number of page reads; and a **search**, which tries the alternatives and keeps the cheapest. `EXPLAIN` gains a `rows=` estimate on every line, so a plan can be read next to the truth. The result is the planner of chapter 18 with its three blind spots filled in: the access path, the join order and the join algorithm are chosen by cost.

## Goals

By the end of this chapter you will be able to:

- explain what statistics a planner keeps (row and page counts, distinct values, NULLs, extremes, most common values, histograms), how `ANALYZE` collects them, and why they are always a little out of date;
- estimate the **selectivity** of a condition from them: equality, ranges, `<>`, `IN`, `IS NULL`, `OR`, `NOT`, conjunctions under the **independence assumption**, and joins under the **containment assumption**;
- state a **cost model** in page reads for a sequential scan, an index scan and each join algorithm, and use it to choose an access path and an algorithm;
- search the **join orders** of a query by dynamic programming over subsets (Selinger), avoid cross products, put the small input on the build side, and fall back to a greedy search when there are too many tables;
- read an `EXPLAIN` plan with estimates, compare them with the real row counts, and explain the cases where they diverge: correlated columns, stale statistics, skew;
- measure what a better plan is worth with the counters of chapters 3 to 6.

## Concepts

### 1. Three questions, and what answers them

Every `SELECT` leaves the planner three questions that chapter 18 answered with rules and that this chapter answers with arithmetic.

1. **How is each table read?** A sequential scan costs the table's pages `P`, however few rows are wanted. An index scan costs a descent, some leaf pages and, for each row, a heap read (chapter 18, Concept 6). Which is cheaper depends on how many rows the condition keeps.
2. **In what order are the tables joined?** A join of three tables can be done in six orders. The sizes of the intermediate results differ by factors of thousands between them, and the cost of the whole plan is mostly the cost of the largest.
3. **By which algorithm is each join done, and which side is built?** The four algorithms of chapter 17 have costs that cross each other as the inputs change: an index probe wins for one outer row and loses for a million; a hash join wins until its build side stops fitting in memory.

All three reduce to one function. Given a plan, estimate its cost; given a query, generate the plans worth considering and keep the cheapest. The estimate is built in layers (*Figure 19.2*): **statistics** describe the stored data; the **selectivity** of a condition is the fraction of rows it keeps; the **cardinality** of an operator is the number of rows it returns; the **cost** is the page reads needed to produce them. Each layer is a small calculation on the one below.

![Pipeline from ANALYZE through statistics, selectivity, cardinality and cost to the chosen plan](figures/ch19-pipeline.svg)

*Figure 19.2. From statistics to a plan. Everything in the middle row is arithmetic on stored numbers; no page of the table is read while planning.*

The middle row is cheap and it is also *wrong*, by design: it works from a summary, not from the data. The skill of a cost-based planner is choosing a summary small enough to store and consult in microseconds and accurate enough that its mistakes rarely change the plan. The rest of the chapter is that trade-off, from the bottom up.

### 2. Statistics and `ANALYZE`

The statement `ANALYZE t` (and `ANALYZE` alone, which means every table) reads each analyzed table once and stores the following in the catalog.

For the **table**:

- `rows`, the number of rows;
- `pages`, the number of pages a sequential scan reads (the `P` of chapters 15 to 18).

For each **column**:

- `nulls`, the number of rows where it is `NULL`;
- `distinct`, the number of different non-`NULL` values;
- `min` and `max`, the extremes of the non-`NULL` values;
- a list of the **most common values** (MCVs) with their exact counts;
- a **histogram** of the values not in that list.

The counts and extremes are exact because a full scan gives them for free. The list and the histogram exist because those numbers are not enough. Knowing that a column has 506 distinct values in 20,000 rows tells you that a typical value occurs 40 times. It does not tell you that six values hold 9,000 of the rows, one of them 3,200 times (16% of the table), while the other 500 values occur about 22 times each; a planner that believes "40" will use an index for the 3,200-row value and read a page per row. That is **skew**, and it is the reason real data defeats the formulas of a textbook.

**Most common values.** Count the occurrences of each value. A column with at most 16 distinct values (booleans, statuses, small enumerations) keeps *all* of them with their exact counts. Otherwise keep the up to 16 values that occur at least twice and more than twice as often as the average, again with exact counts. These are exactly the values where "average" is badly wrong. Their rows are then set aside.

**The histogram.** The remaining values are described by an **equi-depth histogram**: sort them, cut the sorted list into `k` pieces (buckets) that hold the same number of rows, and store the `k + 1` boundary values. Equal *depth* (rows per bucket) and unequal *width* (the range of values per bucket) is the point: where values are dense the buckets are narrow, and every bucket carries the same weight in an estimate. The alternative, an **equi-width** histogram (equal ranges of value, unequal counts), is simpler to build and cruder: a skewed column puts most of its rows in one bucket and the estimate inside it is no better than a guess. A histogram of up to 64 buckets is a few kilobytes per column and answers a range to within one bucket's share of the rows (under 2% of the table); that is the size this chapter's design uses.

*Figure 19.3 shows what is kept for one skewed column.*

![The statistics stored for a table and one of its columns: row and page counts, distinct, nulls, min and max, a list of most common values with exact counts, and an equi-depth histogram of the other values](figures/ch19-statistics.svg)

*Figure 19.3. What `ANALYZE` stores for column `sk` of a 20,000-row table. Six values hold 9,000 rows and are kept exactly; the other 11,000 rows are described by buckets of equal depth.*

**The cost of collecting them.** `ANALYZE` reads the table once (`P` page reads) and sorts each column (`O(R log R)` in memory). That is cheap for a table of 100,000 rows and not for one of a billion, and the standard answer is to **sample**: PostgreSQL reads a random sample of about 30,000 rows whatever the table size and extrapolates. Sampling makes the row count and the histogram approximate and the distinct count hard to estimate (a sample of a column with a million values cannot say how many there are). ByoDB reads everything and stores exact numbers; the harness checks the exact ones.

**Where they live, and how old they are.** The statistics are rows of a catalog table like any other (chapter 7): they survive a restart and disappear when the table is dropped. Nothing updates them as the table changes. `INSERT`, `UPDATE` and `DELETE` do not touch them (Concept 8 shows what that costs). Real systems re-run the analysis automatically when about a tenth of a table has changed; ByoDB runs it when you say so.

### 3. Selectivity: how many rows does a condition keep?

The **selectivity** of a condition on a table is the fraction of the table's rows for which it is true, between 0 and 1. Multiplied by the row count it gives the **cardinality** of the filtered table. Each form of condition has a rule. Write `R` for the table's rows and `n` for the NULLs of the column.

**Equality, `col = v`.** If `v` is a most common value its count is exact. Otherwise the histogram's rows are spread over the values that are not common:

```
selectivity(col = v) =  count(v) / R                           if v is a most common value
                        0                                      if v < min or v > max
                        (histogram rows / (distinct - #MCVs)) / R     otherwise
```

The numbers below come from the 30,000-row table of the Performance section, which has the same column shapes as Figure 19.3's table but its own counts (in it the value 7 occurs 2,316 times). On the uniform column `grp` (1,000 values, 30 rows each on average) a lookup is estimated at 30 rows; `grp = 5` returns 25. On the skewed column `sk` the value 7 is estimated at its exact 2,316; a value from the uniform tail at 36 (it returns 32). The "otherwise" line is the **uniformity assumption**: within what the statistics could not separate, every value is as common as every other.

**Ranges, `col < v` and friends.** Add the exact MCV counts below `v` and the histogram's share. Inside the bucket that contains `v` assume the rows are spread evenly and take the fraction of the bucket's width below `v`. *Figure 19.4 does one by hand.*

![A histogram of 1000 rows in 8 buckets of 125 rows; the condition x less than 50 covers three buckets and 6/16 of the fourth, for an estimate of 422 rows](figures/ch19-histogram-estimate.svg)

*Figure 19.4. `x < 50` over eight buckets of 125 rows: three whole buckets, and `(50 - 44) / (60 - 44)` of the bucket that spans 44 to 60. The estimate is 125 × 3.375 = 422.*

```
fraction_at_or_below(x):                      -- over the histogram's bounds b[0..k]
    if x < b[0]:  return 0
    if x >= b[k]: return 1
    i = the largest index with b[i] <= x
    t = (x - b[i]) / (b[i+1] - b[i])           -- 0.5 for text, which has no distance
    return (i + t) / k
```

The other comparisons follow. `col <= v` is the sum above. `col < v` is `col <= v` minus `col = v`; `col > v` is the non-NULL fraction minus `col <= v`; `col BETWEEN a AND b` is `fraction(<= b)` minus `fraction(< a)`. Two or more range conditions on the *same column* (`x > 5 AND x < 20`) are one range, estimated together: multiplying their separate selectivities would count the overlap twice. The error of a range estimate is about one bucket's share of the rows at most (1/64, under 1.6%, with 64 buckets), plus whatever is wrong with the even-spread assumption inside it.

**The rest.** A short table covers the conditions the book's SQL has:

| Condition | Selectivity |
|---|---|
| `col <> v` | non-NULL fraction − selectivity of `col = v` |
| `col IS NULL` / `IS NOT NULL` | `n / R` / `1 − n / R` |
| `col IN (v1, ..., vk)` | sum of the equality selectivities of the distinct values, at most the non-NULL fraction |
| `a OR b` | `s(a) + s(b) − s(a)·s(b)` |
| `NOT a` | `1 − s(a)` |
| anything else (`LIKE`, an expression over columns, a comparison of two columns of the table) | 1/3 |

The last row is a **default**: when the planner has nothing to count it guesses, and the guess has to be neither 0 (which would make any plan look free) nor 1. A third is the usual choice. It is wrong for most conditions and harmless for most plans, because it is wrong by a similar amount for every alternative.

**Conjunctions: the independence assumption.** The conjuncts of a `WHERE` are combined by multiplying: `s(a AND b) = s(a) · s(b)`. This is correct when the two conditions are **independent**, when knowing that a row satisfies one says nothing about the other. It is a modelling assumption, not a fact, and *Figure 19.5* shows what happens without it. A row of an address table with `city = 'Oslo'` almost always has `country = 'Norway'`; the product of the two selectivities is far below the truth, and a join that follows is planned for a handful of rows and receives thousands.

![Two scatter plots with a vertical and a horizontal band each keeping a tenth of the rows: independent columns put about 1% of the rows in both bands, correlated columns put 9%](figures/ch19-independence.svg)

*Figure 19.5. Why selectivities are multiplied, and when that is wrong. On the left the bands are independent: the product predicts 0.9% and 0.5% (2 of 400 points) are in both, close enough for so few points. On the right the second column follows the first: 9% are, and the product underestimates ninefold.*

Systems that care about this collect **multi-column statistics** (PostgreSQL's `CREATE STATISTICS`), sample the data at planning time (Oracle's dynamic sampling), or learn from executions. ByoDB keeps the assumption and lives with the error; Concept 8 lists what can be done about it.

### 4. Cardinality of joins

For `R JOIN S ON R.x = S.y` the number of result rows is `|R| · |S| · s`, where `s` is the selectivity of the equality over the cross product: the probability that a random pair agrees. If `x` takes `d_R` different values and `y` takes `d_S`, and every value of the *smaller* domain also occurs in the larger (the **containment assumption**, true of a foreign key and the key it references), then a row of `R` finds a partner with probability `1 / max(d_R, d_S)`:

```
selectivity(R.x = S.y) = (1 − nulls_x / |R|) · (1 − nulls_y / |S|) / max(d_x, d_y)
```

The factors in front remove the rows whose key is `NULL`, which never match (chapter 17). The distinct counts are taken *after* the tables' own conditions: a table cut to 40 rows cannot hold more than 40 different keys, so `d` is capped by the rows the table has left.

Take `fact` (6,000 rows, 10% with a `NULL` foreign key, otherwise 400 values) joined to `dim` (400 rows, key `id`). Then `s = 0.9 / 400`, and the join returns `6000 · 400 · 0.9 / 400 = 5,400` rows: every non-NULL fact row finds exactly one dimension row. Add `WHERE dim.g = 3`, which keeps 40 of the 400: `d_dim` is now at most 40, but the formula's `max` still sees `d_fact = 400`, and the estimate is `6000 · 40 · 0.9 / 400 = 540`, the filter's selectivity of one tenth applied to 5,400. That is the right answer, and no part of the formula knew about foreign keys.

A longer join applies the formula step by step: the rows after joining a set of tables are the product of the filtered table sizes and of the selectivities of every join condition among them. The result depends only on *which* tables are in the set, never on the order they were joined, which is what lets the search of Concept 6 reuse it.

Estimates multiply, and so do their errors. If each of five selectivities is wrong by a factor of 2 in the same direction, the result of the whole join is wrong by 32. That is why plans for large joins fail more often than plans for small ones, and why Concept 8 is about what to do about it.

### 5. The cost model

The unit is the **page read**, the quantity the harness counts. The model assumes a cold cache and a pool too small to help (the harness measures with `--pool-size 16`), so that every page access that a plan makes costs. This is pessimistic for a repeated access, and exact enough to rank plans. A production planner also distinguishes a **sequential** read from a **random** one (PostgreSQL charges 1.0 and 4.0 by default), adds a CPU cost per row, and models the cache. The book's model has none of these, and the plans it picks are still the right ones in every case the chapter measures.

The costs, for a table of `R` rows and `P` pages, a condition that keeps `m` rows:

| Operation | Cost in page reads |
|---|---|
| `SeqScan` | `P` |
| B+tree range scan of `m` entries | `h + max(0, ⌈m / ⌊c/2⌋⌉ − 1) + m`: a descent to the first leaf, the further leaves, one heap read per row |
| hash index equality of `m` rows | `2 + m` |

Here `c` is the leaf capacity of chapter 8 for the index's key (`⌊(page_size − 32) / (k + 16)⌋`, with `k` the key bytes plus 8) and the planner estimates the height without reading the index: `h = 1` if `R ≤ ⌊c/2⌋`, else `h = 1 + ⌈log_{⌊c/2⌋}(R / ⌊c/2⌋)⌉`. A key of 9 bytes (an `INTEGER`) gives `c = 123`; a 100,000-row table has `h = 3`, which is what the index of chapter 18's example measures.

**Access path.** For each table the planner lists the choices: a sequential scan, and every index that chapter 18's rules find usable (P.4.3 there). It costs each with the `m` the conditions *that index answers* keep, and takes the cheapest. An index scan has to be *strictly* cheaper than the scan to win, so a tie goes to the scan; and since an index scan costs at least `m` heap reads, **a condition that keeps as many rows as the table has pages can never choose an index**. *Figure 18.6 drew this crossing; the planner now computes where it is, per query.* On a table of 100 rows per page it is at about 1% of the rows.

For the join steps, write `M_o` for the pages the outer rows would fill (their count times an estimated width, rounded up), `A` for the cost of reading the inner table by its best access path (a scan or an index scan with its filter), `n_b` for the pages of the inner rows that would be built, and `B` for `--work-mem`:

| Join step | Cost, on top of the cost of the outer input |
|---|---|
| nested loop | `(outer rows) · A` |
| block nested loop | `⌈M_o / (B − 2)⌉ · A` |
| hash join | `A`, and `2 (n_b + M_o)` more if `n_b > B / 2` (the partitions are written and read back) |
| index nested loop | `(outer rows) · (cost of one probe)` |

These are chapter 17's formulas with the sizes filled in. A probe is a B+tree range of the `m_i` rows one key matches, `m_i = R / distinct`, and is `1` for a unique key: it costs `h + m_i`. The hash join's condition `n_b ≤ B/2` is chapter 17's "fits in memory", with margin.

Two results of the model matter later. First, an outer input that fits in one block makes the block nested loop cost exactly what a hash join does (`outer + inner`, read once): reading a small table into memory *is* the build of a hash table. The planner breaks such ties in favor of the hash join. Second, when both inputs are far larger than memory the Grace hash join's `3(M + N)` can lose to a block nested loop's `M + ⌈M/(B−2)⌉ N`, as long as `M/(B−2)` is small. The model finds this; a rule could not.

### 6. Joins: order, algorithm and build side

A join of `n` tables, with the left-deep shape of chapter 17, can be written in `n!` orders; each has `n − 1` steps with up to four algorithms each. Ten tables give 3.6 million orders before algorithms. No planner enumerates them one by one. The way out is the observation of Selinger's 1979 paper: **the best plan for a set of tables is built from the best plan for a smaller set.**

Define `best(S)` for a set `S` of tables as the cheapest left-deep plan that joins exactly those tables. A plan for `S` is a plan for `S − {t}` (the outer input) with `t` joined in last. The cost of the last step depends on the outer input only through its *row count*, its *width* and its cost, and the row count of a set does not depend on how it was built (Concept 4). So among all plans for `S − {t}` only the cheapest can be part of a best plan for `S`. The search is therefore a dynamic program over subsets:

```
for each table t:  best({t}) = cheapest access path of t
for size = 2 .. n:
    for each set S of that size:
        for each t in S:
            outer = best(S − {t})
            if t is linked to S − {t}  (or nothing outside S − {t} is):
                for each algorithm a that can join t to outer:
                    candidate = outer + step cost(a, t, rows(S − {t}))
                    keep the cheapest for S              -- ties: prefer hash, index, block, nested
return best(all tables)
```

*Figure 19.6 draws the lattice of sets for a three-table chain.*

![A lattice of table sets for a chain of items, orders and cust: single tables with their cost, pairs, and the full set reached from cust and orders with cost 68](figures/ch19-join-lattice.svg)

*Figure 19.6. Dynamic programming over subsets. Each set keeps its cheapest plan. The pair `{cust, items}` is never built: nothing links them, so joining them would be a cross product.*

Three details make it work.

**No cross products.** A table is added to a set only if some condition names both it and a table already in the set; otherwise the step would pair every outer row with every inner row, and an equality that arrives two steps later would not undo the damage. The exception is a query whose tables really are not all connected: when no remaining table is linked, one is added anyway. The check is on the *graph* of conditions: tables are nodes, a condition naming several tables is an edge.

**The algorithm is chosen with the order.** The cost of a step is minimized over the algorithms. This is where the **build side** is chosen: in a left-deep tree the second input of a hash join is a base table, so "which input is built" is "which table comes later". The search tries the small table last when that helps, because the large one as build side may not fit in memory and pays the spill term. When the planner reorders the tables, `SELECT *` still lists the columns in the order the `FROM` clause names them; only the plan changes.

**The search has a size, and a cap.** The program visits `2^n` sets and tries up to `n` last tables for each: for `n = 8` about two thousand steps, microseconds of work; for `n = 16` about a million; for `n = 25` hundreds of millions, more than the query takes. So the search is capped. ByoDB searches exhaustively up to **8 tables** (PostgreSQL searches exhaustively below `geqo_threshold`, 12 items, and reorders explicit `JOIN`s only within `join_collapse_limit`, 8) and above that uses a **greedy** order: start with the table that has the fewest rows after its own conditions, then repeatedly add the linked table that gives the smallest intermediate result. Greedy is `O(n²)` and finds a plan of unknown quality; it exists so that a generated query of fifty joins is planned in milliseconds. PostgreSQL goes further for large queries with a genetic search (`geqo`, from 12 tables).

*Figure 19.7 shows what the search finds for a join of three tables written in the order that is worst for chapter 18.*

![Two plans for the same three-table join: chapter 18's two hash joins that read and spill two big tables, 2,253 page reads; chapter 19's index scan of the one customer followed by two index probes, 43 page reads](figures/ch19-plan-comparison.svg)

*Figure 19.7. The same query planned by rules and by cost. The cost-based plan starts from the table the `WHERE` cuts to one row and probes indexes from there.*

**Interesting orders.** Selinger's paper also keeps, for each set, the best plan *per useful sort order*, because a dearer plan whose rows come out sorted can save a sort later. ByoDB's index scans are not used for ordering, so it keeps one plan per set.

### 7. Estimates with `EXPLAIN`

With statistics for every table of a statement, `EXPLAIN` ends each operator's line with `rows=<n>`: the number of rows the operator is expected to return. The plan of Figure 19.7 reads:

```
Project(c.name, o.id, i.qty) rows=20
  IndexNestedLoopJoin(items.items_oid) [i.oid = o.id] rows=20
    IndexNestedLoopJoin(orders.orders_cid) [o.cid = c.id] rows=10
      IndexScan(cust.cust_name) [c.name = 'cust0042'] rows=1
```

An estimate is meant to be compared with the truth. Run the statement and compare the row count it returns with the `rows=` of the root; to find where they diverge, run each subtree as a `SELECT count(*)` of its own. The *ratio* is the thing to look at. Within a factor of 2, plans rarely change; a factor of 10 or more at one operator usually means a wrong plan above it. Relational engines publish this comparison as `EXPLAIN ANALYZE`; ByoDB leaves it to you and the counters.

A small rule on scans: the estimate of a `SeqScan` is the row count the statistics stored, not the number of rows the table has now. The plan is a prediction made from the last `ANALYZE`, and the next section is about what that costs.

### 8. When estimates go wrong

The estimator is a stack of assumptions, each with a way to fail.

- **Independence** (Concept 3). Correlated columns make conjunctions look more selective than they are; the plan over-trusts the filter.
- **Uniformity inside a bucket or among the rare values.** A range narrower than a bucket or an equality on a value the lists do not hold gets an average. The error is bounded by the bucket's weight, and is a few percent for a 64-bucket histogram.
- **Containment of join keys.** If a foreign key column holds values the other table does not, or the two domains barely overlap, `1 / max(d_x, d_y)` is wrong in the large.
- **Defaults.** `LIKE`, expressions and column comparisons get a third. A table of 6,000 rows is estimated at 2,000 and may return 5.
- **Staleness.** Statistics describe the table as of the last `ANALYZE`. A table that grows tenfold, or has its values rewritten, is still planned as it was.

Staleness is easy to produce and to measure. Take 6,000 rows with a nearly unique column `grp` and analyze. The range `grp BETWEEN 100 AND 139` is a 40-row lookup, and the planner uses the index. Now update half the rows into those 40 values: the range returns 3,000 rows, but the statistics, which nothing refreshed, still say about 40. The plan stays an index scan, which now sweeps the heap once for every key (entries come in key order, so each of the 40 keys visits the table's 57 pages again) and reads about 1,900 pages where a scan of the table would read 57. After `ANALYZE` the estimate becomes about 3,000 and the plan becomes a sequential scan. A cost-based planner turns bad statistics into bad plans, which is the price of not having rules.

What real systems do about it, from cheap to costly: re-analyze automatically when a fraction of the rows has changed; use **safety margins** (prefer plans whose cost grows slowly when the estimate is wrong, such as a hash join over a nested loop); sample the data at planning time; **re-optimize** a running plan when an operator's actual rows differ from its estimate (an adaptive plan); and let people override the planner with hints. ByoDB offers the first by hand.

## Performance

**What a plan is worth.** The effect of this chapter is measured in page reads, as chapter 18's was. Four measured cases, all with `--pool-size 16`, counting after `.pool clear`:

| Statement | Plan by rules (chapter 18) | Plan by cost | Why |
|---|---|---|---|
| `SELECT id FROM t WHERE grp >= 0 AND grp < 30`, 30,000 rows, 299 pages | 899 reads (index scan) | 299 reads (scan) | 929 rows match; the index costs a heap read each |
| the same on the heavy value `sk = 7` (2,316 rows) | 329 reads (index scan) | 299 reads (scan) | the estimate is exact because the value is a most common value |
| `items JOIN orders JOIN cust`, one customer, 1,500 + 750 + 75 pages | 2,253 reads and 2,061 temp pages written | 43 reads | the plan starts from one row and probes indexes (Figure 19.7) |
| the range `grp BETWEEN 100 AND 139` on 6,000 rows (57 pages) after 3,000 rows are moved into those 40 values | about 1,900 reads (statistics stale: still the index) | 57 reads, after `ANALYZE` | the estimate was 40 rows and is now 3,000 |

The first row is a factor of 3 and the third is 50. A planner cannot make a bad plan cheaper than the best one, but it can avoid the plan that reads the big tables.

**How good are the estimates?** On the 30,000-row table above, with the statistics of Concept 2:

| Condition | Estimate | Actual |
|---|---|---|
| `id = 5` | 1 | 1 |
| `grp = 5` | 30 | 25 |
| `grp >= 0 AND grp < 30` | 908 | 929 |
| `sk = 7` (a most common value) | 2,316 | 2,316 |
| `sk = 1200` (the uniform tail) | 36 | 32 |
| `sk BETWEEN 1000 AND 1100` | 3,646 | 3,625 |
| `v < 500` | 1,471 | 1,474 |
| `grp = 5 AND v < 5000` (independent columns) | 15 | 11 |
| `grp IN (1, 2, 3)` | 90 | 89 |
| `grp = 3 OR grp = 4` | 60 | 69 |

Every line is within 40%, and a planner that assumed all values of `sk` equally common would have estimated `sk = 7` at 59 rows, a factor of 40 low.

**The cost of the statistics.** `ANALYZE` reads the table once: 302 page reads for a table of 299 pages, and a fraction of a second even in a slow interpreted language. The store is small (a few kilobytes of boundary values per column) and is read once per process and cached, so planning adds no page read to a statement. The planning itself is `O(q)` work for `q` conjuncts and indexes per table, and `O(2^n · n)` for the join search, all in memory.

**What real systems do.**

- **PostgreSQL** keeps per column (in `pg_statistic`) the null fraction, the average width, the number of distinct values, a list of up to `default_statistics_target` (100) most common values with frequencies, and an equi-depth histogram of up to as many buckets for the rest, from a sample of `300 × target` rows. It estimates a range by the same sum of MCV and histogram shares as above, and multi-column dependencies with `CREATE STATISTICS`. Its planner is the Selinger search (exhaustive below `geqo_threshold` = 12 items; explicit `JOIN`s are reordered within `join_collapse_limit` = 8), with a genetic search for large joins, and costs in units of one sequential page read (`seq_page_cost` 1.0, `random_page_cost` 4.0, plus CPU terms per row and per operator). `autovacuum` re-analyzes a table when 10% of its rows plus a threshold have changed.
- **SQLite** keeps much less: `ANALYZE` stores, per index, the average number of rows for each prefix of its columns (`sqlite_stat1`), optionally samples of keys (`sqlite_stat4`), and the planner (the NGQP) uses them to rank loop orders and indexes.
- **MySQL/InnoDB** estimates a range by *dives* into the index itself (it counts the entries between two keys), which is accurate and costs reads at planning time, and has had histograms since 8.0 for columns without an index; its cost constants are stored in tables you can edit.
- **Oracle** has frequency and hybrid histograms, and samples the data at planning time when statistics are missing or a condition is complicated.
- **SQL Server** keeps a histogram of up to 200 steps per statistic and a *density* (the reciprocal of the distinct count) for column prefixes, its form of multi-column statistic.

All of them make the same choices you have just made: a summary of bounded size, a handful of formulas, independence by default, a dynamic program over join orders, and a cap.

## Project

This section is normative: the harness tests exactly what is written here.

### P.1 What to build

1. **`ANALYZE`** and **`ANALYZE <table>`**: P.2.
2. **A statistics store** in the catalog, and the meta-command **`.stats table <t>`** that prints it: P.2.
3. **An estimator** and the `rows=<n>` annotation of `EXPLAIN`: P.3.
4. **A cost model** and the choice of the access path by cost: P.4.
5. **A join-order search**, with the choice of each step's algorithm: P.5 and P.6.

There is no new flag and no new `.stats` key (the `.stats table` form is a new *argument*). Everything in chapters 1 to 18 keeps working. A table that has never been analyzed, a statement that touches one, and `.set opt off` are planned by chapter 18's rules exactly (P.3.1). The answer of a statement never depends on its plan (chapter 18, P.7).

### P.2 `ANALYZE` and `.stats table`

1. **Statement.** `ANALYZE` and `ANALYZE <table>` answer a bare `OK`. `ANALYZE` alone analyzes every table (none is not an error). An unknown table is `ERR name`. The parser already refuses `ANALYZE t, u` and `ANALYZE t u` with `ERR syntax` (chapter 13). Analyzing changes no row, no index and no other table's statistics.
2. **What it reads and stores.** `ANALYZE t` reads every row of `t` once and stores, replacing what was there: `rows` (exact); `pages`, the number of pages a cold sequential scan of the table reads (the `disk_reads` of a scan that no index can serve; the harness accepts a value within 4 of the measured one); and for every column `distinct`, `nulls`, `min` and `max`, all exact (`min` and `max` are over the non-`NULL` values and absent when there are none). It stores whatever else your estimator needs (most common values, histograms; the harness never reads them).
3. **Cost.** `ANALYZE t` reads at most `pages + 8` and at least `pages − 1` pages (`disk_reads`, after `.pool clear` and `.stats reset`, catalog warm), so it may not sample; it writes only the pages of the statistics store, and spills nothing (`temp_pages_written` 0).
4. **Persistence and staleness.** Statistics survive a graceful restart. `INSERT`, `UPDATE`, `DELETE` and index changes never change them. `DROP TABLE` removes them; a table created afterwards under the same name starts without any. The store is yours to lay out; one more catalog heap (appendix C.10) is the natural choice.
5. **`.stats table <t>`.** One `key=value` row line per key, then `OK`, in this order:
   - `analyzed=false` alone, if `<t>` has no statistics;
   - otherwise `analyzed=true`, `rows=<n>`, `pages=<n>`, and then, for each column in the table's column order, four lines `<column>.distinct=<n>`, `<column>.nulls=<n>`, `<column>.min=<v>`, `<column>.max=<v>`. A value is formatted as in a result row (REAL in shortest round-trip form, BOOLEAN `true`/`false`, TEXT escaped); `\N` stands for "none".
   An unknown table is `ERR name`; no argument, or more than one, is `ERR syntax`. With the catalog and the store warm the command reads and writes no page. `.stats` and `.stats reset` are unchanged; any other argument of `.stats` is still `ERR syntax` (chapter 3).

### P.3 Estimates and `EXPLAIN`

1. **When statistics are used.** A statement is **planned by cost** if `.set opt` is `on` and every table it names (every range variable of a `SELECT`; the table of an `UPDATE` or `DELETE`) has statistics. Any other statement is planned by chapter 18's rules, with no change, and its `EXPLAIN` has no `rows=`.
2. **The annotation.** When a `SELECT` is planned by cost, every line of its `EXPLAIN` ends with a space and `rows=<n>`, after any other annotation: `<n>` is a non-negative integer, the estimate rounded to the nearest whole number and never below 1, except that an operator above an `Empty` source returns 0 (an aggregate without `GROUP BY` returns 1) and `Empty` itself is `rows=0`. The harness reads the annotation of the operators it recognizes (P.3.3) and ignores the rest of the line.
3. **What the harness requires.** For a scan or a `Filter` over one table, and for a join, the estimate must be within a factor of 2 of the real number of rows (both counted as at least 1) for: equality, range, `BETWEEN`, `<>`, `IN`, `IS [NOT] NULL`, `OR`, `NOT` and conjunctions of them on independent columns, on uniform columns and on skewed ones (a few values holding 3% to 16% of the rows each, over a uniform tail); for an equality join and a three-table chain, with and without conditions on either side and `NULL` keys; and for the root of a statement that groups (`GROUP BY` or `DISTINCT` over one column: its distinct count), aggregates without `GROUP BY` (1), and has a `LIMIT` (at most the limit). A condition that keeps fewer than 20 rows is only required to have the annotation. A condition that no statistic describes (an expression over a column, `LIKE`, a comparison of two columns) must get a default guess between 2% and 90% of the table's rows: neither 0 nor everything.
4. **A scan's estimate.** The estimate of a `SeqScan` is exactly the `rows` the statistics store, not the number of rows the table has now (P.2.4). After a second `ANALYZE` it changes.
5. **No page is read.** `EXPLAIN` reads and writes no page (with the catalog and the statistics warm), and prints the same lines every time (chapter 18, P.2.2).

### P.4 Access paths by cost

1. **The choice.** For each table of a statement planned by cost, the plan reads it by the cheapest of: a `SeqScan`, and every index usable by chapter 18's P.4.3 for the table's conjuncts, each costed with the rows its *answered* conjuncts keep (P.4.5 there). The costs are those of Concept 5: `P` for the scan; `h + max(0, ⌈m / ⌊c/2⌋⌉ − 1) + m` for a B+tree range; `2 + m` for a hash index. An index scan must be **strictly** cheaper than the scan to be chosen; among indexes, ties go to chapter 18's order. Everything else in P.4 of chapter 18 holds (what the scan answers, what stays in the `Filter`).
2. **What the harness requires.** Following from the model: a condition that keeps at least as many rows as the table has pages is read by a `SeqScan`; an equality on a unique key of a table of at least 20 pages is read by an `IndexScan`; a table of one page is read by a `SeqScan`. On a 20,000-row table with indexes the harness checks a range over 3% of the rows, a value holding 16% of the rows and `v >= 0` (all scans) against a key lookup, a rare value and a narrow range (all index scans). Without statistics each of these is an `IndexScan`, as in chapter 18.
3. **Updates and deletes.** The `WHERE` of `UPDATE` and `DELETE` is planned the same way when the table has statistics.

### P.5 The order of the tables

1. **A permutation.** A statement planned by cost may join its tables in any order. The answer is the same (chapter 17's multiset); the columns of `SELECT *` and of every select list stay in the order the statement names them; `EXPLAIN` lists the tables in the order the plan joins them (the first scan is the first table of the chain), the plan still being left-deep (chapter 18, P.2.5).
2. **No cross products.** Let two range variables be **linked** if some conjunct (of `ON` or `WHERE`) names columns of both. If the tables of the statement are connected by links, each table after the first in the chosen order must be linked to some table before it. If they are not connected, a table with no link to the tables before it is added only when no remaining table has one.
3. **Search.** Up to 8 range variables the planner minimizes the estimated cost (Concept 6). Above 8 it may use any strategy that respects P.5.2 and the answer: the harness joins ten tables of a chain.
4. **What the harness requires.** In a star join (a large table with an index on each foreign key, three small tables, written fact table first), a table whose condition keeps one row is the first table of the plan, there is no cross product, and every step is a `HashJoin` or an `IndexNestedLoopJoin` (each has an equality key, P.6.2), and the query reads at least 10 times fewer pages than the same query before `ANALYZE`. In a chain `items JOIN orders JOIN cust` written in that order with one customer chosen, the order is `cust`, `orders`, `items`, both steps are `IndexNestedLoopJoin`, and the reads obey P.7. For a hash join of a large table and a small one, in whichever order they are written, the second input (the build side) has fewer estimated rows than the first. The harness does not look at the order of tables whose costs are equal.

### P.6 The algorithm of each step

1. **Forced.** `.set join nested|block|index|hash` behaves as in chapter 18 (P.6.2), including its fallbacks; the order of the tables is still chosen by cost.
2. **`.set join auto`, planned by cost.** Each step's algorithm is the cheapest by Concept 5's costs among those that can be used there (`HashJoin` and `IndexNestedLoopJoin` need an equality key; the index join needs an index that qualifies, chapter 17 P.5.3); ties go to the hash join, then the index join, then the block nested loop, then the nested loop. This replaces chapter 18's rule P.6.3 for such statements. Chapter 17's promise for `auto` (never more than the block nested loop's bound with the same `--work-mem`, chapter 17 P.7) holds for the harness's data, whose estimates are good.
3. **What the harness requires.** Of three joins over two tables with an index on the inner join column: one outer row found by a unique key gives `IndexNestedLoopJoin`; two whole tables joined on an equality, `HashJoin`; a condition with no equality, `BlockNestedLoopJoin`. `.set join auto` returns to the choice by cost.

### P.7 Costs

Measured after `.pool clear` and `.stats reset`, with the catalog, the statistics and every index warm. `P` is the number of pages of the table; `h`, `m`, `c`, `M`, `N`, `B` are as in chapters 17 and 18.

| Statement | `disk_reads` |
|---|---|
| `ANALYZE t` | `pages − 1` to `pages + 8` |
| `.stats table`, `EXPLAIN`, `.set` | 0 |
| a `SELECT` over one table whose condition keeps at least `P` rows, after `ANALYZE` | at most `P + 10` |
| a `SELECT` through an index chosen by cost | at most `h + 1 + ⌈m / ⌊c/2⌋⌉ + m` (chapter 18, P.8) |
| the chain `items JOIN orders JOIN cust`, one customer (P.5.4) | at most `(h_c + 2) + (h_o + 2) + m_o + m_o (h_i + 2) + m_i`, and at least 10 times fewer than before `ANALYZE` |
| the star join (P.5.4) | at least 10 times fewer than before `ANALYZE` |
| a hash join of a table of about 100 pages and one of 2 pages (P.5.4) | `M + N + 8`; `temp_pages_written` 0 |
| a join with `.set join auto` of two equal tables, under `--work-mem 3` and the default | at most the block nested loop's `M + ⌈M / (B − 2)⌉ N` (the larger of the two orders) plus 8 |
| `EXPLAIN` of a join of ten tables | answers within the command timeout |

No upper bound is promised for a plan chosen from statistics that are out of date. The harness reproduces Concept 8's example (6,000 rows, then 3,000 of them moved into a 40-value range under an index): it checks that the stale plan is still the `IndexScan`, which sweeps the heap once per key and so reads at least 15 times the table's pages with `--pool-size 16`, and that after `ANALYZE` the plan is a `SeqScan` reading at most `P + 10` pages.

### P.8 Example session

Lines starting with `#` are annotations. The tables are those of chapter 18's example.

```
> CREATE TABLE dept (id INTEGER PRIMARY KEY, name TEXT)
OK
> CREATE TABLE emp (id INTEGER PRIMARY KEY, name TEXT, dept INTEGER, sal REAL)
OK
> CREATE INDEX emp_dept ON emp (dept)
OK
> INSERT INTO dept VALUES (1, 'eng'), (2, 'ops'), (3, 'hr')
OK 3
> INSERT INTO emp VALUES (1, 'ann', 1, 120.0), (2, 'bob', 1, 90.5), (3, 'cy', 2, 70.0), (4, 'di', NULL, 60.0), (5, 'ed', 3, 1.0)
OK 5
# no statistics yet
> .stats table emp
| analyzed=false
OK
# chapter 18's plan: a lookup by key is an index scan, with no estimate
> EXPLAIN SELECT name FROM emp WHERE id = 3
| Project(name)
|   IndexScan(emp.emp_pk) [id = 3]
OK
> ANALYZE emp
OK
> .stats table emp
| analyzed=true
| rows=5
| pages=1
| id.distinct=5
| id.nulls=0
| id.min=1
| id.max=5
| name.distinct=5
| name.nulls=0
| name.min=ann
| name.max=ed
| dept.distinct=3
| dept.nulls=1
| dept.min=1
| dept.max=3
| sal.distinct=5
| sal.nulls=0
| sal.min=1.0
| sal.max=120.0
OK
# the table is one page: a scan costs 1 read, a lookup by key at least 2, so the scan wins
> EXPLAIN SELECT name FROM emp WHERE id = 3
| Project(name) rows=1
|   Filter(id = 3) rows=1
|     SeqScan(emp) rows=5
OK
# dept has no statistics: this join is planned by chapter 18's rules, with no estimates
> EXPLAIN SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80
| Project(e.name, d.name)
|   HashJoin(e.dept = d.id)
|     Filter(e.sal > 80)
|       SeqScan(emp)
|     SeqScan(dept)
OK
> ANALYZE
OK
> EXPLAIN SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80
| Project(e.name, d.name) rows=2
|   HashJoin(e.dept = d.id) rows=2
|     Filter(e.sal > 80) rows=2
|       SeqScan(emp) rows=5
|     SeqScan(dept) rows=3
OK
# statistics are as old as the last ANALYZE: two more rows, and the estimate does not move
> INSERT INTO emp VALUES (6, 'fay', 3, 55.0), (7, 'gus', 3, 56.0)
OK 2
> EXPLAIN SELECT name FROM emp
| Project(name) rows=5
|   SeqScan(emp) rows=5
OK
> ANALYZE emp
OK
> EXPLAIN SELECT name FROM emp
| Project(name) rows=7
|   SeqScan(emp) rows=7
OK
# the optimizer off: chapter 15's plan, and no estimate
> .set opt off
OK
> EXPLAIN SELECT name FROM emp
| Project(name)
|   SeqScan(emp)
OK
> ANALYZE nosuch
ERR name: no such table: nosuch
> .stats table nosuch
ERR name: no such table: nosuch
```

The `rows=` values here are one correct set of numbers; the harness only compares them with the real counts, within a factor of 2.

### P.9 What you must keep working

Everything chapters 1 to 18 specify. In particular a table you have not analyzed behaves exactly as in chapter 18, and `.set opt off` still gives chapter 15's plans. Run `python3 harness/run.py --cmd "<your launch command>" --through 19` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 19
```

Use `--through 19` to include chapters 1 to 18. The tests are in `harness/chapters/ch19/`: two `.dbt` scripts and five Python files with 20 tests. The randomized tests are seeded (`--seed N` replays a run); their expected answers come from `dbtest/joinmodel.py`, the brute-force model of chapter 17, which knows nothing about statistics or plans, and the estimate tests compare `rows=` with counts the harness takes itself (`SELECT count(*)`). `dbtest/statsmodel.py` reads `.stats table` and the annotations. This chapter changed no earlier test: a database that has not reached chapter 19 answers `ANALYZE` with `ERR syntax`, which chapters 14 and 15 tolerate.

| Test | What it checks |
|---|---|
| `analyze` | The replies of `ANALYZE` and `.stats table`: unknown table, bad arguments, no table, empty tables; drop and re-create. |
| `answers` | Twelve join, aggregate and `ORDER BY` queries over three small tables return the same rows before and after `ANALYZE`, under every `.set join` setting and with the optimizer off; `SELECT *` keeps its column order. |
| `test_stats` (3) | Exact `rows`, `distinct`, `nulls`, `min`, `max` of 1,200 random rows of every type, and of an empty table; `pages` against a cold scan; `ANALYZE` reads the table once and writes no row; persistence across a restart; statistics stay stale under DML, are replaced by a second `ANALYZE`, and are dropped with the table. |
| `test_estimates` (5) | 35 conditions on uniform data and 29 on skewed data, each estimate within 2× of the count; join, group, `DISTINCT` and `LIMIT` estimates; the scan's estimate is the stored row count (stale until `ANALYZE`); which statements carry `rows=` and which do not; `EXPLAIN` reads nothing. |
| `test_plans` (7) | Access paths on a 20,000-row table before and after `ANALYZE`; a one-page table; the chain with one customer (order, algorithms, reads against the probe bound and the naive plan); the star join; the build side; the algorithm by cost and under `.set join`; ten tables. |
| `test_costs` (2) | Stale statistics read 15 times more than fresh ones, and re-analyzing fixes the plan; `auto` stays within the block nested loop's bound under two `--work-mem` values. |
| `test_model` (3) | 40 random join queries after `ANALYZE` under every `.set join` setting, 20 more after the data has changed under stale statistics; 40 random `UPDATE` and `DELETE` statements on an analyzed, indexed table; every `EXPLAIN` parses and carries `rows=`. |

If a test fails:

- **`--verbose` and `.stats table`.** Reproduce the failing statement with `EXPLAIN` in front and print the statistics of its tables. A bad estimate nearly always has a visible cause: a column whose `distinct` is wrong, a value that should have been in the most common list, a range that ignores the `NULL`s.
- **A plan that is not the expected one.** Compute the costs by hand with Concept 5. In the failing statement's message the harness names the condition. Check the ties: a scan beats an index at equal cost, a hash join beats a block nested loop.
- **A cost bound.** Run the statement after `.pool clear` and `.stats reset`, then `.stats`. A join that reads a big table twice has the tables in the wrong order or a wrong estimate for the first one.
- **A wrong answer after `ANALYZE` only.** The order of the tables changed: the columns of `SELECT *` and of the select list must follow the statement, and every expression must be bound against the *plan's* order of columns.
- **`--seed N`** replays a random run; `--keep-data` keeps the data directory.

## Going further

These are optional and untested.

- **Sampling.** Read every k-th page, or a random sample of rows, and extrapolate `rows` and `distinct`. Compare the error of a sampled distinct count with the exact one on a skewed column, and think about why distinct counts are the hard statistic.
- **Multi-column statistics.** Keep the number of distinct *pairs* of two columns, and use `1 / distinct(a, b)` for `a = x AND b = y`. Measure the correlated case of Figure 19.5 before and after.
- **Interesting orders.** Keep, for each set of tables, the cheapest plan *and* the cheapest plan that returns its rows sorted on a useful key; let an index scan satisfy `ORDER BY` and a sort-merge join (chapter 17's concept) use it.
- **Bushy plans.** Search trees whose right input is itself a join, as in a join of two pre-joined pairs. Count the plans for 6 tables and see why the executor, which this book builds left-deep, never needs them.
- **Startup and total cost.** A `LIMIT 10` over a join does not need the whole join: give each plan a cost to the first row and a cost to the last, and choose by the one the query needs.
- **Cache effects.** Add the pool size to the model: the upper levels of an index are cached, and a probe that repeats a key costs less. Check against the counters.
- **Automatic `ANALYZE`.** Count the rows changed since the last one and re-analyze at 10%; what does that do to the stale-statistics test?
- **`EXPLAIN ANALYZE`.** Run the plan and print the *actual* rows of every operator next to the estimate; it is the fastest way to find which estimate is wrong.
- **Reading.** Selinger et al., *Access Path Selection in a Relational Database Management System* (1979), the source of the dynamic program, the cost model and the independence assumption; Ioannidis, *The History of Histograms* (VLDB 2003); Leis et al., *How Good Are Query Optimizers, Really?* (VLDB 2015), which measures the errors of the estimates in real systems and shows that cardinality estimation, not the cost model or the search, is where plans go wrong; PostgreSQL's documentation, "Planner Statistics" and "How the Planner Uses Statistics", and `src/backend/optimizer/path/costsize.c`; the SQLite documentation on `ANALYZE` and *The Next-Generation Query Planner*.
