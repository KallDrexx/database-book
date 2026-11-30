# Build Your Own SQL Database

A 28-chapter, project-driven book. You build **ByoDB**, a persistent, indexed, replicated,
transactional SQL database, in **any programming language you like**. The book explains the
concepts; you write the code. A Python test harness checks each chapter's milestone by talking
to your program over stdin/stdout, so it never cares what language you chose.

## Quick start

1. **Create your own repository** for your database (any language):

       mkdir ~/byodb && cd ~/byodb && git init

2. **Copy the test harness into it** (from a clone of this book):

       /path/to/database-book/tools/copy-harness.sh ~/byodb

   This creates `~/byodb/harness/`. It is self-contained and needs only Python 3.10+ (standard
   library, no pip installs). To update it later, delete `~/byodb/harness` and run the script again.

3. **Read [Chapter 1](book/part01-foundations/ch01-shape-of-a-database.md)** and implement its
   *Project* section. Then run its tests from your repository:

       python3 harness/run.py --cmd "<your launch command>" --chapter 1

   `<your launch command>` is whatever starts your program, e.g. `./target/release/byodb` or
   `python3 mydb.py`. The harness appends flags such as `--data-dir DIR` itself.

4. Move on one chapter at a time. Keep earlier chapters passing with `--through N`:

       python3 harness/run.py --cmd "<your launch command>" --through 5

## Harness options

    --chapter N            run one chapter's tests
    --through N            run chapters 1..N (regression)
    --test <name>          run a single test
    --seed 1234            reproduce a randomized run
    --verbose              print full transcripts
    --keep-data            keep temp data directories of failed tests
    --timeout SECONDS      per-command timeout (default 5)
    --bench [WORKLOAD]     chapter 28: regression through 27, then a benchmark report

A failure prints the seed, the last ~30 commands and responses, expected versus actual output,
and your database's stderr. Exit code 0 means everything selected passed. From chapter 22 the
tests use loopback TCP ports, and from chapter 23 they use `SIGSTOP`/`SIGCONT`, so you need a
POSIX system.

## How each chapter works

Every chapter has the same sections: **Where we are, Goals, Concepts, Performance, Project,
Validation, Going further**. The *Project* section is the normative spec for the commands,
output formats and errors the harness tests. The book contains pseudocode, byte layouts and
protocol transcripts only; you write every line of the implementation. Keep
[Appendix E](book/appendix/e-harness-protocol.md) open as the full protocol reference.

## Chapters

### Part I: Foundations
1. [The Shape of a Database](book/part01-foundations/ch01-shape-of-a-database.md)
2. [Encoding Values and Rows](book/part01-foundations/ch02-encoding-values-and-rows.md)
3. [Files and Pages: The Disk Manager](book/part01-foundations/ch03-files-and-pages.md)

### Part II: The Storage Engine
4. [Slotted Pages](book/part02-storage-engine/ch04-slotted-pages.md)
5. [Heap Files and Record IDs](book/part02-storage-engine/ch05-heap-files-and-record-ids.md)
6. [The Buffer Pool](book/part02-storage-engine/ch06-buffer-pool.md)
7. [Tables, Tuples, and the System Catalog](book/part02-storage-engine/ch07-tables-tuples-and-catalog.md)

### Part III: Indexing
8. [B+Trees I: Search and Insert](book/part03-indexing/ch08-btrees-search-and-insert.md)
9. [B+Trees II: Delete, Range Scans, Bulk Loading](book/part03-indexing/ch09-btrees-delete-range-bulkload.md)
10. [Secondary and Composite Indexes](book/part03-indexing/ch10-secondary-and-composite-indexes.md)
11. [Hash Indexes](book/part03-indexing/ch11-hash-indexes.md)

### Part IV: The SQL Front End
12. [Tokenizing SQL](book/part04-sql-front-end/ch12-tokenizing-sql.md)
13. [Parsing to an Abstract Syntax Tree](book/part04-sql-front-end/ch13-parsing-to-an-ast.md)
14. [Binding and Semantic Analysis](book/part04-sql-front-end/ch14-binding-and-semantic-analysis.md)

### Part V: Query Processing
15. [The Iterator Execution Model](book/part05-query-processing/ch15-iterator-execution-model.md)
16. [Sorting and Aggregation](book/part05-query-processing/ch16-sorting-and-aggregation.md)
17. [Joins](book/part05-query-processing/ch17-joins.md)
18. [Logical Planning and Rule-Based Optimization](book/part05-query-processing/ch18-rule-based-optimization.md)
19. [Cost-Based Optimization](book/part05-query-processing/ch19-cost-based-optimization.md)

### Part VI: Durability
20. [Write-Ahead Logging](book/part06-durability/ch20-write-ahead-logging.md)
21. [Crash Recovery](book/part06-durability/ch21-crash-recovery.md)

### Part VII: Replication
22. [Log Shipping: Primary and Secondary](book/part07-replication/ch22-log-shipping.md)
23. [Operating Replicas: Sync, Failover, and Read Scaling](book/part07-replication/ch23-operating-replicas.md)

### Part VIII: Transactions, Concurrency, and Cursors
24. [Transactions and Atomicity](book/part08-transactions-concurrency/ch24-transactions-and-atomicity.md)
25. [Locking and Isolation](book/part08-transactions-concurrency/ch25-locking-and-isolation.md)
26. [MVCC and Snapshot Isolation](book/part08-transactions-concurrency/ch26-mvcc-and-snapshot-isolation.md)
27. [Cursors](book/part08-transactions-concurrency/ch27-cursors.md)

### Part IX: Performance in Practice
28. [Benchmarking and Tuning the Whole System](book/part09-performance/ch28-benchmarking-and-tuning.md)

### Appendices
- [A. Token format](book/appendix/a-token-format.md)
- [B. AST grammar](book/appendix/b-ast-grammar.md)
- [C. File format (byte-exact pieces)](book/appendix/c-file-format.md)
- [D. EXPLAIN operators and `.stats` keys](book/appendix/d-explain-and-stats.md)
- [E. Harness protocol](book/appendix/e-harness-protocol.md)

## Ebooks

EPUB and PDF editions are in [`output/`](output/).
