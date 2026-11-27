# Chapter 10. Secondary and Composite Indexes

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch10-architecture.svg)

*Figure 10.1. The ByoDB architecture. This chapter joins two things the access-methods layer already holds: the tables of chapter 7 and the B+tree of chapters 8 and 9.*

You now have tables that store rows in a heap, and a B+tree that maps keys to 64-bit integers, quickly and in order. They do not know each other. To find the rows of `people` whose `name` is `'bob'` you scan the whole table, and the tree sits in a different namespace with keys that you insert by hand.

This chapter connects them. An **index** is a B+tree attached to a table: its keys are the values of one or more columns, and its values say where the rows are. The table layer keeps every index in step with the heap, so that no insert, update or delete can leave an index lying. By the end, a lookup on a table of 100,000 rows costs a handful of page reads instead of a scan, a `PRIMARY KEY` is enforced by an index, `UNIQUE` is a flag on an index, and you can build an index over a table that already holds rows. Chapter 11 adds a second structure (hashing) behind the same commands, and the planner of chapter 18 will choose among the indexes you create here.

## Goals

By the end of this chapter you will be able to:

- explain the difference between a primary index and a secondary index, and why an index entry is a `(key, RID)` pair;
- make non-unique keys distinct inside a B+tree, and answer an equality or **leftmost-prefix** lookup on a composite index with one range scan;
- enforce `UNIQUE` and `PRIMARY KEY` with a check that leaves no partial state, and say how `NULL` behaves in a unique index;
- keep every index in sync on insert, update and delete, and build an index over a table that already has rows;
- tell when an index is **covering**, and measure the heap fetches it saves with `heap_reads`;
- state the write amplification that each additional index costs.

## Concepts

### 1. Two ways to find a row

A table is a heap: rows in no particular order, each at a RID (`page:slot`, chapter 5). There are two ways to put an order on top of it.

A **clustered** (or primary) index stores the rows *in* the tree, ordered by one key, the primary key. There is no separate heap: the leaf entry is the row. A lookup by primary key descends the tree and is done. InnoDB works this way, and SQLite stores each table as a B-tree keyed by its `rowid`. The price: the tree is the only copy of the row, so every row move is a tree operation, and every other index must point at rows by primary key rather than by address.

A **secondary** index leaves the heap alone and stores `(key, RID)` pairs in a tree of its own. A lookup descends the secondary tree, collects the RIDs, and fetches each row from the heap. PostgreSQL works this way for all its indexes. A table can have any number of secondary indexes, each an independent sorted list of the same rows (Figure 10.2).

![A secondary index is a sorted list of key and RID pairs over an unordered heap](figures/ch10-secondary-index.svg)

*Figure 10.2. Heap rows are unordered; the index on `name` lists `(name, RID)` pairs in key order, and each RID is an arrow to a heap row. Equal names sit next to each other.*

ByoDB uses secondary indexes only. Your heap from chapter 5 already makes this workable: a row's RID **never changes** while the row lives, even when an update makes it grow and the heap installs a forwarding pointer. Because the RID is stable, an index entry stays valid until the row is deleted, and an update that does not change an indexed column does not touch that index at all. A `PRIMARY KEY` is then nothing special: it is a **unique** secondary index that the system creates for you, plus a rule that its columns may not be `NULL`.

### 2. An entry is a key plus a RID

What is stored in the tree for the row `(4, 'bob', 25)` at RID `7:0` when the index is on `name`? The key `'bob'`, in the order-preserving encoding of chapter 2, and the RID. There are two things to decide: where the RID goes, and what happens when several rows share `'bob'`.

Chapter 8's tree refuses duplicate keys, and you do not want to teach it otherwise. The simplest and most robust answer is to **make every key distinct by appending the RID to it**:

```
entry key   =  key bytes of the indexed columns  ||  RID as page (4 bytes, big endian) , slot (2 bytes, big endian)
```

Big endian keeps the byte order equal to the numeric order, so for equal column values the entries sort by `(page, slot)`. No two rows have the same RID, so no two entries are equal, and the unmodified tree stores them. The tree's value slot can hold the RID again (convenient for a reader that does not want to parse the key) or be ignored.

This has three consequences that the rest of the chapter uses.

1. **All matches are adjacent.** The entries for `'bob'` are consecutive in key order, ordered by RID. An equality lookup is a range scan: start at the key `'bob'` and read entries until one no longer starts with those bytes.
2. **An entry is unique, so deleting it is exact.** Removing a row removes `(key, RID)`, a point delete from chapter 9, and cannot take another row's entry with it.
3. **Keys get longer.** The RID adds six bytes, which lowers the fanout slightly (Performance 1).

Alternatives exist. A **posting list** stores one key with a list of RIDs, which saves the repeated key bytes when there are many duplicates, but makes inserts and deletes into long lists awkward. PostgreSQL's btree breaks ties between equal keys by the heap location (since version 12), as here, and since version 13 it can fold duplicates into posting-list tuples in the leaf. The designs differ in space, not in what a lookup returns.

