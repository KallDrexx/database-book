# Chapter 18. Logical Planning and Rule-Based Optimization

## Where we are

![The ByoDB architecture with the planner and optimizer layer highlighted](figures/ch18-architecture.svg)

*Figure 18.1. The ByoDB architecture. The planner is the layer under construction: it sits between the bound tree of Part IV and the executor of chapters 15 to 17.*

Until now the planner was a formality. Chapter 15 turned every `SELECT` into a scan, a filter and a projection; chapter 16 added the operators that sort and group; chapter 17 added four ways to join and a switch, `.set join`, because nothing yet knew which to pick. Apart from the index join you could force with `.set join index`, every plan read every table from first page to last. A statement that wants one row out of 100,000 reads 1,000 pages to find it, and the indexes of chapters 8 to 11, which cost a write on every `INSERT`, have saved almost nothing.

This chapter makes the database use what it has. It builds a **planner**: code that turns the bound tree into a plan, rewrites it into a cheaper one that returns the same rows, and chooses an access path for each table. It also builds `EXPLAIN`, which prints the plan instead of running it. The planner is **rule-based**: it applies rules that are good ideas almost always, without counting rows. Chapter 19 will count; this chapter shows exactly where counting is needed.

## Goals

By the end of this chapter you will be able to:

- describe a query as a **logical plan** (what is computed) and a **physical plan** (which algorithm computes each part), and say why the two are kept apart;
- split a condition into **conjuncts**, **push** each one down to the lowest operator that has all the columns it names, and say why that is sound for inner joins and what it saves;
- **fold** constant expressions, drop conditions that are always true, and recognize a condition that is never true and replace the whole read by an empty plan;
- decide whether a condition is **sargable** (a *search argument*: one an index can answer), turn it into a range of index keys, and choose among several indexes by a fixed rule;
- print a plan with `EXPLAIN`, read one, and use `EXPLAIN` together with `.stats` to see how a rewrite changed the page reads;
- say what a rule-based planner cannot know, with the case where an index scan loses to a sequential scan, and what chapter 19 adds.

## Concepts

### 1. Logical and physical plans

A `SELECT` says what rows to return, not how to find them. The planner's job is the how, and it does it in two steps.

A **logical plan** is a tree of relational operators that says *what* is computed, with no algorithm chosen. Its leaves are tables. Its inner nodes are the operators of relational algebra: **selection** σ (keep the rows for which a condition is true), **projection** π (compute the select list), **join** ⋈ (combine two inputs under a condition), and the operators chapter 16 added: grouping, sorting, `LIMIT`. The plan of

```
SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80 AND d.name <> 'hr'
```

is the tree π(e.name) over σ(e.sal > 80 ∧ d.name ≠ 'hr') over emp ⋈ dept. It is a statement of meaning. It says nothing about indexes, hashing or the order of reads.

A **physical plan** is the same tree with every operator replaced by one that can run: a table becomes `SeqScan` or `IndexScan`, a join becomes one of the four of chapter 17, a σ becomes `Filter`. A physical plan is what the executor of chapter 15 runs and what `EXPLAIN` prints. Many physical plans implement one logical plan, and they differ in cost by orders of magnitude.

*Figure 18.2 shows the path from a statement to running operators. The rewrite and the index choice are the steps this chapter adds; `.set opt off` bypasses them.*

![The life of a SELECT: text, bound tree, logical plan, rewritten plan, physical plan, operators; EXPLAIN prints the physical plan](figures/ch18-pipeline.svg)

*Figure 18.2. A statement's path to execution. Everything left of the physical plan is planning; `EXPLAIN` prints the physical plan and stops.*

Why not go straight from the bound tree to operators, as chapters 15 to 17 did? Because the interesting decisions need the whole query in view. "This condition mentions only `dept`" cannot be decided while building a scan, and "this table has an index that answers the condition" cannot be decided while building a join. Keeping a plan as data, a tree you can inspect and rewrite, lets each decision be a small function over it. A plan that can be printed can also be checked without running it; the tests of this chapter read `EXPLAIN`.

### 2. Equivalences

A **rewrite rule** replaces a plan with another that returns the same rows. The justification is an *equivalence* of relational algebra. The ones this chapter uses are few and simple. Write σ_p for "keep the rows where `p` is true".

- **Splitting.** σ_{p ∧ q}(R) = σ_p(σ_q(R)). A condition that is an `AND` of two parts is two conditions applied one after the other. The parts are the **conjuncts**; a plan can treat each separately.
- **Commuting.** σ_p(σ_q(R)) = σ_q(σ_p(R)). The order of conditions does not change which rows survive, only how much work each does.
- **Pushing a selection through a join.** If `p` mentions only columns of `R`, then σ_p(R ⋈ S) = σ_p(R) ⋈ S. Filter before joining and the answer is the same.
- **A product with a filter is a join.** σ_p(R × S) = R ⋈_p S. This is what chapter 17 did for `FROM a, b WHERE a.x = b.y`.
- **Constants.** A subexpression with no columns has the same value for every row, so it can be evaluated once.

The pushing rule needs one remark, because SQL has three truth values. A row is kept only if the condition is *true*; false and unknown reject it. Rejection is final. A pair of rows rejected by `p` stays rejected whatever other conditions say, so testing `p` early on one table rejects exactly the pairs that testing it late on the pair would. That is why the rule is sound for inner joins. It would not be for outer joins, where a row without a partner survives, which is one more reason the book's SQL leaves them out.

Projection has a pushing rule too: columns nothing above needs can be dropped early. ByoDB does not build it (Concept 9).

### 3. Conjuncts and pushdown

Take a condition and split it at its top-level `AND`s. Each piece is a conjunct, and the `ON` conditions of an inner join and the `WHERE` condition are one pool of conjuncts: for inner joins it does not matter where a condition was written. The rule is then simple.

> **Pushdown.** A conjunct belongs at the lowest operator that has every column it names.

Three cases cover everything.

- A conjunct that names columns of **one table** belongs on that table. It becomes a `Filter` directly above the table's scan, below every join. If the table has an index that answers it, the scan itself uses it (Concept 5) and the `Filter` keeps whatever the index does not.
- A conjunct that names columns of **several tables** belongs to the join step that brings in the last of them, because that is the first operator whose rows hold all its columns. If it is `x = y` over plain columns of the new table and an earlier one, it is that step's key (chapter 17, P.3.3); otherwise it is a residual condition tested on each pair.
- A conjunct that names **no column** (`1 = 1`, `2 < 3`) is a constant (Concept 4).

