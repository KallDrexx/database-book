# Chapter 15. The Iterator Execution Model

## Where we are

![The ByoDB architecture with the executor layer highlighted](figures/ch15-architecture.svg)

*Figure 15.1. The ByoDB architecture. The executor is the layer under construction; the SQL front end above it is finished and the access methods below it are the ones you built in Parts II and III.*

For three chapters SQL was something the database could read but not do. Chapter 12 cut a line into tokens, chapter 13 gave the tokens a shape, chapter 14 checked that the shape meant something against the catalog. A line that did not start with a dot still answered `ERR syntax`, because nothing sat behind the front end. This chapter puts the **executor** behind it. After it, `CREATE TABLE`, `INSERT`, `SELECT`, `UPDATE` and `DELETE` run: they create tables, add rows, find them, change them and remove them, through the heap files, indexes and buffer pool of the earlier parts. This is the point where the book turns from components into a database.

The executor is small in this chapter on purpose. It has four operators for queries (scan, filter, project, limit), three statements that change data, a planner that does nothing clever, and no sorting, grouping or joins; those are chapters 16 and 17. What it has instead is the design that all of them will plug into: a uniform operator interface called **open, next, close**, a way of evaluating expressions with SQL's three-valued logic, and a discipline for statements that change data so that they touch each row once and either complete or leave nothing behind. Get these right and the next four chapters add operators; get them wrong and every operator inherits the bug.

## Goals

By the end of this chapter you will be able to:

- explain the **iterator (Volcano) model**, implement `open`, `next` and `close` for scan, filter, project and limit, and say why pulling one row at a time lets `LIMIT` stop a scan early;
- evaluate SQL expressions with **three-valued logic**, **NULL propagation**, exact 64-bit arithmetic, and a fixed, documented behavior for overflow and division by zero;
- execute `INSERT`, `UPDATE` and `DELETE` while keeping every index in step, and explain the **Halloween problem** and the design that avoids it;
- check constraints on the **final state** of a statement, so that a statement that fails changes nothing even though there is no log yet;
- run `CREATE TABLE`, `CREATE INDEX` and their `DROP` forms as SQL over the same catalog the meta-commands use;
- predict the page I/O of a scan, of a `LIMIT`, and of a statement that changes rows.

## Concepts

### 1. From a bound statement to rows

A statement reaches the executor having passed three gates. The tokenizer and parser (chapters 12 and 13) turned the line into a tree, the binder (chapter 14) resolved every name and type, and now the **planner** turns the tree into a **physical plan** and the **executor** runs the plan.

![The stages from a SQL line to rows](figures/ch15-pipeline.svg)

*Figure 15.2. The path of one statement. This chapter builds the Plan and Execute stages and the answer they return; storage is what Parts II and III built.*

A **physical plan** is a tree of **operators**. Each operator does one small thing to a stream of rows: read a table, drop the rows that fail a test, compute new columns, stop after n. The leaves read data; the root hands rows to the protocol layer. Plans for different statements differ in their shape, not in the machinery that runs them.

The planner of this chapter is a handful of rules, not an optimizer. A `SELECT` over one table becomes a chain:

```
Limit(n, offset)      only if the statement has LIMIT
  Project(exprs)      the select list, with * expanded
    Filter(cond)      only if the statement has WHERE
      SeqScan(table)  every row of the table
```

There is exactly one way to read a table, a sequential scan, even when an index on the filtered column exists. Choosing an `IndexScan` is the first job of chapter 18's planner. Until then an indexed column speeds up `.lookup` and nothing in SQL. Keep the planner a separate step anyway, a function from a bound tree to a plan tree: the executor you write now will run the plans of chapters 18 and 19 unchanged, provided it does not know how a plan was chosen.

### 2. The iterator model

The classic way to run a plan is the **iterator model**, also called the **Volcano model** after the research system that popularized it (Goetz Graefe, 1994). Every operator implements the same three calls:

- **`open()`** prepares the operator: it opens its children, allocates whatever state it needs (a position in the table, a counter), and reads nothing it does not have to.
- **`next()`** returns the next row of the operator's output, or an **end** marker if there are no more. To produce a row, an operator calls `next()` on its children as often as it needs to.
- **`close()`** releases what `open` took: it closes the children and frees state. It runs on every path, including errors.

Because every operator speaks the same three calls, they compose like building blocks. A filter does not know whether its child is a table scan, an index scan, or another filter; it asks for a row, tests it, and either returns it or asks again. This is the whole appeal: any operator can sit on top of any other, and the planner is free to rearrange them.

![A plan with Limit, Project, Filter and SeqScan, and the calls of one query](figures/ch15-iterator-protocol.svg)

*Figure 15.3. `SELECT id FROM t WHERE x > 1 LIMIT 2`. Each call to the root's `next` pulls one row up the tree. The third call finds the limit reached and returns end without calling its child, so the scan never reads the rest of the table.*

The model is a **pull** model: the consumer asks, the producer answers. The opposite design, **push**, has the leaves drive, each scan reading a row and pushing it into its parent; many modern engines do this. Pull has a property this chapter depends on: nothing is produced before it is asked for. A `LIMIT 10` at the root asks ten times and stops, and the scan underneath has done ten rows' worth of work.

What each operator needs to know is small.

**SeqScan** holds a position in the table's heap (chapter 5): a page and a slot. `next` returns the row at the position and advances, moving to the next heap page when a page is used up. It fetches a page when it needs the page and not before, which is what makes it cost pages in proportion to rows consumed. It decodes each record with the row codec of chapter 2 into an in-memory row.

**Filter** holds a condition. `next` loops: ask the child for a row; evaluate the condition; return the row if the result is *true*, otherwise loop. A row for which the condition is false or unknown is dropped (section 3).

**Project** holds a list of expressions. `next` asks its child for a row and returns a new row whose columns are the expressions evaluated against it. `*` has already been expanded by the binder's rules (chapter 14, P.7), so by now it is just a list of column references.

**Limit** holds `n` and an offset, and two counters. This is the one place worth showing:

