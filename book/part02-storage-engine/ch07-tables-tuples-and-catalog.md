# Chapter 7. Tables, Tuples, and the System Catalog

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch07-architecture.svg)

*Figure 7.1. The ByoDB architecture. This chapter adds tables and the catalog to the access-methods layer, turning heaps of bytes into named, typed tables.*

Chapters 4 to 6 gave you a stack that stores and caches records: slotted pages, a heap file that addresses its records by RID, and a buffer pool under both. It stores bytes. It has no idea what the bytes mean, and it has exactly one heap, which belongs to the `.heap` commands of chapter 5.

This chapter adds meaning. A **table** has a name, an ordered list of typed columns, and a heap of rows. The definitions of all tables are **metadata**, data about data, and they must be stored somewhere. The answer database systems give is the one that makes them elegant: store them in the database itself, in tables, using the same heaps and pages as everything else. That raises a chicken-and-egg question (how do you find the table that describes the tables?) and this chapter answers it. By the end you can create tables, insert typed rows, scan them, drop them and get their pages back, and the whole thing survives a restart. SQL text arrives only in Part IV, so for now the commands are meta-commands. Part III will hang indexes on these tables, and Part V will run queries over them.

## Goals

By the end of this chapter you will be able to:

- explain what a system catalog holds, and why it is stored in the database's own tables;
- bootstrap the catalog from a fixed place in page 0, and find every table from there;
- store a table as a heap of rows in the encoding of chapter 2, and check each row against the table's schema before anything is written;
- create and drop tables so that dropped pages are reused and the file stops growing;
- cache catalog lookups, and say what the cache costs and saves;
- implement `.table create|list|describe|drop`, `.insert` and `.scan`, and predict their page I/O.

## Concepts

### 1. Data about data

Until now every command carried its own interpretation. `.heap insert` took hex because the heap did not care what the bytes were. `.encode_row INTEGER,TEXT 1 'ann'` took the column types in the request because the codec of chapter 2 had no other way to learn them. A real database cannot work like that. A row of a table `users` is a few bytes of encoded values, and nothing in those bytes says that the first is an INTEGER, that the second is TEXT, or that the table has a second column at all. The knowledge lives outside the row, in the table's **schema**.

The **system catalog** (also called the data dictionary) is the place where schemas are kept. For this chapter it holds, for each table:

- the table's **name**;
- the table's **columns**, in order, each with a name and a type;
- the table's **root**: where its rows live, here the directory page of its heap (chapter 5).

Later chapters add to it: chapter 10 records indexes and the columns they cover, chapter 19 records statistics. Whenever a layer needs to know what exists, it asks the catalog.

### 2. The catalog is made of tables

You could keep the schemas in a separate file in some format of your own: a text file, a serialized blob. Some small systems do. It has two drawbacks that grow with the system. The file needs its own code for reading, writing and crash-safe replacement. And its changes are not covered by the machinery that protects everything else: the buffer pool, and from chapter 20 the log. A table change and its catalog entry should survive or vanish together.

The standard solution is **self-hosting**: the catalog is a set of ordinary tables stored in ordinary heaps in the database file. PostgreSQL calls them `pg_class` and `pg_attribute`; SQLite has one called `sqlite_master`; InnoDB kept `SYS_TABLES` and `SYS_COLUMNS` until MySQL 8.0 moved its dictionary into ordinary InnoDB tables of the `mysql` schema. Whatever can store a table can store the catalog, and the catalog gets caching, space reuse and (later) logging for free.

ByoDB uses two catalog tables. Figure 7.2 shows how a table `users(id INTEGER, name TEXT, score REAL, ok BOOLEAN)` appears in them.

![Two catalog tables: sys_tables with one row per table and sys_columns with one row per column, joined by table id](figures/ch07-catalog-rows.svg)

*Figure 7.2. A table as catalog rows. The thick rows describe `users`: one row in `sys_tables` and one row per column in `sys_columns`, tied together by the table id. Another table, `orders`, has its own rows.*

| Catalog table | Columns | One row per |
|---|---|---|
| `sys_tables` | `id INTEGER`, `name TEXT`, `root INTEGER` | table |
| `sys_columns` | `table_id INTEGER`, `ordinal INTEGER`, `name TEXT`, `type TEXT` | column of a table |