```
place(conjunct c, tables of the FROM list in order):
    T = the set of tables whose columns c names
    if T is empty:      treat c as a constant                       -- Concept 4
    else if |T| = 1:    add c to the filter of that table
    else:               add c to the join step of the last table in T
```

*Figure 18.3 shows the effect on a two-table plan: the optimizer off keeps one `Filter` above the join; the optimizer on has one `Filter` per table, below it.*

![Two plans for one query: one Filter above the hash join, and a Filter above each scan below the join](figures/ch18-pushdown.svg)

*Figure 18.3. Pushdown. With the optimizer off (left) both conditions run on the joined rows. With it on (right) each runs on one table's rows, so the join sees fewer rows.*

What does pushdown save? Not page reads, in general: a table is scanned whether or not its rows are kept. It saves what happens to the rows after they leave the scan. A hash join builds its table from the inner side; filter that side first and the table is smaller, and a build side that would have spilled (chapter 17: `3(M + N)` page I/Os) may fit in memory. A join of a thousand outer rows by a hundred inner rows, each side filtered to a tenth, examines a thousand pairs instead of a hundred thousand. And when the pushed condition is one an index can answer, pushdown saves reads too, because the filtered table is not scanned at all. That is Concept 5, and where the large savings are.

The planner pushes conditions down but does not reorder the joins: the `FROM` list is the order of the left-deep chain. Reordering is chapter 19's job, because the right order depends on how many rows each table yields.

### 4. Constant folding and the empty plan

A subexpression made of literals and operators has one value, and the planner can compute it once instead of once per row. `x = 2 + 3 * 4` becomes `x = 14`. The two reasons to do it are small savings (no arithmetic per row) and one big one: a comparison of a column with a literal is something an index can answer, and `2 + 3 * 4` is not a literal until it has been folded. Without folding, `WHERE id = 2 + 2` is a full scan and `WHERE id = 4` reads four pages.

*Figure 18.4 shows four conditions and what folding makes of them.*

![Conditions before and after folding: an arithmetic constant folds, a true conjunct vanishes, a false conjunct empties the plan, a failing expression is left alone](figures/ch18-folding.svg)

*Figure 18.4. Folding. The last row is the rule's limit: an expression that fails is not folded.*

The rules are mechanical.

- **Evaluate** a subtree with no column and no aggregate, using the same arithmetic, comparison and three-valued logic as the executor, and replace it by the literal result. `NULL` is a result: `NULL = NULL` folds to `NULL`.
- **Do not fold what fails.** `1 / 0` and `9223372036854775807 + 1` raise errors when evaluated (chapter 15). The error belongs to the moment a row is read: on an empty table `SELECT * FROM t WHERE x = 1 / 0` succeeds and returns nothing. Folding it at planning time would turn a harmless statement into a failing one. The expression is left as it is.
- **Simplify booleans.** `c AND true` is `c`, `true AND c` is `c`, and `c AND false` and `false AND c` are `false`. `c OR false` is `c`, and `c OR true` is `true`.

Then the planner looks at the conjuncts. A conjunct that folded to `true` is **dropped**: it filters nothing. A conjunct that folded to `false` or to `NULL` is **never true**: no row can satisfy it, so no row can satisfy the whole condition, and the planner replaces everything that reads rows by an **`Empty`** source, an operator with no children that returns no rows and reads no page. The plan above it is unchanged, so `SELECT count(*) FROM t WHERE 1 = 2` is still an aggregate, and still returns one row with a 0 in it (chapter 16, empty groups). Nobody writes `WHERE 1 = 2` by hand, but programs that generate SQL do: `WHERE 1 = 1 AND ...` is a common way to start a condition, and a `false` can come from a value the generating program substituted.

A word on **errors**. The optimizer changes which rows an expression is evaluated for: an index skips rows a filter would have tested, a pushed-down conjunct runs on rows an earlier condition would have rejected, an `AND false` evaluates nothing. Each can remove a run-time error or add one. SQL promises no evaluation order, and ByoDB promises only what it can keep: the *answer* of a statement that succeeds never depends on the plan, and an expression that fails is never evaluated at planning time, so folding never reports an error and never replaces a failing expression by a value (a simplification such as `c AND false` may still discard it). Conjuncts of one table that share a `Filter` are still tested in the order written, which keeps chapter 15's guard `den <> 0 AND 10 / den > 1` working. `.set opt off` restores chapter 15's exact error behaviour.

### 5. Access paths: sargable conditions and index ranges

Now the central case. An index on `id` can find `id = 54321` in a few page reads. Can it find `id + 1 = 54322`? Not without knowing what function it is looking at: an index sorts values of `id`, not of `id + 1`, and the only way to answer is to compute `id + 1` for every row. A condition an index can answer is called **sargable** (*search-argument-able*, a term from the 1979 System R paper). Everything else needs a scan.

**Which conditions are search conditions.** ByoDB recognizes a short list. A conjunct is a **search condition** on a column if it has one of these forms, with a **literal** (after folding) on the other side:

```
col = lit        col < lit        col <= lit        col > lit        col >= lit
lit = col        lit < col        ...                                  (operands swapped: flip the operator)
col BETWEEN lit AND lit
```

Everything else is not: `col <> lit` (every key but one is not a range), `OR`, `IN`, `NOT`, `LIKE`, `IS NULL`, an expression over the column (`id + 1`, `-id`), a comparison of two columns, a column with no index. Several could be made sargable with more machinery (Going further); the short list earns its keep.

**The literal must fit the column.** An index on an `INTEGER` column holds 64-bit integers ordered as integers. A condition `id = 3.5` compares a REAL with an INTEGER by widening the integer (chapter 15), and an INTEGER index is not ordered by that widening for values beyond 2⁵³, so the planner does not use it. The rule is: INTEGER against INTEGER, REAL against REAL, TEXT against TEXT, BOOLEAN against BOOLEAN, and one more, an INTEGER literal against a REAL column, because the comparison widens the literal, which gives a key the REAL index can search. A `NULL` literal fits nothing: `x = NULL` is never true, but the planner leaves that to the filter.

