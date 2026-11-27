# AGENTS.md — *Build Your Own SQL Database*

This file is the blueprint for the book in this repository. Any agent writing chapters, figures, appendices, or the test harness should read it first. It defines:

1. what the book is and how it is written (§1, §6);
2. the architecture of the database the reader builds (§2);
3. the parts and chapters, and for each chapter the concept it teaches, what the reader builds, the performance focus, and how the result is validated (§3);
4. the contract between the reader's database and the test harness (§4, §5).

If a chapter and this file disagree, fix the disagreement. Don't let the two drift apart.

---

## 1. Purpose and philosophy

- **Project-driven.** Over 28 chapters the reader builds a working, persistent, indexed, replicated, transactional SQL database. Each chapter ends with a project milestone that the test harness checks.
- **Any language.** The reader picks their implementation language. The book never assumes one, and the harness talks to the reader's program only through a process boundary (stdin/stdout, files on disk, and TCP for replication).
- **Concepts in the book, code from the reader.** The prose explains *why* and *how* a technique works. The reader writes the code from their own knowledge. Code appears in the text only when a concept can't be conveyed without it, and then only as:
  - language-neutral pseudocode (short; one algorithm at a time),
  - byte-layout tables or diagrams,
  - example protocol sessions (harness ⇄ database).
  Complete implementations in a real programming language are **never** included.
- **Performance is first-class.** Every chapter has a section on the cost of what it builds: big-O, but mainly **page I/O counts**, memory footprint, and the trade-offs a real engine makes. The harness checks performance using deterministic I/O counters, not wall-clock time.
- **Scope.** The book covers mainstream SQL: DDL for tables and indexes, `INSERT`, `SELECT`, `UPDATE`, `DELETE`, joins, aggregation, ordering, and `EXPLAIN`. It skips obscure statements (window functions, CTEs, triggers, stored procedures, `MERGE`, etc.). Transactions, concurrency control, and cursors come near the end, once storage, indexing, query processing, durability, and replication are in place.
- **Diagrams.** SVG diagrams are encouraged anywhere a picture beats a paragraph: page layouts, tree splits, buffer pool state, plan trees, WAL timelines, replication topologies. See §6.4.

---

## 2. Architecture of the database the reader builds

In the text the database is called **ByoDB** ("build your own DB"). It is a single-process, single-node engine that later gains a primary/secondary mode. It is organised in layers; each layer uses only the layers below it.

```
               ┌───────────────────────────────────────────────┐
  stdin/stdout │  Front door: REPL + line protocol             │  Part I  (ch 1)
               ├───────────────────────────────────────────────┤
               │  SQL front end: tokenizer → parser → binder   │  Part IV (ch 12–14)
               ├───────────────────────────────────────────────┤
               │  Planner / optimizer (rules + cost model)     │  Part V  (ch 18–19)
               ├───────────────────────────────────────────────┤
               │  Executor (Volcano iterators: scan, filter,   │  Part V  (ch 15–17)
               │  project, sort, aggregate, join, limit)       │
               ├──────────────────────┬────────────────────────┤
               │  Transaction mgr,    │  Access methods:       │  Part VIII (ch 24–27)
               │  lock mgr, MVCC,     │  heap files, B+trees,  │  Part II–III (ch 4–11)
               │  cursors             │  hash index, catalog   │
               ├──────────────────────┴────────────────────────┤
               │  Buffer pool (pin/unpin, eviction, dirty)     │  Part II (ch 6)
               ├───────────────────────────────────────────────┤
               │  WAL + recovery manager                       │  Part VI (ch 20–21)
               ├───────────────────────────────────────────────┤
               │  Disk manager / pager (fixed-size pages)      │  Part I  (ch 2–3)
               └───────────────────────────────────────────────┘
                              │ WAL stream over TCP
                              ▼
               ┌───────────────────────────────────────────────┐
               │  Replication: primary ⇄ secondary log ship    │  Part VII (ch 22–23)
               └───────────────────────────────────────────────┘
```

Part I also needs a polished SVG version of this diagram: `book/part01-foundations/figures/ch01-architecture.svg`. Every later chapter opens with this diagram, the layer being built highlighted.

### 2.1 Layer → Part mapping

| Layer | Responsibility | Built in |
|---|---|---|
| REPL / line protocol | Reads commands, prints results in canonical form, meta-commands | Part I, ch 1 (extended in every chapter) |
| Value & row encoding | Serializes typed values and rows to bytes; order-preserving key encoding | Part I, ch 2 |
| Disk manager / pager | Fixed-size page I/O, file header, page allocation, free list | Part I, ch 3 |
| Slotted pages, heap files | Variable-length records in pages; record IDs; free-space map | Part II, ch 4–5 |
| Buffer pool | Caches pages in memory, pins, eviction (Clock/LRU), dirty write-back | Part II, ch 6 |
| Catalog | Table/column/index metadata stored in the database itself | Part II, ch 7 |
| Indexes | B+tree (primary access path), secondary/composite indexes, hash index | Part III, ch 8–11 |
| SQL front end | Tokens → AST → bound, type-checked logical tree | Part IV, ch 12–14 |
| Executor | Iterator model operators, external sort, aggregation, joins | Part V, ch 15–17 |
| Planner / optimizer | Rewrites, access-path selection, statistics, cost model, `EXPLAIN` | Part V, ch 18–19 |
| WAL & recovery | Logging, WAL rule, group commit, ARIES-lite redo/undo, checkpoints | Part VI, ch 20–21 |
| Replication | WAL streaming, base snapshot, read-only replicas, sync/async, failover | Part VII, ch 22–23 |
| Transactions & concurrency | Atomic multi-statement txns, strict 2PL, deadlocks, MVCC, vacuum | Part VIII, ch 24–26 |
| Cursors | Streaming, stable result iteration across `FETCH` calls | Part VIII, ch 27 |
| Benchmarking | Whole-system measurement and tuning | Part IX, ch 28 |

### 2.2 Fixed design decisions

These decisions are fixed so the chapters build on one another and the harness can make concrete assertions. A chapter may discuss alternatives (and should, in its performance section), but the project always implements the choice below.

- **Files:** one data file `DATA_DIR/db.byo` plus a write-ahead log `DATA_DIR/wal/` (segment files). Temporary spill files go in `DATA_DIR/tmp/`.
- **Pages:** fixed size, default **4096 bytes**, configurable with `--page-size` (any power of two from 1024 to 65536). Page 0 is the file header. Page IDs are unsigned 32-bit integers.
- **Byte-exact pieces** (specified in Appendix C; the harness checks these bytes directly): the varint encoding, the 20-byte file header (magic `BYODB\0\0\1`, page size, page count, free-list head), and the 8-byte page-LSN plus 4-byte checksum at the start of every page from ch 21 on (on page 0, right after the 20-byte header). Everything else about the on-disk format is the reader's choice, guided by the book.
- **Record layout:** slotted pages; records are addressed by a **RID** = `page_id:slot`. The layout is the reader's choice within an overhead budget of 64 bytes per page and 8 bytes per slot entry (Appendix C.5).
- **Large records:** overflow page chains for records larger than ¼ page.
- **Buffer pool:** fixed number of frames (`--pool-size`, default 256); eviction policy chosen with `--eviction clock|lru` (default `clock`).
- **Indexes:** B+tree with sibling-linked leaves is the primary index structure; extendible hashing is the alternative structure. Index keys use the order-preserving encoding from ch 2, so the B+tree compares raw bytes.
- **Types:** `INTEGER` (signed 64-bit), `REAL` (IEEE-754 double), `TEXT` (UTF-8), `BOOLEAN`, and `NULL`. Three-valued logic for comparisons involving `NULL`.
- **Execution:** Volcano/iterator (`open`/`next`/`close`) pull model.
- **Optimizer:** rule-based rewrites (ch 18), then a cost-based optimizer over left-deep join trees using statistics gathered by `ANALYZE` (ch 19).
- **Durability:** physiological WAL; **steal / no-force** buffer policy; ARIES-lite recovery (analysis, redo, undo with compensation log records); fuzzy checkpoints; full-page images to repair torn pages.
- **Autocommit:** until ch 24 every statement is its own transaction. From ch 24, `BEGIN`…`COMMIT`/`ROLLBACK` groups statements.
- **Concurrency:** strict two-phase locking with deadlock detection (ch 25), then MVCC with snapshot isolation behind `--concurrency mvcc` (ch 26). Locking stays the default so the ch 25 tests keep passing. Chapter 25 admits **one writing transaction at a time** (a `writer` lock) so that ch 24's physical undo stays exact; ch 26 adds logical undo where it needs several writers.
- **Replication:** physical WAL shipping from one primary to one or more secondaries over TCP. The reader designs the replication wire format, since they write both ends. Secondaries are read-only until promoted.