The `id` identifies a table inside the catalog; `ordinal` is the column's position, 0 for the first. Splitting tables and columns, rather than storing one row per table with the column list serialized into a string, is a choice of normal form. A serialized list is shorter to write. But the two-table form follows the relational pattern, needs no parser for the list, and is the shape chapter 14's binder will want when it asks "which tables have a column called `id`?". Either design passes the tests; this chapter describes the two-table one.

Two practical notes. The `id` can be one more than the largest id in use. That reuses the id of a dropped table if it was the newest, which is harmless while the id is used only inside the catalog; a persistent counter is a refinement for the day an id appears elsewhere on disk. And the catalog's own tables are not user tables: they do not appear in `.table list`, they cannot be scanned or dropped by name, and user table names starting with `sys_` are reserved so that no future catalog table can clash with a user's.

### 3. Bootstrapping: where does it start?

The catalog tables are stored in heaps. A heap is found through the directory page recorded in its **root**. User tables keep their root in a `sys_tables` row, but `sys_tables` itself needs a root and no table can hold it. This is the **bootstrap problem**, and the way out is the same as for the free list in chapter 3 and the heap root in chapter 5: put it in a **fixed place that is known without looking anything up**. Page 0 is that place.

![Page 0 holds two root pointers; each leads to a catalog heap; sys_tables rows lead to the heaps of user tables](figures/ch07-bootstrap.svg)

*Figure 7.3. Everything is reachable from page 0. Two fixed pointers locate the catalog heaps; rows of `sys_tables` locate the heap of each user table.*

The recommended layout puts two 4-byte page IDs in page 0, after the file header of Appendix C and the heap root of chapter 5:

| Offset in page 0 | Size | Content |
|---|---|---|
| 0 to 19 | 20 | the file header (Appendix C) |
| 32 | 4 | root of the chapter 5 heap (as recommended there) |
| 36 | 4 | directory page of the `sys_tables` heap; 0 means "not created yet" |
| 40 | 4 | directory page of the `sys_columns` heap; 0 means "not created yet" |

The harness checks none of these bytes; they are yours to choose. Treat them as an example of the principle: a bounded number of fixed locations, each one a root.

**Lazy bootstrap.** A database that never held a table should not own catalog pages. Creating the catalog's two heaps at the first `CREATE`, not at startup, keeps a fresh file at one page (the header), as chapter 3 promised, and makes the empty case simple: if both roots are 0, there are no tables. The rule is easy to break by accident, so the harness checks it (P.3.4): reading commands on an empty database allocate nothing.

**Startup.** On the first command that needs the catalog (not necessarily at process start) read the two root pointers; if non-zero, scan both heaps and build the in-memory catalog of section 7. After that the pages are needed only to make changes durable.

### 4. Names, types and nullability

A schema is only useful if its parts have rules. Chapter 7 fixes the following; later chapters tighten or extend them.

- **Identifiers.** A table or column name is 1 to 64 characters, each an ASCII letter, digit or underscore, not starting with a digit. Anything else is `ERR syntax`. Names are **case-sensitive** here: `users` and `Users` are two tables. Chapter 12 will make the SQL tokenizer fold unquoted identifiers to one case before they reach the catalog; the catalog never guesses.
- **Reserved names.** A table name starting with `sys_`, in any letter case, is `ERR name`.
- **Uniqueness.** Two tables with the same name, or two columns of one table with the same name, are `ERR name`.
- **Types.** The four types of chapter 2: INTEGER, REAL, TEXT, BOOLEAN. They are written in any letter case in a column definition, and always printed in upper case. Any other word is `ERR type`.
- **Nullability.** Every column may hold NULL. Constraints (`NOT NULL`, `PRIMARY KEY`) arrive with the SQL front end and with chapter 10, which will extend the column syntax and the catalog rows; leaving them out now keeps the first version small.

"Not a valid name" and "unknown type" are different categories. A column definition `a:INT` is well formed and names a type the database does not have, so it is `ERR type`; `a-b:INTEGER` is not a well-formed identifier, so it is `ERR syntax`. Section P.5 pins down the full order.

### 5. Tuples: rows checked against a schema

A row of a table is a **tuple**: one value for each column, in column order. The tuple is stored as one record in the table's heap, in the **row encoding of chapter 2**: a null bitmap, then the non-NULL values in column order. Figure 7.4 follows one insert from request to bytes.

![The path of an insert: parse, look up schema, check, encode, heap insert; below, the seven bytes of the encoded row](figures/ch07-tuple.svg)