**From a condition to a key range.** Chapter 2 built the key encoding so that bytewise comparison matches value order, and chapter 10 stored index entries as the encoded column values followed by the RID. A condition on the first column of an index therefore selects a contiguous run of entries, bounded by two byte strings:

- `col = v`: every key that starts with the encoding of `v`.
- `col >= v`: from the encoding of `v` to the end of the non-NULL keys; `col > v` skips the keys that start with the encoding of `v`.
- `col <= v`, `col < v`: from the first non-NULL key to the encoding of `v` (inclusive or exclusive).
- `col BETWEEN a AND b`: from `a` to `b`, both inclusive.

The planner then asks the B+tree of chapter 9 for the range: one descent, then the sibling-linked leaves. Note the phrase "non-NULL". The encoding of `NULL` sorts before every value (chapter 2), so `x < 5` as a raw range from the start of the index would include the `NULL` keys, and `NULL < 5` is not true. Every range must start at the first non-NULL key unless it has an explicit lower bound.

**Composite indexes and the leftmost-prefix rule.** An index on `(a, b)` sorts by `a` and, within equal `a`, by `b` (chapter 10). A condition can use it in this pattern and no other: **equalities on the leading columns, then optionally one range on the next column.** `a = 5` is a prefix: the range of all keys starting with the encoding of 5. `a = 5 AND b > 1` is an equality followed by a range on the next column: still one contiguous run, from `(5, >1)` to the end of the keys starting with 5. `b > 1` alone is not: the entries with `b > 1` are scattered through the whole index, one run per value of `a`. *Figure 18.5 shows these three selections on a small index.*

![Three selections on the leaf level of an index on (a, b): a = 5 is one run, a = 5 AND b > 1 is one shorter run, b > 1 alone is scattered](figures/ch18-key-ranges.svg)

*Figure 18.5. A search condition is one contiguous run of index entries. The third selection is not a run, so that condition has no index plan.*

A **hash index** (chapter 11) hashes the whole key, so it can answer only an equality on **every** column of the index, never a range and never a prefix.

**Choosing among indexes.** A table may have several indexes that could answer something. The planner needs a rule and the rule must be deterministic, because the tests (and you, reading `EXPLAIN`) need to predict it. ByoDB's rule prefers, in order:

1. a **unique** index (the primary key included) with every column equated, because it returns at most one row;
2. the index with **more equated leading columns**;
3. an index with a **range** after its equated columns over one with none;
4. a **hash** index over a B+tree;
5. the index with the **smaller name**.

The first rule matters most; the others mostly keep the choice stable. Notice what is missing: any measure of how many rows the index will return. A rule-based planner has none, and Concept 6 shows what that costs.

```
choose_access(table, conjuncts):
    best = none
    for each index X of the table:
        eq = longest list of leading columns of X, each equated by a search condition
        if X is a hash index and eq is not all of its columns:   skip
        range = if X is a B+tree and eq is shorter than X:
                    the lower and upper bounds that search conditions put on the next column
        if eq is empty and range is empty:                       skip
        rank = (unique and eq is all of X, |eq|, has range, is hash, name)   -- compared as P.4.4 says
        keep X if its rank is best so far
    return best: the index, the key range, and the conjuncts it answers exactly
```

**What stays in the filter.** The scan answers exactly the conjuncts that supplied its equalities and its bounds. Every other conjunct of the table (a condition on another column, a second lower bound, `<>`) stays in one `Filter` directly above the scan, because the index does not apply it. The plan of `WHERE id = 3 AND sal > 4` is an `IndexScan` on the primary key under a `Filter` on `sal`. A row costs the heap read either way; the index decided *which* rows to read, and the filter decides which of those to keep.

A plan is chosen for the statement at hand from the indexes that exist at that moment: create an index and the next statement uses it. There is no plan cache in this book, so nothing to invalidate.

### 6. What an index scan costs, and when it loses

An index scan of `m` entries costs a descent to the first leaf (`h` reads for a tree of height `h`), the leaves that hold the `m` entries (`⌈m / ⌊c/2⌋⌉` at worst, with `c` the leaf capacity of chapter 8), and, for each entry, a heap read to fetch the row by its RID. The heap reads are the expensive part: consecutive entries of a secondary index point at rows scattered through the table, so each is, in the worst case, a different page. Chapter 10 gave the bound, and the planner's scans keep it:

```
reads  ≤  h + 1 + ⌈ m / ⌊c/2⌋ ⌉ + m
```

A full scan costs `P`, the number of pages of the table, however few rows match. The two lines cross at about `m = P`: an index scan wins while it fetches fewer rows than the table has *pages*, which for a table with 100 rows per page is when the condition keeps under about 1% of the rows. *Figure 18.6 draws the crossing.*

![Page reads against matching rows: a flat line for the sequential scan, a rising line for the index scan, crossing near m = P](figures/ch18-cost-crossover.svg)

*Figure 18.6. The index scan is cheaper for few matches and dearer for many. The crossing is at about as many matches as the table has pages.*

Here is the weakness of a rule-based planner. Equality on a unique key always wins, because `m ≤ 1`. For a non-unique column or a range, nobody has counted `m`. The rule "use the index if the condition is sargable" is right for `id = 54321`, right for `id BETWEEN 40000 AND 40099`, and wrong for `grp >= 0`, which matches every row and, with a small pool, costs about a read per row. Measured on a 30,000-row table of 292 pages with `--pool-size 16`: a scan reads 292 pages, and `WHERE grp >= 0 AND grp < 30` (3% of the rows) reads 909 through the index, three times more. ByoDB's planner takes the index in both cases, because it cannot tell them apart. The fix is not a better rule; it is the statistics, histograms and cost model of chapter 19, which estimate `m` before choosing. Systems that cannot count fall back on rules of thumb; an old and often-quoted one for MySQL is "scan instead if the range covers more than about 30% of the table".