### 3. Composite keys and the leftmost prefix

An index may cover several columns: `CREATE INDEX ... ON people (city, age)`. The key of a row is the concatenation of the chapter 2 key encodings of its columns, in the order of the index. Figure 10.3 shows the bytes.

![Byte layout of an index entry: columns then RID](figures/ch10-entry-layout.svg)

*Figure 10.3. The entry for city `'oslo'`, age 30, RID `7:3`: each column part, then the RID. A prefix of the columns is a prefix of the bytes.*

Chapter 2 made this possible: each column part carries a presence tag (`00` for `NULL`, `01` for a value) and is **self-delimiting**. A text ends with its two-byte terminator, an integer is always eight bytes. So the bytes of `(city)` alone are a true byte prefix of the bytes of `(city, age)`, and the string `'oslo'` can never be the prefix of the encoding of `'oslo2'`, because the terminator comes first. Two things follow.

**The leftmost-prefix rule.** Entries are sorted by the first column, then by the second within equal first columns, and so on. All entries with `city = 'oslo'` are therefore adjacent, and so are those with `city = 'oslo' AND age = 30`. But the entries with `age = 30` alone are scattered through the whole index, one run per city (Figure 10.4). An index on `(a, b)` can serve a lookup on `a`, or on `a` and `b`; it cannot serve a lookup on `b` alone. If you need that, you create a second index on `b`.

![The entries of an index on a and b, showing that a=2 is contiguous and b=x is not](figures/ch10-leftmost-prefix.svg)

*Figure 10.4. In key order, the entries with a = 2 form one run; the entries with b = 'x' are three scattered entries.*

**Finding a prefix range.** Let `P` be the bytes of the given leading columns. Every entry that matches starts with `P`. What follows `P` in a matching entry is either a tag byte (`00` or `01`) of the next column, or the RID (six bytes). Eight `0xFF` bytes after `P` therefore compare larger than any such continuation. So scan the tree from `P` to `P` followed by eight `0xFF` bytes: everything in that range starts with `P`, and everything that starts with `P` is in it. The same range serves equality on the full key and any shorter prefix.

**Column order is a design decision.** An index on `(city, age)` serves "all people in Oslo" and "people in Oslo aged 30"; an index on `(age, city)` serves "everyone aged 30" and the same combined lookup. Put first the column that your queries most often test alone; between two columns that are tested together, either order serves the pair. A common rule of thumb adds: put the more selective column first so that the prefix narrows the range sooner. Chapter 18 turns these rules into choices the planner makes for you.

Range predicates (`age > 30`) on a prefix are also a range scan of the same kind, and chapter 18 uses them. In this chapter the lookup command takes equality values only.

### 4. Unique constraints, and what NULL means

A **unique index** refuses a second row with the same key. With the RID suffix, entries are always distinct, so uniqueness cannot be enforced by the tree; it is a check you make before inserting: *range-scan the key bytes without the RID; if any entry starts with them, refuse the row*. The scan is the same one a lookup makes, and it ends on the leaf where the insert will go, so the descent is paid once and the second visit hits the pool (Performance 4).

Two details need decisions.

**NULL is not equal to NULL.** SQL's three-valued logic (evaluated in chapter 15) says `NULL = NULL` is not true. A unique index follows: **a row with a `NULL` in any indexed column never conflicts**, so you may insert many rows whose `email` is `NULL` into a table with a unique index on `email`. (PostgreSQL, SQLite and MySQL do this; SQL Server allows a single `NULL`.) Such rows still have entries; the entry's `NULL` part sorts first. A *lookup* with `NULL` as a value matches nothing, for the same reason.

**A primary key is unique and not NULL.** A `PRIMARY KEY` over `(a, b)` is a unique index on `(a, b)` and refuses a row where either column is `NULL`. A table has at most one primary key, which may be composite.

The check-then-insert order is safe because ByoDB runs one statement at a time. When sessions arrive in chapter 25, two sessions could both check and then both insert; the lock manager will close that gap. For now, one statement is one atomic step.

### 5. Keeping indexes in sync

Every statement that changes a table changes its indexes. The rule is *the heap and every index describe the same set of rows*, always, at the end of every statement. Three operations, one per kind of change (Figure 10.5):

![The steps of an update: validate, rewrite the heap row, move the index entries that changed](figures/ch10-update-flow.svg)

*Figure 10.5. An update validates first, rewrites the heap row under its old RID, and moves only the entries whose key changed.*

- **Insert.** Validate the row against the schema (chapter 7). Build the key of every index, then check what the indexes refuse: first a key too big for any index (`ERR capacity`), then a `NULL` in a primary key or a unique conflict (`ERR constraint`). Only when every check has passed, insert into the heap, take the RID, and insert `(key, RID)` into each index.
- **Delete.** Read the row (you need its column values to compute its keys), delete the heap row, and delete its entry from each index. Without the values you could not find the entries.
- **Update.** Read the old row, build the new row, and for each index compute the old and the new key. Check the unique indexes whose key *changes* (ignoring the row itself: updating a row to its own values must not conflict with itself). Rewrite the heap row (same RID). For each index whose key changed, delete the old entry and insert the new. An index whose key is unchanged is not touched, so updating a column that nothing indexes costs no index I/O.