### 2.3 SQL subset

```
CREATE TABLE t (col TYPE [NOT NULL] [PRIMARY KEY], ...)
DROP TABLE t
CREATE [UNIQUE] INDEX i ON t (col, ...) [USING BTREE | USING HASH]
DROP INDEX i
INSERT INTO t [(cols)] VALUES (...), (...)
SELECT [DISTINCT] exprs FROM t [ [INNER] JOIN u ON cond ]... | FROM t, u
       [WHERE cond] [GROUP BY exprs [HAVING cond]] [ORDER BY expr [ASC|DESC], ...] [LIMIT n [OFFSET m]]
UPDATE t SET col = expr, ... [WHERE cond]
DELETE FROM t [WHERE cond]
EXPLAIN <select>
ANALYZE [t]
VACUUM [t]
BEGIN | COMMIT | ROLLBACK
DECLARE c CURSOR FOR <select> | FETCH [n] FROM c | CLOSE c
```

Expressions: literals, column references (optionally qualified), `+ - * / %`, comparisons, `AND OR NOT`, `IS [NOT] NULL`, `BETWEEN`, `IN (list)`, `LIKE` (with `%` and `_`), and aggregates `COUNT(*)`, `COUNT`, `SUM`, `MIN`, `MAX`, `AVG`. No subqueries, outer joins, or window functions.

---

## 3. Book structure

There are nine Parts and 28 chapters. Every chapter entry below gives:

- **Concept**: what the chapter teaches.
- **Reader builds**: the code the reader writes to master the concept.
- **Performance focus**: the costs the chapter analyses.
- **Validation**: how the harness checks the milestone. It names the meta-commands or SQL under test and the key assertions. The command is always `python3 harness/run.py --cmd "<your launch command>" --chapter N` (see §5).

---

### Part I — Foundations

*Layers: REPL/protocol, value encoding, disk manager.* By the end of Part I the reader has a program that speaks the harness protocol and stores raw bytes in pages that survive a restart.

#### Chapter 1 — The Shape of a Database
- **Concept:** What a DBMS is made of; the layered architecture (§2); the life of a query from text to bytes on disk and back; why databases manage their own pages rather than trusting the OS. Introduces the harness protocol as the database's "client interface."
- **Reader builds:** The process skeleton: argument parsing for the standard flags (§4.1), a REPL loop that reads one command per line from stdin, the response framing (`OK`/`ERR`, row prefix `| `), and the first meta-commands: `.ping`, `.echo`, `.exit`. Unknown commands must yield `ERR syntax`.
- **Performance focus:** The cost hierarchy (CPU cache → RAM → SSD → network) with order-of-magnitude latencies; why the rest of the book counts page I/Os.
- **Validation:** `--chapter 1`. Checks: `.ping` → `OK pong`; `.echo` round-trips arbitrary UTF-8, including characters that must be escaped; blank lines are ignored; unknown meta-commands and garbage input return `ERR syntax:` and the process keeps running; `.exit` and closing stdin both terminate with exit code 0; the process starts and answers within the startup timeout; stdout carries only protocol output (diagnostics go to stderr).

#### Chapter 2 — Encoding Values and Rows
- **Concept:** Turning typed values into bytes. Fixed- versus variable-length encodings, varints, length prefixes, a null bitmap, row headers, endianness. **Order-preserving key encoding**: making byte-wise comparison match value ordering for integers (sign-bit flip, big-endian), reals (IEEE-754 bit tricks), text (terminator/escaping), and composite keys.
- **Reader builds:** A value/row codec and a key codec, exposed through `.encode`, `.decode`, `.encode_row`, `.decode_row`, and `.encode_key`.
- **Performance focus:** Space per row versus decode cost; why varints save space for small integers; cost of decoding one column without decoding the whole row (offset tables); alignment.
- **Validation:** `--chapter 2`. Checks: the varint encoding is byte-exact to Appendix C; `.decode(.encode(v)) == v` for randomized values of every type including edge cases (`INT64_MIN`, `-0.0`, NaN rejection, empty string, multi-byte UTF-8); row round-trips with mixed NULLs; the encoded size of an all-NULL row is within the header bound; for thousands of random pairs `a < b` ⇔ `hex(.encode_key a) < hex(.encode_key b)` byte-wise, including composite keys and prefix cases (`"ab"` < `"ab\0"` < `"abc"`).

#### Chapter 3 — Files and Pages: The Disk Manager
- **Concept:** Why storage is organized in fixed-size pages; the file header; allocating, freeing, and reusing pages with a free list; `fsync` and what "durable" actually means; partial writes; direct I/O versus the OS page cache.
- **Reader builds:** A disk manager that owns `db.byo`: page allocation and free list, reads and writes at page granularity, the header page, and I/O counters. Meta-commands: `.page alloc`, `.page free`, `.page write`, `.page read`, `.page count`, `.stats`, `.stats reset`.
- **Performance focus:** Sequential versus random I/O; why page size matters (a fanout preview); the cost of `fsync`; counting `disk_reads`/`disk_writes`.
- **Validation:** `--chapter 3`. Checks: page 0 header bytes match Appendix C (magic, page size); file size = `page_count × page_size`; bytes written to a page are read back exactly after a graceful **restart**; freed pages are reused before the file grows; `--page-size 1024` and `--page-size 16384` both work; `.stats` shows exactly one `disk_write` per `.page write` and one `disk_read` per `.page read` (no caching yet); out-of-range page IDs return `ERR io`.

---

### Part II — The Storage Engine

*Layers: slotted pages, heap files, buffer pool, catalog.* By the end of Part II the reader can create tables and store and scan typed rows, all cached through a buffer pool.

#### Chapter 4 — Slotted Pages
- **Concept:** Storing variable-length records inside a page: the page header, a slot directory growing from one end and record data from the other, tombstones, compaction, and why slot numbers stay stable so RIDs remain valid.
- **Reader builds:** A slotted-page module and the meta-commands `.slot init`, `.slot insert`, `.slot get`, `.slot update`, `.slot delete`, `.slot free`, `.slot compact`.
- **Performance focus:** Space overhead per record (slot entry size); fragmentation and when to compact; in-place update versus relocation; why a binary search over sorted slots matters later for B+tree nodes.
- **Validation:** `--chapter 4`. Checks: inserted records read back exactly; deleted slots return `ERR name`; slot numbers are stable across delete + compact; `.slot free` grows after delete+compact by at least the deleted bytes; a page accepts records until full and then returns `ERR capacity` without corrupting existing records; a 4 KiB page holds at least `floor((4096 − 64) / (n + 8))` records of n bytes (overhead budget); everything survives restart.

#### Chapter 5 — Heap Files and Record IDs
- **Concept:** A table as an unordered collection of pages; RIDs; finding a page with room (the free-space map); full table scans; deletes and updates that grow a record (forwarding pointers keep the RID stable); overflow chains for large records.
- **Reader builds:** A heap file over the slotted pages, plus a free-space map. Meta-commands: `.heap insert` (prints the RID), `.heap get`, `.heap update`, `.heap delete`, `.heap scan`.
- **Performance focus:** Insert cost with and without a free-space map (O(1) versus O(pages)); scan cost = number of pages; the space-amplification bound; extra I/O when following forwarding pointers and overflow chains.
- **Validation:** `--chapter 5`. Checks: randomized insert/update/delete workloads (10k operations, seeded) match a Python dictionary model; `.heap scan` returns exactly the live records; RIDs are stable across updates that grow a record; records of 1 MiB round-trip via overflow; after inserting N records of size s, the page count stays within 15% of the ideal packing (30% when fewer than eight records fit per page); average `disk_reads` per insert stays bounded (constant, not growing with table size); deleting space and then reinserting reuses pages.