*Figure 7.4. `.insert users 1 'ann' NULL true`. The values are checked against the schema, then encoded. The bitmap byte `04` says column 2 (`score`) is NULL, so no bytes are stored for it. Nothing in the bytes names a column or a type.*

**Check everything before writing anything.** A tuple is accepted or rejected as a whole. The pipeline parses all literals, looks up the table, checks the arity (the number of values equals the number of columns) and the type of each value, and only then encodes the row and gives it to the heap. A failed insert must leave the table exactly as it was, including its page count. If you check a value after the heap has already stored half of the row, you have to undo the store; chapter 24 builds undo for that purpose, but there is no reason to need it for a plain type error.

**Types are checked, with one implicit conversion.** A value fits a column if:

| Column | Accepts |
|---|---|
| INTEGER | an integer literal in the signed 64-bit range, or NULL |
| REAL | a real or **integer** literal, or NULL (an integer is converted to the nearest double) |
| TEXT | a text literal, or NULL |
| BOOLEAN | `true` or `false`, or NULL |

Nothing else converts: not a REAL into an INTEGER column (which would lose information silently), not a number into TEXT. The INTEGER-to-REAL rule is the single implicit coercion of the whole book (chapter 14 states it again for expressions). A wrong arity is also a type error: the row does not have the type of the table.

**The row can only be read with the schema.** `.scan` must know each column's type to decode the bytes, and the rule "bytes plus schema give values" is why chapter 2 spent so long on the codec. It is also why changing a column's type later is expensive: every stored row would have to be rewritten, or the system must keep several row formats alive. Chapter 7 has no `ALTER TABLE`, so it does not face this, but the performance section returns to it.

A tuple that exceeds a quarter page goes through chapter 5's overflow path without any new code: the heap sees a record of some length and does what it does. Your table layer must not assume a row fits in a page, and the harness checks 300 KB rows.

The **RID** that `.insert` answers is the heap's: `page:slot`, stable as long as the row lives. Nothing in this chapter updates or deletes a row (`.update` and `.delete` arrive with chapter 10, and SQL `UPDATE` and `DELETE` with chapter 15), but the RID is what they will name, and `.insert` reports it now so the tests of later chapters can use it.

### 6. Creating and dropping tables

Creating a table is a short sequence, shown on the left of Figure 7.5.

![Create writes the directory page, the column rows, then the table row; drop deletes the catalog rows first and returns all pages to the free list](figures/ch07-create-drop.svg)

*Figure 7.5. Left, `.table create`; right, `.table drop`. Create writes the table row last, drop deletes it first, so a half-finished operation is never visible to readers of the catalog (crash safety itself comes with the log, chapters 20 and 21). The freed pages join the free list of chapter 3.*

```
create(name, columns):
    validate name and columns                    # syntax, type, name errors; touches nothing
    root  <- allocate a page and make it an empty heap directory
    id    <- 1 + largest id in sys_tables, or 1
    for each (position, column) in columns:
        insert (id, position, column.name, column.type) into sys_columns
    insert (id, name, root) into sys_tables
    add the table to the in-memory catalog
```

The order has a reason. A reader of the catalog finds tables through `sys_tables`, so the row that makes the table visible is written **last**. In the program's own view, a partially executed create is therefore never visible to readers of the catalog: extra `sys_columns` rows or an allocated page with no table are wasted space, not corruption. The ordering gives no on-disk guarantee yet, though. Today the buffer pool decides when each page reaches the disk, and a crash can leave any mixture (a `sys_tables` row whose column rows were never written, or, after a drop, a catalog row that still points at freed pages). The ordering only pays off once chapter 20 logs the steps in this order. Chapter 7 does not promise crash atomicity.

Dropping reverses it. The rows come out of `sys_tables` first, so the table disappears from view, then out of `sys_columns`. Then the table's pages are **returned to the free list**: every heap page, every overflow chain chunk, every directory page. This last step is the expensive one. A heap's pages are found through its directory, but an overflow chain is found only through the stub in some record, so the code must visit every heap page and look for stubs. The cost is proportional to the size of the table, one pass over each page, as the performance section counts.

Why free pages? Without it, a script that creates, fills and drops a table a thousand times would leave a file a thousand tables long. With it, the second table takes the first one's pages: chapter 3's allocator hands out free pages before it extends the file. The file never shrinks, because chapter 3's free list has no way to truncate, but it stops growing. This is the property the harness measures with `.page count`.

### 7. Caching the catalog

Every table command begins with "which table is this?". Done by scanning the catalog heaps each time, that is a read of every catalog page, and the work grows with the number of tables.