**Validate everything before writing anything.** The ordering above is the whole trick behind "no partial state": a refused statement has changed nothing, because the checks that can refuse came first. The alternative, writing and then undoing on failure, needs an undo log, which you will build in chapters 21 and 24. Until then, a statement that fails *after* its checks, for example on an I/O error, can leave the heap and an index disagreeing. Chapter 21 repairs that; this chapter only requires that **refusals** are clean.

**Oversized keys.** An insert of a row that the table accepts but whose key is too large for an index (more than a quarter page, the limit of chapter 8) is refused with `ERR capacity`, again before anything is written. The heap alone would have taken the row (overflow chains), but the table and its indexes must agree.

### 6. Building an index over existing rows

`CREATE INDEX` on a table that already has rows must produce an index equal to one maintained from the start. The build:

1. Scan the heap once. For each row compute its entry key and RID.
2. For a unique index, detect duplicates (among entries whose columns have no `NULL`) **before** creating anything. If rows already violate the constraint, the build fails with `ERR constraint` and no index exists afterwards.
3. Allocate the tree and insert the entries.

Step 3 can insert one at a time, in scan order: correct, and costing about as much as inserting into a table that has the index already. It is faster to **sort** the entries first (the work you will do with the external sort of chapter 16) and then insert them in key order, so every insert lands on the right edge of the tree and its pages stay hot. The fastest is bulk loading the sorted entries bottom-up, which is chapter 9's loader generalized from integers to byte strings; the sorted order and a fill factor leave room for future inserts. This chapter's tests accept any of them. They only check that the result is complete and correct, and that a table of 100,000 rows can be indexed in a reasonable time.

Dropping an index frees its tree pages through the allocator of chapter 3, so create/drop cycles do not grow the file. Dropping a **table** drops its indexes with it.

### 7. Covering indexes and index-only answers

A lookup by `name` finds RIDs; the row's other columns are in the heap, so each match costs a heap page read, because matching rows are usually scattered over different pages (Figure 10.2). `.stats` will count these fetches in a new key, **`heap_reads`**, so you can see them.

If the *index itself* holds every column the query needs, the heap fetch is unnecessary. Such an index is **covering**. A query `SELECT name, age FROM people WHERE name = 'bob'` is covered by an index on `(name, age)`: the answer is sitting in the index entries (Figure 10.6). The cost is that the index is wider, so its fanout is lower and every update to any of its columns also writes the index.

![Left: an index on name needs a heap fetch per match. Right: an index on name, age and id answers alone.](figures/ch10-covering.svg)

*Figure 10.6. A non-covering lookup reads a heap page for each match; a covering lookup reads only index pages and leaves `heap_reads` at 0.*

Real systems do this with projections: a query that needs only some columns uses an index that holds those columns (PostgreSQL's "Index Only Scan", MySQL's "Using index"). You do not have projections yet, so ByoDB's `.lookup` always prints whole rows. It is covering exactly when **the index holds every column of the table**. Then it reconstructs the row from the entry's key, decoding the columns (the inverse of the key encoding) and placing them back in table column order, and never goes to the heap. This is enough to measure the effect; chapter 18 will generalize it to projections.

A caution that comes from the key encoding: `-0.0` and `0.0` are the same key (chapter 2), so a covering lookup prints a stored `-0.0` as `0.0`. The harness compares REAL values numerically, where the two are equal.

### 8. Where the metadata lives