#### Chapter 6 — The Buffer Pool
- **Concept:** Caching pages in a fixed pool of frames; the page table; pin counts; dirty bits and write-back; eviction policies (LRU, Clock, a discussion of LRU-K/2Q); sequential flooding; why the database doesn't rely on `mmap`.
- **Reader builds:** A buffer pool that every higher layer goes through. Meta-commands: `.pool pin`, `.pool unpin <id> [dirty]`, `.pool flush`, `.pool clear` (flush and drop all unpinned frames to simulate a cold cache). `.stats` gains `pool_hits`, `pool_misses`, `evictions`, `dirty_writes`.
- **Performance focus:** Hit ratio; working-set size versus pool size; how one large scan wipes out an LRU cache (and how Clock or scan-resistant policies help); write amplification from early eviction.
- **Validation:** `--chapter 6`. Checks: with `--pool-size 4 --eviction lru`, scripted pin/unpin sequences produce the exact expected hit/miss/eviction counts; with `--eviction clock`, counts fall inside the documented bounds; pinning more pages than there are frames returns `ERR capacity`; dirty pages are written exactly once on eviction or flush, never when clean; re-running the ch 5 heap workload with `--pool-size 8` still matches the model, and `disk_reads` drops substantially once the pool covers the working set; data survives restart after `.pool flush`.

#### Chapter 7 — Tables, Tuples, and the System Catalog
- **Concept:** Describing data about data: storing table and column definitions in the database's own pages (bootstrapping the catalog from a fixed root page); tuples as encoded rows checked against a schema; dropping tables and reclaiming their pages.
- **Reader builds:** A catalog and a typed table API. Meta-commands (temporary, until SQL arrives in Part IV): `.table create <name> <col>:<TYPE> ...`, `.table list`, `.table describe`, `.table drop`, `.insert <table> <values...>`, `.scan <table>`.
- **Performance focus:** Caching catalog lookups; the cost of schema changes; row width and how many rows fit per page.
- **Validation:** `--chapter 7`. Checks: tables and schemas persist across restart; `.insert` rejects wrong arity or type with `ERR type`; inserting into an unknown table → `ERR name`; `.scan` returns rows in canonical value format; dropping a table frees its pages (the page count stops growing on create/drop cycles); there can be many tables (100) with an interleaved workload.

---

### Part III — Indexing

*Layer: access methods.* By the end of Part III the reader has B+tree and hash indexes that the table layer maintains automatically.

#### Chapter 8 — B+Trees I: Search and Insert
- **Concept:** Why balanced, high-fanout trees suit block storage; internal versus leaf nodes; key separators; search; insert with leaf and internal splits; root splits; storing nodes in pages through the buffer pool.
- **Reader builds:** A disk-based B+tree over order-preserving keys. Meta-commands: `.btree create <name> <TYPE>`, `.btree insert <name> <key> <value>`, `.btree get`, `.btree stats` (height, node count, leaf count, key count), `.btree check` (verifies the invariants).
- **Performance focus:** Fanout as a function of page and key size; height = O(log_f N); a point lookup costs `height` page reads on a cold cache; the effect of the pool keeping the upper levels hot.
- **Validation:** `--chapter 8`. Checks: 100k randomized inserts match the model; duplicate keys → `ERR constraint`; `.btree check` returns `OK` throughout; reported `height ≤ ⌈log_{f/2}(N)⌉ + 1`, where f comes from the page size; after `.pool clear` + `.stats reset`, a `.btree get` costs at most `height` `disk_reads`; sequential and reverse-sequential insert orders work; persistence across restart.

#### Chapter 9 — B+Trees II: Delete, Range Scans, Bulk Loading
- **Concept:** Delete with borrow and merge; lazy deletion trade-offs; range scans over sibling-linked leaves; bulk loading from sorted input with a fill factor.
- **Reader builds:** `.btree delete`, `.btree range <name> <lo|*> <hi|*>` (inclusive bounds, `*` = open), `.btree bulkload <name> <start> <count>`.
- **Performance focus:** A range scan costs `height + ⌈k / leaf_capacity⌉` reads; why bulk loading is O(N) sequential writes versus O(N log N) random writes; fill factor versus future insert cost; space reclaimed after mass deletes.
- **Validation:** `--chapter 9`. Checks: randomized insert/delete mixes match the model, with `.btree check` passing after every batch; range results are exactly the sorted model slice for random bounds; range scan `disk_reads` are within the bound above; after deleting 90% of keys the node count shrinks proportionally; bulk loading 100k keys produces no more leaves than `N / (0.8 × capacity) + 1` (fill factor 0.9, capacity from the chapter 8 overhead budget) and costs far fewer `disk_writes` than inserting the same keys one by one.

#### Chapter 10 — Secondary and Composite Indexes
- **Concept:** Primary (clustered-by-RID) versus secondary indexes; index entries as `(key, RID)`; non-unique keys; composite keys and the leftmost-prefix rule; unique constraints; keeping every index in sync on insert/update/delete; covering indexes.
- **Reader builds:** Table-attached indexes. Meta-commands: `.index create <name> <table> <col,...> [unique]`, `.index drop`, `.index stats`, `.lookup <table> <index> <values...>` (equality, or a leftmost prefix), `.delete <table> <rid>`, `.update <table> <rid> <values...>`. Columns marked `:pk` in `.table create` (`<col>:<TYPE>:pk`) get a unique index automatically, named `<table>_pk`.
- **Performance focus:** Write amplification (each index adds I/O per write); index-only lookups versus heap fetches (`.stats` gains `heap_reads`); choosing the column order in a composite index.
- **Validation:** `--chapter 10`. Checks: indexes match a full-scan model after randomized DML; unique violations → `ERR constraint` and leave **no** partial state (no heap row, no entries in other indexes); prefix lookups on composite indexes are correct; an index built over an existing table equals one maintained incrementally; a lookup on a 100k-row table costs ≤ `height + 1 + ⌈m / ⌊c/2⌋⌋ + m` page reads for `m` matches (`c` = leaf capacity); covering lookups report `heap_reads=0`.

#### Chapter 11 — Hash Indexes
- **Concept:** Static hashing and its limits; extendible hashing (global/local depth, directory doubling, bucket splits); overflow; why hash indexes can't do ranges or ordered scans.
- **Reader builds:** An extendible hash index. Meta-commands: `.hash create`, `.hash insert`, `.hash get`, `.hash delete`, `.hash stats` (`global_depth`, `buckets`, `splits`, `entries`, `overflow_pages`). `.index create ... hash` makes a table-attached hash index. The hash function is fixed (FNV-1a 64 plus a finalizer, top bits pick the slot) so the harness can build colliding keys.
- **Performance focus:** O(1) point lookups (≤ 2 page reads: directory page and bucket) versus B+tree O(log N); split cost; skewed keys and the hash function; when to choose which index.
- **Validation:** `--chapter 11`. Checks: randomized workloads match the model; on a cold cache `.hash get` costs ≤ 2 `disk_reads` at 100k keys; the global depth grows logarithmically with N; adversarial same-bucket keys still work (overflow handling); persistence across restart.

---

### Part IV — The SQL Front End

*Layer: tokenizer, parser, binder.* By the end of Part IV, SQL text becomes a validated, typed tree. Nothing executes yet.

#### Chapter 12 — Tokenizing SQL
- **Concept:** Lexical analysis: keywords versus identifiers (case rules, quoted identifiers), numeric and string literals (`''` escapes), operators, comments (`--`, `/* */`), position tracking for error messages.
- **Reader builds:** A tokenizer. Meta-command: `.tokens <sql>` prints one token per line in the Appendix A format (`KEYWORD SELECT`, `IDENT users`, `INTEGER 42`, `STRING it's`, `OP <=`, `PUNCT (`, ...), ending with `EOF`. Identifiers are folded to lower case, keywords printed in capitals, number tokens keep their source text, and `.tokens` decodes `\n` and `\\` in its argument so that tests can send multi-line input.
- **Performance focus:** Single-pass, linear-time lexing; avoiding substring copies; keyword lookup (perfect hash or switch versus map).
- **Validation:** `--chapter 12`. Checks: golden token streams for about 290 inputs, including case-folding, quoted identifiers, escaped quotes, real-number forms (`1.`, `.5`, `1e-3`), comments in odd places, and multi-character operators; unterminated strings or comments → `ERR syntax: ... at <line>:<col>` with the correct position; a 1 MB statement tokenizes within the generous timeout (a linearity check).

