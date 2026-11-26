# Build Your Own SQL Database

Over 28 chapters you build **ByoDB**: a working, persistent, indexed, replicated,
transactional SQL database, in any programming language you like. The book explains the
concepts; you write the code. A test harness (Python 3, standard library only) checks
each chapter's milestone by talking to your program over stdin/stdout.

## How to use the book

1. Pick a language and a launch command (for example `./target/release/byodb` or
   `python3 mydb.py`). The harness appends flags such as `--data-dir DIR`.
2. Read a chapter in order. Each one has the same shape: **Where we are**, **Goals**,
   **Concepts**, **Performance**, **Project**, **Validation**, **Going further**.
3. Implement the **Project** section. It is the normative spec for that chapter's commands,
   output formats and error cases.
4. Run the chapter's tests (below). Earlier chapters must keep passing: use `--through N`.
5. Keep [Appendix E](appendix/e-harness-protocol.md) open; it is the full protocol contract.

Code in the book is limited to language-neutral pseudocode, byte-layout tables, and protocol
transcripts. You write every line of the implementation.

## Running the harness

    python3 harness/run.py --cmd "<your launch command>" --chapter N      # one chapter
    python3 harness/run.py --cmd "<your launch command>" --through N      # chapters 1..N
    python3 harness/run.py --cmd "..." --chapter N --test <name>          # one test
    python3 harness/run.py --cmd "..." --chapter N --seed 1234            # reproduce a random run
    python3 harness/run.py --cmd "..." --chapter N --verbose --keep-data  # debugging
    python3 harness/run.py --cmd "..." --bench [WORKLOAD]                 # chapter 28: regression, then a benchmark report

The harness needs only Python 3.10 or later; it uses no third-party packages. Every test gets a
fresh temporary data directory. A failure prints the seed, the last 30 commands and responses,
expected versus actual output, and your database's stderr. Exit code 0 means every selected test
passed; a chapter with no tests yet reports `no tests` and does not fail. The per-command timeout
is `--timeout` seconds (default 5). From chapter 22 the tests start a primary and one or two secondaries, each with its own data directory, and let them connect over loopback TCP ports (`127.0.0.1`) that the harness picks; they need a machine that allows that. From chapter 23 some tests pause a process with `SIGSTOP` and resume it with `SIGCONT`, so they need a POSIX system. From chapter 20 the harness adds `--fsync off` to every launch that does not name `--fsync` (a `kill -9` cannot lose data the operating system already holds).

## Table of contents

### Part I: Foundations
1. [The Shape of a Database](part01-foundations/ch01-shape-of-a-database.md)
2. [Encoding Values and Rows](part01-foundations/ch02-encoding-values-and-rows.md)
3. [Files and Pages: The Disk Manager](part01-foundations/ch03-files-and-pages.md)

### Part II: The Storage Engine
4. [Slotted Pages](part02-storage-engine/ch04-slotted-pages.md)
5. [Heap Files and Record IDs](part02-storage-engine/ch05-heap-files-and-record-ids.md)
6. [The Buffer Pool](part02-storage-engine/ch06-buffer-pool.md)
7. [Tables, Tuples, and the System Catalog](part02-storage-engine/ch07-tables-tuples-and-catalog.md)

### Part III: Indexing
8. [B+Trees I: Search and Insert](part03-indexing/ch08-btrees-search-and-insert.md)
9. [B+Trees II: Delete, Range Scans, Bulk Loading](part03-indexing/ch09-btrees-delete-range-bulkload.md)
10. [Secondary and Composite Indexes](part03-indexing/ch10-secondary-and-composite-indexes.md)
11. [Hash Indexes](part03-indexing/ch11-hash-indexes.md)

### Part IV: The SQL Front End
12. [Tokenizing SQL](part04-sql-front-end/ch12-tokenizing-sql.md)
13. [Parsing to an Abstract Syntax Tree](part04-sql-front-end/ch13-parsing-to-an-ast.md)
14. [Binding and Semantic Analysis](part04-sql-front-end/ch14-binding-and-semantic-analysis.md)

### Part V: Query Processing
15. [The Iterator Execution Model](part05-query-processing/ch15-iterator-execution-model.md)
16. [Sorting and Aggregation](part05-query-processing/ch16-sorting-and-aggregation.md)
17. [Joins](part05-query-processing/ch17-joins.md)
18. [Logical Planning and Rule-Based Optimization](part05-query-processing/ch18-rule-based-optimization.md)
19. [Cost-Based Optimization](part05-query-processing/ch19-cost-based-optimization.md)

### Part VI: Durability
20. [Write-Ahead Logging](part06-durability/ch20-write-ahead-logging.md)
21. [Crash Recovery](part06-durability/ch21-crash-recovery.md)

### Part VII: Replication
22. [Log Shipping: Primary and Secondary](part07-replication/ch22-log-shipping.md)
23. [Operating Replicas: Sync, Failover, and Read Scaling](part07-replication/ch23-operating-replicas.md)

### Part VIII: Transactions, Concurrency, and Cursors
24. [Transactions and Atomicity](part08-transactions-concurrency/ch24-transactions-and-atomicity.md)
25. [Locking and Isolation](part08-transactions-concurrency/ch25-locking-and-isolation.md)
26. [MVCC and Snapshot Isolation](part08-transactions-concurrency/ch26-mvcc-and-snapshot-isolation.md)
27. [Cursors](part08-transactions-concurrency/ch27-cursors.md)

### Part IX: Performance in Practice
28. [Benchmarking and Tuning the Whole System](part09-performance/ch28-benchmarking-and-tuning.md)

### Appendices
- [A. Token format](appendix/a-token-format.md)
- [B. AST grammar](appendix/b-ast-grammar.md)
- [C. File format (byte-exact pieces)](appendix/c-file-format.md)
- [D. EXPLAIN operators and `.stats` keys](appendix/d-explain-and-stats.md)
- [E. Harness protocol](appendix/e-harness-protocol.md)

For authors: the [figure style guide](figures-style.md) fixes the palette and SVG rules.

## Dependency hints for readers

Chapters build on earlier ones, and `--through N` runs every earlier chapter's tests. A few
groups depend on little: the tokenizer and parser (ch 12-13) need only the ch 1 REPL, and the
binder (ch 14) adds only the catalog from ch 7. Replication (ch 22-23) needs the WAL from ch 20-21
but nothing from Part VIII. Transactions (ch 24) need the log and recovery of ch 20-21 and SQL statements from Part V; replicas (ch 22-23) apply a transaction only when it ends, so they need nothing added for it.