An index is described in the catalog next to its table: its name, the table, its columns in order, whether it is unique (and whether it is the primary key's), and the page ID of its tree's root. The root changes when the root splits or collapses, so the catalog row must be rewritten when it moves, just as chapter 8's registry does for free-standing trees. An index's name lives in its own namespace, shared by all tables (an index name identifies one index in the whole database), and independent of the `.btree` names of chapter 8. The index for a primary key is named `<table>_pk`.

Load the index metadata the first time anything needs it and keep it in memory, as you did for tables. The harness warms the metadata after each start by issuing a lookup before it measures costs.

## Performance

### 1. Fanout, height and the price of the RID

An index entry carries the encoded columns plus the RID, so for a key of `k_c` column bytes the tree behaves as a chapter 8 tree with keys of

```
k = k_c + 8        (RID budget)
c = floor((P - 32) / (k + 16))              leaf entries a leaf can hold
f = floor((P - 32) / (k + 12)) + 1          children an internal node can hold
height <= ceil(log_{f/2}(N)) + 1
```

where `P` is the page size and `N` the number of entries (one per row). The formulas are chapter 8's, with the RID folded into the key; the eight bytes are a budget, and your RID may take six. An `INTEGER` column has `k_c = 9`, so `k = 17`: at `P = 4096` that is `c = 123` and `f = 141`, the bound allows height 4 for 100,000 rows, and a tree built by inserts has height 3. At `P = 1024`, `c = 30`, `f = 35`, and 30,000 rows need height 4. A `TEXT` key of 20 characters has `k_c = 23`, `k = 31` and `c = 86` at `P = 4096`. Wider keys, lower fanout, more pages.

### 2. A lookup: height plus matches

A **cold** lookup (empty pool, warm catalog) with `m` matching rows does three things: it descends the tree, reads the further leaves that the `m` entries span, and fetches each row from the heap.

```
descent               : height reads (the last one is a leaf)
more leaves           : at most ceil(m / floor(c/2)) + 1   (leaves are at least half full; the +1 is
                         the leaf after the last match, which the scan must look at to see the range end)
heap fetches          : m, one page each (rows that were never moved)
reads <= height + 1 + ceil(m / floor(c/2)) + m
```

The typical cost is much lower: **`height + m`**, because the matches fit in the leaf where the descent ended. A unique lookup (`m = 1`) costs about `height + 1`; averaged over many keys it stays within `height + 2`, the extra read being the occasional peek at the next leaf when the match is the last entry of its leaf. At the sizes above that is 4 reads for 100,000 rows, against about 500 pages for a table scan. A lookup that finds nothing costs at most `height + 1` and no heap read. The upper levels are almost always in the buffer pool (chapter 8), so a warm lookup is closer to 2 reads, a leaf and a heap page.

For a **covering** lookup the last term is 0: `reads <= height + 1 + ceil(m / floor(c/2))`, and `heap_reads` is 0. For a **non-covering** lookup `heap_reads = m`.

When `m` is large, the scattered heap fetches dominate: 5,000 matches cost 5,000 heap reads if the rows are spread, where the table has only 2,000 pages in all. That is the point where a scan beats an index, and the reason a planner (chapter 19) uses statistics to estimate `m` before it chooses.

### 3. Write amplification

Every index is another structure to update on every write (Figure 10.7).

![One insert fans out to the heap and one leaf per index](figures/ch10-write-amplification.svg)

*Figure 10.7. An insert into a table with three indexes writes the heap page and one leaf in each index.*

For a table with `i` indexes, a **cold insert** reads the heap page (about 1 to 2 reads) and, for each index, the path of `height_j` pages (+1 for the unique check, which may peek at the next leaf):

```
reads  <= 2 + sum over indexes of (height_j + 1)
writes ~= 1 (heap page) + i (one leaf each) + splits
```

Splits are rare: a leaf splits once every `c/2` or so inserts, so with a flush after each insert the bound on pages written, on average, is `2 + 1.5 i` (2, 3.5 and 6.5 for zero, one and three indexes); typical measured values are about 1.5, 2.8 and 5. **Each index adds about one page write to every insert**, and costs buffer pool space for its hot path. Updates are cheaper when they do not change indexed columns (no index entry moves), but dearer when they do: an update that changes a column indexed twice rewrites two entries (delete and insert) in each tree. Deletes touch every index.

This is why you do not index every column. Index what queries filter or join on, or what a constraint needs. Many systems let you measure an index's use and drop the unused ones.

### 4. Unique checks and refused statements

The unique check is a lookup. It reads the index path that the insert would read anyway, so the extra cost of a unique index over a plain one is at most one more leaf (the peek). A refused statement reads the checks it made and writes nothing, so a refused insert costs about the cold-insert bound; the harness allows 4 reads of slack on top of it, for implementations that check the indexes in a different order or revisit a leaf.

### 5. Building an index

Inserting `N` entries one at a time in scan order costs `N` root-to-leaf descents, mostly pool hits once the tree is hot: about `N` leaf touches and `N / (c/2)` splits. Sorting first and inserting in order turns the writes sequential; bulk loading writes each page once, at the cost of the sort (`2N × passes` page I/Os when it spills, chapter 16). On the 100,000-row test table the difference between the naive and the bulk build is large but not required.

### 6. What real systems do

- **PostgreSQL** keeps every index separate from the heap and points at rows by `(block, offset)`, as you do. Since 8.3 an update that changes no indexed column and fits on the same heap page (a HOT update) creates no new index entries at all, an optimization that makes the stable-RID design pay twice. It builds an index by sorting the heap's keys and loading them bottom-up, and offers `CREATE INDEX CONCURRENTLY` to build without blocking writes.
- **InnoDB** clusters the table by primary key, and every secondary index entry stores the **primary key** instead of an address. A secondary lookup is therefore two tree descents; the benefit is that rows can move (page splits in the clustered tree) without touching any secondary index.
- **SQLite** is the same in spirit: a rowid table is a B-tree on `rowid`, and a secondary index entry is `(key, rowid)`. `WITHOUT ROWID` tables cluster by the declared primary key.
- All three offer covering access (PostgreSQL's `INCLUDE` columns and index-only scans, InnoDB's secondary indexes that implicitly contain the primary key, SQLite's covering-index scans).

### 7. What the harness measures

All costs use the counters of chapter 6, `.index stats` and `heap_reads`: cold lookup reads against the bound of Performance 2 for a unique lookup, a lookup of many matches and an absent key; the average unique lookup against `height + 2`; `heap_reads` equal to `m` or 0; reads below 1% of the file for a lookup in a 100,000-row table; the height and leaf bounds; reads and writes of inserts with 0, 1 and 3 indexes, and writes growing with the index count; zero I/O for refused lookups and zero writes for a refused insert; and the page count after create and drop cycles.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. **Primary keys.** `.table create` accepts a `:pk` suffix on a column and creates a unique index for the primary key.
2. **Table-attached indexes.** `.index create`, `.index drop` and `.index stats`.
3. **`.lookup`**, equality and leftmost-prefix lookup through an index.
4. **`.delete`** and **`.update`** of a row by RID.
5. **Index maintenance** in `.insert`, `.delete`, `.update` and `.table drop`.
6. **`heap_reads`**, a new row in `.stats`.

No new flags. Everything from chapters 1 to 9 keeps working: tables without indexes behave exactly as before, and `.btree` trees are untouched.

### P.2 Commands

Arguments and literals are as in chapter 7. A `<rid>` is `<page>:<slot>`.

| Request | Effect and response |
|---|---|
| `.table create <name> <col>:<TYPE>[:pk] ...` | As in chapter 7; a column may end in `:pk` (the exact lowercase word). The `:pk` columns, in column order, form the **primary key**. Response `OK`. |
| `.index create <name> <table> <col>[,<col>...] [unique]` | Creates an index on the listed columns, in that order, and fills it from the rows the table already has. The word `unique` makes it unique. Response `OK`. |
| `.index drop <name>` | Removes the index and returns its pages. Response `OK`. |
| `.index stats <name>` | Four row lines `height=<n>`, `nodes=<n>`, `leaves=<n>`, `entries=<n>`, then `OK`. |
| `.lookup <table> <index> <value>...` | Rows whose leading index columns equal the values (one value per leading column, from one up to all). One row line `\| <rid>\|<col1>\|<col2>\|...` per match, with **all** the table's columns in table order after the RID, then `OK <n> rows`. |
| `.delete <table> <rid>` | Removes the row and its entries. Response `OK`. |
| `.update <table> <rid> <value>...` | Replaces the row at `<rid>` with the given values (one per column, as `.insert`). The RID does not change. Response `OK`. |
| `.insert <table> <value>...` | As in chapter 7, and now also adds an entry to every index of the table. Response `OK <rid>`. |
| `.table drop <name>` | As in chapter 7, and also drops every index of the table. |

Details.

1. **Primary key.** The index created for it is named `<table>_pk`, is unique, and covers the `:pk` columns in column order. A `NULL` in a primary key column is refused. `.table describe` is unchanged and does not show the key. A table with no `:pk` column has no primary key. `.table create` is refused with `ERR name` if an index named `<table>_pk` already exists and the table would have a primary key; nothing is created. A `:pk` suffix is a syntax error if it is not exactly `pk`, or repeated.
2. **Index names.** An index name follows the identifier rules of table names (chapter 7) and is unique among all indexes of all tables. It does not clash with a `.btree` name or a table name.
3. **Index columns.** At least one column; names separated by `,` with no spaces; each must exist in the table; none twice.
4. **Build.** `.index create` indexes the rows the table holds, as `.insert` would have. If `unique` is given and two rows already hold equal non-`NULL` column values, the answer is `ERR constraint` and no index exists afterwards. If a key is larger than a quarter page, `ERR capacity` and no index exists. The fourth word, if present, must be exactly `unique`: `hash` comes in chapter 11, and is `ERR syntax` now.
5. **Entries.** An index has **one entry per live row**, whether or not a column is `NULL`. `.index stats` reports `entries` equal to the table's row count at every moment, `height` and the others as for `.btree stats`.
6. **Uniqueness.** In a unique index (or a primary key), a row is refused if another row has equal values in all the index's columns and none of them is `NULL`. Rows with a `NULL` among the columns never conflict. For `REAL`, `-0.0` and `0.0` are equal; `TEXT` is compared by its UTF-8 bytes.
7. **`.lookup` values.** A value is a literal of the column's type; an INTEGER literal is accepted for a REAL column (chapter 2's only implicit coercion). A `NULL` value matches nothing: `OK 0 rows`. More values than the index has columns is `ERR type`.
8. **`.lookup` order.** Rows come in **index order**: by the index's columns in order (`NULL` first, then ascending in the key encoding's order: numeric, `false` before `true`, UTF-8 bytes), and rows that are equal in all columns by RID (page, then slot).
9. **`.lookup` row format.** `| <rid>|<col1>|...|<coln>`: the RID, then every column of the table in table order, in the canonical cell format of `.scan` (`\N` for `NULL`, `|` escaped as `\|`).
10. **Covering.** If the index holds every column of the table, `.lookup` does not read the heap (`heap_reads` does not change); otherwise it reads each matching row from the heap and adds one to `heap_reads` per row.
11. **`.update` and `.delete`** take the RID of a **live row of that table**. A RID that is not one (deleted, never allocated, on a page that belongs to another table) is `ERR name`. After `.update`, `.lookup` finds the row by its new values and no longer by its old ones, and `.scan` shows the new values; the RID is unchanged.
12. **`heap_reads`.** `.stats` gains the row `heap_reads=<n>` after `dirty_writes`. It counts rows fetched from the heap by `.lookup`; `.stats reset` zeroes it. Nothing else changes it.