#### Chapter 13 — Parsing to an Abstract Syntax Tree
- **Concept:** Grammars; recursive-descent parsing; operator precedence and associativity with precedence climbing / Pratt parsing; AST design; error recovery and useful messages.
- **Reader builds:** A parser for every statement in §2.3. Meta-command: `.ast <sql>` prints the AST as a single-line S-expression in the Appendix B grammar. The argument is decoded like `.tokens`'s, the whole text is tokenized first, and a syntax error is `ERR syntax: ... at <line>:<col>` at the first token that cannot continue any valid statement (or at the end of the text).
- **Performance focus:** Why parsing is rarely the bottleneck; prepared statements and plan caching as the real fix (discussed, not built); AST allocation patterns.
- **Validation:** `--chapter 13`. Checks: golden S-expressions for about 350 statements (the harness normalizes whitespace before comparing); precedence and associativity tables (`a - b - c`, `NOT a = b AND c`, `-x * y`); every statement type in §2.3; malformed input → `ERR syntax` with a position; deep nesting (1000 parentheses) doesn't crash.

#### Chapter 14 — Binding and Semantic Analysis
- **Concept:** Resolving names against the catalog; qualified names, aliases, and ambiguity; type inference and checking; implicit coercions (INTEGER → REAL only); aggregate/GROUP BY validity rules; the bound tree as the planner's input.
- **Reader builds:** A binder. Meta-command: `.bind <sql>` (argument decoded like `.tokens`'s; syntax errors exactly as `.ast`'s) prints the output schema of a query (one row `name:TYPE` per column, then `OK`) or a bare `OK` for DML/DDL and every other statement, or `ERR name` / `ERR type` (no position; `ERR capacity` for absurd nesting). Errors are found in a fixed order so the category is the same everywhere. It resolves against the cached catalog and reads no page.
- **Performance focus:** Catalog lookup caching; constant folding at bind time.
- **Validation:** `--chapter 14`. Checks: unknown table or column → `ERR name`; ambiguous unqualified column in a join → `ERR name`; `'a' + 1`, `WHERE 5`, and `SUM(text_col)` → `ERR type`; selecting a non-grouped column alongside an aggregate → `ERR type`; output schemas are correct for expressions, aliases, `*`, and `t.*`; `INSERT` arity and type mismatches are caught; the first error in the documented binding order wins; with a warm catalog `.bind` leaves every `.stats` counter at 0; 1,000-level nesting and 50,000-item lists bind.

---

### Part V — Query Processing

*Layers: executor and optimizer.* By the end of Part V the reader has a working SQL database: tables are created, queried, joined, aggregated, and planned through SQL.

#### Chapter 15 — The Iterator Execution Model
- **Concept:** The Volcano model (`open`/`next`/`close`); physical operators SeqScan, IndexScan, Filter, Project, Limit; expression evaluation with three-valued logic; executing `INSERT`, `UPDATE`, and `DELETE` (including index maintenance and the Halloween problem); pipelining versus materialization.
- **Reader builds:** An executor and a trivial planner (SeqScan + Filter + Project + Limit; IndexScan is concept only until ch 18). A request line that does not start with `.` is now one SQL statement: `CREATE TABLE` (with `NOT NULL`, enforced by every path that writes rows), `CREATE [UNIQUE] INDEX`, `DROP`, `INSERT`, `SELECT` over one table with `WHERE`/`LIMIT`/`OFFSET`, `UPDATE`, `DELETE`; answers `OK`, `OK <n>`, or rows then `OK <n> rows`; an error carries no rows and changes nothing (collect-check-apply, constraints on the final state). Run-time errors (INTEGER overflow, division by zero, non-finite REAL) are `ERR type`; AND/OR evaluate left to right and may short-circuit. Joins, ORDER BY, DISTINCT, GROUP BY, aggregates and the statements of later chapters parse and bind but are not executed yet. The meta-commands from Parts II–III keep working, operating on the same tables.
- **Performance focus:** Per-tuple virtual-call overhead; how pipelining lets `LIMIT` stop early; a brief comparison with vectorized and compiled execution (concept only).
- **Validation:** `--chapter 15`. Checks: `.dbt` scripts covering DDL and DML; WHERE with NULL semantics (`NULL = NULL` is not true; `IS NULL`); `UPDATE` that changes an indexed column keeps indexes consistent (cross-checked with `.lookup`); `UPDATE t SET x = x + 1` touches each row exactly once (Halloween); `SELECT ... LIMIT 10` on a 100k-row table reads only a handful of pages (`disk_reads` ≪ table pages); rows affected are reported as `OK <n>`; a failing multi-row statement leaves no row, no index entry and no dirty page; expression semantics (truncating division, overflow, short-circuit) match a model on thousands of random expressions.

#### Chapter 16 — Sorting and Aggregation
- **Concept:** In-memory sort versus external merge sort (run generation, k-way merge, number of passes); `ORDER BY`, `LIMIT` + top-N; `DISTINCT`; hash aggregation versus sort aggregation; `GROUP BY`/`HAVING`; spilling to `DATA_DIR/tmp/`.
- **Reader builds:** Sort, TopN, HashAggregate, SortAggregate, and a streaming hash `DISTINCT`, with external sorting and hash spilling limited by a memory budget measured in buffer pool pages (`--work-mem` pages, default 64), a `temp_pages_written` counter, and a manual selector `.set agg hash|sort|auto` so both aggregation algorithms can be tested before the optimizer chooses.
- **Performance focus:** I/O cost of external sort, `2N × (1 + ⌈log_{B−1}(N/B)⌉)`; top-N with a heap in O(N log k); when hash aggregation beats sort aggregation and vice versa.
- **Validation:** `--chapter 16`. Checks: `ORDER BY` on multiple keys, mixing ASC/DESC and NULL ordering (NULLs first ascending, as documented); `--work-mem 8` sorting a table 50× larger than the budget succeeds and returns correct results; `.stats` `temp_pages_written` is within the pass-count bound; aggregates (`COUNT(*)`, `COUNT(col)` ignoring NULLs, `SUM`, `MIN`, `MAX`, `AVG` as REAL), empty-group behavior, `HAVING`; `ORDER BY ... LIMIT 10` doesn't spill.

#### Chapter 17 — Joins
- **Concept:** Nested-loop, block nested-loop, index nested-loop, and hash join (with a Grace-partitioning discussion); sort-merge join (concept); join predicates and residual filters; multi-way joins.
- **Reader builds:** Join operators and a manual selector `.set join nested|block|index|hash|auto` so each algorithm can be tested before the optimizer chooses.
- **Performance focus:** I/O formulas for each algorithm (`M + m·N`, `M + ⌈M/B⌉·N`, `M + m·(index cost)`, `3(M + N)` for Grace); build-side selection; memory budgets.
- **Validation:** `--chapter 17`. Checks: every algorithm returns identical results (compared with `rowsort`) on 2- and 3-way joins, including duplicate keys and NULL join keys (never matching); with `.set join index` and an index on the inner key, `disk_reads` stay within the index-nested-loop bound and are far below the nested-loop cost; with `.set join hash`, reads ≈ pages(outer) + pages(inner) when the build side fits in `--work-mem`.

#### Chapter 18 — Logical Planning and Rule-Based Optimization
- **Concept:** Logical versus physical plans; relational algebra equivalences; predicate pushdown; projection pushdown; constant folding; choosing an access path (SeqScan versus IndexScan by sargable predicates); `EXPLAIN`.
- **Reader builds:** A logical plan, a rewrite pass (constant folding, empty plans, predicate pushdown), a physical planner (access-path choice by fixed rules, a rule for `.set join auto`), and `EXPLAIN`, which prints the plan tree in the Appendix D format (operator names, two-space indent per level). A switch `.set opt on|off` turns the optimizer off so the plans of chapters 15 to 17 can be compared.
- **Performance focus:** How rewrites change I/O by orders of magnitude; sargability (`WHERE x + 1 = 5` versus `x = 4`); index selectivity thresholds.
- **Validation:** `--chapter 18`. Checks: `EXPLAIN` output contains `IndexScan(<table>.<index>)` for equality or range predicates on indexed columns and `SeqScan` otherwise; filters on a single table appear below joins (pushdown); `.set join auto` restores automatic choice; results are unchanged with and without optimization; a selective indexed query on 100k rows reads < 1% of table pages; a pushed-down filter keeps a hash join from spilling; empty plans read nothing.