```
Limit.open():   child.open();  skipped = 0;  given = 0
Limit.next():
    if given == n:  return END              # do not ask the child again
    while skipped < offset:
        if child.next() == END: return END
        skipped += 1
    row = child.next()
    if row != END: given += 1
    return row
```

The first line of `next` is the point of the chapter. When the limit is reached, `Limit` answers end without calling `child.next()`, so the children never produce row `n + 1`. A scan under it never reads the page that row would have come from.

**IndexScan** is the fifth operator the executor would have. It is a `SeqScan` that gets its rows from an index: it holds a position in an index range (chapter 9), and for each entry it fetches the heap row by RID (chapter 10). It speaks the same three calls and produces rows with the same layout, so a planner can put it where a `SeqScan` was and nothing above it changes. You will not need it until chapter 18; the `.lookup` command you wrote in chapter 10 is already its core.

**What a row is.** Pick one in-memory form and use it everywhere: an array of values, one per column, in the order of the operator's output, with a distinct marker for NULL. The binder has resolved each column reference to an *ordinal* in its child's output, so evaluating a column is an array access, not a name lookup. Operators that change data also need the **RID** of the row they read; let scans attach it to their rows, and let `Project`, which builds new rows, drop it.

**Errors and `close`.** An operator can fail mid-stream: an expression divides by zero, a page cannot be read. The error ends the statement, but pins, memory and temporary files must still be released, so `close` runs on the error path too. Let the code that opens the plan be the code that closes it, in a place that runs however the statement ends.

### 3. Evaluating expressions

Every `WHERE`, select-list item, `SET` and `VALUES` expression is evaluated by the same machinery, once per row. Two decisions matter: how to represent an expression so that evaluating it is cheap, and what each operator means.

**Representation.** The bound tree can simply be walked for every row, re-examining each node's kind every time. Two designs cost little more effort and avoid that: **compile each expression once, before the scan starts, into a tree of small function objects** (one per node, holding its children's functions), or into a flat **bytecode** for a tiny stack machine. The work of deciding what a node is happens once; what remains per row is calling functions. SQLite compiles to bytecode (its VDBE) and PostgreSQL to a flat array of steps (`ExprState`). The tests cannot tell which you chose; the book calls the result "a compiled expression".

**Three-valued logic.** A comparison involving NULL has no true or false answer: `NULL = 1` asks whether an unknown is one, and the honest reply is "unknown". SQL therefore has three truth values, **true**, **false** and **unknown**, and a NULL BOOLEAN is unknown.

![Truth tables of AND, OR and NOT over true, false and NULL, with the WHERE rule](figures/ch15-three-valued-logic.svg)

*Figure 15.4. Three-valued logic. `false` wins an AND, `true` wins an OR, and otherwise unknown spreads.*

**`AND`** is false if either operand is false, even if the other is unknown (the answer cannot be rescued), true if both are true, unknown otherwise. **`OR`** is true if either is true, false if both are false, unknown otherwise. **`NOT`** swaps true and false and leaves unknown alone. Every other operator, whether arithmetic, comparison or `LIKE`, returns NULL when any operand is NULL; `IS NULL` and `IS NOT NULL` ask the question directly and answer true or false, never unknown. `x BETWEEN a AND b` is `x >= a AND x <= b`, and `x IN (a, b, c)` is `x = a OR x = b OR x = c`, so they inherit the rules: `1 IN (1, NULL)` is true, `2 IN (1, NULL)` is unknown, and therefore `2 NOT IN (1, NULL)` is unknown too, never true. That case is the most common source of "my query returns nothing".

`WHERE` keeps a row **only if its condition is true**. False and unknown both reject it. This is why `WHERE x = NULL` returns nothing whatever x is (the right test is `x IS NULL`), and why `WHERE NOT (x = 5)` does not return the rows where x is NULL: `NOT unknown` is unknown. The same rule governs the `ON` of chapter 17's joins and the `HAVING` of chapter 16.