### P.3 Structure and storage

1. **Persistence.** Primary keys, indexes (with their uniqueness) and their entries survive a graceful restart, and `kill -9` after `.pool flush`. A dropped index stays dropped. Constraints are still enforced after a restart. Nothing is promised for a crash without a flush until chapter 20.
2. **Where indexes live.** In the same data file as everything else, in pages from the allocator of chapter 3, through the buffer pool. Index metadata is in the catalog. Nothing about the format is byte-exact.
3. **Consistency.** At the end of every command, the heap and every index of the table describe the same rows: each live row has one entry in each index, and no other entries exist.
4. **Atomicity of a refusal.** A command refused with an error changes nothing: no heap row, no entry in any index, no new index, no leaked page. For `.insert` and `.update` the checks are in P.4.
5. **Key size.** As in chapter 8, encoded column bytes up to `floor(P / 8)` must be accepted, and an index key (the encoded columns, with or without the RID you add) larger than `floor(P / 4)` bytes must be refused with `ERR capacity`. In between is your choice and is not tested.
6. **Pages.** Pages of dropped indexes and dropped tables go back to the allocator and are reused before the file grows: after repeated cycles of create, fill and drop, `.page count` stops growing (it is at most its value after the second cycle plus 4 for tables and plus 2 for indexes). Failed builds leak nothing (at most 4 pages in total after ten failures).
7. **Pool.** All commands work with `--pool-size 8` and trees of height up to 4, and leave no frame pinned.

