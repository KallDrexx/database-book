# Appendix E: Harness Protocol

The complete contract between your database and the test harness. The chapter text, this
appendix, and the harness agree; if you find a disagreement, the chapter's **Project** section wins.

## E.1 Process invocation

You supply a launch command, such as `./target/release/byodb` or `python3 mydb.py`. The
harness appends flags:

    <cmd> --data-dir DIR [--page-size B] [--pool-size N] [--eviction clock|lru]
          [--work-mem N] [--fsync on|off] [--group-commit-us N]
          [--listen PORT] [--replicate-from HOST:PORT] [--sync-commit]
          [--concurrency locking|mvcc]
          [--checkpoint-bytes N] [--lock-escalation N]
          [--crash-after-page-writes N] [--crash-after-wal-flushes N] [--torn-write-at N]

- Accept every flag from the start; ignore the ones belonging to chapters you have not reached.
- An empty or missing `DIR` means "create a new database".
- Defaults: page size 4096, pool size 256, eviction `clock`, work-mem 64 pages, concurrency `locking`.
- From chapter 20 the harness adds `--fsync off` to every launch that does not name `--fsync`: `kill -9` cannot lose data the operating system already holds, and a power cut cannot be simulated.
- Startup is complete when the database answers the first `.ping`. The harness waits up to
  15 seconds for it.
- From chapter 3 the database opens or creates `DIR/db.byo` before answering the first `.ping`.
  `--page-size` must be a power of two from 1024 to 65536 and, for an existing file, must equal
  the page size in its header. A start that cannot proceed (invalid flag value, page-size
  mismatch, bad magic, a file shorter than its header says) writes a message to stderr, writes
  nothing to stdout, leaves the file unmodified and exits with a non-zero code.

## E.2 Request and response framing

**Requests**: one command per line, UTF-8, terminated by `\n`. SQL statements are always on a single
line; a trailing `;` is optional. Meta-commands start with `.`. Blank lines (empty, or only spaces and
tabs) are ignored (no output). A `\r` just before the `\n` is part of the terminator. A final request
without `\n` before EOF is still executed. Lines of at least 1 MiB must be accepted (chapter 5 raises this to 4 MiB, so a 1 MiB record fits in a `.heap insert`). A line that is not
valid UTF-8 gets `ERR syntax`. Meta-command names are matched exactly (case-sensitive); until chapter 15 a
line that does not start with `.` gets `ERR syntax`; from chapter 15 on such a line is one SQL statement (chapter 15, P.1).

**Responses**: zero or more **row lines**, each starting with `| `, then exactly one **status line**:

| Status line | Meaning |
|---|---|
| `OK` or `OK <detail>` | success; detail examples: `OK pong`, `OK 3` (rows affected), `OK 12 rows`, `OK 4:7` (a RID) |
| `ERR <category>: <message>` | failure |
| `WAIT` | the statement is blocked on a lock (from chapter 25, section E.5) |

**Row encoding**: columns are separated by `|`. The text after the `| ` prefix is the row body.

| Value | Encoding |
|---|---|
| NULL | `\N` |
| TEXT | UTF-8, with three escapes (below) |
| INTEGER | decimal |
| REAL | shortest round-trip decimal; compared with relative tolerance 1e-9 |
| BOOLEAN | `true` / `false` |
| binary output | lowercase hex |

TEXT escapes: a backslash is written as two backslashes (`\\`), a pipe as backslash-pipe
(`\|`), and a newline as backslash-n (`\n`). A cell that is exactly `\N` is NULL; the text
`\N` is written `\\N`.

**Error categories** (fixed set): `syntax`, `name`, `type`, `constraint`, `capacity`, `io`,
`readonly`, `txn`, `deadlock`, `conflict`, `replication`. The harness matches the category only,
never the message text.

**Streams**: stdout carries only protocol output. Anything else (logs, debug) goes to stderr, which
the harness captures and shows when a test fails. Flush stdout after every response.

**Shutdown**: `.exit` replies `OK`, then flushes and exits with code 0. EOF on stdin means flush and exit
with code 0 (no reply).

## E.3 Meta-command catalogue

Once a meta-command is introduced it must stay supported; `--through N` runs reuse earlier tests.