**Comparison.** Two values of one type compare naturally: integers numerically, text by the bytes of its UTF-8 encoding (the order chapter 2's keys already use, so `'Z' < 'a'`), booleans with `false < true`. An INTEGER and a REAL compare after converting the INTEGER to REAL, chapter 14's widening, so `1 = 1.0` is true. REAL equality is exact.

**Arithmetic.** INTEGER arithmetic is exact 64-bit signed arithmetic. Three things need an explicit decision, because the machine's answer is wrong or undefined:

- **Overflow.** Wrapping `9223372036854775807 + 1` around turns a large positive number into a large negative one in the middle of a query, silently. ByoDB raises `ERR type`. To detect it without a wider type, check the signs of operands and result for `+` and `-`, divide the product back for `*`, or use your language's checked operations.
- **Division.** `/` on two INTEGERs **truncates toward zero**: `7 / 2` is 3 and `-7 / 2` is -3. `%` is the matching remainder, so `a = (a / b) * b + (a % b)` and the remainder has the **sign of the dividend**: `-7 % 3` is -1. A language that floors needs a correction.
- **Zero divisors.** `/` or `%` by zero is `ERR type`, as is the single overflowing division `-9223372036854775808 / -1`. The remainder `-9223372036854775808 % -1` is mathematically 0, and is 0; do not compute it through the quotient.

Unary minus follows the same rule: `-(-9223372036854775808)` overflows, while the *literal* `-9223372036854775808` does not, because chapter 14 treats the minus and its literal as one constant.

REAL arithmetic is IEEE-754 double arithmetic with an INTEGER operand converted first. ByoDB never stores NaN or infinity (chapter 2), so an operation whose result is not finite is `ERR type`: `1e308 * 10` and `1.5 / 0` are errors, not `inf`, and dividing by `0` or `0.0` is an error whatever the types. Underflow toward zero is silent.

Other systems choose differently: SQLite returns NULL for `1 / 0`, MySQL returns NULL too (with a warning; its strict mode turns it into an error only for `INSERT` and `UPDATE`), PostgreSQL raises an error. A NULL hides a bug in the data behind a value that every later comparison silently rejects. Whatever you choose, make it identical at every call site; ByoDB's choice is fixed in the Project section so the tests can check it.

**`LIKE`.** `s LIKE p` matches the whole of `s` against `p`, where `%` is any run of characters (including none), `_` exactly one, everything else itself, case-sensitively. A character is a code point, not a byte: `'é' LIKE '_'` is true. There is no escape character. The obvious recursive matcher takes exponential time on `%a%a%a%a%b` against a long string of a's. The two-pointer algorithm with one backtrack point does not:

```
match(s, p):
    i = 0; j = 0; star = none
    while i < len(s):
        if j < len(p) and p[j] is not '%' and (p[j] == '_' or p[j] == s[i]):
            i += 1; j += 1                    # a plain match
        else if j < len(p) and p[j] == '%':
            star = (j, i); j += 1             # remember where this % began
        else if star exists:
            star.i += 1                       # let that % swallow one more char
            (j, i) = (star.j + 1, star.i)
        else: return false
    skip trailing '%' in p
    return j == len(p)
```

Only the *last* `%` is ever revisited: earlier ones can always match as little as possible. The cost is at most `len(s) × len(p)`. (Real engines also turn a pattern without a leading `%` into an index range; that is chapter 18.)

**Order of evaluation.** An expression can fail, so the tests need to know what runs when. The rule is the simplest that is still useful: **operands are evaluated left to right, all of them, except that `AND` and `OR` may skip their right operand when the left one decides.** `false AND x` is false without looking at x, `true OR x` is true without looking at x, and `NULL AND x` still evaluates x, because it might be false. Everything else evaluates everything even when a NULL has settled the result: `NULL + 1 / 0` is an error, and so are `x IN (7, 1 / 0)` and `x BETWEEN 0 AND 1 / 0`. You can rely on `WHERE den <> 0 AND 10 / den > 1`: a row with `den = 0` never reaches the division. (SQL promises no such thing, and PostgreSQL's documentation warns about it. ByoDB promises it with `.set opt off`, and with the optimizer on for conjuncts of one table, which chapter 18 keeps in written order in one `Filter`; a guard on another table's column may be lost when the optimizer moves a condition below a join, chapter 18, P.3.4.)

**Storing a value.** The binder has accepted the types (chapter 14, P.4.6), so the only conversion left is **widening**: an INTEGER stored in a REAL column becomes the REAL of the same value. NULL stores as NULL, subject to `NOT NULL` (section 5).

### 4. Running a `SELECT`

With operators and expressions in hand, a `SELECT` over one table is the chain of section 1 plus a loop: open the root, call `next` until it answers end, send each row to the client, close. The row sent is the `Project` output written in the row format of chapter 1 (`NULL` as `\N`, the three escapes for text, REAL in its shortest round-trip form), followed by `OK <n> rows`.

**Which order do the rows come in?** The order of the scan: SQL promises no order without `ORDER BY`, and ByoDB promises exactly one thing, that the order is the same every time as long as the table does not change, and that `Filter`, `Project` and `Limit` do not reorder. It makes `LIMIT 10 OFFSET 20` and `LIMIT 10 OFFSET 30` select different, non-overlapping rows, which is what anyone paging through a table expects, and the tests check it. (From chapter 18 a `WHERE` on an indexed column may be answered through the index, and the rows then come in the order of that index scan; the rule is about the order of a given plan, and chapter 18, P.7 restates it.)

**Pipelining.** Every operator in this chapter's plans is **pipelined**: it produces rows as input arrives and keeps a few values of state, so a plan's memory is a few counters whatever the table size. The contrast is a **materializing** (or *blocking*, or *pipeline-breaking*) operator such as a sort, which cannot produce its first row before reading its whole input. Chapters 16 and 17 add several, and a plan stops pipelining at the first. Pipelining is what turns `LIMIT 10` into reading one page, and it is exactly what a blocking operator below the `Limit` forfeits: `ORDER BY ... LIMIT 10` must sort everything before it knows the ten.

**Complete or nothing.** A `SELECT` has two possible answers: rows then `OK <n> rows`, or one `ERR` line and no rows. A statement that fails on its 5,000th row would break that if rows were sent as they were produced, so the executor **buffers** the result, writes it out when the plan has finished, and on an error discards it and sends `ERR`. The buffer is the size of the answer the client is about to receive anyway. Real streaming, where a client fetches a few rows at a time of a result never held in memory, comes with cursors in chapter 27 and costs real design: the executor must suspend between calls, and an error mid-stream must be reported *after* rows were delivered.

### 5. Running `INSERT`, `UPDATE` and `DELETE`

A statement that changes data is a query with a different root. `DELETE FROM t WHERE c` is a `Filter` over a `SeqScan` with a **Delete** operator on top; `UPDATE` has an **Update** operator; `INSERT ... VALUES` has no scan, only rows built from expressions. The root produces no rows, only the count of rows it touched, printed as `OK <n>`. Writing the root is easy. Four things around it are not.

**Indexes.** A table's heap and its indexes must agree after every statement (chapter 10's central rule). Inserting a row adds its heap record and one entry to each index. Deleting removes both. An update rewrites the heap record in place, keeping the RID (chapter 5 promises this through forwarding pointers, so the index entries need not change when the row only moves inside the heap) and changes an index only if a column of that index changed: remove the old entry, add the new. Skipping the unchanged indexes matters: an `UPDATE t SET note = ...` on a table with five indexes should touch the heap and nothing else. Use the maintenance code of chapter 10; the executor calls it, it does not duplicate it.

**The Halloween problem.** It is named after the day in 1976 when IBM researchers noticed it. A manager asks the database to give everyone with a salary under 25,000 a 10% raise, there is an index on salary, and the plan scans that index in order. The scan reaches Ann at 20,000, updates her to 22,000, and moves her index entry to key 22,000, which is still ahead of the scan position. The scan reaches Ann again, and again, until she is over 25,000. Everyone ends up just above the threshold, having received several raises instead of one. In general: **a statement that reads a structure while it changes the same structure can see its own changes.**

![Updating while scanning meets a row twice; collecting first updates each row once](figures/ch15-halloween.svg)

*Figure 15.5. Left: an update applied during the scan. The row grows, moves to a later page, and the scan finds it again. Right: the same statement with the matching rows collected first.*