### P.4 Errors

Check in this order; the first that applies decides. An error response has no row lines, the process keeps running, and nothing changes (P.3.4).

1. **`ERR syntax`.** A wrong number of arguments; a bad identifier; a column list that is empty, has an empty element or repeats a column; a fourth word of `.index create` that is not `unique`; an argument that is not a literal or an unterminated string; a RID that is not `<page>:<slot>`; `.index` with a missing or unknown subcommand; a column suffix other than `:pk`. Decided before any name is looked up.
2. **`ERR name`.** The table, the index or a column does not exist; an index of that name already exists (`.index create`, or `<table>_pk` for `.table create`); the index belongs to another table (`.lookup`); the RID is not a live row of the table (`.delete`, `.update`).
3. **`ERR type`.** `.lookup`: more values than index columns, or a value of the wrong type. `.insert` and `.update`: arity or value types, as in chapter 7. `.table create`: an unknown column type.
4. **`ERR capacity`.** An index key would exceed `floor(P / 4)` bytes (`.insert`, `.update`, `.index create`). The key of *every* index is checked before any constraint is, so a row that is oversized for one index and violates another's unique constraint is `ERR capacity`.
5. **`ERR constraint`.** A unique index or primary key would be violated, or a primary key column is `NULL` (`.insert`, `.update`); existing rows already violate a unique index (`.index create`); an attempt to drop an index that belongs to a primary key (`.index drop <table>_pk`).

The checks of `.insert` and `.update` are all made before the first write. `.lookup` of a name or type error reads nothing.

### P.5 I/O costs and space

Measured after `.pool clear` and `.stats reset`, with the catalog warm (the harness issues one lookup after each start). `k = k_c + 8`, `c`, `f` and `height` (from `.index stats`) as in Performance 1; `m` is the number of matches; `i` the number of indexes of the table.

| Command | `disk_reads` | `disk_writes` | `heap_reads` |
|---|---|---|---|
| `.lookup`, cold, not covering, `m` matches | at most `height + 1 + ceil(m / floor(c/2)) + m` | 0 | `m` |
| `.lookup` on a unique or primary key index, `.pool clear` and `.stats reset` before each of 300 random keys, mean | at most `height + 2` | 0 | 1 |
| `.lookup`, cold, covering, `m` matches | at most `height + 1 + ceil(m / floor(c/2))` | 0 | 0 |
| `.lookup` of an absent key | at most `height + 1` | 0 | 0 |
| `.lookup` in a table of 100,000 rows (page size 4096) | at most `height + 3`, under 1% of the file's pages | 0 | |
| `.insert` into a table with `i` indexes, `.pool clear` and `.stats reset` before each of 200 inserts, mean | at most `2 + sum(height_j + 1)` | | |
| the same, then `.pool flush`: pages written, averaged | | at most `2 + 1.5 i` | |
| `.insert` refused with `ERR constraint` | at most `2 + sum(height_j + 1) + 4` | 0 | |
| `.lookup`, `.index create/drop/stats`, `.delete`, `.update` refused with `ERR syntax`, `ERR name` (unknown table, index or column, or a RID past the end of the file) or `ERR type` | 0 | 0 | 0 |