![Uncached lookups read the catalog pages on every command; cached lookups cost nothing and only DDL touches the catalog pages](figures/ch07-catalog-cache.svg)

*Figure 7.6. The cost of a lookup. Uncached, every command reads the catalog pages. Cached, a lookup is a dictionary access in memory; the data page is the only page read.*

The cure is the obvious one: keep the catalog in memory. After the first command that needs it, the process holds a dictionary from table name to a small record: id, root, column names and types, and an open handle on the table's heap (chapter 5's directory, with its free-space map, which is itself a cache of pages). Lookups cost no page access. The catalog pages still matter, as the durable copy: DDL writes them and updates the dictionary in the same step, and a restart rebuilds the dictionary from them.

Rules that keep the cache honest:

1. **The pages are the truth.** The cache holds nothing the pages do not hold, so it can be dropped and rebuilt at any time. If your tests ever disagree after a restart, the cache had something the pages lacked.
2. **Write-through.** DDL changes pages and cache together, in an order that leaves both consistent if the statement fails midway. Validate first, then change.
3. **Single process, single copy.** With one process there is nothing to invalidate. Chapter 25 adds several sessions, which are still one process and so one cache, but then DDL has to coordinate with running statements. A replica (chapter 22) applies catalog changes as page changes, and must rebuild its cache when it sees them.

The cache also makes the harness's cost checks possible. After one warm-up command, `.table list` and `.table describe` cost zero page I/O even when the buffer pool is empty, because they never look at a page.

### 8. Tables next to the older commands

The `.heap` commands of chapter 5 address a single anonymous heap, whose root was recorded at offset 32 of page 0. That heap stays. Chapter 7 does **not** turn it into a table or make `.heap` take a table name, because the tests of chapter 5 must keep passing unchanged. It is simply a different heap, reached through a different root, and the two coexist. The only requirement is that your heap code can serve many heaps: it takes the root of the heap it works on as a parameter, which is how chapter 5 suggested you write it. A table's heap is created by allocating a directory page and handing its page ID to that code.

The raw commands of chapters 3 and 4 (`.page alloc`, `.page free`, `.page write`, `.slot ...`) work on pages directly and would happily overwrite a table's pages. They stay available, and the harness never mixes them with tables.

## Performance

### 1. Row width and rows per page

A scan of a table reads every page of its heap, so **the number of pages is the cost of a scan**, and the number of pages is the number of rows divided by the number of rows per page. The row width decides the second number. Using the chapter 4 budget of 64 bytes per page and 8 bytes per slot (the harness uses exactly this):

```
rows_per_page = floor((P - 64) / (s + 8))      s = encoded row size in bytes, P = page size
pages         = ceil(N / rows_per_page)
```

The size `s` is the chapter 2 encoding: `ceil(columns / 8)` bytes of null bitmap, then for each non-NULL value 1 to 10 bytes for an INTEGER (a zigzag varint, so small numbers are short), 8 for a REAL, 1 for a BOOLEAN, and the length prefix plus the UTF-8 bytes for TEXT.

A worked example at P = 4096. A table `(id INTEGER, name TEXT, score REAL, ok BOOLEAN)` with names of 10 characters and no NULLs has rows of 1 (bitmap) + 1 + 11 + 8 + 1 = 22 bytes while the ids stay under 64. A million distinct ids need up to 3 bytes each, so take 24 bytes: `floor(4032 / 32) = 126` rows per page, and a million rows take about 8,000 pages, 32 MB. Changing `score` from REAL to a 20-byte TEXT makes the row 37 bytes, 89 rows per page, and about 11,200 pages. Width is a design decision with a measurable price, and a cheap one to analyse by hand.

Three consequences are worth keeping in mind.

- **Overflow cliff.** A row longer than P/4 (1 KiB at 4 KiB pages) leaves the page and goes to an overflow chain, so reading it costs at least one more I/O, and the heap page keeps only a stub. A table whose rows are mostly large behaves very differently from one whose rows are mostly small. Real systems have the same cliff: PostgreSQL moves values over about 2 KB out of line ("TOAST"); InnoDB stores long values in separate overflow pages.
- **Hot and cold columns.** If 5% of the queries read a large TEXT column and the rest read three small ones, splitting the table in two (vertical partitioning) makes the common scans several times cheaper. Column stores take the idea to its limit and store each column on its own pages.
- **Per-record overhead.** At 8 bytes per slot plus a little per record, a table of tiny rows spends a visible share of its space on overhead. A row of one small INTEGER is 2 bytes of data and 8 of slot.