The index scan is the textbook case, but you can meet the problem with this chapter's sequential scan. When an updated record grows and no longer fits its page, chapter 5's heap stores it elsewhere, possibly on a page the scan has not reached yet, and, if your scan reports a moved record where it now lives (chapter 5 allows either), the scan meets the record again when it gets there. Updating `x = x + 1000000` on a full table makes every record grow by a few bytes and sends many of them to later pages; if the scan is still running, those rows are updated twice.

PostgreSQL's remedy is to give every row version the ID of the command that created it, so a command never sees its own writes; SQLite copies the row IDs it will change into a temporary table when an update could disturb its scan. The remedy here is the most direct: **a statement that changes data reads all the rows it will change before it changes any.** The Update (and Delete) operator drains its child into a list of `(RID, old row)` pairs, `open` to `close`, and only then writes. The scan is finished before the first write, so nothing interferes. This makes the operator **blocking** by design: it costs memory proportional to the number of matching rows, and the first change waits for the last read. Real systems spill such a list to temporary files once it is large.

**Statement atomicity, with no log.** Chapter 24 will give you transactions and chapter 20 a write-ahead log, and until then there is nothing to roll back with. Yet a failed statement should leave nothing behind: an `UPDATE` that divides by zero on its last row must not leave the first 4,999 rows updated, and an `INSERT` of three rows whose third violates a constraint must not leave two. The way to get this without a log is to arrange the statement so that **everything that can fail happens before the first page is changed**.

![Three phases of INSERT, UPDATE and DELETE: collect, evaluate and check, apply](figures/ch15-dml-phases.svg)

*Figure 15.6. A statement that changes data runs in three phases. A failure in the first two writes no page.*

```
run_update(table, assignments, condition):
    # phase 1: collect (this is also the Halloween rule)
    matches = drain( Filter(condition, SeqScan(table)) )        # [(rid, old_row)]
    # phase 2: evaluate and check; nothing is written
    changes = []
    for (rid, old) in matches:
        new = copy(old)
        for (column, expr) in assignments:  new[column] = evaluate(expr, old)   # the OLD row
        new = widen_and_check_not_null(table, new)
        changes.append((rid, old, new))
    check_indexes(table, changes)         # unique, primary key, key size, on the FINAL state
    # phase 3: apply; no check left that can fail
    for (rid, old, new) in changes:
        heap.update(rid, encode(new));  for each index whose key changed:  swap entry
    return len(matches)
```

Three details in phase 2 are worth a paragraph each. **Every assignment sees the old row**: `UPDATE t SET a = b, b = a` swaps the two columns, which it could not if the second assignment saw the first's result. This is the SQL rule, and evaluating against the saved old row gives it for free. **Constraints are checked on the final state.** Consider `UPDATE t SET id = id + 1` on a table whose primary key holds 1, 2, ..., n. Row by row, in key order, the first update makes `id = 2` while the row with 2 is still there: a duplicate for an instant, although the statement as a whole produces a perfectly valid table. SQL says a unique constraint applies to the state *after* the statement, so ByoDB checks uniqueness over the new keys of the changed rows together with the old keys of the rows that stay: no two may be equal. (PostgreSQL checks each row immediately, so this statement can fail there depending on the physical order, unless the constraint is declared `DEFERRABLE`; the standard's behavior is the better teaching default.) The check costs one probe of each unique index per row whose key changes. **`NOT NULL` and `PRIMARY KEY`** are checked here as well: a column declared `NOT NULL` may not receive NULL, and a primary key column may not either.

Because the checks all precede the writes, the cost of a refused statement is the cost of finding the problem. It writes no page, which the harness verifies by asking `.pool flush` afterwards: nothing is dirty. The exception is a failure in the *middle of phase 3*, for example the disk filling up. A power failure there leaves a half-applied statement, which is exactly what chapters 20 and 21 exist to repair.

`INSERT` has the same phases with an empty phase 1: evaluate every `VALUES` row, place its values in table order (columns not mentioned in the column list get NULL), widen, check `NOT NULL`, check the unique indexes against the existing rows **and against the other new rows of the same statement**, and only then insert them. `DELETE` has only phases 1 and 3: nothing it does can violate a constraint.

**Definitions.** `CREATE TABLE`, `CREATE INDEX`, `DROP TABLE` and `DROP INDEX` need no operators. They call what you already wrote: `.table create` and `.index create` have always been the meta-command forms of `CREATE TABLE` and `CREATE INDEX`, and the SQL forms call the same code paths. A `PRIMARY KEY` column makes the unique index `<table>_pk` exactly as `:pk` does (chapter 10), several flagged columns a composite key in column order, and `USING HASH` the hash index of chapter 11. `NOT NULL` is the one thing the catalog could not store: add a flag per column next to the type. A table made by `.table create` has no `NOT NULL` columns; a table made by SQL can, and **every path that writes rows must enforce the flag**: SQL, `.insert` and `.update`.

## Performance

### 1. The cost of a scan

A sequential scan reads every page of the table once. Its I/O cost is `pages(t)`, which is the number of pages the table owns (heap pages, plus the few directory pages that lead to them). Its CPU cost is one decode and one filter evaluation per row. When the buffer pool is smaller than the table, which is the case this book cares about, the pages go through the pool once each and evict each other: the sequential flooding of chapter 6. A scan that finds nothing, `WHERE grp = 99999` on a 100,000-row table, reads 883 of the file's 890 pages in the harness's measurement (the rest hold the catalog), each once.

A scan must not read a page twice (no re-reading the current page for each row). A `WHERE` costs only CPU, because the whole table is read anyway.

### 2. Pipelining and `LIMIT`

The second formula is the one this chapter exists to teach. A scan consumed through a `Limit` stops when the limit is reached, so a `SELECT ... LIMIT k OFFSET m` over a table whose rows are all kept by the `WHERE` reads about

```
ceil((m + k) / r) + d          pages, where r = rows per page and d = the pages the scan needs to find its first page
```