#### Chapter 19 — Cost-Based Optimization
- **Concept:** Table and column statistics (row count, page count, distinct values, NULLs, min/max, most common values, equi-depth histograms); selectivity estimation and the independence assumption; a cost model in page I/Os; join ordering by dynamic programming over left-deep trees (Selinger); when estimates go wrong.
- **Reader builds:** `ANALYZE [t]`, a statistics store in the catalog, a cardinality estimator, a cost model, and a join-order search (exhaustive up to 8 tables, greedy above). A statement whose tables all have statistics (and `.set opt on`) is planned by cost: access path (scan versus each usable index), join order, join algorithm and build side. `EXPLAIN` annotates each operator of such a plan with `rows=<estimate>`. Meta-command `.stats table <t>` prints the stored statistics.
- **Performance focus:** Optimization time versus plan quality (DP is exponential, so cap it and fall back to greedy); the cost of stale statistics.
- **Validation:** `--chapter 19`. Checks: after `ANALYZE`, `rows=` estimates on generated uniform and skewed data fall within 2× of actual for equality and range predicates; in a 4-table star join the planner never produces a cross product and puts the most selective table first; the hash-join build side is the smaller input; an unselective range or a heavy value is scanned, not read through an index; stale statistics are stale until the next `ANALYZE`; total `disk_reads` for benchmark queries stay below thresholds that a naive join order exceeds by more than 10×; answers never depend on the plan.

---

### Part VI — Durability

*Layer: WAL and recovery.* By the end of Part VI every acknowledged write survives a `kill -9`, a torn page, or a crash in the middle of recovery.

#### Chapter 20 — Write-Ahead Logging
- **Concept:** Why in-place updates need a log; log records (physical, logical, physiological); LSNs; page-LSNs; the WAL rule (log before data) and the commit rule (log flushed before acknowledging); steal/no-force; group commit; WAL segments.
- **Reader builds:** A WAL writer, WAL record formats for every page-modifying operation, page-LSN tracking in the buffer pool, flushing on commit, and redo-from-start recovery (full ARIES comes in ch 21). Meta-commands: `.wal stats` (`lsn`, `flushed_lsn`, `records`, `bytes`, `flushes`), `.wal dump [n]` (record type per line), `.page lsn <id>`. Flags: `--fsync on|off`, `--group-commit-us N`.
- **Performance focus:** `fsync` dominates commit latency; group commit throughput; log volume per operation; sequential log writes versus random page writes.
- **Validation:** `--chapter 20`. Checks: each acknowledged autocommit statement has a COMMIT record with LSN ≤ `flushed_lsn`; for every page on disk, `page LSN ≤ flushed_lsn` (WAL rule, checked after forced evictions with a small pool); **crash tests**: SIGKILL immediately after `OK`, restart, and every acknowledged row is present; `.wal dump` shows the expected record types for a known script; with `--group-commit-us 2000`, many pipelined commits use fewer `flushes` than commits.

#### Chapter 21 — Crash Recovery
- **Concept:** ARIES-lite: analysis (dirty page table, active transactions), redo (repeat history), undo with compensation log records; idempotence; fuzzy checkpoints and WAL truncation; torn pages, checksums, and full-page images; recovering from a crash during recovery.
- **Reader builds:** The three-phase recovery manager, checkpoints (`.checkpoint` and a periodic automatic one), page checksums, full-page images after each checkpoint, and fault-injection flags the harness uses to crash at exact points: `--crash-after-page-writes N`, `--crash-after-wal-flushes N`, `--torn-write-at N`. Meta-command: `.recovery stats` (`redo_records`, `redo_skipped`, `undo_records`, `start_lsn`, `torn_pages`); `.checkpoint`; flag `--checkpoint-bytes N` (the automatic checkpoint).
- **Performance focus:** Recovery time ∝ log since the last checkpoint; checkpoint frequency versus runtime I/O; full-page-image log bloat.
- **Validation:** `--chapter 21`. Checks: hundreds of seeded crash loops (randomized workload, crash at a random injected point, restart, compare against the model of acknowledged statements); multi-row statements interrupted by a crash are entirely absent (statement atomicity via undo); torn writes are detected by checksum and repaired; crashing during recovery and recovering again gives the same result; after `.checkpoint`, `.recovery stats` `redo_records` is bounded by work done since the checkpoint; the WAL directory size stops growing across checkpoint cycles.

---

### Part VII — Replication

*Layer: replication.* By the end of Part VII the reader can run a primary with secondaries, read from replicas, choose sync or async commit, and fail over.