Two cheaper variants exist. A **bitmap heap scan** (PostgreSQL) reads the index, sorts the RIDs, and reads the heap pages in order, so each page is read once: the heap part falls from `m` to at most `min(m, P)` and the crossing moves to a much higher selectivity. An **index-only scan** skips the heap when the index holds every column the query needs (chapter 10's covering index). ByoDB builds neither; Going further has both.

**The order of the rows.** A sequential scan returns rows in heap order; an index scan returns them in index order. Without `ORDER BY`, ByoDB promises (as chapter 15 did) only that a statement returns its rows in the same order every time while the table does not change, and that `LIMIT` and `OFFSET` slice that order. The order is now a property of the plan (P.7). An index scan in key order could also *replace* a sort for `ORDER BY id`; ByoDB's planner does not do this (chapter 27's ordered cursors do), because it chooses an access path by `WHERE` alone.

### 7. A rule for joins

Chapter 17 left `.set join auto` as "your choice". With the pieces of this chapter there is a simple rule that is often far cheaper than either scan-based join:

- If the **outer input is at most one row** and the inner table has an index that qualifies (chapter 17, P.5.3), use an **index nested loop**: one probe.
- Else if the step has a **key conjunct**, use a **hash join**.
- Else use a **block nested loop**.

"At most one row" is a property the planner can know without counting: the outer input is one row if it is a unique index with every column equated (`WHERE e.id = 3`), or a chain of steps that each probe a unique index on one outer row. The first branch matters in practice, because it is the shape of "look up one thing and everything that hangs off it": a customer by key and their orders, an employee and their department. It turns two scans into two index descents. It is not free of risk: if the one outer row has thousands of partners through a non-unique index, each costs a heap read, and a hash join that reads the inner table once could be cheaper. Only a count, chapter 19's, can tell. The second branch is chapter 17's hash join; the third is the fallback for conditions with no equality.

What this rule does *not* decide is the order of the tables or which side of a hash join is the build side. Both depend on sizes. They are chapter 19's.

### 8. EXPLAIN

`EXPLAIN` prints the physical plan of a `SELECT` without running it. Each operator is one line, indented two spaces below its parent:

```
Project(e.name, d.name)
  HashJoin(e.dept = d.id)
    Filter(e.sal > 50)
      IndexScan(emp.emp_pk) [e.id >= 100]
    Filter(d.name <> 'hr')
      SeqScan(dept)
```

*Figure 18.7 annotates the plan of a two-table query.*

![An EXPLAIN output with callouts: the Project root, the join with outer input first, the index scan chosen by the range, the filters above the scans](figures/ch18-explain-reading.svg)

*Figure 18.7. Reading a plan. A join prints its outer input first and its inner input second; a `Filter` sits directly above the scan it filters.*

Read a plan from the bottom up: leaves produce rows, each parent consumes its children's rows, and the root's rows are the answer. Three questions find most problems. *How is each table read?* `SeqScan` of a big table with a selective `WHERE` means an index is missing or the condition is not sargable. *In what order are the tables joined, and how?* The first child of a join is the outer input. *Where does each condition run?* A `Filter` far above where it could be is a missed pushdown. Run `EXPLAIN`, then the statement between `.stats reset` and `.stats`, and check that the page reads match the plan.

### 9. What a rule-based planner leaves out

The rules above have the best ratio of effect to effort. Three things are deliberately left out.

- **Projection pushdown** would drop the columns nothing above needs, so rows held by sorts, hash tables and blocks are narrower: a build side that carries a 200-byte row to use 8 of its bytes. It reduces memory and spill volume, not page reads. It is not built because chapters 16 and 17 state their budgets for whole rows.
- **Join reordering**, **build-side selection**, and the choice between an index scan and a sequential scan by selectivity need row counts: chapter 19.
- **More sargable forms** (`IN`, `LIKE 'ab%'`, `OR` of equalities, `IS NULL`) and **transitive predicates** (`a.x = b.y AND a.x = 5` implies `b.y = 5`) are small extensions; Going further lists them.

## Performance

**What a rewrite is worth.** The effect of this chapter is measured in page reads, and it is large. On a table of 100,000 rows of about 60 bytes (about 100 rows per 4 KiB page, so close to 1,000 pages), with a primary key index of height 3:

| Statement | Plan of chapters 15 to 17 | Plan of this chapter |
|---|---|---|
| `SELECT * FROM big WHERE id = 54321` | scan: about 1,000 reads | `h + 1` = 4 reads |
| `WHERE id + 0 = 54321` | scan: about 1,000 reads | the same: not a search condition |
| `WHERE id BETWEEN 40000 AND 40099` | about 1,000 reads | 7 reads (one descent, two leaves, a few heap pages) |
| `WHERE grp = 17` (non-unique, 100 rows) | about 1,000 reads | 104 reads |
| `WHERE 1 = 2` | 1,000 reads | 0 reads |

The first row is a ratio of 250. The second shows how little it takes to lose it: `id + 0 = 54321` and `id = 54321` return the same row and differ by a factor of 250, because only one is a search argument. This is **sargability**, and it is the single most useful thing to know about writing SQL for any database: keep the indexed column bare on one side of the comparison. The fourth shows the heap-read term: a non-unique index returns `m` row pointers and each is a read, so the cost is about the number of matches. The last shows folding's biggest effect, a plan that reads nothing.

**Planning cost.** The planner does constant work per conjunct and per index (a few comparisons and one range of key bytes): microseconds, invisible beside one page read, and independent of the table's size. Chapter 19's join-order search, a dynamic program over subsets of tables, is the first planning step that can outlast the query; that is why it is capped.

**Pushdown and memory.** The harness's hash-join test builds a 3,000-row inner table of about 48 pages with `--work-mem 8`: the build side is far over twice the budget and the join spills. A condition on the inner table that keeps 5% of its rows, pushed below the join, leaves a build side of about 3 pages, under half the budget, and the join writes no temp page. Both plans read each table once; the difference is temp I/O.

**What real systems do.**

- **PostgreSQL** rewrites views, then plans with a cost-based search (`src/backend/optimizer/`). It folds constants, pushes quals down to scans, derives transitive equalities (equivalence classes), and chooses among sequential, index, **bitmap heap** and **index-only** scans by cost, from `ANALYZE` statistics. Its documentation says the evaluation order of `WHERE` is not defined.
- **SQLite** has no separate logical plan: its planner (`where.c`) picks a loop nest and an index per loop, using `sqlite_stat1` if `ANALYZE` has run and fixed rules if not, a hybrid of this chapter and the next.
- **MySQL/InnoDB** runs rule-based transformations before a cost-based choice. The primary key *is* the table (a clustered index), so a primary-key range needs no heap fetch.
- **Oracle** was long rule-based (the "RBO"), with a fixed ranking of access paths ("single row by rowid", "single row by unique key", ..., "full table scan" last), and retired it for the reason of Concept 6: rules cannot see data.
- **Hints.** Planners are sometimes wrong, so most systems let the user override them (`USE INDEX`, `/*+ ... */`). ByoDB's `.set opt` and `.set join` are a crude version.