With `r` around 114 for the harness's rows of about 30 encoded bytes (about 36 with the slot entry), `LIMIT 10` reads 3 pages of the 890 (a heap page, and a page or two of bookkeeping to find it), `LIMIT 10 OFFSET 20000` reads 175 (the offset rows are skipped, but they must be *read* to be counted; `r` is an average, and the early rows have small ids and so shorter varints, which is why the measured figure is a few pages under the formula), and `LIMIT 0` reads no heap page: `Limit` answers end before it asks its child for anything (opening the scan may read the table's directory).

![Pages read by four queries on a table of 890 pages](figures/ch15-limit-cost.svg)

*Figure 15.7. Measured page reads, cold pool: pipelining makes `LIMIT` cost what it returns. A scan whose condition never matches cannot stop early.*

Note what `OFFSET` costs. There is no way to skip the first twenty thousand rows without producing them, so `OFFSET m` costs `m / r` pages however small `k` is. Paging through a large table with a growing offset is quadratic in the number of pages; real applications use keyset pagination (`WHERE id > last_seen ... LIMIT k`) with an index, which is chapter 18's access path.

If the filter is selective, `LIMIT` helps less. `WHERE grp = 3 LIMIT 5` on a table where every tenth row matches stops after about 50 rows, a page. `WHERE grp = 99999 LIMIT 1` on a table with no such row reads all of it, because the `Limit` never sees its first row. Limit bounds the *output*, not the *search*.

### 3. Per-row overhead

Every row costs a `next` call at each operator, a decode and an expression evaluation: with four operators, perhaps 100 to 300 ns per row in a compiled language. A million rows is a fifth of a second, while reading them from disk takes seconds, so for a table that does not fit in memory I/O dominates, and for one that fits in the pool the interpretation overhead becomes the bottleneck. Two families of improvement live there, beyond this book's scope.