#### Chapter 22 — Log Shipping: Primary and Secondary
- **Concept:** Physical versus logical replication; streaming the WAL; the replica as a recovery process that never finishes; LSN-based progress; bootstrapping a new replica from a base snapshot when the WAL it needs has been truncated; replica reads and replication lag.
- **Reader builds:** A replication server on the primary (`--listen PORT`) and a client on the secondary (`--replicate-from HOST:PORT`) that streams WAL, applies it via redo, and acknowledges applied LSNs; base-snapshot transfer. Meta-commands: `.replication status` (`role`, `connected`, `primary_lsn`, `received_lsn`, `applied_lsn`) and `.replication stats` (counters: `records_sent`, `bytes_sent`, `snapshots_sent`, `snapshot_pages_sent`, `records_applied`, `snapshots_installed`). A secondary applies a statement's records only once its `COMMIT`/`ABORT` has arrived.
- **Performance focus:** Network throughput versus apply speed; batching WAL; the snapshot cost for large databases; replica cache warmth.
- **Validation:** `--chapter 22`. The Python tests launch a primary and two secondaries on ephemeral ports. Checks: writes on the primary appear on the replicas (polling `applied_lsn ≥` the primary's LSN, with a timeout); full-table comparisons match exactly; a replica started after the primary has checkpointed and truncated its WAL bootstraps from a snapshot; a replica killed and restarted resumes from its last applied LSN without a full re-snapshot; index lookups on replicas work.

#### Chapter 23 — Operating Replicas: Sync, Failover, and Read Scaling
- **Concept:** Async versus sync commit (durability versus latency); "remote apply" semantics; read-your-writes problems on replicas; failover and promotion; timelines and divergence; split-brain and fencing (discussed).
- **Reader builds:** Read-only enforcement on secondaries; `--sync-commit` (commit waits for one replica's apply); `.promote`; timeline IDs in the WAL (a `TIMELINE` record plus a history that outlives the log and travels with snapshots); detecting divergence when an old primary rejoins. `.replication status` gains `timeline`, `lag`, `secondaries`, `sync_commit` and `diverged`; `.replication stats` gains `sync_waits`.
- **Performance focus:** Commit latency under sync versus async; lag under write bursts; read scaling across replicas.
- **Validation:** `--chapter 23`. Checks: DML or DDL on a secondary → `ERR readonly`; with `--sync-commit`, a row is visible on the replica as soon as the primary returns `OK`; with the only sync replica down, a commit does **not** return within the probe window and completes once the replica returns; after killing the primary and running `.promote` on a replica, it reports `role=primary` and accepts writes, and the other replica can follow it; an old primary with unshipped divergent writes rejoins with `ERR replication: diverged` instead of silently corrupting data; reported lag shrinks to 0 once writes stop.

---

### Part VIII — Transactions, Concurrency, and Cursors

*Layers: transaction manager, lock manager, MVCC, cursors.* Last among the main parts, because these features build on everything before them.

#### Chapter 24 — Transactions and Atomicity
- **Concept:** ACID; multi-statement transactions; rollback via the undo log (reusing ch 21's machinery); statement-level versus transaction-level failure; the transaction table; commit and abort log records.
- **Reader builds:** `BEGIN`, `COMMIT`, `ROLLBACK`; transaction IDs; runtime undo that also reverts index entries and catalog changes.
- **Performance focus:** Cost of long transactions (undo volume, WAL retention); commit batching inside one transaction versus autocommit.
- **Validation:** `--chapter 24`. Checks: `ROLLBACK` restores tables and indexes exactly (verified with scans and `.lookup`); a failed statement inside a transaction (e.g. a unique violation) undoes only that statement and the transaction can still commit; `COMMIT`/`ROLLBACK` without `BEGIN` and nested `BEGIN` → `ERR txn`; crash before `COMMIT` means none of the transaction survives, crash after `OK` from `COMMIT` means all of it does (crash loop); replicas never show uncommitted data; a 10k-row transaction commits with a number of WAL flushes bounded by 1 plus the pages it allocated or freed plus the dirty pages the pool wrote back (not by its row or statement count), against one flush per statement in autocommit. A test hook, `.fail after <n>`, makes the n-th page-changing log record fail so that statement-level undo is tested at every position.

#### Chapter 25 — Locking and Isolation
- **Concept:** Concurrency anomalies (dirty read, lost update, non-repeatable read, phantom); serializability; strict two-phase locking; lock modes and the compatibility matrix; multi-granularity (intention) locks; predicate/next-key locking for phantoms; deadlock detection with a waits-for graph and victim selection.
- **Reader builds:** A lock manager (modes `IS IX S SIX X`; catalog, table, row and `writer` resources; `--lock-escalation N`) and multiple logical sessions within one process. The harness drives them with `.session <n>` (see §4.5); `.locks` lists held and awaited locks and `.stats` gains `lock_grants`, `lock_waits`, `deadlocks`. Blocked statements print `WAIT` and complete later.
- **Performance focus:** Lock-table overhead; lock granularity versus concurrency; lock escalation; throughput collapse under contention; deadlock detection frequency.
- **Validation:** `--chapter 25`. Deterministic interleaving scripts (`.dbt`), one per anomaly, show the anomaly is prevented: a writer blocks a conflicting reader (`WAIT`) until commit; lost updates are impossible; a range scan blocks an insert into that range (no phantoms); a classic two-session deadlock produces `ERR deadlock` in exactly one session, whose transaction is rolled back, while the other completes; a randomized concurrent workload over N sessions produces a final state equivalent to some serial order (checked by the harness against its model).

#### Chapter 26 — MVCC and Snapshot Isolation
- **Concept:** Multi-version concurrency control; version chains and visibility rules (xmin/xmax, snapshots); readers don't block writers; first-updater-wins conflicts; snapshot isolation versus serializability (write skew); garbage collection / vacuum; how indexes and replication interact with versions.
- **Reader builds:** MVCC behind `--concurrency mvcc`: versioned tuples (`xmin`/`xmax`), snapshots at transaction start, visibility checks in scans and index lookups, first-updater-wins conflict detection (`ERR conflict`), logical undo (so several sessions may have uncommitted changes), recovery that rolls back the transactions open at a crash, and `VACUUM`. `.stats table <t>` gains `live_versions` and `dead_versions`.
- **Performance focus:** Version bloat; long-running transactions blocking vacuum; index entries pointing at dead versions; read throughput gained by never blocking.
- **Validation:** `--chapter 26`. Checks: with `--concurrency mvcc`, reads never print `WAIT`; a transaction keeps seeing its snapshot while another session commits changes; concurrent updates of the same row → the second gets `ERR conflict`; a write-skew script succeeds (documenting that SI isn't serializable); `VACUUM` reduces `dead_versions` to 0 and the page count stops growing in update-heavy loops; an open old snapshot prevents removal of the versions it can see; crash recovery and replicas give consistent snapshots.

#### Chapter 27 — Cursors
- **Concept:** Server-side cursors as a suspended iterator tree; `DECLARE`/`FETCH`/`CLOSE`; streaming versus materialized results; cursor lifetime and transactions; cursor stability under concurrent modification (snapshot cursors under MVCC, or locks under 2PL); resource cleanup.
- **Reader builds:** Cursor support in the executor and session state: `DECLARE`/`FETCH`/`CLOSE` (inside a transaction), an operator tree that is built at the first `FETCH` and suspended between commands without pinned frames (index scans resume by key), release of the tree, temp files and cursors at `CLOSE` and at transaction end, stability by locks (default mode) or the snapshot (mvcc), a first-rows rule that streams `ORDER BY` through an index, `.cursors`, `.cursor plan <name>`, and the `.stats` keys `cursors_open`, `cursor_rows`, `pinned_frames`.
- **Performance focus:** Constant memory for arbitrarily large results; pages read ∝ rows fetched; cost of holding pins and locks across fetches; why materializing cursors (e.g. those with `ORDER BY` without an index) cost more.
- **Validation:** `--chapter 27`. Checks: `DECLARE` outside a transaction → `ERR txn`; a session may not change a table its own open cursor reads (`ERR txn`); `FETCH n` returns successive slices that together equal the full query result; `FETCH` past the end → `OK 0 rows`; unknown or closed cursor → `ERR name`; cursors close at transaction end; with `--pool-size 16` on a 100k-row table, the first `FETCH 10` costs a small number of `disk_reads` (no full scan) and the pinned-frame count stays bounded; under `--concurrency mvcc` a cursor doesn't see rows committed by other sessions after `DECLARE`; ordered cursors over an indexed column stream without a sort spill (`temp_pages_written=0`).

---

### Part IX — Performance in Practice

#### Chapter 28 — Benchmarking and Tuning the Whole System
- **Concept:** Designing benchmarks (workload mix, warm-up, steady state, percentiles); a TPC-C-lite / YCSB-style workload; reading `.stats` to find bottlenecks; tuning page size, pool size, eviction policy, work-mem, group commit, and checkpoint interval; profiling the reader's own implementation in their chosen language.
- **Reader builds:** No new engine features. The reader runs experiments, records results, and makes at least one tuning change that they justify with data.
- **Performance focus:** The whole chapter.
- **Validation:** `python3 harness/run.py --cmd ... --bench [workload]`. Benchmark mode **reports**: throughput, latency percentiles, and I/O per operation for several configurations. It never fails on performance (exit 1 if the regression fails, exit 2 for a usage error or a run that cannot complete). It does run the full `--through 27` regression first, so tuning can't break correctness. Workloads: `ycsb-a`, `ycsb-b`, `ycsb-c`, `ycsb-e`, `oltp` (TPC-C-lite), `report`. `--chapter 28` tests the workloads and the benchmark command at small sizes.

---

## 4. Database ⇄ harness contract

This contract applies from chapter 1 and is extended chapter by chapter. Appendix E reproduces it in full for readers. The chapter text, Appendix E, and the harness must all agree.

### 4.1 Process invocation

The reader supplies a launch command, such as `./target/release/byodb` or `python3 mydb.py`. The harness appends flags:

```
<cmd> --data-dir DIR [--page-size B] [--pool-size N] [--eviction clock|lru]
      [--work-mem N] [--fsync on|off] [--group-commit-us N]
      [--listen PORT] [--replicate-from HOST:PORT] [--sync-commit]
      [--concurrency locking|mvcc] [--lock-escalation N]
      [--checkpoint-bytes N]
      [--crash-after-page-writes N] [--crash-after-wal-flushes N] [--torn-write-at N]
```

The database must accept and may ignore flags belonging to chapters it hasn't reached. From ch 20 the harness adds `--fsync off` to every launch that does not name `--fsync` (a `kill -9` cannot lose data the OS already holds, and thousands of fsyncs would make the suite slow). An empty or missing `DIR` means "create a new database." Startup is complete when the database answers the first `.ping`. A start that cannot proceed (invalid flag value, `--page-size` that disagrees with an existing file, corrupt header) writes to stderr, prints nothing on stdout, and exits non-zero.

### 4.2 Request/response framing

- **Requests:** one command per line (UTF-8, `\n`-terminated). SQL statements are always on a single line; a trailing `;` is optional. Meta-commands start with `.`. Lines of at least 4 MiB must be accepted (ch 5: a 1 MiB heap record is a 2 MiB hex string).
- **Responses:** zero or more **row lines**, each starting with `| `, then exactly one **status line**:
  - `OK` or `OK <detail>` (e.g. `OK pong`, `OK 3` rows affected, `OK 12 rows`, `OK 4:7` for a RID),
  - `ERR <category>: <message>`.
- **Row encoding:** columns separated by `|`; `NULL` is `\N`; within TEXT, `\` → `\\`, `|` → `\|`, newline → `\n`; INTEGER in decimal; REAL in shortest round-trip form (the harness compares REALs with a relative tolerance of 1e-9); BOOLEAN as `true`/`false`; binary output (hex) in lowercase.
- **Error categories** (fixed set): `syntax`, `name`, `type`, `constraint`, `capacity`, `io`, `readonly`, `txn`, `deadlock`, `conflict`, `replication`. The harness matches the category, never the message.
- **Streams:** stdout carries only protocol output; stderr is free for logs (the harness captures it and shows it when a test fails).
- **Shutdown:** `.exit` replies `OK`, then flushes and exits 0; EOF on stdin means flush and exit 0 (no reply).

### 4.3 Meta-command catalogue

Once a meta-command is introduced it must stay supported, because `--through N` regression runs reuse earlier chapters' tests.

| Chapter | Meta-commands |
|---|---|
| 1 | `.ping`, `.echo <text>`, `.exit` |
| 2 | `.encode <TYPE> <literal>`, `.decode <TYPE> <hex>`, `.encode_row <T1,T2,..> <lits..>`, `.decode_row <T1,T2,..> <hex>`, `.encode_key <T1,..> <lits..>` (`.encode` and `.decode` also accept the pseudo-type `VARINT`, an unsigned varint) |
| 3 | `.page alloc\|free <id>\|write <id> <off> <hex>\|read <id> <off> <len>\|count`, `.stats`, `.stats reset` |
| 4 | `.slot init <page>`, `.slot insert <page> <hex>` (`OK <slot>`), `.slot get <page> <slot>`, `.slot update <page> <slot> <hex>`, `.slot delete <page> <slot>`, `.slot free <page>` (`OK <bytes>`), `.slot compact <page>` |
| 5 | `.heap insert <hex>\|get <rid>\|update <rid> <hex>\|delete <rid>\|scan` |
| 6 | `.pool pin <id>\|unpin <id> [dirty]\|flush\|clear` |
| 7 | `.table create\|list\|describe\|drop ...`, `.insert <t> <lits..>`, `.scan <t>` |
| 8–9 | `.btree create\|insert\|get\|delete\|range\|bulkload\|stats\|check ...` |
| 10 | `.index create <name> <t> <cols> [unique] [hash]\|drop <name>\|stats <name>`, `.lookup <t> <idx> <lits..>`, `.delete <t> <rid>`, `.update <t> <rid> <lits..>`; `.table create` accepts `<col>:<TYPE>:pk` |
| 11 | `.hash create <name> <TYPE>\|insert <name> <key> <value>\|get <name> <key>\|delete <name> <key>\|stats <name>`; `.index create ... [unique] [hash]` (words in either order); `.lookup` on a hash index needs every column |
| 12 | `.tokens <sql>` (argument escapes `\\` and `\n`; one row `KIND text` per token, then `EOF`; errors `ERR syntax: ... at <line>:<col>`) |
| 13 | `.ast <sql>` (argument escapes as for `.tokens`; one row holding the S-expression, then `OK`; errors `ERR syntax: ... at <line>:<col>`) |
| 14 | `.bind <sql>` (argument escapes as for `.tokens`; a `SELECT` answers one row `name:TYPE` per output column then `OK`, any other statement a bare `OK`; errors `ERR name`, `ERR type`, `ERR capacity`, or the parser's `ERR syntax: ... at <line>:<col>`) |
| 15 | none: a line that does not start with `.` is one SQL statement (`CREATE`/`DROP`, `INSERT`, `SELECT` over one table with `WHERE`/`LIMIT`, `UPDATE`, `DELETE`); `NOT NULL` is enforced everywhere rows are written |
| 16 | `.set agg hash\|sort\|auto` (answers `OK`; any other `.set` form is `ERR syntax`); `.stats` gains `temp_pages_written`; `--work-mem` takes effect |
| 17 | `.set join nested\|block\|index\|hash\|auto` (answers `OK`; any other form is `ERR syntax`; lasts until the process exits, a new process starts in `auto`); `SELECT` runs multi-table `FROM` lists (`JOIN ... ON`, commas) as left-deep joins; no new flag or `.stats` key |
| 18 | `.set opt on\|off` (answers `OK`; any other form is `ERR syntax`; lasts until the process exits, a new process starts `on`); SQL `EXPLAIN <select>` answers one row line per operator (`<indent><Name>(<detail>)`, two spaces per level), then `OK`; no new flag or `.stats` key |
| 19 | SQL `ANALYZE [<t>]` (answers `OK`); `.stats table <t>` (one `key=value` row line each: `analyzed`, then `rows`, `pages` and `<column>.distinct\|nulls\|min\|max`); `EXPLAIN` lines gain a trailing `rows=<n>` when the statement is planned by cost; no new flag or `.stats` key |
| 20 | `.wal stats\|dump [n]`, `.page lsn <id>` (`.stats` gains `flushes`) |
| 21 | `.checkpoint`, `.recovery stats` |
| 22 | `.replication status\|stats` |
| 23 | `.promote`; `.replication status` gains `timeline`, `lag`, `secondaries`, `sync_commit`, `diverged`; `.replication stats` gains `sync_waits`; `--sync-commit` takes effect; secondaries answer writes with `ERR readonly`; a diverged process answers `ERR replication: diverged`; `.wal dump` gains the record type `TIMELINE` |
| 24 | SQL `BEGIN`, `COMMIT`, `ROLLBACK` (bare `OK`; `ERR txn` for a nested `BEGIN` and for `COMMIT`/`ROLLBACK` with none open); `.txn status` (eight `key=value` rows: `active`, `txid`, `first_lsn`, `records`, `commits`, `rollbacks`, `statement_undos`, `undo_records`); `.fail after <n>\|off` (the n-th page-changing log record fails with `ERR io`, once; a test hook like the chapter 21 fault flags); `.checkpoint` is `ERR txn` while a transaction with changes is open; `.wal dump` gains the record type `BEGIN` |
| 25 | `.session <n>`, `.locks` (`.stats` gains `lock_grants`, `lock_waits`, `deadlocks`) |
| 26 | `--concurrency mvcc` takes effect (no locks, no `WAIT`, snapshots, `ERR conflict`); SQL `VACUUM [t]` (`OK <n>`; `OK 0` in the default mode); `.stats table` gains `live_versions`, `dead_versions` in mvcc mode; `.wal dump` gains the record type `STMT` |
| 27 | SQL `DECLARE c CURSOR FOR <select>` (bare `OK`; `ERR txn` outside a transaction, `ERR name` for a name in use), `FETCH [n] FROM c` (rows, then `OK <k> rows`; `OK 0 rows` past the end; `ERR name` for an unknown or closed cursor), `CLOSE c`; cursors end with their transaction; `.cursors` (`\| <name>\|<fetched>\|<exhausted>`), `.cursor plan <name>`; `.stats` gains `cursors_open`, `cursor_rows`, `pinned_frames` |
| 28 | no new meta-command, flag or `.stats` key; harness option `--bench [WORKLOAD,...]` with `--bench-config`, `--bench-rows`, `--bench-ops`, `--bench-warmup`, `--bench-dist`, `--bench-pipeline`, `--bench-json`, `--no-regression`, `--no-verify` (chapter 28, P.7) |

`.stats` output is one `key=value` per row line. The full key list, with the chapter that introduces each key, is in Appendix D. Keys a chapter hasn't reached yet may be omitted.

### 4.4 Literal syntax in meta-commands

Meta-commands use SQL literal syntax: `42`, `-3.5`, `'text with ''quote'''`, `NULL`, `true`/`false`. Hex arguments are bare lowercase hex (`deadbeef`). RIDs are `page:slot`. A TEXT literal may also be written `x'6162'` (lowercase hex of its UTF-8 bytes), the only way to put a NUL or a newline in a one-line request (from ch 2).

### 4.5 Sessions and deterministic concurrency (from ch 25)

- `.session <n>` switches the current logical session (session 1 is the default). Each session has its own transaction state. The harness sends every command over the same stdin, so interleavings are fully deterministic.
- If a statement must wait for a lock, the database prints the status line `WAIT` and the harness moves on to commands for other sessions.
- When a later command unblocks a waiting statement, the database prints the waiter's output **after** the unblocking command's own response. Each of those lines is prefixed `[s<n>] ` (e.g. `[s2] | 5|bob`, `[s2] OK 1 rows`).
- Sending a command to a session that is currently waiting → `ERR txn: session busy`.

---

## 5. Test harness architecture

**Status: built (chapters 1-28), with a private reference implementation in `reference/` and harness self-tests in `harness/selftest/`.** The harness for a chapter is written only after that chapter's prose is written, and it must implement exactly the contract the chapter text states. Each chapter's harness is verified against the reference implementation. Don't write harness code ahead of the book content.

### 5.1 Technology

- Python 3.10+, **standard library only** (no pip installs), so any reader can run it whatever their implementation language.
- It drives the reader's database as a subprocess (`subprocess.Popen`, pipes), with per-command timeouts (default 5 s, generous for slow languages), and uses `socket` for port allocation in replication tests and signals for crash tests.

### 5.2 Planned layout

```
harness/
  run.py                    # CLI entry point
  dbtest/
    driver.py               # spawn/restart/kill the DB, send commands, read until status line, timeouts
    protocol.py             # parse row/status lines, unescape values, [sN] session tagging
    script.py               # .dbt script runner
    assertions.py           # result comparison (exact, rowsort, REAL tolerance), error-category matching
    models.py               # reference models: dict/sorted-map, relational model for SQL results
    gen.py                  # seeded data and workload generators
    cluster.py              # multi-process primary/secondary orchestration (ports, readiness, teardown)
    report.py               # pass/fail summary, failing transcript dump, stderr capture
    bench.py                # ch 28 benchmark mode
  chapters/
    ch01/ *.dbt  test_*.py
    ch02/ ...
    ...
    ch28/
```

### 5.3 Invocation

```
python3 harness/run.py --cmd "<launch command>" --chapter N        # one chapter
python3 harness/run.py --cmd "<launch command>" --through N        # chapters 1..N (regression)
python3 harness/run.py --cmd "..." --chapter N --test <name>       # one test
python3 harness/run.py --cmd "..." --chapter N --seed 1234         # reproduce a randomized run
python3 harness/run.py --cmd "..." --bench [workload[,workload...]] # ch 28: regression through 27, then the report
                                       [--bench-config NAME|NAME=FLAGS]... [--bench-rows N] [--bench-ops N] [--bench-warmup N]
                                       [--bench-dist zipf|uniform] [--bench-pipeline N] [--bench-json FILE] [--no-regression] [--no-verify]
```

Options: `--timeout`, `--keep-data` (keeps temp data dirs on failure), `--verbose` (prints the full transcript). Every test gets a fresh temp `--data-dir`. Exit code 0 means everything passed. A failure prints the seed, the last ~30 commands and responses, the expected versus actual output, and the database's stderr.

### 5.4 Two kinds of tests

1. **`.dbt` script tests** (most tests). A plain-text, sqllogictest-like format readers can open and understand:
   ```
   # comment
   > CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)
   OK
   > INSERT INTO users VALUES (1, 'ann'), (2, NULL)
   OK 2
   @rowsort
   > SELECT id, name FROM users
   | 1|ann
   | 2|\N
   OK 2 rows
   > SELECT nope FROM users
   @error name
   @restart                 # graceful restart (close stdin, wait, relaunch, same data dir)
   @crash                   # SIGKILL then relaunch
   @sexp                    # next command's rows compare as S-expressions (ch 13)
   @at 1:11                 # previous ERR message must end with ' at 1:11' (ch 12-13)
   @session 2               # sugar for `.session 2`
   @expect-wait
   @stats disk_reads <= 12  # assert on .stats after the previous command
   @flags --pool-size 8     # (file header) launch flags for this script
   ```
   A listed status `OK <rid>` matches any `OK <page>:<slot>`, for commands whose RID the database chooses (`.insert`, ch 7).
2. **Python tests** (`test_*.py`) for things scripts can't express: randomized workloads checked against `models.py`, crash loops with fault-injection flags, torn-write checks that inspect `db.byo` bytes directly, multi-process replication with `cluster.py`, and serializability checks over randomized multi-session interleavings. They use a tiny in-house runner (`run.py` discovers `test_*` functions), not pytest.

### 5.5 Assertion principles

- **Behavior over internals.** Only the byte-exact pieces listed in §2.2 are checked at the byte level. Everything else is checked through the protocol.
- **Deterministic performance checks.** Performance is checked with `.stats` counters (`disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions`, `heap_reads`, `temp_pages_written`, `flushes`, ...) after `.pool clear` + `.stats reset`, against bounds derived from the formulas in that chapter's performance section. Wall-clock time is used only as a generous timeout (e.g. linear-time tokenizing) and in ch 28 benchmark reports.
- **Bounds, not exact numbers**, except where the algorithm is fully specified (e.g. LRU hit/miss counts in ch 6). Bounds must leave room for any reasonable implementation of the book's design.
- **Seeded randomness.** Every randomized test prints its seed, and `--seed` reproduces it exactly.
- **Regression.** Chapter N's tests must keep passing in every later chapter. A chapter must not change earlier observable behavior without updating the earlier chapter's text and tests.

### 5.6 Harness build workflow (for agents, later)

1. Read the finished chapter text, especially its *Project spec* and *Validation* sections.
2. Write the `.dbt` and Python tests for exactly the behavior the text specifies. If a test needs behavior the text doesn't specify, fix the text first.
3. Run the tests against the reference implementation (kept outside the reader-facing material) until they pass, then check that they fail against deliberately broken variants (e.g. no fsync, wrong eviction, missing undo).
4. Update §4.3 and Appendices A–E if the contract changed.

---

## 6. Authoring conventions

### 6.1 Repository layout

```
AGENTS.md
book/
  README.md                         # table of contents, how to use the book and harness
  part01-foundations/
    ch01-shape-of-a-database.md
    ch02-encoding-values-and-rows.md
    ch03-files-and-pages.md
    figures/ch01-architecture.svg ...
  part02-storage-engine/            (ch04–ch07)
  part03-indexing/                  (ch08–ch11)
  part04-sql-front-end/             (ch12–ch14)
  part05-query-processing/          (ch15–ch19)
  part06-durability/                (ch20–ch21)
  part07-replication/               (ch22–ch23)
  part08-transactions-concurrency/  (ch24–ch27)
  part09-performance/               (ch28)
  appendix/
    a-token-format.md
    b-ast-grammar.md
    c-file-format.md               # byte-exact pieces: varint, file header, page header
    d-explain-and-stats.md         # EXPLAIN operator names, .stats keys
    e-harness-protocol.md          # full §4 contract for readers
harness/                            # built later, see §5
tools/build_ebook.py                # builds output/*.epub and output/*.pdf: python3 tools/build_ebook.py REVISION
output/                             # committed EPUB and PDF editions (title page, TOC, chapter order from book/README.md)
```

File names use two-digit chapter numbers and kebab-case slugs.

### 6.2 Chapter template

Every chapter has these sections in this order:

1. **Where we are**: the architecture diagram with the current layer highlighted; one paragraph connecting to the previous chapter.
2. **Goals**: 3–6 bullets the reader will be able to do.
3. **Concepts**: the teaching core, with several subsections, SVG figures, worked examples, and pseudocode only where required.
4. **Performance**: costs, I/O formulas, trade-offs, and what real systems (PostgreSQL, SQLite, InnoDB, etc.) do differently and why.
5. **Project**: a precise spec of required behavior, new flags, new meta-commands and their exact output formats, and error cases. This section is normative: the harness tests exactly this.
6. **Validation**: the harness command, what the tests check, and tips for debugging failures (`--verbose`, `--seed`, `--keep-data`).
7. **Going further**: optional extensions (not tested) and further reading.

Target length: 5,000–9,000 words per chapter.

### 6.3 Code policy

- Allowed: language-neutral pseudocode (≤ ~25 lines per block), byte-layout tables, protocol transcripts, formulas.
- Not allowed: implementations in a real programming language, scaffolding or starter code, and anything that dictates the reader's module structure beyond the interfaces in §4.
- Prefer explaining an algorithm's invariants and edge cases over showing its code. The reader should be able to implement it from the prose.

### 6.4 SVG figures

- Hand-authored, self-contained SVG in `figures/`, referenced with relative Markdown image links. Each has a `<title>` and `<desc>` for accessibility.
- No external fonts, images, or scripts. Use a generic font stack (`font-family="system-ui, sans-serif"`, monospace for bytes).
- A consistent palette across the book, readable on light and dark backgrounds (transparent background, mid-tone strokes, or explicit light panels). Keep one color per concept (e.g. pages, pinned frames, WAL records, locks) for the whole book.
- Use a figure for any layout, state change, or flow: page and slot layouts, B+tree splits before and after, buffer pool frame states, plan trees, WAL and LSN timelines, recovery phases, replication topologies, lock waits-for graphs, MVCC version chains.
- Aim for 3–8 figures per chapter. Every figure has a caption sentence in the Markdown, and the prose refers to it.

### 6.5 Consistency rules

- Terminology is fixed: page, frame, RID, LSN, page-LSN, pin, dirty, primary/secondary (replica), snapshot. Define each term on first use and link back to that definition later.
- A change to the protocol, a flag, a meta-command, a `.stats` key, or an `EXPLAIN` operator name must update §4.3 in this file, the relevant appendix, and the chapter's Project section in the same change.
- Numbers used in Validation bounds must match the formulas in the chapter's Performance section.