Space, for a table of `N` rows and an index on columns of `k_c` encoded bytes:

- `entries = N`, always.
- `height <= ceil(log_{f/2}(N)) + 1` and `leaves <= ceil(N / floor(c/2))`, for an index maintained by inserts. After deletes, the bounds of chapter 9 (`m_min`) apply.
- Writes grow with the number of indexes: the average of the `.insert` row above is larger for 3 indexes than for 1, and for 1 than for 0.

### P.6 Interaction with earlier chapters

1. `.insert` into a table without indexes behaves as in chapter 7. `.scan` shows rows exactly as inserted or updated, whatever the indexes.
2. `.table describe`, `.table list` and everything of chapters 1 to 9 keep their behavior. The `.stats` of chapter 6 gains `heap_reads` after the existing rows.
3. `.btree` trees and indexes do not share names or pages. `.pool flush` and `.pool clear` cover index pages.
4. SQL arrives in Part IV. `CREATE INDEX`, `DROP INDEX` and `CREATE TABLE ... PRIMARY KEY` will call the code you wrote here; chapter 15 maps `INSERT`, `UPDATE` and `DELETE` onto the same maintenance steps.

### P.7 Example session

Fresh data directory. Lines starting with `#` are annotations. Your RIDs, and the pool counts in `.stats`, may differ.

```
> .table create people id:INTEGER:pk name:TEXT age:INTEGER city:TEXT
OK
> .insert people 1 'ann' 30 'oslo'
OK 9:0
> .insert people 2 'bob' 25 'rome'
OK 9:1
> .insert people 3 'cy' 30 'oslo'
OK 9:2
> .insert people 4 'dee' NULL 'rome'
OK 9:3
> .index create by_name people name
OK
> .index create by_city_age people city,age
OK
# the primary key index is called people_pk
> .lookup people people_pk 3
| 9:2|3|cy|30|oslo
OK 1 rows
> .insert people 3 'dup' 1 'x'
ERR constraint: duplicate key in unique index people_pk
# leftmost prefix, then the full key
> .lookup people by_city_age 'oslo'
| 9:0|1|ann|30|oslo
| 9:2|3|cy|30|oslo
OK 2 rows
> .lookup people by_city_age 'rome'
| 9:3|4|dee|\N|rome
| 9:1|2|bob|25|rome
OK 2 rows
> .lookup people by_city_age 'rome' 25
| 9:1|2|bob|25|rome
OK 1 rows
# NULL is never equal to anything
> .lookup people by_city_age 'rome' NULL
OK 0 rows
# update moves the entry; the RID stays
> .update people 9:1 2 'bobby' 26 'rome'
OK
> .lookup people by_name 'bob'
OK 0 rows
> .lookup people by_name 'bobby'
| 9:1|2|bobby|26|rome
OK 1 rows
> .stats reset
OK
> .lookup people by_name 'bobby'
| 9:1|2|bobby|26|rome
OK 1 rows
> .stats
| disk_reads=0
| disk_writes=0
| pool_hits=2
| pool_misses=0
| evictions=0
| dirty_writes=0
| heap_reads=1
OK
> .delete people 9:3
OK
> .index stats by_name
| height=1
| nodes=1
| leaves=1
| entries=3
OK
> .index drop people_pk
ERR constraint: the primary key index people_pk cannot be dropped
> .table drop people
OK
> .lookup people by_name 'ann'
ERR name: no such table: people
```

### P.8 What you must keep working

Everything chapters 1 to 9 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 10` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 10
```

Use `--through 10` to include chapters 1 to 9. The tests are in `harness/chapters/ch10/`: four `.dbt` scripts and three Python files, 20 tests in all. The randomized tests are seeded (`--seed N` replays a run). The slowest is the 100,000-row test, which takes about half a minute against a Python implementation and a few seconds in a fast language. Because the test scripts cannot know your RIDs, a `.dbt` file writes `<rid>` in a cell where the database chooses the RID.