**Vectorized execution** (MonetDB/X100, DuckDB, Velox) makes `next` return a batch of about a thousand rows stored column by column: the per-call overhead is amortized and tight loops use the CPU cache and SIMD well. **Compiled execution** (HyPer, PostgreSQL's optional JIT) generates code for a whole pipeline, so a scan, filter and projection become one loop with values in registers. Both keep the operators and the plan; only the way rows move between operators changes, which is why planning and execution are separate.

### 4. Statements that change data

A statement that changes rows costs the scan of its phase 1 (`pages(t)` reads, whatever the `WHERE`; there is no index access yet), the checking probes of phase 2, and the writes of phase 3. The probes: one lookup in each unique index per row whose key changes or is new, which is about `height` page reads each (chapter 10's formula). The writes: the heap pages, and for each index whose key changed, one or two leaf pages, so inserting a row into a table with `i` indexes costs about `2 + 1.5 i` page writes eventually. A multi-row `INSERT` costs, per row, exactly what the chapter 10 `.insert` cost: a batch changes the amount of protocol traffic, not the page I/O, except that the pool stays warm across rows, so a batch is usually cheaper. The harness bound is deliberately the loose one, `n × (2 + Σ(height_j + 1))` reads.

Memory deserves a line: phase 1 holds one `(RID, row)` per matching row, so a statement that deletes a quarter of a large table holds that quarter in memory. Real systems keep only RIDs for `DELETE` and spill to disk beyond a threshold; keep the whole row only where `UPDATE` needs it for index maintenance.

### 5. What real systems do

- **PostgreSQL** executes plans with the iterator model: `ExecProcNode` calls a per-node function that returns a *slot* (its row), and `ExecInitNode` and `ExecEndNode` play `open` and `close`. A data-changing statement is a `ModifyTable` node over the scan, and the Halloween problem is avoided with command IDs: a command does not see rows it wrote itself.
- **SQLite** is not an iterator engine: its planner emits **bytecode** for a register machine (the VDBE), and when an `UPDATE` or `DELETE` might disturb its own scan it first collects the rowids into an ephemeral table.
- **MySQL** moved to iterators (`RowIterator`) in 8.0. **DuckDB** is vectorized and push-based. **HyPer** compiles to machine code. The operator tree is the common idea.
- **Arithmetic.** PostgreSQL raises on integer overflow and division by zero, like ByoDB. SQLite turns an overflowing integer sum into a floating-point one, which keeps queries running and changes the type of the result.

### 6. What the harness measures

- On a 100,000-row table of about 890 pages, cold pool, allowing `d = 6`: `LIMIT 10` reads at most `ceil(10 / r) + 6` pages, under 1% of the table; `LIMIT 10 OFFSET 20000` stays within `ceil(20010 / r) + 6` and under half the table; `LIMIT 0` reads at most 2; a `WHERE` that matches nothing reads at least 90% and at most 100% of the pages, once each.
- A `SELECT` writes nothing. A statement refused by the parser or binder moves no counter. A statement that fails while running leaves no dirty page: `.pool flush` answers `OK 0`.
- A multi-row `INSERT` of 200 rows into a table with a primary key and one index, cold, reads at most `200 × (2 + Σ(height_j + 1))` pages and writes at most `200 × 5` after a flush.
- `LIKE` with eight `%` against 6,000 characters answers within the ordinary timeout; expressions nested 1,000 deep and chains of 2,000 operators evaluate.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. An **executor** over the heap files, indexes and catalog of the earlier chapters: the operators `SeqScan`, `Filter`, `Project` and `Limit` behind the interface `open`, `next`, `close`, and the three data-changing statements of section 5.
2. A **planner**: the chain of section 1 for a `SELECT`, with a `SeqScan` as the only way to read a table.
3. An **expression evaluator** with the semantics of P.4.
4. **SQL as a request.** A request line that does not start with `.` is one SQL statement. It is tokenized, parsed and bound as chapters 12 to 14 specify (the same errors, the same positions), then executed. A line that is empty or only spaces and tabs is still ignored. Chapter 1's rule that a non-blank line without a leading dot is `ERR syntax` now applies only when the line is not a valid SQL statement.

No new flags, no new meta-commands, no new `.stats` keys. Everything in chapters 1 to 14 keeps working, on the same tables: SQL and the meta-commands use one catalog, one set of indexes and one buffer pool.

### P.2 The statements and their answers

The statement text is the whole request line, taken as it is: unlike `.tokens`, `.ast` and `.bind`, **no backslash escapes are decoded**. A line of at least 1 MiB must be accepted. A trailing `;` is optional; keywords and unquoted names are case-insensitive and folded as in chapter 12.

| Statement | Success | Notes |
|---|---|---|
| `CREATE TABLE`, `CREATE [UNIQUE] INDEX`, `DROP TABLE`, `DROP INDEX` | `OK` | P.3 |
| `INSERT INTO t [(cols)] VALUES (...), ...` | `OK <n>`, n = rows inserted | P.5 |
| `UPDATE t SET ... [WHERE c]` | `OK <n>`, n = rows matched | P.7 |
| `DELETE FROM t [WHERE c]` | `OK <n>`, n = rows deleted | P.7 |
| `SELECT items FROM t [alias] [WHERE c] [LIMIT n [OFFSET m]]` | one row line per result row, then `OK <n> rows` | P.6 |

A failing statement answers one line `ERR <category>: <message>`, **no row lines**, and changes nothing: not a row, not an index entry, not a page. This holds whichever phase fails.

### P.3 Definitions

1. `CREATE TABLE` creates the table with the columns in the order written. `PRIMARY KEY` on one or more columns creates the unique index `<table>_pk` over them in column order, and implies `NOT NULL`. `NOT NULL` is recorded in the catalog, survives a restart, and is enforced by SQL, `.insert` and `.update` alike (a violation is `ERR constraint`). `.table describe` is unchanged and does not show it. A table made by `.table create` has no `NOT NULL` column except its `:pk` columns.
2. `CREATE INDEX i ON t (c1, ...)` builds a B+tree index over the existing rows, `CREATE UNIQUE INDEX` a unique one, `USING HASH` a hash index (chapter 11), `USING BTREE` the default. They are what `.index create i t c1,... [unique] [hash]` creates, and `.index stats`, `.lookup` and `.index drop` work on them.
3. `DROP TABLE` drops the table and its indexes; `DROP INDEX` one index, except the primary key's, which is `ERR constraint` (chapter 10).
4. The errors of chapter 14, P.6, hold unchanged: they are found before anything runs. Errors only an executor can find are `ERR constraint` (a unique index over duplicate rows when `CREATE UNIQUE INDEX` runs; a primary key column holding NULL) and `ERR capacity` (an index key longer than a quarter page).
5. A table created in SQL is a table of `.table list`, and the other way round. Table names made by `.table create` are case-sensitive: `.table create Items ...` is `"Items"` in SQL, and the unquoted `items` is `ERR name`.

### P.4 Expressions

Everything in this section applies to every expression, wherever it appears: select items, `WHERE`, `SET`, `VALUES`. Types are as in chapter 14, P.4.

1. **Order.** Operands are evaluated left to right. `AND` and `OR` do not evaluate their right operand when the left one is `false` (for `AND`) or `true` (for `OR`). Every other operator evaluates all its operands, even when one is NULL.
2. **Three-valued logic.** The truth tables are those of Figure 15.4. A NULL BOOLEAN is unknown.
3. **NULL.** An arithmetic operator, a comparison or `LIKE` with a NULL operand (after both are evaluated) is NULL; unary `-` of NULL is NULL. `IS NULL` and `IS NOT NULL` are never NULL. `x BETWEEN a AND b` is `x >= a AND x <= b`, `NOT BETWEEN` its negation; `x IN (e1, ..., en)` is `x = e1 OR ... OR x = en` with all of the `ei` evaluated first, `NOT IN` its negation; `NOT LIKE` is the negation of `LIKE`.
4. **Comparison.** INTEGER with INTEGER, REAL with REAL numerically; INTEGER with REAL by converting the INTEGER to REAL; TEXT by the bytes of its UTF-8 encoding; BOOLEAN with `false < true`.
5. **INTEGER arithmetic.** Exact. A result outside the 64-bit signed range is `ERR type`. `/` truncates toward zero. `%` is `a - b × trunc(a / b)`, computed without overflow (so `-9223372036854775808 % -1` is 0). A zero right operand of `/` or `%` is `ERR type`, and so is `-9223372036854775808 / -1`. Unary minus of `-9223372036854775808` is `ERR type` (the *literal* with its minus, chapter 14, is not).
6. **REAL arithmetic.** IEEE-754 double, an INTEGER operand converted first. A zero (`0` or `0.0`) right operand of `/` is `ERR type`, and so is any result that is infinite or NaN. `%` is INTEGER only (chapter 14).
7. **`LIKE`.** As in Concepts 3: `%` any run of code points, `_` exactly one, case-sensitive, no escape. A pattern that is NULL gives NULL.
8. **Run-time errors** are `ERR type`, with a message of your choosing.
9. **Depth.** Expressions nested to a depth of 1,000, chains of 2,000 binary operators, and `IN` lists of 5,000 elements are evaluated. A deeper expression may be refused with `ERR capacity`; the process must not crash.

### P.5 INSERT

1. The table must exist and the rows must bind (chapter 14, P.6). The value expressions mention no columns.
2. A row is built by placing each value in its column; columns the statement does not list are NULL. The column list may be in any order and need not name every column.
3. Every row's expressions are evaluated first (so a run-time error beats a constraint error). INTEGER values widen into REAL columns.
4. Then the checks run in **two passes** (the one rule of the statement checks, repeated in P.7.4 and P.8.3). Pass 1: `NOT NULL` and primary key columns of every row, in row order (`ERR constraint`). Pass 2, only if pass 1 found nothing: the index checks. A key longer than a quarter page is `ERR capacity`, and a unique index refuses a row whose columns are all non-NULL and equal to the columns of an existing row **or of an earlier row of the same statement** (`ERR constraint`). A row with a NULL in a unique index's columns never conflicts. Which of a key size and a uniqueness violation is reported first, when one statement has both, is unspecified; the harness never builds such a statement. Example: when row 1 of an `INSERT` has a key too long for its index and row 2 has a NULL in a `NOT NULL` column, the answer is `ERR constraint`, because pass 1 sees every row before pass 2 sees any.
5. Only if no row is refused, the rows are inserted. Otherwise nothing is: the table, its indexes, and the pages are as before.

### P.6 SELECT

1. One table in `FROM`, optionally with an alias; items are expressions, `*` and `t.*` as in chapter 14, P.7; one optional `WHERE`, which must be a condition; optional `LIMIT n` with optional `OFFSET m`. Every row of the table for which the condition is true is a result row.
2. **Order.** Rows are produced in scan order. The order is yours to choose but must be the same for every `SELECT` of an unchanged table, with or without `WHERE`, `LIMIT` or `OFFSET` (a `WHERE` or `LIMIT` does not reorder). From chapter 18, the order is that of the plan's access path, which is this scan order unless the planner reads the table through an index.
3. `LIMIT n OFFSET m` skips the first `m` rows of the result and returns at most `n`. `OFFSET` beyond the end gives `OK 0 rows`; `LIMIT 0` gives `OK 0 rows`.
4. **Complete or nothing.** If any row evaluated fails, the answer is the `ERR` line alone. A row that `WHERE` rejects is never evaluated by the select list, and rows beyond a satisfied `LIMIT` are never evaluated at all.
5. **Row format.** As in the contract: columns separated by `|`, `\N` for NULL, the text escapes, shortest round-trip REAL, `true` and `false`. The cells are the same as `.scan` prints for the same values.

### P.7 UPDATE and DELETE

1. `UPDATE t SET c1 = e1, ... [WHERE cond]`: every expression is evaluated against the row as it was before the statement. The answer `OK <n>` counts the rows for which the condition was true, whether or not any value changed.
2. `DELETE FROM t [WHERE cond]`: `OK <n>` counts the rows removed.
3. **Each row once.** A statement visits each matching row exactly once, whatever the update does to its size, its position, or the columns the `WHERE` tests (the Halloween rule).
4. **Checks on the final state.** For `UPDATE`, the same two passes as P.5.4: `NOT NULL` and primary key columns of every changed row first, then key sizes and uniqueness: the new keys of the changed rows, together with the keys of the rows that stay, must satisfy every unique index. A key may pass through a duplicate while the statement runs: `UPDATE t SET id = id + 1` on ids 1 to n succeeds. Failing any check is `ERR constraint` or `ERR capacity`, and nothing is changed.
5. **Indexes and RIDs.** After the statement every index holds exactly one entry per row, for the row's new columns, and a row keeps its RID. `.lookup` shows the result.
6. **A failing statement.** A run-time error while evaluating `WHERE` or `SET` (for any row), or a failed check, leaves the table and all indexes as they were, and writes no page: the next `.pool flush` writes nothing (`OK 0`).

### P.8 Order of errors

1. `ERR syntax` from the tokenizer or parser, with the position of chapter 13.
2. `ERR name` and `ERR type` from the binder, in the order of chapter 14, P.8. Nothing runs, and a counter does not move.
3. At run time, in this order: `ERR type` from evaluating expressions (all rows of an `INSERT`, all matches of an `UPDATE`); then pass 1 of the constraint checks (`ERR constraint` for `NOT NULL` or a primary key column, every row in row order), then pass 2 (`ERR capacity` for a key size, `ERR constraint` for uniqueness, in either order; P.5.4).

From chapter 18 on, `.set opt off` gives the plans of this chapter. With the optimizer on, a statement may skip rows through an index or fold a condition away, and so may succeed where this chapter's rules say it fails (chapter 18, P.3.4); the tests of this chapter's error rules therefore run with the optimizer off.

### P.9 Limits and costs

- **I/O.** As Performance 6: a `SELECT` writes nothing; `LIMIT` stops the scan; a scan reads each page at most once; refused statements cost nothing once the catalog is warm; a statement that fails while running leaves no dirty page; a multi-row `INSERT` costs, per row, at most what chapter 10's `.insert` costs.
- **Memory.** `SELECT` uses memory for the answer, `UPDATE` and `DELETE` for the matching rows. A table larger than memory must not make a `SELECT` fail: it is a scan, not a load.
- **Large values.** A TEXT value larger than a page, up to the size of a request line, is stored (a chapter 5 overflow record), returned byte for byte, and compared like any other.

### P.10 Features of later chapters

`ORDER BY`, `DISTINCT`, `GROUP BY`, `HAVING`, aggregates, joins (chapters 16 and 17), `EXPLAIN` (18), `ANALYZE` (19), `VACUUM` (26), `BEGIN`, `COMMIT`, `ROLLBACK` (24) and `DECLARE`, `FETCH`, `CLOSE` (27) parse and bind as before. What they answer now is up to you; `ERR syntax` is the natural choice. The harness requires only a well-formed answer (an error carries no rows), a process that keeps running, and that nothing changes.

### P.11 Interaction with earlier chapters

- **Meta-commands.** `.insert`, `.update`, `.delete`, `.scan`, `.lookup`, `.table` and `.index` see rows and tables made by SQL and the reverse. `.insert` and `.update` refuse `NULL` for a `NOT NULL` column with `ERR constraint`, after the checks of chapter 7 and 10 (`ERR syntax`, `name`, `type`).
- **`.stats`** counts SQL like any other access: no new keys. **`.tokens`, `.ast`, `.bind`** are unchanged and still decode their argument; a SQL line is not decoded.
- **Chapters 1, 12 and 13** said a line without a leading dot is a syntax error. That is now true only of a line that is not a SQL statement; their tests send `select from t` where they sent `select * from t`.

### P.12 Example session

Lines starting with `#` are annotations.

```
> CREATE TABLE emp (id INTEGER PRIMARY KEY, name TEXT NOT NULL, pay INTEGER, bonus REAL)
OK
> INSERT INTO emp VALUES (1, 'ann', 100, 1.5), (2, 'bob', 80, NULL), (3, 'cy', NULL, 0.5)
OK 3
> SELECT name, pay * 2 FROM emp WHERE pay > 90
| ann|200
OK 1 rows
# a NULL pay is neither above nor below: the row is rejected, whichever way you ask
> SELECT id FROM emp WHERE NOT pay > 90
| 2
OK 1 rows
> SELECT id FROM emp WHERE pay IS NULL
| 3
OK 1 rows
# an INTEGER widens to REAL; division truncates
> SELECT pay / 3, pay % 3, pay + bonus FROM emp WHERE id = 1
| 33|1|101.5
OK 1 rows
> UPDATE emp SET pay = pay + 10 WHERE bonus IS NOT NULL
OK 2
# a failing statement changes nothing
> UPDATE emp SET pay = 100 / (id - 2)
@error type
> INSERT INTO emp VALUES (4, 'di', 1, 1.0), (1, 'dup', 2, 2.0)
@error constraint
> SELECT id FROM emp WHERE id > 3
OK 0 rows
# the primary key may pass through a duplicate and end unique (the RID is whatever your heap chose)
> UPDATE emp SET id = id + 1
OK 3
> .lookup emp emp_pk 4
| 9:2|4|cy|\N|0.5
OK 1 rows
> DELETE FROM emp WHERE pay IS NULL
OK 1
```

(`@error type` is the harness's notation for a line `ERR type: ...`.)

### P.13 What you must keep working

Everything chapters 1 to 14 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 15` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 15
```

Use `--through 15` to include chapters 1 to 14. The tests are in `harness/chapters/ch15/`: nine `.dbt` scripts with 348 requests, and four Python files with 24 tests. The randomized tests are seeded (`--seed N` replays a run). Their expected answers come from `dbtest/sqlmodel.py`, a model of exactly the rules of P.4 to P.8, separate from the generators that write the statements: each generated expression knows both its SQL text and its value. The chapter runs in about half a minute against a Python implementation.

| Test | What it checks |
|---|---|
| `ddl`, `insert`, `constraints` | `CREATE`/`DROP` in every form, cross-checked with `.table`, `.index stats`, `.lookup`; column lists, omitted columns, widening, escapes; `NOT NULL`, primary key, unique with many NULLs, all-or-nothing inserts with the bad row in each position. |
| `select`, `nulls`, `arith` | Projection, `*`, aliases, `WHERE`, `LIKE`, `LIMIT`; every entry of the three truth tables and NULL in each operator; division, remainders, every overflow edge, zero divisors, evaluation order, errors in rows that `WHERE` rejects. |
| `update_delete`, `errors`, `restart` | Counts, old-row semantics, indexes after changes, final-state uniqueness, refused updates; syntax errors with positions and which error wins; persistence after a restart. |
| `test_model` (6 tests) | 600 random expressions and 300 random conditions against the model; `LIMIT`/`OFFSET` as slices of the scan order; 450 random statements against a table with three indexes and `NOT NULL`; thirteen kinds of failure that must change nothing; `SET id = id + 1` and reversing a unique column. |
| `test_halloween` (3 tests) | Updates that grow every record; `SET x = x * 2 WHERE x < 100000` with and without an index on `x`; every key moved. Each row changes exactly once. |
| `test_protocol` (10 tests) | What is a statement; the shape of each answer; the row format; 300 KB values; SQL and meta-commands on the same tables; later features answer and do not crash; CRLF and pipelining; no rows with an error; deep expressions; `LIKE` without exponential time. |
| `test_costs` (5 tests) | Performance 6: `LIMIT`, `OFFSET`, full scans, refused and failing statements, the cost of a batch `INSERT`. |

### Debugging tips

- **Start with the shape.** A failing test prints the request and the expected and actual rows. Run the statement by hand, then `.ast` and `.bind` on it: if they disagree with what you expect, the fault is not in the executor.
- **`WHERE x = NULL` returns rows.** Your test accepts "not false". It must accept only true: keep three distinct cases, not a boolean and a NULL check.
- **`-7 / 2` is -4.** Your language floors. Divide the absolute values and fix the sign. **An overflow wraps:** the tests probe `+`, `-`, `*`, negation and `/` at `INT64_MIN`.
- **`false AND 1 / 0 = 1` fails.** You evaluate both operands. **`NOT IN` with a NULL returns rows:** `IN` is an `OR` of equalities with unknown propagating; do not special-case NULL.
- **Some rows get `x + 2000000`.** You update while scanning. Collect the matches first.
- **`SET id = id + 1` reports a duplicate.** You check each row as you apply it. Compute all new keys, then compare them with the keys of the rows that stay.
- **A failed statement left rows or a dirty page.** Some write precedes the last check. `.pool flush` answering `OK <n>` with n above 0 after an `ERR` shows it.
- **`LIMIT 10` reads the whole table.** `Limit.next` must not call the child after the limit, and the scan must be lazy: a page when it needs one, not the table up front.
- **A scan reads pages twice.** You re-fetch the current page for each row. Keep it pinned while you walk its slots.
- **`.insert` accepts NULL in a `NOT NULL` column.** Enforce the flag in the table layer, not the SQL layer.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **`IndexScan`.** Build the operator (an index range in, heap rows out) and give the planner one rule: a `WHERE` of the form `col = literal` on the first column of an index uses it. `SELECT ... WHERE id = 5` falls from a table scan to a handful of reads. Chapter 18 does this properly, with ranges, residual filters and costs.
- **A cheaper Halloween.** For `DELETE` phase 1 needs only RIDs; for `UPDATE` keep the RID and re-read the row in phase 3. Spill the list to `DATA_DIR/tmp/` beyond a budget. Measure on a million rows.
- **Batches.** Make `next` return up to 1,000 rows stored by column, and `Filter` and `Project` work on whole columns. Compare the per-row cost with the one-row version on a table that fits in the pool.
- **Compile the expressions** to a small bytecode, and compare it with a tree of closures.
- **Immediate uniqueness.** Check unique keys row by row, as PostgreSQL does, run `UPDATE t SET id = id + 1`, and see how the answer depends on the physical order of the rows.
- **Reading.** Graefe, *Volcano: An Extensible and Parallel Query Evaluation System* (1994) and *Query Evaluation Techniques for Large Databases* (1993); Boncz, Zukowski and Nes, *MonetDB/X100* (2005); Neumann, *Efficiently Compiling Efficient Query Plans for Modern Hardware* (2011); PostgreSQL's `src/backend/executor/` (`execMain.c`, `nodeSeqscan.c`, `nodeModifyTable.c`) and the SQLite documentation of the VDBE.