| Chapter | Meta-commands |
|---|---|
| 1 | `.ping`, `.echo <text>`, `.exit` (`.ping` and `.exit` take no arguments; `.echo` text is everything after one space) |
| 2 | `.encode <TYPE> <literal>`, `.decode <TYPE> <hex>`, `.encode_row <T1,T2,..> <lits..>`, `.decode_row <T1,T2,..> <hex>`, `.encode_key <T1,..> <lits..>` (`.encode` and `.decode` also accept the pseudo-type `VARINT`, an unsigned varint) |
| 3 | `.page alloc\|free <id>\|write <id> <off> <hex>\|read <id> <off> <len>\|count`, `.stats`, `.stats reset` |
| 4 | `.slot init <page>`, `.slot insert <page> <hex>` (`OK <slot>`), `.slot get <page> <slot>`, `.slot update <page> <slot> <hex>`, `.slot delete <page> <slot>`, `.slot free <page>` (`OK <bytes>`), `.slot compact <page>` |
| 5 | `.heap insert <hex>\|get <rid>\|update <rid> <hex>\|delete <rid>\|scan` |
| 6 | `.pool pin <id>\|unpin <id> [dirty]\|flush\|clear` |
| 7 | `.table create\|list\|describe\|drop ...`, `.insert <t> <lits..>`, `.scan <t>` |
| 8-9 | `.btree create\|insert\|get\|delete\|range\|bulkload\|stats\|check ...` |
| 10-11 | `.index create <name> <t> <col,..> [unique] [hash]` (`hash` from chapter 11; the two words in either order), `.index drop <name>`, `.index stats <name>`, `.lookup <t> <idx> <lits..>`, `.delete <t> <rid>`, `.update <t> <rid> <lits..>`; `.table create` accepts `<col>:<TYPE>:pk` |
| 11 | `.hash create <name> <TYPE>`, `.hash insert <name> <key> <value>`, `.hash get <name> <key>`, `.hash delete <name> <key>`, `.hash stats <name>` |
| 12 | `.tokens <sql>` (the argument is decoded first: `\\` is one backslash, `\n` a line feed; one row `\| KIND text` per token, then `\| EOF`, then `OK`) |
| 13 | `.ast <sql>` (the argument is decoded as for `.tokens`; one row `\| <s-expression>`, then `OK`; errors `ERR syntax: ... at <line>:<col>`) |
| 14 | `.bind <sql>` (the argument is decoded as for `.tokens`; a `SELECT` answers one row `\| <name>:<TYPE>` per output column, then `OK`; any other statement a bare `OK`; errors `ERR name`, `ERR type`, `ERR capacity`, or the parser's `ERR syntax: ... at <line>:<col>`) |
| 15 | no new meta-command: a line that does not start with `.` is one SQL statement (see below) |
| 16 | `.set agg hash\|sort\|auto` (answers `OK`; any other `.set` form is `ERR syntax`) |
| 17 | `.set join nested\|block\|index\|hash\|auto` (answers `OK`; any other form is `ERR syntax`; see below) |
| 18 | `.set opt on\|off` (answers `OK`; any other form is `ERR syntax`; lasts until the process exits, a new process starts `on`); SQL `EXPLAIN <select>` (see below) |
| 19 | `.stats table <t>` |
| 20 | `.wal stats\|dump [n]`, `.page lsn <id>` (`.stats` gains `flushes`) |
| 21 | `.checkpoint`, `.recovery stats` (`.page` offsets keep addressing the whole page; bytes 0 to 11 are its prefix) |
| 22 | `.replication status\|stats` |
| 23 | `.promote`; `.replication status` gains `timeline`, `lag`, `secondaries`, `sync_commit`, `diverged`; `.replication stats` gains `sync_waits` |
| 24 | SQL `BEGIN`, `COMMIT`, `ROLLBACK`; `.txn status`; `.fail after <n>\|off` |
| 25 | `.session <n>`, `.locks` (`.stats` gains `lock_grants`, `lock_waits`, `deadlocks`; flag `--lock-escalation N`) |
| 26 | flag value `--concurrency mvcc`; SQL `VACUUM [t]` (`OK <n>`); `ERR conflict`; `.stats table` gains `live_versions`, `dead_versions` (mvcc only); `.wal dump` gains the record type `STMT` |
| 27 | SQL `DECLARE`, `FETCH`, `CLOSE`; `.cursors`, `.cursor plan <name>`; `.stats` gains `cursors_open`, `cursor_rows`, `pinned_frames` |
| 28 | no new meta-command, flag or `.stats` key; the harness gains `--bench` (section E.7) |

`.page alloc` answers `OK <id>` and `.page count` answers `OK <n>`; `.page read` answers one row
line of lowercase hex. Requests are classified `ERR syntax` first, then `ERR io` (page or byte
range outside the file, write or free of page 0). Chapter 3 gives the exact rules.

`.slot` commands operate on one page and answer `OK <slot>` (insert), `OK <bytes>` (free), a row line of
hex (get) or `OK`. Requests are classified `ERR syntax`, then `ERR io` (page missing or page 0), then
`ERR name` (slot not live), then `ERR capacity` (record does not fit). Chapter 4 gives the exact rules.

`.heap` commands answer `OK <page>:<slot>` (insert), a row line of hex then `OK` (get), `OK` (update, delete),
and one row line `| <rid>|<hex>` per live record followed by `OK <n> rows` (scan, any order). Requests are classified
`ERR syntax`, then `ERR name` (a RID that names no live record). A heap never answers `ERR capacity`. Chapter 5 gives the
exact rules.

`.pool` commands answer `OK` (pin, unpin) or `OK <n>` (flush: pages written; clear: frames dropped). Requests are
classified `ERR syntax`, then `ERR io` (page 0 or a page past the end), then `ERR name` (unpin of a page that is not
pinned), then `ERR capacity` (pin when every frame is pinned). Chapter 6 gives the exact rules, including how `.page`,
`.slot` and `.heap` behave with the pool in place.

`.table`, `.insert` and `.scan` (chapter 7) answer `OK` (create, drop), one row line per table or column then
`OK <n> rows` (list, describe, scan) and `OK <page>:<slot>` (insert, the new row's RID). Table names match
`[A-Za-z_][A-Za-z0-9_]*`, are case-sensitive, and `sys_` is reserved. `.table create` requests are classified
`ERR syntax`, then `ERR type` (unknown column type), then `ERR name` (reserved, duplicate); `.insert` requests
`ERR syntax` (including bad literals), then `ERR name` (unknown table), then `ERR type` (arity or value type).
Chapter 7 gives the exact rules.

`.btree` (chapter 8) answers `OK` (create, insert, check), `| <value>` then `OK 1 rows` or just `OK 0 rows` (get), and four
row lines `height=`, `nodes=`, `leaves=`, `keys=` then `OK` (stats). Tree names follow the identifier rules of tables (no
reserved names) and live in their own namespace. Requests are classified `ERR syntax`, then `ERR name`, then `ERR type`,
then `ERR capacity` (inserting a key over a quarter page; a `get` of one answers `OK 0 rows`), then `ERR constraint` (a duplicate key; also what a failing `.btree check`
answers). Chapter 8 gives the exact rules.

`.btree delete`, `range` and `bulkload` (chapter 9) answer `OK 1` or `OK 0` (delete: removed or absent), `| <key>|<value>` per entry in
ascending key order then `OK <n> rows` (range; `*` is an open bound, bounds are inclusive), and `OK <count>` (bulkload of the
keys `start .. start+count-1`, value = key, into an empty INTEGER tree). Requests are classified `ERR syntax`, then `ERR name`,
then `ERR type`, then `ERR constraint` (bulkload into a tree that is not empty). Chapter 9 gives the exact rules.

`.index`, `.lookup`, `.delete` and `.update` (chapter 10) answer `OK` (create, drop, delete, update), four row lines `height=`, `nodes=`,
`leaves=`, `entries=` then `OK` (`.index stats`), and `| <rid>|<col1>|...` per matching row (all table columns, table order) then
`OK <n> rows` (`.lookup`, index order: columns, then RID). `.insert` answers `OK <rid>` as before. A `:pk` column suffix creates a unique
index named `<table>_pk`. Requests are classified `ERR syntax`, then `ERR name` (table, index, column, a duplicate index name, an index of
another table, a RID that is not a live row of the table), then `ERR type`, then `ERR capacity` (an index key over a quarter page, checked for every index before any constraint), then `ERR constraint` (unique or primary key violated, `NULL` in a
primary key, a unique build over duplicates, dropping a primary key's index). A refused
command changes nothing. Chapter 10 gives the exact rules.

`.hash` (chapter 11) is classified like `.btree`: `ERR syntax`, `ERR name`, `ERR type`, `ERR capacity`, `ERR constraint`. `insert` answers `OK`, `get`
answers `| <value>` then `OK 1 rows` or `OK 0 rows`, `delete` answers `OK 1` or `OK 0`, and `stats` answers five rows `global_depth=`, `buckets=`,
`splits=`, `entries=`, `overflow_pages=` then `OK` (so does `.index stats` of a hash index). A hash index answers `.lookup` only when given one value for
every column (otherwise `ERR type`), with matching rows in RID order. The hash function is normative (chapter 11, P.3.1). Chapter 11 gives the exact rules.

`.tokens` (chapter 12) answers one row line per token, `| <KIND> <text>`, then `| EOF`, then plain `OK`; a lexical error answers `ERR syntax: <message> at <line>:<col>` with no row lines. It reads and writes no page. The token format and error positions are in [Appendix A](a-token-format.md). Chapter 12 gives the exact rules.

`.ast` (chapter 13) decodes its argument like `.tokens`, tokenizes the whole text, parses it, and answers one row line holding the S-expression of the syntax tree, then plain `OK`; a lexical or syntax error answers `ERR syntax: <message> at <line>:<col>` with no row lines. It needs no catalog and reads and writes no page. The tree format, the grammar and the error positions are in [Appendix B](b-ast-grammar.md). Chapter 13 gives the exact rules.

`.bind` (chapter 14) decodes its argument like `.tokens`, parses it (a lexical or syntax error is answered exactly as `.ast` answers it), and binds the tree against the catalog. A `SELECT` answers one row line `| <name>:<TYPE>` per output column (`TYPE` is `INTEGER`, `REAL`, `TEXT`, `BOOLEAN` or `NULL`; the type follows the last colon), then plain `OK`; every other statement answers a bare `OK`. A bind error answers `ERR name` (unknown or ambiguous table, column, function or index; invalid or taken names in DDL) or `ERR type` (operand, condition, assignment, arity, aggregate and grouping rules), with no position and no rows; `ERR capacity` is allowed for absurdly deep nesting. When a statement has several errors the first in the order of chapter 14 (P.8) is the one reported. `.bind` reads the cached catalog only: no page is read or written and no counter moves. Chapter 14 gives the exact rules.

SQL statements (chapter 15) are lines that do not start with `.`. `CREATE TABLE`, `CREATE INDEX`, `DROP TABLE` and `DROP INDEX` answer a bare `OK`; `INSERT`,
`UPDATE` and `DELETE` answer `OK <n>` (rows inserted, matched, deleted); `SELECT` answers one row line per result row and then `OK <n> rows`. An error
answers one `ERR` line and no row lines, and the statement changes nothing. Errors are classified `ERR syntax` (the tokenizer or parser, with `at <line>:<col>`),
then `ERR name` and `ERR type` (the binder), then at run time `ERR type` (INTEGER overflow, division by zero, a REAL that is not finite),
`ERR constraint` (`NOT NULL`, `PRIMARY KEY`, unique) and `ERR capacity` (an index key over a quarter page). `NOT NULL` is enforced for `.insert` and `.update` too.
Features of later chapters (joins, `EXPLAIN`, `ANALYZE`, `VACUUM`, transactions, cursors) may answer anything
well-formed until their chapter. Chapter 15 gives the exact rules.

From chapter 16 a `SELECT` over one table also runs `ORDER BY` (NULL smallest, ties in scan order), `DISTINCT`, `GROUP BY`, `HAVING` and the aggregates `COUNT(*)`, `COUNT`, `SUM`, `MIN`, `MAX`, `AVG`. `--work-mem N` is the budget of one sort, aggregation or `DISTINCT` in pages (default 64, at least 3); what does not fit is written to `DATA_DIR/tmp/` (deleted when the statement ends and at startup) and counted in `temp_pages_written`. `.set agg hash|sort|auto` chooses how aggregating queries find their groups: it answers `OK`, changes cost and not answers, lasts until the process exits, and any other `.set` form is `ERR syntax`. Chapter 16 gives the exact rules.

From chapter 17 a `SELECT` may name several tables (`t JOIN u ON c`, `t INNER JOIN u ON c`, `t, u`, mixed) and runs them as a left-deep chain of inner joins in `FROM` order: the answer is the multiset of combinations of one row per range variable for which every `ON` and the `WHERE` condition is true, in no promised order (`NULL` keys never match; an INTEGER key and a REAL key match numerically). `.set join nested|block|index|hash|auto` chooses the algorithm of every join step (a step that cannot use it, for lack of an equality or of an index, runs as a block nested loop); it answers `OK`, changes cost and not answers, lasts until the process exits (a new process starts in `auto`), and any other `.set join` form is `ERR syntax`. There is no new flag or `.stats` key; a hash join that spills counts its partition files in `temp_pages_written`. Chapter 17 gives the exact rules.

From chapter 18 the planner rewrites each statement's conditions and reads tables through indexes. `EXPLAIN <select>` answers one row line per operator of the plan the `SELECT` would run now (`<indent><Name>(<detail>)`, two spaces of indent per level, optional annotations after the closing parenthesis), then a plain `OK`; its errors are the `SELECT`'s own, and it reads no page and runs nothing. With `.set opt on` (the default) constant conditions are folded, a condition that is never true gives an `Empty` source, each condition moves to the lowest operator that has its columns, a table is read through the best index its `col op literal` conditions fit (`IndexScan(<table>.<index>)`), and `.set join auto` picks an index nested loop join when the outer input is one row found by a unique key; `.set opt off` gives chapter 15 to 17's plans. The answer of a statement never depends on the plan; its row order is the plan's; which statements fail at run time may. There is no new flag or `.stats` key. Chapter 18 gives the exact rules.

From chapter 19 `ANALYZE` and `ANALYZE <table>` (answer `OK`; an unknown table is `ERR name`) read each table once and store its statistics: rows, pages, and per column the distinct count, NULL count, minimum and maximum, plus whatever the planner needs for estimates. `.stats table <t>` prints the stored numbers (`analyzed=false` alone if there are none; otherwise `analyzed`, `rows`, `pages` and four `<column>.<key>` lines per column) and reads no page. Statistics change only at the next `ANALYZE`, survive a restart and vanish with their table. A statement whose tables all have statistics (with `.set opt on`) is planned by cost: the access path is the cheaper of a scan and each usable index, the tables of a join are ordered by a search that avoids cross products, each step's algorithm is the cheapest (`.set join` still forces one), and every `EXPLAIN` line ends with `rows=<n>`, the estimated row count. Any other statement is planned as in chapter 18. The answer never depends on the plan. There is no new flag or `.stats` key. Chapter 19 gives the exact rules.

From chapter 20 every command that changes the data file is its own transaction, logged in `DATA_DIR/wal/` and committed with a flushed `COMMIT` record before its reply (a command that changes nothing logs nothing). `.wal stats` prints `lsn=`, `flushed_lsn=`, `records=`, `bytes=`, `flushes=` then `OK`; `.wal dump [n]` prints `| <lsn>|<TYPE>|<page>|<size>` per record (`PAGE`, `ALLOC`, `FREE`, `COMMIT`; `-` as the page of a `COMMIT`) then `OK <count> rows`; `.page lsn <id>` answers `OK <lsn>`; `.stats` gains `flushes`, printed after `temp_pages_written` (chapter 25 adds three keys after it). Requests are classified `ERR syntax`, then `ERR io` (`.page lsn` past the end). A start finds the log, replays it from its start up to the last `COMMIT` (ignoring and removing a damaged tail), keeps it, and a graceful shutdown retires it (`records=0` after the restart, `lsn` unchanged). `--fsync on|off` and `--group-commit-us N` (hold replies until one flush per window; N = 0 flushes at each commit) take effect. The log's I/O is not counted in any chapter 3 to 6 counter. Chapter 20 gives the exact rules.

From chapter 21 every page starts with a 12-byte prefix, the page-LSN and a CRC-32 checksum of the page (Appendix C.3; page 0 keeps its 20-byte file header first). `.page write` into bytes 0 to 11 is `ERR io`; `.page read` returns the prefix; a page whose checksum fails when it is read into the buffer pool is `ERR io`; `.page lsn` reads the page-LSN from the page and so survives a restart. `.checkpoint` (a bare `OK`) logs `CKPT_BEGIN`, writes every dirty frame, logs `CKPT_END` and deletes the log segments older than the `CKPT_BEGIN`; `--checkpoint-bytes N` does the same by itself once N bytes of log have been written since the last one (0: never; default 67,108,864). The log gains the record types `FPI` (a full-page image before the first change of a page after a checkpoint), `CLR`, `ABORT`, `CKPT_BEGIN` and `CKPT_END` (`-` as the page of `ABORT`, `CKPT_BEGIN` and `CKPT_END`). A start runs analysis, redo from the last complete checkpoint (skipping records a page already has, repairing a torn page from its image) and undo of the unfinished statement with compensation records and a final `ABORT`; `.recovery stats` prints `redo_records=`, `redo_skipped=`, `undo_records=`, `start_lsn=`, `torn_pages=` then `OK`, for the recovery of this process's start. `--crash-after-wal-flushes N`, `--crash-after-page-writes N` and `--torn-write-at N` (0: off) kill the process, as by SIGKILL, after the Nth log flush, after the Nth page write, or in the middle of the Nth page write (the first half of the page is written), counted from process start including recovery. Chapter 21 gives the exact rules.

From chapter 22 `--listen PORT` makes the process a primary that accepts secondaries on that port of the loopback interface (`0` means it does not listen; a port that cannot be bound, or a value that is not a number from 0 to 65535, is refused at start), and `--replicate-from HOST:PORT` makes it a secondary of the primary there (a value that is not `HOST:PORT` with a port from 1 to 65535 is refused at start; a secondary starts and answers whether or not its primary is reachable, and keeps trying). The primary streams the records its log flushes; a secondary appends them to its own log under the same LSNs and applies each statement's records when its `COMMIT` or `ABORT` has arrived, so reads on a secondary see whole statements only; a secondary the log cannot serve (its next record was deleted, or it is ahead) is sent a snapshot of the data file; both must have the same page size. `.replication status` prints `role=`, `connected=`, `primary_lsn=`, `received_lsn=`, `applied_lsn=` then `OK`; `.replication stats` prints `records_sent=`, `bytes_sent=`, `snapshots_sent=`, `snapshot_pages_sent=`, `records_applied=`, `snapshots_installed=` then `OK`; any other form is `ERR syntax`. Writes to a secondary are not tested before chapter 23. The wire format between the two processes is yours. Chapter 22 gives the exact rules.

From chapter 23 a secondary answers every command that changes the database (SQL `INSERT`, `UPDATE`, `DELETE`, `CREATE`, `DROP`, `ANALYZE`, `VACUUM` and the meta-commands that write pages, tables, indexes or the log, `.checkpoint` included) with `ERR readonly`, before names and types are checked, and changes nothing. `--sync-commit`, on a primary that listens on a port from 1 to 65535, holds the reply of every command that appended log records until a connected secondary has acknowledged an `applied_lsn` at or above the command's last LSN (no timeout; the harness's probe window is 1.5 s); elsewhere it is ignored. `.promote` (no argument; `ERR replication` on anything but a secondary that is not diverged) binds the secondary's `--listen` port (if it cannot: `ERR replication`, and nothing has changed), stops following, cuts its log after the last record that ends a batch, applies any complete batch still waiting, appends a `TIMELINE` record (shown by `.wal dump` as `<lsn>|TIMELINE|-|<size>`) with the next timeline number and makes it a primary. The HELLO carries the timeline of the secondary's last record; a secondary whose last record is not in the primary's history is refused, reports `diverged=true` and `connected=false`, writes nothing (a graceful stop does not retire its log), and answers everything but `.ping`, `.echo`, `.exit`, `.replication`, `.wal` and `.recovery` with `ERR replication: diverged`. `.replication status` prints ten rows (`role`, `connected`, `primary_lsn`, `received_lsn`, `applied_lsn`, `timeline`, `lag`, `secondaries`, `sync_commit`, `diverged`) and `.replication stats` seven counters (`sync_waits` last). Chapter 23 gives the exact rules.

From chapter 24 `BEGIN`, `COMMIT` and `ROLLBACK` (bare `OK`, no rows; `ERR txn` for `BEGIN` while a transaction is open and for `COMMIT` or `ROLLBACK` with none) group commands into a transaction: nothing is committed between its commands, `COMMIT` appends `COMMIT` and flushes before it answers, `ROLLBACK` reverts every change (rows, indexes, catalog, page count) with one compensation record per page-changing record and then appends `ABORT`, and a transaction that logged nothing writes nothing. Every command that changes a page belongs to the open transaction; a command that answers `ERR` after changing pages is reverted alone and leaves the transaction open (in autocommit its records end with `ABORT`). A transaction that is open at a crash or at a graceful exit is undone entirely. `.checkpoint` is `ERR txn` while a transaction with changes is open (the automatic checkpoint waits). The log gains the record type `BEGIN` (`-` as its page, written just before the transaction's first other record). A secondary applies a transaction when its `COMMIT` or `ABORT` arrives; with `--sync-commit` the wait is at `COMMIT` and `ROLLBACK`; a primary starts no snapshot while a transaction with records is open. `.txn status` prints `active=`, `txid=`, `first_lsn=`, `records=`, `commits=`, `rollbacks=`, `statement_undos=`, `undo_records=` then `OK`; `.fail after <n>` (n >= 1) makes the n-th page-changing record from then on fail its command with `ERR io` (once), `.fail off` disarms; both answer `OK`. Chapter 24 gives the exact rules.

From chapter 26 `--concurrency mvcc` (anything but `locking` or `mvcc` is refused at start; the mode is not recorded in the data directory) stores each row of a user table as a version with a creator and a deleter, and replaces locking by snapshots: no command locks or waits (`WAIT`, `ERR deadlock` and `session busy` never appear, `.locks` is a bare `OK`, the three lock counters stay 0), a transaction reads the snapshot it took at `BEGIN` (a statement outside a transaction takes one at its start), any number of sessions may have uncommitted changes, and a statement that finds a row another transaction has changed or deleted, in progress or committed since the snapshot, answers `ERR conflict` and changes nothing (first updater wins; the transaction stays open). A unique key held by a row that exists is `ERR constraint`; one whose holder depends on a transaction that has not ended is `ERR conflict`. `ROLLBACK` removes the versions the transaction created and clears the deleter marks it set. `VACUUM` and `VACUUM <table>` (`OK <n>`, the versions removed; `ERR name`, `ERR txn` inside a transaction) remove the versions no open snapshot can see; in the default mode they remove nothing and answer `OK 0`. `CREATE`, `DROP`, `ANALYZE` and `.table`/`.index` writes are `ERR txn` inside a transaction, and the schema changes are `ERR conflict` while another session has a transaction open; `.page`, `.slot`, `.heap`, `.btree` and `.hash` writes are `ERR txn` inside a transaction. `.stats table <t>` appends `live_versions=` and `dead_versions=` rows. A transaction's id is the LSN of its `BEGIN` record, written before its first row change (`.txn status` shows it as `txid`, 0 until then). The log gains the record type `STMT` (`-` as its page, the end of a statement of an open transaction), and `COMMIT` and `ABORT` of such a transaction carry its id. A crash rolls back every open transaction; a secondary shows only transactions committed on the primary, and a transaction on a secondary reads one snapshot. In mvcc mode `STMT` ends an apply batch on a secondary like `COMMIT` and `ABORT`. Chapter 26 gives the exact rules.

From chapter 27 `DECLARE c CURSOR FOR <select>` (a bare `OK`; `ERR txn` outside a transaction, `ERR name` if the session has an open cursor `c`, and the `SELECT`'s own `ERR syntax`, `ERR name`, `ERR type`), `FETCH [n] FROM c` (up to `n` rows in `SELECT` row format, default 1, then `OK <k> rows`; `k < n` only at the end, after which `OK 0 rows`; `ERR name` for an unknown or closed cursor; a runtime error answers the `SELECT`'s error, prints no row of that `FETCH` and closes the cursor) and `CLOSE c` (bare `OK`) run a query in slices. The slices together equal the `SELECT` run in the same transaction at the `DECLARE`. A cursor belongs to its session and transaction: `COMMIT`, `ROLLBACK`, a deadlock rollback and the end of the process close it; it writes no log record. In the default mode `DECLARE` takes the locks the `SELECT` would take (it may answer `WAIT`) and keeps them to the end of the transaction, not to `CLOSE`; with `--concurrency mvcc` it reads the transaction's snapshot and never waits. A session may not change a table one of its own open cursors reads (`INSERT`, `UPDATE`, `DELETE`, dropping the table or an index of it, `.insert`, `.update`, `.delete`, `.table drop`, `.index drop`: `ERR txn`, decided by the table before the command's other checks). A cursor holds no pinned buffer-pool frame between commands. A cursor over one table whose `ORDER BY` is the leading ascending columns of a B+tree index (and whose plan would be a sequential scan) streams through that index and does not sort. `.cursors` prints `| <name>|<fetched>|<exhausted>` per open cursor of the session; `.cursor plan <name>` prints the cursor's plan as `EXPLAIN` does; `.stats` gains `cursors_open`, `cursor_rows`, `pinned_frames` after `deadlocks`. Chapter 27 gives the exact rules.

`.stats` prints one `key=value` per row line (keys in [Appendix D](d-explain-and-stats.md)).
Keys a chapter has not reached yet may be omitted.

## E.4 Literal syntax in meta-commands

Meta-commands use SQL literal syntax: `42`, `-3.5`, `'text with ''quote'''`, `NULL`, `true`,
`false`. Hex arguments are bare lowercase hex (`deadbeef`). RIDs are `page:slot`. A TEXT literal may also be
written `x'6162'` (lowercase hex of its UTF-8 bytes); it is the only way to put a NUL or a newline in
a one-line request (chapter 2). Chapter 2 gives the full literal grammar and error classification.

## E.5 Sessions and deterministic concurrency (from chapter 25)

- `.session <n>` switches the current logical session (session 1 is the default). Each session has
  its own transaction state. All commands travel over the same stdin, so interleavings are deterministic.
- A statement that must wait for a lock prints the status line `WAIT`; the harness moves on to commands
  for other sessions.
- When a later command unblocks a waiting statement, the database prints the waiter's output **after**
  the unblocking command's own response, each line prefixed `[s<n>] ` (for example `[s2] | 5|bob`
  then `[s2] OK 1 rows`).
- Sending a command to a session that is currently waiting returns `ERR txn: session busy`. `.session <n>` is
  the one command a waiting session accepts: it addresses the process, not the session.
- A statement waits only before it changes anything, and the database runs it again from its start when its
  lock is granted; a statement that has to wait again prints nothing new. A deadlock victim's command answers
  `ERR deadlock` (its transaction is rolled back), and the sessions it unblocks follow as `[s<n>]` lines.
- At most one session has uncommitted changes at a time (the `writer` lock); a second writer waits. (With `--concurrency mvcc`, chapter 26, nothing waits and any number of sessions may have changes.)
- `--lock-escalation N`: with more than N row locks `X` wanted on one table, a statement takes `X` on the table
  (default 1000, 0 = never). `.locks` lists every held or awaited lock. Chapter 25 gives the lock rules.

The harness reads the unblocking command's own response first, then keeps reading for a short grace
period (about 250 ms of silence) to collect `[s<n>]` lines while any session is known to be waiting.
Print the waiter's complete output promptly and flush.

## E.6 Test script format (`.dbt`)

Tests are plain text; you can read them in `harness/chapters/chNN/`. A line starting with `>` is
a command; the lines after it are its expected output; lines starting with `@` are directives.

    # comment
    @flags --pool-size 8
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
    @restart
    @stats disk_reads <= 12

A two-session lock wait (chapter 25):

    > BEGIN
    OK
    > UPDATE users SET name = 'bob' WHERE id = 2
    OK 1
    @session 2
    > BEGIN
    OK
    > SELECT name FROM users WHERE id = 2
    @expect-wait
    @session 1
    > COMMIT
    OK
    [s2] | bob
    [s2] OK 1 rows

| Directive | Meaning |
|---|---|
| `@flags <flags>` | launch flags for this script; only before the first command |
| `@rowsort` | the next command's rows are compared as a multiset |
| `@sexp` | the next command's rows are compared as S-expressions: white space between tokens is ignored (chapter 13) |
| `@at <line>:<col>` | the previous command's `ERR` message must end with ` at <line>:<col>` (chapters 12 and 13) |
| `@error <category>` | the previous command must fail with this error category |
| `@expect-wait` | the previous command must print `WAIT` |
| `@restart [flags]` | graceful restart: close stdin, expect exit 0, relaunch on the same data dir |
| `@crash [flags]` | SIGKILL the database's process group, relaunch on the same data dir |
| `@session <n>` | same as sending `.session <n>` and expecting `OK` |
| `@stats <key> <op> <n>` | run `.stats` and compare one key (`<`, `<=`, `==`, `!=`, `>=`, `>`) |
| `[s<n>] <line>` | expected deferred output of session n, printed after the previous command |

Rules:

- A command with no listed status must return some `OK...` status. A listed `OK` status must
  match exactly; `@error <category>` matches the category only.
- When a command returns `OK`, the listed rows must equal the returned rows exactly, in order
  (REAL cells within 1e-9 relative tolerance). `@rowsort` drops the order requirement.
- Every `[s<n>]` line the database prints after a command must be listed under that command, and
  every listed one must appear.
- Flags after `@restart` or `@crash` are added to the script's `@flags` for that launch only.
  After relaunching, the harness sends `.ping` and requires `OK pong`.
- The status line `OK <rid>` stands for any `OK <page>:<slot>`; scripts use it for commands whose RID the
  database chooses (`.insert`, chapter 7).
- Lines starting with `#` are comments. A directive (`@...`) may also end with ` # comment`.
  Command lines (`>`) and expected output lines may not, because `#` can be part of the data.

## E.7 Running the harness

    python3 harness/run.py --cmd "<launch command>" --chapter N
    python3 harness/run.py --cmd "<launch command>" --through N
    python3 harness/run.py --cmd "..." --chapter N --test <name> [--seed S] [--timeout SEC]
                                       [--keep-data] [--verbose]

Each test gets a fresh temporary `--data-dir`. Exit code 0 means everything passed.

### Benchmark mode (chapter 28)

    python3 harness/run.py --cmd "<launch command>" --bench [WORKLOAD[,WORKLOAD...]]
          [--bench-config NAME | NAME=FLAGS]... [--bench-rows N] [--bench-ops N] [--bench-warmup N]
          [--bench-dist zipf|uniform] [--bench-pipeline N] [--bench-json FILE]
          [--no-regression] [--no-verify] [--seed S] [--timeout SEC]

Workloads: `ycsb-a`, `ycsb-b`, `ycsb-c`, `ycsb-e`, `oltp`, `report` (all by default). Configurations: `baseline`, `pool-small`, `pool-large`, `clock`, `lru`, `page-small`, `page-large`, `work-mem-small`, `work-mem-large`, `fsync-on`, `group-commit`, `mvcc`, or `NAME=FLAGS` (default set: `baseline`, `pool-small`, `pool-large`, `lru`, `page-large`). Unless `--no-regression` is given it first runs chapters 1 to 27 and stops with exit code 1 if any test fails. It then reports, per workload and configuration, throughput, p50/p95/p99/max latency and reads, writes and log flushes per operation, from the `.stats` counters `disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions`, `dirty_writes`, `temp_pages_written`, `flushes`, `lock_waits`, `deadlocks` (a key your database does not print is shown as `-`). It never fails on performance; exit code 2 means a usage error or a run that could not complete (the database died, a command timed out, an error answer, or data that differs from the workload's model). Chapter 28, Project P.2 to P.8, is the full specification.