| Test | What it checks |
|---|---|
| `basic` | Primary key, secondary, composite and unique indexes; equality and prefix lookups; lookup order; `NULL` never matching; covering and non-covering `heap_reads`. |
| `errors` | The classification of P.4, every case and its order; nothing changes. |
| `unique` | A violation of the first, middle and last unique index leaves no partial state; `NULL` in unique indexes; a failed unique build leaves no index. |
| `restart` | Indexes, primary keys, constraints and drops survive restarts; a table drop takes its indexes; names are reusable. |
| `test_model.test_random_dml_matches_the_model` | 3,000 seeded inserts, updates and deletes over a primary key, two unique indexes and three plain ones; refusals predicted by the model; scan, `entries` and random lookups every 250 steps. |
| `test_model.test_random_dml_with_a_tiny_pool_and_restarts` | The same with 8 frames and a restart every 300 steps. |
| `test_model.test_an_index_built_over_existing_rows_equals_an_incremental_one` | Same rows, indexes created before and after: equal lookups and entry counts; both match the model. |
| `test_model.test_refused_statements_leave_no_partial_state` | 120 refused inserts and updates, each violating the primary key, the first, a middle or the last unique index; heap rows and every index's entries are unchanged. |
| `test_model.test_composite_prefix_lookups_and_ordering` | 3-column index with `NULL`s, extreme integers, `-0.0`, texts that are prefixes of each other; prefixes of 1 to 3 columns against the model, in order; too many values; `NULL` value. |
| `test_model.test_delete_and_update_by_rid` | Growing, shrinking and same-value updates keep RIDs and entries; deletes; RIDs of dead rows, other tables and nowhere. |
| `test_model.test_keys_larger_than_a_quarter_page_are_refused` | `ERR capacity` for insert, update and build, with no partial state. |
| `test_costs.test_a_cold_lookup_costs_height_plus_matches` | P.5 rows 1, 2 and 4 on 30,000 rows at page size 1024. |
| `test_costs.test_covering_lookups_do_not_touch_the_heap` | P.5 row 3 and `heap_reads` rules. |
| `test_costs.test_a_hundred_thousand_rows_and_the_height_bound` | P.5 row 5 and the space bounds at 100,000 rows. |
| `test_costs.test_inserts_pay_for_each_index` | P.5 rows 6 and 7, and writes growing with the number of indexes. |
| `test_costs.test_refused_and_failing_commands_write_nothing` | P.5 rows 8 and 9. |
| `test_costs.test_dropping_indexes_and_tables_returns_their_pages` | P.3.6. |
| `test_persistence.test_indexes_survive_graceful_restarts` | P.3.1: restarts, constraints after a restart, a dropped index, a re-created one. |
| `test_persistence.test_flushed_indexes_survive_a_crash` | P.3.1: `.pool flush`, `kill -9`. |
| `test_persistence.test_table_and_index_catalogs_with_many_indexes` | Eight tables, sixteen indexes, interleaved writes, restart, one table dropped. |

### Debugging tips

- **A lookup returns the right rows in the wrong order.** Ties must sort by RID, and the RID bytes in the key must be big endian; a little-endian RID sorts by the low byte of the page number first (page 256 before page 1). Check with two rows of equal key whose RIDs are on pages 1 and 256.
- **`.lookup t idx 'oslo'` also returns `'oslo2'`.** You are matching a prefix of the *characters* and not of the encoded columns. Build the prefix with the same `.encode_key` code (terminator included) and compare bytes.
- **A prefix lookup misses rows.** Your upper bound is too small. Scan from `P` to `P` followed by `0xFF` bytes, and filter with `startswith(P)`.
- **A unique violation leaves a row in `.scan`.** You inserted into the heap before you checked the indexes. Validate everything first.
- **An update leaves the old entry.** You deleted the old entry using the new key, or compared keys without the RID. Compute the old key from the *old* row, which you must read before you write.
- **`entries` is off by a few after updates.** The update changed a key, the delete of the old entry failed silently (wrong bytes), and the insert of the new entry succeeded. Make the tree delete report whether it found the entry, and treat "not found" as a bug.
- **Rows with `NULL` are missing from the index.** They must be indexed; only the unique check skips them.
- **A lookup of a `REAL` column misses `-0.0`.** Use the chapter 2 encoder for the lookup value, so `-0.0` and `0.0` become the same bytes.
- **`heap_reads` is not 0 for a covering lookup.** Test the rule on *columns* (every column of the table in the index), not on the index's name or width.
- **The page count grows across create/drop cycles.** Dropping an index must free every node of its tree, not just the root, and must remove the catalog row.
- **The catalog forgets an index after a restart.** The root page ID changed in a split, and you wrote the catalog row only at creation.
- **Use `--seed N`** to replay a random run exactly, `--keep-data` to look at the file, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Index-only scans with projections.** Let `.lookup` take a column list and use an index that holds just those columns. Chapter 18 builds on exactly this.
- **Include columns.** Add payload columns to an index entry that are not part of the key (PostgreSQL's `INCLUDE`), so a covering index need not be sorted by them.
- **Prefix compression.** Consecutive keys share a long prefix; store each leaf entry as a shared-prefix length plus the new bytes (WiredTiger, MyISAM packed keys and RocksDB blocks do variants of this). Measure the fanout gain on a `TEXT` index.
- **Partial and expression indexes.** Index only the rows where a predicate holds, or the value of an expression; both need chapter 14's binder to evaluate.
- **Sorted builds.** Replace one-at-a-time insertion in `.index create` by sort then bulk load, using chapter 16's external sort for tables bigger than memory. Plot build time against `N`.
- **HOT-style updates.** Skip the index update when the new row has the same key *and* stays on the same page. Count the writes saved on an update-heavy workload.
- **Reading.** Graefe, "Modern B-Tree Techniques" (2011), the chapters on non-unique keys and composite keys; the PostgreSQL documentation on index-only scans and `src/backend/access/nbtree/README` on duplicate keys and posting lists; the SQLite file-format document's section on index B-trees.