### 2. Catalog lookups

Without a cache, a lookup scans both catalog heaps: `C` pages, with `C` growing in proportion to the number of tables and columns. A catalog row is some 25 bytes with its slot, so 100 tables of 5 columns need about seven catalog pages, and a command whose data page is cold would cost eight reads instead of one. With a cache, a lookup is `O(1)` memory work (a hash lookup) and no page I/O; the catalog is `O(tables × columns)` in memory, a few hundred bytes per table.

The cache is cheap to the point that no real system does without one. PostgreSQL has a `relcache` (parsed table descriptors) and a `syscache` (catalog rows by key), invalidated by messages when another session changes the catalog. SQLite parses the schema once per connection and re-parses it only if a schema cookie in the file header changes, which is how it notices that another process altered the schema. InnoDB keeps a dictionary cache. Each has an invalidation story because each has more than one process; ByoDB's single process does not, until replicas appear.

### 3. The cost of schema changes

`.table create` is cheap: one page for the directory (the first insert later allocates the first data page), and a few catalog rows, typically two catalog page reads and writes. The catalog pages are hot, so with the pool they cost almost nothing.

`.table drop` is **proportional to the table**: one visit per page, either reading it (to find overflow stubs) or writing it (to put it on the free list). The harness bounds it at 5 I/Os per page plus a constant. The free list of chapter 3 is a linked list threaded through free pages, and each `free` also rewrites the header, which is why the constant per page is not 1. A real system can do much better. PostgreSQL stores each table in its own file, so a drop is a file deletion and the cost to the database is one catalog change; the operating system reclaims the space. A single-file design like SQLite's or ByoDB's must hand pages back one at a time (SQLite's free list keeps many page numbers in each trunk page, so it frees pages in bulk with far less I/O than a one-page-at-a-time list).

Changing a table after the fact, `ALTER TABLE`, which ByoDB does not build, shows why the schema and the stored rows are tied. Adding a nullable column can be a catalog-only change if the row codec treats a short row as having NULLs at the end: old rows are read with the old column count and no row is touched. Changing a column's type, or removing a column from the middle, rewrites every row, an `O(table)` operation. PostgreSQL's fast `ADD COLUMN ... DEFAULT` and its table-rewriting `ALTER COLUMN TYPE` illustrate the two cases.

### 4. Space amplification of small tables

A table with one row owns at least two pages in this design: the directory and one data page. Empty, it owns the directory page. At 4 KiB that is 8 KiB for a table that could hold 20 bytes. A hundred small tables are 200 pages, 800 KiB, plus the catalog's own pages (about seven, as computed above); the harness's test with 100 tables does not bound this, but you will notice it. It is a price of the heap design (a directory page per heap), and a reason some systems share one file page between several tiny tables or store a tiny table's rows directly in the catalog page.

### 5. What the harness measures

Space: `N` rows occupy at most `1.15 × ideal + 8` pages, where `ideal = ceil(N / rows_per_page)` from the formula above. The slack of 8 pays for page 0, two catalog heaps of two pages each, the table's directory and one partly filled page. Cost checks use `.stats` after `.pool clear` and `.stats reset`, with the bounds in P.6: with the catalog cached, a cold insert reads about one page (a data page), a cold scan reads each page of the table once, and a drop touches each page a small constant number of times.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **catalog** and a **typed table layer**, and the meta-commands `.table create`, `.table list`, `.table describe`, `.table drop`, `.insert` and `.scan`. No new flags and no new `.stats` keys. Everything of earlier chapters keeps working.

### P.2 Names, types and values

1. **Identifiers.** A table or column name matches `[A-Za-z_][A-Za-z0-9_]*` and has at most 64 characters. Names are case-sensitive and compared byte for byte.
2. **Reserved.** A table name that starts with `sys_` in any letter case is reserved (`ERR name`). There is no way to address a catalog table.
3. **Types.** `INTEGER`, `REAL`, `TEXT`, `BOOLEAN`. In `.table create` any letter case is accepted (`text`, `Text`); every output prints upper case. Every column accepts NULL.
4. **Values.** `.insert` takes the literals of chapter 2: `42`, `-3.5`, `1e3`, `'text'` with `''` for a quote, `x'hex'` for TEXT, `NULL`, `true`, `false`. An INTEGER literal is accepted for a REAL column and stored as a REAL. Nothing else converts. An INTEGER literal must fit 64 bits, a REAL must be finite (`1e999` does not fit), and the bytes of an `x'hex'` literal must be valid UTF-8.
5. **Output format.** Rows printed by `.scan` use the canonical value format of §4.2 of the contract: columns separated by `|`, NULL as `\N`, TEXT with `\`, `|` and newline escaped, INTEGER in decimal, REAL in shortest round-trip form (the harness compares REALs with relative tolerance 1e-9), BOOLEAN `true` or `false`.

### P.3 The catalog and storage

1. A table, its schema and its rows survive a graceful shutdown (`.exit` or end of input), whose flush covers the catalog as well, and `kill -9` after `.pool flush`. Nothing is promised for a crash without a flush until chapter 20.
2. A table created and then dropped does not exist after a restart; a dropped name can be created again with a different schema, and the new table has no rows.
3. There is no limit on the number of tables below what the file can hold; the harness uses 100. A table has at least one column.
4. **Lazy catalog.** In a database where no table has ever been created, `.table list`, `.table describe`, `.table drop`, `.scan` and `.insert` (all with their usual answers) allocate no pages: `.page count` stays 1.
5. **Reclaiming.** `.table drop` returns every page of the table (heap pages, directory pages and overflow chains) to the free list of chapter 3. Pages are reused before the file grows, as chapter 3 already requires, so the page count stops growing in a loop of create, fill and drop.
6. **Rows.** A row may be larger than a page; it goes through the overflow path of chapter 5. The harness inserts a TEXT value of 300,000 bytes.
7. **The chapter 5 heap.** `.heap` commands keep addressing the one anonymous heap, independent of tables: its records never appear in `.scan`, table rows never appear in `.heap scan`, and dropping a table leaves it untouched.

### P.4 Commands

Arguments are separated by one or more spaces or tabs, except that a quoted literal may contain spaces. Subcommand names are lower case.

| Request | Effect and response |
|---|---|
| `.table create <name> <col>:<TYPE> ...` | Creates the table. At least one column. Response `OK`, no row lines. |
| `.table list` | One row line `\| <name>` per table, sorted by the bytes of the names, then `OK <n> rows`. |
| `.table describe <name>` | One row line `\| <column>\|<TYPE>` per column, in column order, then `OK <n> rows`. |
| `.table drop <name>` | Removes the table, its rows and all its pages. Response `OK`. |
| `.insert <name> <value> ...` | Appends one row, one value per column. Response `OK <page>:<slot>`, the RID of the new row, no row lines. |
| `.scan <name>` | One row line per row, columns in schema order, then `OK <n> rows`. The order of rows is not specified. |

A RID that `.insert` returns is unique among the live rows of the table.

### P.5 Errors

Check in this order. An error response has no row lines, the process keeps running, and nothing changes: no row, no table, no page.

**`.table create`**

1. **`ERR syntax`.** Fewer than two arguments (a name and at least one column); a column that is not `<name>:<TYPE>` with exactly one colon and both parts non-empty; a table or column name that is not a valid identifier (P.2.1), including a name longer than 64 characters.
2. **`ERR type`.** A type that is not one of the four.
3. **`ERR name`.** A reserved name; a table that already exists; two columns with the same name.

**`.table list`, `.table describe`, `.table drop`, `.scan`**

1. **`ERR syntax`.** A missing or unknown subcommand; the wrong number of arguments (`list` none; `describe` and `drop` one; `.scan` one).
2. **`ERR name`.** A table that does not exist.

**`.insert`**

1. **`ERR syntax`.** No table name; a value that is not a literal, or an unterminated string. This is checked **before** the table is looked up, so `.insert nope notaliteral` is a syntax error.
2. **`ERR name`.** The table does not exist.
3. **`ERR type`.** The number of values differs from the number of columns (including zero values); a value that does not fit its column per P.2.4, including an INTEGER literal out of range, an infinite REAL and an `x'hex'` literal that is not UTF-8. These well-formed but unfitting literals are type errors, so they are reported only after the table is found: `.insert nope x'ff'` is `ERR name`.

### P.6 I/O costs

`P` is the page size. A table **owns** its heap pages, directory pages and overflow chunks; `owned` is their number. *Warm* means that the catalog has been used since the process started: the harness issues `.table list` after each start before it measures, and `.scan` of a table before measuring costs on that table. The pool counters of chapter 6 are the measure; all rows are after `.pool clear` and `.stats reset` unless stated.

| Command (warm catalog, cold pool) | `disk_reads` | `disk_writes` |
|---|---|---|
| `.table list`, `.table describe` | 0 | 0 |
| `.insert`, `.scan`, `.table describe` or `.table drop` that fails with `ERR name` | 0 | 0 |
| `.insert` into an existing table | at most 2 | no bound |
| `.scan`, first | at most `owned` | 0 |
| `.scan` again, table fits in the pool | 0 | 0 |
| `.table drop` | `disk_reads + disk_writes` at most `5 × owned + 12` | |

Space, from `.page count` and the chapter 4 budget of 64 bytes per page and 8 per slot:

- **Packing.** `N` rows of `s` encoded bytes (`s` from `.encode_row`) fit in at most `1.15 × ideal + 8` pages, `ideal = ceil(N / floor((P − 64) / (s + 8)))`. Includes everything the database owns, page 0 and the catalog.
- **Reuse after drop.** Create, fill (150 rows of up to 80 bytes and one 20,000-byte row) and drop of a table 12 times at page size 1024: the page count after any round is at most 4 more than after the first. After a restart and one more such round it is at most 6 more. A second table of the same size as a dropped one grows the file by at most 2 pages.

### P.7 Interaction with earlier chapters

1. `.heap`, `.pool`, `.slot`, `.page`, `.stats` and the codec commands keep their behavior. `.stats reset` is the same. `.pool flush` and `.pool clear` also cover table pages and the catalog.
2. A table's heap uses the buffer pool, as does the catalog. Nothing reads or writes the data file directly except the disk manager.
3. The harness never sends `.page alloc|free|write` or `.slot` commands to a database that holds tables, as chapter 5 never did for `.heap`.

### P.8 Example session

Fresh data directory, default flags. RIDs and page counts are examples; yours will differ with your layout. Lines starting with `#` are annotations.

```
> .table list
OK 0 rows
> .page count
OK 1                              # nothing was allocated by reading an empty catalog
> .table create users id:INTEGER name:TEXT score:REAL ok:BOOLEAN
OK
> .insert users 1 'ann' 2.5 true
OK 6:0
> .insert users 2 'bob|b' NULL false
OK 6:1
> .insert users 3 'cy'
ERR type: table users has 4 columns, got 2 values
> .insert users 3 'cy' 1 true       # an INTEGER literal for a REAL column
OK 6:2
> .insert users 'x' 'cy' 1 true
ERR type: expected an INTEGER literal
> .insert nope 1
ERR name: no such table: nope
> .scan users
| 1|ann|2.5|true
| 2|bob\|b|\N|false
| 3|cy|1.0|true
OK 3 rows
> .table describe users
| id|INTEGER
| name|TEXT
| score|REAL
| ok|BOOLEAN
OK 4 rows
> .page count
OK 7                              # page 0, two catalog heaps, the table's pages
> .pool clear
OK 6                              # every page in use was dropped from the pool; your count differs
> .stats reset
OK
> .table describe users
| id|INTEGER
| name|TEXT
| score|REAL
| ok|BOOLEAN
OK 4 rows
> .stats
| disk_reads=0                    # the catalog is cached: not a single page was read
| disk_writes=0
| pool_hits=0
| pool_misses=0
| evictions=0
| dirty_writes=0
OK
> .table drop users
OK
> .table list
OK 0 rows
> .page count
OK 7                              # the file does not shrink; the pages are on the free list
```

### P.9 What you must keep working

Chapters 1 to 6, including every I/O bound of chapters 3 to 6. The `.heap` tests do not know that tables exist; they must see the same heap as before.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 7
```

Use `--through 7` to include chapters 1 to 6. The tests are in `harness/chapters/ch07/`: five `.dbt` scripts and three Python files, 21 tests in all. In a `.dbt` script the status line `OK <rid>` stands for any `OK <page>:<slot>`.

| Test | What it checks |
|---|---|
| `basic` | Create, list, describe, insert, scan with every type, NULL, escaped text, `x'..'` text, an INTEGER in a REAL column, two tables with names that differ in case, type names in mixed case, non-finite REAL and non-boolean values rejected; an empty database is one page. |
| `errors` | The classification of P.5, every case, and that nothing changed afterwards. |
| `drop` | Drop, re-create with another schema, no leftover rows, `ERR name` for a dropped table. |
| `restart` | Tables, schemas, rows and drops survive graceful restarts; work after a restart. |
| `pagesize_1024` | Tables and a row larger than a quarter page at the smallest page size. |
| `test_model.test_random_tables_default` | 1,200 seeded random creates, inserts (including 2,000 to 9,000-character TEXT values) and drops over random schemas, against a model; restarts and cold pools in between. |
| `test_model.test_random_tables_small_pages_small_pool` | The same at page size 1024 with an 8-frame LRU pool. |
| `test_model.test_every_type_round_trips` | Edge values of each type (INT64 limits, `-0.0`, empty text, quotes, pipes, backslashes, newline, multi-byte UTF-8, all-NULL rows) and the INTEGER-to-REAL coercion. |
| `test_model.test_large_rows_use_overflow_and_round_trip` | A 300,000-byte row and others from 100 bytes to 70,000. |
| `test_catalog.test_a_hundred_tables_with_an_interleaved_workload` | 100 tables, 1,500 interleaved inserts, restart, drop of 50, 20 new tables, restart. |
| `test_catalog.test_names_are_case_sensitive_and_listed_in_byte_order` | The order of `.table list`. |
| `test_catalog.test_unflushed_work_survives_graceful_exit_and_flushed_work_survives_a_crash` | P.3.1. |
| `test_catalog.test_an_empty_database_owns_no_pages_for_the_catalog` | P.3.4. |
| `test_catalog.test_the_chapter_5_heap_and_the_tables_do_not_disturb_each_other` | P.3.7. |
| `test_catalog.test_a_failed_command_changes_nothing` | P.5: rejected creates and inserts (some with a valid 20,000-byte value) leave the page count, the list and the rows unchanged. |
| `test_costs.test_rows_pack_into_pages_within_15_percent` | The packing bound at four page sizes. |
| `test_costs.test_dropping_a_table_returns_its_pages` | Twelve create/fill/drop rounds with overflow rows, then a restart. |
| `test_costs.test_dropped_pages_are_reused_by_other_tables` | A second table of the same size does not grow the file. |
| `test_costs.test_catalog_reads_cost_no_io_once_warm` | P.6, rows 1 and 2, on a cold pool with 30 tables. |
| `test_costs.test_insert_and_scan_costs_on_a_cold_pool` | P.6, `.insert` and `.scan`. |
| `test_costs.test_drop_cost_is_proportional_to_the_table` | P.6, `.table drop`. |

### Debugging tips

- **Print `.page count` after each step** of a create, fill and drop loop. If it grows by the same amount every round, pages are not reaching the free list: check the overflow chains first, since they are found only through stubs.
- **A table scans wrong after a restart** but right before: the in-memory catalog had something the pages did not, usually the column order. Reload from the pages in your own test and compare.
- **Rows come back with shifted values or garbage** means the schema used to decode is not the one used to encode. Check column order (`ordinal`) when you rebuild a table from `sys_columns`: heap order is arbitrary.
- **`.table list` out of order.** Sort by the bytes of the names, not by locale or ignoring case: `B` comes before `_a`, which comes before `a`.
- **A failed `.insert` leaves a row.** Validate first, then touch the heap. A failed `.table create` that leaves a name behind is the same bug for the catalog.
- **Cost checks fail by a small constant.** Look for a catalog read on a hot path: `.table describe` or an unknown-table error that scans the catalog pages. Both must be answered from memory.
- **Use `--seed N`** to replay a random run exactly, `--keep-data` to look at the file, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Show the catalog.** Make `sys_tables` and `sys_columns` readable with `.scan` (read-only), and check that your catalog describes itself. What does a table's root look like for the catalog tables?
- **A persistent id counter.** Keep the next table id in page 0 so ids are never reused, and think about when that would matter.
- **Constraints.** Add `:notnull` to the column syntax and extend `sys_columns`. Where must the check go: before the heap insert, in the row codec, or both?
- **`ALTER TABLE ADD COLUMN`.** Make it a catalog-only change by teaching row decoding that a row with fewer values than columns has NULLs at the end. What breaks if the new column is `NOT NULL`?
- **Bulk free.** Free a table's pages in one pass by building the chain in memory and writing the header once. Measure the drop bound again.
- **Row-size statistics.** Keep a running average row size per table in the catalog; chapter 19 will want one.
- **Reading.** The PostgreSQL documentation chapter on system catalogs (`pg_class`, `pg_attribute`); the SQLite file format document, section on the schema table; Hellerstein, Stonebraker and Hamilton, "Architecture of a Database System" (2007), the section on the catalog manager.