## Project

This section is normative: the harness tests exactly what is written here.

### P.1 What to build

1. **`EXPLAIN`** over one `SELECT`: P.2.
2. **A rewrite pass** over the conditions of `SELECT`, `UPDATE` and `DELETE`: folding and empty plans (P.3), pushdown (P.5).
3. **Index scans and empty sources**, and the choice of access path by the rules of P.4, for the one table of an `UPDATE` or `DELETE` as well as for the tables of a `SELECT`.
4. **A rule for `.set join auto`** (P.6.3).
5. **The meta-command** `.set opt on|off` (P.6.1).

There is no new flag and no new `.stats` key. Everything in chapters 1 to 17 keeps working. A statement's answer does not depend on any of this (P.7): the rewrites change which pages are read and how rows are held, never which rows come back.

### P.2 EXPLAIN

1. **Statement.** `EXPLAIN SELECT ...` takes exactly one `SELECT` (the parser of chapter 13 already refuses anything else with `ERR syntax`). The reply is one row line per operator of the plan the `SELECT` would run now (under the current `.set opt`, `.set join` and `.set agg`), in tree order from the root, then the status line `OK` with no count. A lexical, syntax, name or type error is exactly the error the `SELECT` itself would give (`ERR syntax`, `ERR name`, `ERR type`), with no rows. `.bind` of an `EXPLAIN` statement is a bare `OK`, as in chapter 14.
2. **Nothing runs.** `EXPLAIN` reads and writes no table or index page (the catalog and the index registry are cached, as for any statement), changes no row, evaluates no expression of the statement (so `EXPLAIN SELECT 1 / 0 FROM t` succeeds) and does not need the table to have any rows. With the catalog warm, every counter of `.stats` is unchanged by it. The same `EXPLAIN` on an unchanged database prints the same lines.
3. **Line format.** A row line is one column: the plan line `<indent><Name>(<detail>)`, optionally followed by a space and annotations (chapter 19 adds `rows=<n>`). The indent is two spaces per level of depth, none for the root. The text obeys the row encoding of chapter 1: a `|` or `\` inside it is escaped. `<Name>` is an operator name of Appendix D, letters only. The **detail** is free text on one line, except:
   - `SeqScan(<table>)` and `IndexScan(<table>.<index>)` name the table and the index exactly (the table's own name, not an alias);
   - `IndexNestedLoopJoin(<table>.<index>)` names the inner table and the index it probes.
   The harness ignores all other detail and every annotation.
4. **Operators above the source.** The operators of chapters 15 and 16 appear in this order from the root, each exactly when the statement has the feature, with one child each: `Limit` (`LIMIT`), `Sort` (`ORDER BY`, no `LIMIT`) or `TopN` (`ORDER BY` with `LIMIT`), `HashDistinct` (`DISTINCT`), `Project` (always), `Filter` for `HAVING`, `HashAggregate` or `SortAggregate` (the one `.set agg` selects; `auto` is either) for a statement with `GROUP BY` or an aggregate. An implementation may keep more operators internally (for instance a projection that feeds an aggregate) and print only these.
5. **The source.** Below those operators is the plan that reads and joins the tables. For a `FROM` of *n* range variables it has one scan line per range variable (`SeqScan` or `IndexScan`), except that the inner table of an `IndexNestedLoopJoin` has none, and *n − 1* join lines, **left-deep** in `FROM` order (a statement planned by cost, chapter 19, may join the tables in another order): a join's first child is its outer input (the join below it, or the first table's scan), and its second child is the inner table's scan, under its `Filter` if it has one; an `IndexNestedLoopJoin` has only its outer child. A `Filter` of the source has exactly one child, the scan it filters (P.4.5); nothing lies between them. When P.3.3 applies, the whole source is one line `Empty()` with no children.

### P.3 Conditions and constants

1. **Conjuncts.** The `WHERE` condition and each `ON` condition are split at their top-level `AND`s. For planning, all the conjuncts of a statement form one pool: where a conjunct of an inner join was written (`ON` or `WHERE`) does not matter.
2. **Folding.** In every conjunct, a subexpression with no column and no aggregate is replaced by its value (a literal), computed exactly as the executor computes it, with these exceptions: an expression whose evaluation fails (`ERR type`: division by zero, overflow of INTEGER or REAL) is left as it is. Further, `c AND true` and `true AND c` become `c`, `c AND false` and `false AND c` become `false`, `c OR false` and `false OR c` become `c`, `c OR true` and `true OR c` become `true`. A negative number is a literal. Conditions of `HAVING`, select lists and `SET` clauses are not folded.
3. **Always true, never true.** After folding, a conjunct that is `true` is dropped. If a conjunct is `false` or `NULL`, the source is **Empty**: the plan has the single source line `Empty()`, and running it returns no rows, reads no page and (for `UPDATE` and `DELETE`) changes nothing. The operators above it are as usual: an aggregate over `Empty` returns its empty-group row (chapter 16).
4. **Errors.** A statement that succeeds returns the same answer with the optimizer on and off. Conjuncts that share one `Filter` (the leftover conjuncts of one table, P.4.5) are tested left to right in the order written, with `AND` skipping as chapter 15 says, so a guard such as `den <> 0 AND 10 / den > 1` on one table keeps working. Beyond that, which rows an expression is evaluated for is **not** specified when the optimizer is on, and a guard that spans tables is not preserved: a statement may succeed with it on that fails with it off, and an expression pushed below a join may be evaluated for rows that the unoptimized plan would have rejected first. An expression that fails is never evaluated at planning time (item 2), so folding never reports an error and never replaces a failing expression by a value; a simplification such as `c AND false` may still discard it. `WHERE x = 1 / 0` fails whenever a row is evaluated. The harness's tests use no expression whose failure depends on this, except where the failure is certain either way (for example, a condition that every row of a non-empty table must evaluate).

### P.4 Access paths

1. **Search conditions.** A conjunct (after folding and pushdown, so over one table) is a **search condition on column `c`** if it is one of `c = L`, `c < L`, `c <= L`, `c > L`, `c >= L`, `L = c`, `L < c`, `L <= c`, `L > c`, `L >= c`, or `c BETWEEN L1 AND L2` (not `NOT BETWEEN`), where `c` is a plain column reference (qualified or not) of the table and `L`, `L1`, `L2` are literals that **fit** `c` (item 2). The comparison `L < c` means `c > L`, and so on.
2. **Fit.** A literal fits a column of the same type, and an INTEGER literal fits a REAL column (it is widened). Nothing else fits: not a REAL literal against an INTEGER column (`id = 3` fits; `id = 3.0` and `id < 3.5` do not), not `NULL`, not a literal of another type.
3. **Usable indexes.** An index of the table is **usable** if the search conditions give it a nonempty key range of one of these shapes: (a) an equality search condition on each of its first *j* columns (*j ≥ 1*), and, if it is a B+tree index with more than *j* columns, optionally a lower bound, an upper bound or both on column *j + 1*; (b) for a B+tree index with *j = 0*, bounds on its first column. A **hash index** is usable only with an equality on **every** column. The key range contains exactly the entries whose columns satisfy those conditions; an entry with a `NULL` in any column mentioned never satisfies a comparison. If a column has several conjuncts of one kind (two equalities, two lower bounds), the index uses one and the others stay in the filter (item 5); which one is yours to choose.
4. **Choosing.** If the table has usable indexes, the planner reads it through the one that is best by the following order, each rule applied only to the indexes tied under the one before: (1) a unique index (a primary key counts) with every column equated; (2) more equated leading columns; (3) a range on the next column over none; (4) a hash index over a B+tree index; (5) the smaller index name (bytewise). If the table has none, it is read by a `SeqScan`. The planner never reads a table through an index that no search condition makes usable.
5. **What the scan answers.** The conjuncts that supplied the equalities and the bounds of the chosen key range are answered by the scan and are not repeated. Every other conjunct of the table is kept, in the order written, in one `Filter` that is the parent of the scan. A `BETWEEN` is answered only if both its bounds are used. A table read by a `SeqScan` keeps all its conjuncts in one `Filter`, and a table with no conjuncts has none.
6. **IndexScan.** The scan returns exactly the rows of the table that satisfy the conjuncts it answers, each once, fetched from the heap by RID. The order of its rows is yours (P.7). It reads leaves as it needs them, so a `LIMIT` above it stops it early.
7. **When planned.** The plan of a statement uses the indexes that exist when the statement starts. A `CREATE INDEX` or `DROP INDEX` affects the next statement.
8. **`UPDATE` and `DELETE`.** The `WHERE` of an `UPDATE` or a `DELETE` is planned like the `WHERE` of a `SELECT` of the table's rows, including P.3 and this section; the statement then proceeds as chapter 15 says (all matching rows are found first, so each row is processed once, the checks run on the final state, and a failing statement changes nothing).

### P.5 Conditions in joins

With the optimizer on, each conjunct of the pool goes to one place, and the order of the joins is the order of the `FROM` list:

1. A conjunct that names columns of one range variable becomes part of the access path (P.4) or of the `Filter` of that range variable's scan, below every join. A conjunct that names no column and was not folded (for example `1 / 0 = 1`) goes with the first range variable.
2. A conjunct that names columns of several range variables belongs to the join step of the last of them. It is a key conjunct if it is `x = y` over plain columns, one of the new table and one of an earlier one (chapter 17, P.3.3); otherwise it is a residual condition of that step. **No `Filter` is an ancestor of a join** (except the `HAVING` filter of P.2.4).
3. The inner input of a nested loop, a block nested loop or a hash join is the inner table's access path with its filter (P.4), so a condition on the inner table can use an index and shrinks the build side of a hash join. An `IndexNestedLoopJoin` has no inner scan: the conditions on the inner table are tested on each row it fetches by probing.
4. With the optimizer off (P.6.1) the conditions are placed as chapter 17 says: `ON` conditions at their step, `WHERE` conjuncts of the form `column = column` between two range variables at the step of the later one, every other `WHERE` conjunct in one `Filter` above the last join (or, for one table, above its scan). Every scan is a `SeqScan`.

### P.6 Settings and the choice of join

1. **`.set opt on|off`.** `.set opt on` and `.set opt off` answer `OK`. `off` disables everything in P.3, P.4 and P.5 and in P.6.3: no folding, no `Empty`, no `IndexScan`, no pushdown, no index nested loop chosen by `auto`. The plans are those of chapters 15 to 17. `on` is the default, in a new process; the setting lasts until the process exits. Any other form (`.set opt`, `.set opt maybe`, `.set opt ON`, `.set opt on off`) answers `ERR syntax` and changes nothing. `.set agg` and `.set join` are unchanged and independent.
2. **`.set join` and `.set agg` in the plan.** `EXPLAIN` shows the algorithm they select. `.set join nested`, `block` and `hash` give `NestedLoopJoin`, `BlockNestedLoopJoin` and `HashJoin` for every step (hash with no key conjunct gives `BlockNestedLoopJoin`); `.set join index` gives `IndexNestedLoopJoin` for a step with a qualifying index (chapter 17, P.5.3) and `BlockNestedLoopJoin` otherwise; `.set agg hash` and `.set agg sort` give `HashAggregate` and `SortAggregate`. An `auto` setting is `auto` again after `.set join auto`.
3. **The `auto` rule.** With `.set join auto` and the optimizer on, a join step is planned as follows (for a statement whose tables all have statistics, chapter 19 replaces this rule by a choice by cost). (a) If the **outer input is at most one row** and an index qualifies (chapter 17, P.5.3), `IndexNestedLoopJoin`. (b) Otherwise, if the step has a key conjunct, `HashJoin`. (c) Otherwise `BlockNestedLoopJoin`. The outer input is **at most one row** if it is an `IndexScan` of a unique index (primary key included) with every column equated, or a join step that is an `IndexNestedLoopJoin` over such an input and probes a unique index with every column equated, or a join of two such inputs. With the optimizer off, `auto` is: `HashJoin` with a key conjunct, otherwise `BlockNestedLoopJoin`. With the optimizer off, `auto` keeps chapter 17's P.7 bound for a block nested loop; with it on, a step chosen by (a) costs what P.8 says, and (b) and (c) keep chapter 17's bounds.

### P.7 Order of rows

1. The rows of a statement without `ORDER BY` come in the order of its plan. A plan whose tables are read by `SeqScan` returns them in scan order (chapter 15, P.6.2). When a table is read through an index the order is yours to choose, and no test assumes it is the order of the keys.
2. For every statement, while the table is unchanged: the same statement returns the same order every time, and `LIMIT n OFFSET m` returns the slice `[m, m + n)` of the same statement without them.
3. `ORDER BY` is stable (chapter 16): rows equal on every key keep the order the same statement would return without its `ORDER BY`. The access path does not depend on `ORDER BY`, `LIMIT` or the select list.

### P.8 Costs

Measured after `.pool clear` and `.stats reset`, with the catalog warm and every index opened (the harness runs one search on each index after each start). `P` is the number of pages of the table (the `disk_reads` of a scan that no index can serve), `h` the height of an index (`height=` of `.index stats`; `h_max` the largest height among the table's indexes, `h_o` and `h_i` the heights of the outer and the inner index of a join), `m` the rows returned (`m_i` the inner matches of a probe), `k` the key bytes plus 8 as in chapter 10, `c = ⌊(page_size − 32) / (k + 16)⌋`, `W = work-mem × page_size`. `M`, `N`, `B` and `n_b` are chapter 17's: the pages of the outer and the inner table, `work-mem`, and the payload pages of the build side.

| Statement | `disk_reads` | `disk_writes` |
|---|---|---|
| `EXPLAIN` of any statement, `.set opt` | 0 | 0 |
| a source that is `Empty`, or `UPDATE` or `DELETE` whose `WHERE` is never true | 0 | 0 |
| `SELECT` with equality on every column of a unique index, 100,000-row table | at most `h + 2`, under 1% of `P` | 0 |
| `SELECT` through a B+tree index, `m` rows | at most `h + 1 + ⌈m / ⌊c/2⌋⌉ + m` | 0 |
| the same with `LIMIT k` and no other operator that must see every row | at most `h + ⌈k / ⌊c/2⌋⌉ + k + 2` | 0 |
| `SELECT` through a hash index, unique key | at most 3 (an absent key: 2) | 0 |
| a condition that is not a search condition, or `.set opt off` | at most `P`, and at least `P / 2` when the whole table is read | 0 |
| `UPDATE` or `DELETE` of one row found by primary key | at most `(h + 2) + 2 (h_max + 2) + 4`, under 5% of `P` | no bound |
| hash join (`.set join hash`) whose inner condition leaves a build side of at most `W / 2` | at most `M + N`; `temp_pages_written` is 0 | 0 |
| the same query with `.set opt off` and a build side over `2W` | at most `M + N`; `temp_pages_written` at least `n_b − 2B` (chapter 17) | 0 |
| `.set join auto`, outer input one row found by primary key, probe of a primary key or a secondary index | at most `(h_o + 2) + (h_i + 2)`; for `m_i` matches `(h_o + 2) + h_i + 1 + ⌈m_i / ⌊c/2⌋⌉ + m_i` | 0 |

The bounds leave room for one descent that finds the first leaf, one more leaf, one heap page per row, and a few pages of other use. No bound is promised for an unselective range through an index: it is allowed to cost what the second row says, a heap read per entry.

### P.9 Interaction with earlier chapters

- **Chapter 14.** `.bind` is unchanged, and accepts `EXPLAIN SELECT ...` as a bare `OK`.
- **Chapters 15 and 16.** Statements keep their answers. Chapter 15's rule that a `WHERE` does not reorder rows holds for a `SeqScan` and is replaced for an index scan by P.7. Chapter 15's error rules hold with `.set opt off` (P.3.4). Chapter 16's ties in scan order refer to the statement's own order (P.7.3).
- **Chapter 17.** `.set join` and every cost of its P.7 are unchanged when the statement has no search condition on the tables it joins (so a harness that measures `M` and `N` by scanning uses a condition that is not one, such as `id + 0 < 0`).
- **Meta-commands.** `.scan`, `.lookup` and the rest are unchanged.

### P.10 Example session

Lines starting with `#` are annotations.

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
# an equality on the primary key: an index scan, and no filter is left
> EXPLAIN SELECT name FROM emp WHERE id = 3
| Project(name)
|   IndexScan(emp.emp_pk) [id = 3]
OK
# the column inside an expression: not a search condition
> EXPLAIN SELECT name FROM emp WHERE id + 1 = 4
| Project(name)
|   Filter((id + 1) = 4)
|     SeqScan(emp)
OK
# 1 + 2 folds to 3; the other conjunct is not sargable on any index, so it stays above the scan
> EXPLAIN SELECT name FROM emp WHERE id = 1 + 2 AND sal > 50
| Project(name)
|   Filter(sal > 50)
|     IndexScan(emp.emp_pk) [id = 3]
OK
# two indexes could serve; more equated columns win, and the rest of the condition stays in a Filter
> EXPLAIN SELECT name FROM emp WHERE dept = 1 AND id > 1
| Project(name)
|   Filter(id > 1)
|     IndexScan(emp.emp_dept) [dept = 1]
OK
# never true: nothing is read
> EXPLAIN SELECT name FROM emp WHERE 1 = 2
| Project(name)
|   Empty()
OK
# single-table conditions are pushed below the join
> EXPLAIN SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80 AND d.name <> 'hr'
| Project(e.name, d.name)
|   HashJoin(e.dept = d.id)
|     Filter(e.sal > 80)
|       SeqScan(emp)
|     Filter(d.name <> 'hr')
|       SeqScan(dept)
OK
# one outer row found by key: probe the inner table's primary key instead of hashing it
> EXPLAIN SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.id = 2
| Project(e.name, d.name)
|   IndexNestedLoopJoin(dept.dept_pk) [e.dept = d.id]
|     IndexScan(emp.emp_pk) [e.id = 2]
OK
> .set join hash
OK
> EXPLAIN SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.id = 2
| Project(e.name, d.name)
|   HashJoin(e.dept = d.id)
|     IndexScan(emp.emp_pk) [e.id = 2]
|     SeqScan(dept)
OK
> .set join auto
OK
# the optimizer off: chapter 15's plan
> .set opt off
OK
> EXPLAIN SELECT name FROM emp WHERE id = 3
| Project(name)
|   Filter(id = 3)
|     SeqScan(emp)
OK
> SELECT name FROM emp WHERE id = 3
| cy
OK 1 rows
> .set opt maybe
ERR syntax: usage: .set agg ... | .set join ... | .set opt on|off
> EXPLAIN INSERT INTO emp VALUES (9, 'x', 1, 1.0)
ERR syntax: unexpected keyword INSERT, expected SELECT at 1:9
```

The detail text and annotations are only an example: they are not compared.

### P.11 What you must keep working

Everything chapters 1 to 17 specify. Run `python3 harness/run.py --cmd "<your launch command>" --through 18` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 18
```

Use `--through 18` to include chapters 1 to 17. The tests are in `harness/chapters/ch18/`: six `.dbt` scripts and three Python files with 23 tests. The randomized tests are seeded (`--seed N` replays a run); their expected answers come from `dbtest/joinmodel.py`, the brute-force model of chapter 17 (a nested loop over the cross product, which knows nothing about indexes or plans), and the `EXPLAIN` tests read plans through `dbtest/planmodel.py`. This chapter changed two earlier tests: chapter 15's error tests run with `.set opt off` (P.3.4), and chapter 17's cost tests measure table sizes with a condition that is not a search condition (P.9). A database that has not reached chapter 18 answers the `.set opt` those tests send with `ERR syntax`, which they ignore.

| Test | What it checks |
|---|---|
| `setopt` | The forms of `.set opt`; a refused `.set` changes nothing; `.set join` and `.set agg` unaffected. |
| `explain_errors` | `EXPLAIN` of an unknown table or column, a type error, a non-`SELECT`, nothing at all; nothing ran. |
| `search` | 73 queries over a table with a primary key and secondary, composite, REAL, TEXT, BOOLEAN and hash indexes (equality, ranges, `BETWEEN`, flipped operands, NULLs, widening, `OR`, `IN`, `LIKE`, `ORDER BY` with `LIMIT`), each with the optimizer on and off. |
| `folding` | 35 constant conditions, aggregates and `LIMIT`, 4 expressions that must still fail, and `UPDATE` and `DELETE` with constant conditions, on and off. |
| `dml` | `UPDATE` and `DELETE` through equality and range search conditions; an update that moves rows forward in the range it scans is applied once; failures change nothing. |
| `joins` | 17 join queries (conditions on either side, in `ON`, constants, three tables, a self-join) under every `.set join` and with the optimizer off. |
| `test_explain` (13) | The reply's format; that nothing runs; which index each of about 80 conditions selects, which literals fit, the ranking of indexes, what stays in a `Filter`; folding and `Empty`; filters below joins; each join algorithm and the `auto` rule; the operators above the source; the optimizer off. |
| `test_model` (5) | Random conditions, `UPDATE`, `DELETE` and `INSERT` statements, and join queries against the model, on and off, with every index checked against a scan; order and `LIMIT` consistency. |
| `test_costs` (5) | A 100,000-row table: key lookups at `h + 2` reads, ranges and secondary lookups within the bound, `LIMIT` stopping an index range, non-sargable conditions costing a scan, `UPDATE` and `DELETE` by key; empty plans reading nothing; a pushed filter keeping a hash join from spilling; the one-row outer probe; a hash index at 3 reads. |

If a test fails:

- **`--verbose` and `EXPLAIN`.** Reproduce the failing statement by hand, with `EXPLAIN` in front, and compare the plan with P.2 to P.6. Most failures are a plan that is not the one the rules say, and the failing test's message names the `WHERE`.
- **A cost bound.** Run the statement after `.pool clear` and `.stats reset`, then `.stats`. A key lookup that reads a whole table is a non-sargable plan.
- **A wrong answer under the optimizer only.** Run the same statement after `.set opt off` and compare. Usual causes: a `NULL` key in a range (the lower bound must skip it), a strict bound treated as inclusive, a REAL literal used against an INTEGER index, or a conjunct dropped from the filter that the scan answered only in part.
- **`--seed N`** replays a random run; `--keep-data` keeps the data directory.

## Going further

These are optional and untested.

- **More search conditions.** `IN (a, b, c)` as several index probes; `OR` of equalities on one column; `LIKE 'ab%'` as the range `['ab', 'ac')`, with the `LIKE` kept as a filter; `IS NULL` (the `NULL` keys are contiguous at the start of an index). Add each, and let `EXPLAIN` show the effect.
- **Covering and index-only scans.** Chapter 10's covering lookup: if an index holds every column the query needs, never touch the heap. Let `Project` name the columns it needs and let the planner find an index that has them.
- **A bitmap heap scan.** Sort the RIDs an index range returns and fetch the heap pages in order. Measure `grp >= 0 AND grp < 30` on 30,000 rows with `--pool-size 16`: the 909 reads of the plain index scan fall to at most the 292 pages of the table.
- **Order from an index.** If `ORDER BY` names a prefix of the index the plan scans, skip the sort; with a `LIMIT` the query reads a few pages. Chapter 27's ordered cursors need this.
- **Projection pushdown.** Drop the columns nothing above needs before a sort or a hash build, and compare `temp_pages_written` for a join of two wide tables selecting one column from each.
- **Transitive conditions.** From `a.x = b.y AND a.x = 5` derive `b.y = 5` and push it to `b`.
- **A selectivity guard.** Estimate the entries in a range (leaf pages times average fill) and prefer a scan for a range that spans most of the index: a first, crude cost model. Chapter 19 does it properly.
- **Reading.** Selinger et al., *Access Path Selection in a Relational Database Management System* (1979), the origin of "sargable" and of cost-based planning; Graefe, *The Cascades Framework for Query Optimization* (1995); PostgreSQL's `src/backend/optimizer/` and `EXPLAIN` documentation; SQLite's *The SQLite Query Planner*; Markus Winand, *Use the Index, Luke*.
