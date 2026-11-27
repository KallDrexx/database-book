# Appendix D: EXPLAIN Operators and `.stats` Keys

> Skeleton. Each chapter that introduces a `.stats` key or EXPLAIN operator adds it here
> in the same change (AGENTS.md section 6.5).

## `.stats` keys

Output is one `key=value` per row line. Keys a chapter has not reached yet may be omitted.

| Key | Introduced in | Meaning |
|---|---|---|
| `disk_reads` | ch 3 | pages read from the data file |
| `disk_writes` | ch 3 | pages written to the data file |
| `pool_hits` | ch 6 | page accesses served from the buffer pool |
| `pool_misses` | ch 6 | page accesses that were not in the pool (each is one `disk_read`) |
| `evictions` | ch 6 | frames that held a page and were reclaimed for another page |
| `dirty_writes` | ch 6 | write-backs of dirty frames, by eviction, `.pool flush` or `.pool clear` (each is also a `disk_write`) |
| `heap_reads` | ch 10 | rows fetched from the heap by `.lookup` (0 for a covering index); printed after `dirty_writes`; zeroed by `.stats reset` |
| `temp_pages_written` | ch 16 | pages of `page_size` bytes written to `DATA_DIR/tmp/` by sorts, aggregations and `DISTINCT` (reads are not counted; temp I/O is not in `disk_reads`, `disk_writes` or any pool counter); printed after `heap_reads`; zeroed by `.stats reset` |
| `flushes` | ch 20 | WAL flushes: operations that wrote buffered log records to the log file (commit, the WAL rule before a page write, a disk-manager change); printed after `temp_pages_written`; zeroed by `.stats reset`; the same counter as `flushes` of `.wal stats` |
| `lock_grants` | ch 25 | locks first taken or upgraded by any session, immediately or after a wait (a lock already held in a sufficient mode counts nothing); printed after `flushes`; zeroed by `.stats reset` |
| `lock_waits` | ch 25 | lock requests that had to wait; printed after `lock_grants`; zeroed by `.stats reset` |
| `deadlocks` | ch 25 | deadlock victims chosen; printed after `lock_waits`; zeroed by `.stats reset` |
| `cursors_open` | ch 27 | open cursors of all sessions (a gauge); printed after `deadlocks`; not zeroed by `.stats reset` |
| `cursor_rows` | ch 27 | rows returned by `FETCH` (`FETCH 0` and failed `FETCH`es add nothing); printed after `cursors_open`; zeroed by `.stats reset` |
| `pinned_frames` | ch 27 | buffer-pool frames with a pin count above 0 right now (a gauge); printed after `cursor_rows`; not zeroed; 0 after every command unless `.pool pin` left a pin |

(Later chapters complete this table; the above are the keys named in AGENTS.md.)

Chapter 28 adds no key; its benchmark reads `disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions`, `dirty_writes`, `temp_pages_written`, `flushes`, `lock_waits` and `deadlocks` after `.stats reset` and divides them by the measured operations. Chapter 12 adds no key: `.tokens` reads and writes no page and leaves every counter unchanged. Neither does chapter 13: `.ast` touches no counter. Nor chapter 14: with the catalog loaded, `.bind` reads and writes no page and leaves every counter at 0, and the first `.bind` after a start reads only the catalog's pages (at most 12 in the harness's two-table database). Nor does chapter 18: `EXPLAIN` reads no page, and the planner's index scans use the counters of chapters 3 to 10. Nor chapter 19: `ANALYZE` and the cost-based planner use the counters of chapters 3 to 6, and `.stats table <t>` (below) is a new argument of `.stats`, not a key.

### Counting rules for `disk_reads` and `disk_writes` (ch 3)

Both count requests the disk manager makes to `db.byo` while processing a command, one per
request whatever its length. They start at 0 at process start; `.stats reset` zeroes every
counter. The startup header read and the shutdown writes are not counted.

| Command | Effect |
|---|---|
| `.page read` | `disk_reads` +1 exactly |
| `.page write` | `disk_writes` +1 exactly (a direct ranged write; no read) |
| `.page alloc`, `.page free` | at most 4 I/Os in total, independent of file size |
| `.page count`, `.stats`, any command that returns an error | nothing |

There is no cache before chapter 6, so reading a page twice counts twice. From chapter 6 on,
`disk_reads` counts only requests the buffer pool could not serve.

### Counting rules for `.slot` commands (ch 4)

There is still no cache, so each command reads and writes its page directly. No new `.stats` keys.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.slot get`, `.slot free` | at most 1 | 0 |
| `.slot insert`, `.slot update`, `.slot delete`, `.slot compact`, `.slot init` | at most 1 | at most 1 |
| any `.slot` command that returns an error | at most 1 | 0 |

### Counting rules for `.heap` commands (ch 5)

No new `.stats` keys; there is still no cache. `P` is the page size, `n` a record's length.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.heap get`, record in its page | at most 1 | 0 |
| `.heap get`, forwarded record | at most 2 | 0 |
| `.heap get`, overflow record | at most `ceil(n / (P - 64)) + 2` | 0 |
| `.heap update` to a shorter record, `.heap delete` of a normal record | at most 1 | at most 2 |
| `.heap update` / `.heap delete` of a forwarded record | at most 3 / 2 | at most 6 / 4 |
| `.heap insert` | average at most 2 | average at most 4 |
| `.heap scan` | at most `page count - 1` (twice that with moved records) | 0 |
| any `.heap` command that returns an error | at most 1 | 0 |

The harness issues one `.heap get` after each start before measuring, so loading the heap's directory may cost extra reads then.

### Counting rules for the buffer pool (ch 6)

`.stats` prints `disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions`, `dirty_writes`
in that order. `.stats reset` zeroes all six. A command that returns an error changes none of them.
`.slot` and `.heap` go through the pool, so the bounds of chapters 4 and 5 above now hold with the
pool in place and are usually far lower: a resident page costs no read and a change costs no write until
the page is evicted, flushed or cleared. Page 0 and the disk manager's own allocation writes bypass the pool.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.pool pin`, hit | 0 | 0 |
| `.pool pin`, miss | exactly 1 | 1 if a dirty victim is evicted, else 0 |
| `.pool unpin`, any failing `.pool` command | 0 | 0 |
| `.pool flush`, `.pool clear` | 0 | one per dirty frame (also counted in `dirty_writes`) |
| `.page write` | 0 | exactly 1 (a resident frame is updated in memory as well) |
| `.page read` | at most 1 (0 if resident) | 0 |

For `--eviction lru` every counter of a sequence of `.pool` commands is determined (recency is stamped by
`pin`, never by `unpin`). For `--eviction clock` the harness checks only the policy-independent bounds in chapter 6, P.7.

### Counting rules for tables (ch 7)

No new `.stats` keys. Tables, like `.heap`, go through the buffer pool. The catalog is cached in memory after the
first command that needs it. `owned` is the number of pages a table owns (heap pages, directory pages, overflow chunks).
Measured after `.pool clear` and `.stats reset`, with a warm catalog:

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.table list`, `.table describe`, any table command failing with `ERR name` | 0 | 0 |
| `.insert` into an existing table | at most 2 | no bound |
| `.scan`, first / again with the table resident | at most `owned` / 0 | 0 |
| `.table drop` | reads + writes at most `5 x owned + 12` | |

### Counting rules for B+trees (ch 8)

No new `.stats` keys. Trees go through the buffer pool. `height` is what `.btree stats` reports. Measured after
`.pool clear` and `.stats reset`, with the registry warm (the harness issues `.btree stats <name>` after each start):

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.btree get`, any key, cold pool | at most `height` | 0 |
| `.btree get`, path resident | 0 | 0 |
| `.btree insert`, cold pool, average over 300 random inserts | at most `height + 1` | no bound |
| any `.btree` command failing with `ERR syntax`, `name`, `type` or `capacity` | 0 | 0 |
| 1,000 random `.btree get`s, cold default pool | at most `1000 + 3 x (nodes - leaves)` in total | 0 |

Tree pages follow the write-back rule of chapter 6: 50 inserts into a tree that fits in the pool write at most 4 pages
before the next `.pool flush`, and that flush writes at most `height + 6`.

`.btree stats <name>` prints four row lines, in this order: `height=<n>`, `nodes=<n>`, `leaves=<n>`, `keys=<n>`, then `OK`.
These are properties of a tree, not `.stats` counters.

### Counting rules for B+tree delete, range and bulk load (ch 9)

No new `.stats` keys. Same measuring conditions as chapter 8. `c = floor((P - 32) / (k + 16))`, `m_min = max(1, floor((P/3 - 32) / (k + 16)))`.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.btree range`, cold, `k` rows, both bounds keys of the tree | at most `height + ceil(k / m)`, with `m = floor(c/2)` (insert-built), `m_min` (after deletes), `floor(0.8 c)` (bulk-loaded) | 0 |
| `.btree range * *`, cold | at most `height - 1 + leaves` | 0 |
| `.btree range`, path resident | 0 | 0 |
| `.btree delete`, present key, cold, average over 300 random deletes | at most `height + 2` | no bound |
| `.btree delete`, absent key, cold | at most `height` | 0 |
| `.btree bulkload` of `N` keys, then `.pool flush` | at most `nodes + 8` | at most `4 x nodes + 8` |
| bulk load of 20,000 keys, `--pool-size 16` | | at most a quarter of 20,000 random-order inserts |
| refused with `ERR syntax`, `name` or `type` | 0 | 0 |
| `bulkload` refused with `ERR constraint` | at most 1 | 0 |

Space: after deletes `leaves <= ceil(N / m_min)` and `height <= ceil(log_{f/3}(N)) + 1`; every non-root node uses at least
a third of its page. After a bulk load `leaves <= ceil(N / floor(0.8 c)) + 1`. Pages freed by merges are reused before the
file grows. `.btree range` prints `| <key>|<value>` per entry, then `OK <n> rows`.

### Counting rules for indexes (ch 10)

One new `.stats` key, `heap_reads`. Measured after `.pool clear` and `.stats reset`, with the catalog warm (the harness issues
one `.lookup` after each start). `k = k_c + 8` (encoded column bytes plus a RID budget), `c = floor((P - 32) / (k + 16))`,
`f = floor((P - 32) / (k + 12)) + 1`; `height` is what `.index stats` reports, `m` the number of matches, `i` the number
of indexes of the table.

| Command | `disk_reads` | `disk_writes` | `heap_reads` |
|---|---|---|---|
| `.lookup`, cold, not covering | at most `height + 1 + ceil(m / floor(c/2)) + m` | 0 | `m` |
| `.lookup`, unique or primary key index, average over 300 | at most `height + 2` | 0 | 1 |
| `.lookup`, cold, covering (index holds every column) | at most `height + 1 + ceil(m / floor(c/2))` | 0 | 0 |
| `.lookup` of an absent key | at most `height + 1` | 0 | 0 |
| `.lookup` in a 100,000-row table, page size 4096 | at most `height + 3`; under 1% of the file | 0 | |
| `.insert`, `i` indexes, cold, average over 200 | at most `2 + sum(height_j + 1)` | | |
| the same, then `.pool flush`, pages written, average | | at most `2 + 1.5 i` | |
| `.insert` refused with `ERR constraint` | at most `2 + sum(height_j + 1) + 4` | 0 | |
| `.lookup`, `.index`, `.delete`, `.update` refused with `ERR syntax`, `name` (unknown table, index, column or a RID past the end) or `type` | 0 | 0 | 0 |

Space: `.index stats` prints `height=`, `nodes=`, `leaves=`, `entries=`; `entries` equals the table's row count; `height <= ceil(log_{f/2}(N)) + 1`
and `leaves <= ceil(N / floor(c/2))` for an index built by inserts. Pages of dropped indexes and tables are reused: page counts stop growing
across create/drop cycles.

### Counting rules for hash tables and hash indexes (ch 11)

No new `.stats` keys. Measured after `.pool clear` and `.stats reset`, with the registry warm. `c = floor((P - 32) / (k + 16))`, `m` the number
of matches, a chain is a bucket page plus its overflow pages.

| Command | `disk_reads` | `disk_writes` | `heap_reads` |
|---|---|---|---|
| `.hash get`, 100,000 `INTEGER` keys, `P = 4096`, no overflow | at most 2 (fewer than a B+tree's `height`) | 0 | |
| `.hash get`, a chain of `p` pages | at most `1 + p` | 0 | |
| `.hash insert`, cold, average over 300 into 30,000 keys | at most 2.5 | after `.pool flush`: average at most 2 | |
| `.hash insert` refused with `ERR constraint` | at most 2 | 0 | |
| `.hash` refused with `ERR syntax`, `name`, `type` or `capacity` | 0 | 0 | |
| `.lookup`, unique hash index, average over 300 | at most 3 | 0 | 1 |
| `.lookup` of an absent key, or covering hash index | at most 2 | 0 | 0 |
| `.lookup`, `m` matches, no overflow pages | at most `2 + m` | 0 | `m` |

Space: `.hash stats` and `.index stats` of a hash index print `global_depth=`, `buckets=`, `splits=`, `entries=`, `overflow_pages=`. Always
`buckets = splits + 1` and `buckets <= 2^global_depth <= 4096`. Without overflow pages: `ceil(N (k + 8) / P) <= buckets <= floor(2N / c) + 1` and
`ceil(log2(buckets)) <= global_depth <= min(12, ceil(log2(N / c)) + 3)`. Deletes change none of `buckets`, `splits`, `global_depth`.

### Counting rules for SQL statements (ch 15)

No new `.stats` keys. SQL goes through the same buffer pool and catalog as the meta-commands. `r` is the number of rows of your layout
per heap page (at least `floor((P - 64) / (w + 8))` for rows of `w` encoded bytes), `pages` the number of pages the table owns, `i` the number of
indexes of the table, `h_j` the height of index `j`. Measured after `.pool clear` and `.stats reset`, with the catalog warm (the harness runs
`SELECT ... LIMIT 0` after each start):

| Statement | `disk_reads` | `disk_writes` |
|---|---|---|
| `SELECT` with `LIMIT k OFFSET m`, no `ORDER BY`, the rows found at the front of the table | at most `ceil((m + k) / r) + 6`; under 1% of a 100,000-row table | 0 |
| `SELECT ... LIMIT 0` | at most 2 | 0 |
| `SELECT` (any `WHERE`) that reads the whole table: no `LIMIT`, or a `LIMIT` never satisfied | at most `pages` (each page read once) | 0 |
| multi-row `INSERT` of `n` rows | at most `n * (2 + sum(h_j + 1))` | after `.pool flush`: at most `n * (2 + 1.5 i)` |
| any statement refused by the parser or binder (`ERR syntax`, `name`, `type`), catalog warm | 0 | 0 |
| any `INSERT`, `UPDATE` or `DELETE` that fails while running (`ERR type`, `constraint`, `capacity`) | no bound | 0; the next `.pool flush` answers `OK 0` |

A `SELECT` writes no page. Chapter 15 requires only `SeqScan`, so a statement that names an indexed column may read the whole table until chapter 18 chooses an `IndexScan`.

### Counting rules for sorting and aggregation (ch 16)

One new `.stats` key, `temp_pages_written`. Temp files live in `DATA_DIR/tmp/` and are deleted when the statement ends. `B` is `--work-mem` (at least 3), `M = B x page_size`
bytes of payload (8 per INTEGER or REAL, 1 per BOOLEAN, UTF-8 length per TEXT, 0 per NULL), `P` the pages of the table, `N` the pages of payload of a sort
(its rows are the select list plus hidden sort keys; for sort aggregation the group key and aggregate argument cells), `N_in` the pages of aggregation input rows,
`S` the pages of group state (key payload plus 8 per aggregate call). Measured after `.pool clear` and `.stats reset`, with the catalog warm:

| Statement | `disk_reads` | `disk_writes` | `temp_pages_written` |
|---|---|---|---|
| any `ORDER BY`, `GROUP BY`, aggregate or `DISTINCT` over a table | at most `P` | 0 | see below |
| sort with payload at most `M / 2`; top-N whose `LIMIT + OFFSET` rows have payload at most `M / 2`; hash aggregation or `DISTINCT` with total group size at most `M / 2` | at most `P` | 0 | 0 |
| sort with payload over `2M` | at most `P` | 0 | at least `N - 2B`, at most `2N m + R + 2` with `R = ceil(2N / (B - 2))`, `m = max(1, ceil(log_{max(2,B-2)} R))` |
| hash aggregation or `DISTINCT` with total size over `2M` | at most `P` | 0 | at least 1; at least `0.5 N_in` when `S >= 10 B` and the groups have equal row counts; at most `2 N_in L + 2 F L + 4` with `F = max(2, B - 2)`, `L = max(1, ceil(log_F (S / B)))` |
| `ORDER BY ... LIMIT 0` | at most 2 | 0 | 0 |
| `DISTINCT ... LIMIT k`, no `ORDER BY`, the first `r` rows holding `k` different rows | at most `ceil(r / rows per page) + 6` | 0 | 0 |

No operator holds more than `2M` of payload in memory (except one row or group larger than that); the lower bounds assume a temp encoding at least as large as the payload, the upper bounds allow twice it. Sort aggregation with a group key sorts all its input, so it follows the sort rows even for few groups; hash aggregation of few groups writes nothing whatever the table's size.

### Counting rules for joins (ch 17)

No new `.stats` key. `M`, `N` are the pages of the outer and inner table (measured by a cold scan), `m` the outer rows, `B` is `--work-mem` (at least 3),
`F` is `--pool-size`, `h` the height of an index, `k` the rows returned, `P` the payload of the outer rows, `n_b` and `n_o` the pages of payload of the build and
probe rows of a hash join (rows with a non-NULL key). Measured after `.pool clear` and `.stats reset`, with the catalog warm:

| Statement (equality join) | `disk_reads` | `disk_writes` | `temp_pages_written` |
|---|---|---|---|
| nested loop | at most `M + m N`; at least `m (N - F)` | 0 | 0 |
| block nested loop | at least `M + N`; at most `M + b N`, `b = ceil(2P / ((B - 2) page_size)) + 1` | 0 | 0 |
| index nested loop | at most `M + m (h + 1) + k`; with `LIMIT 3` (every outer row matching) at most `10 + 3 (h + 2) + 3` | 0 | 0 |
| hash join, build payload at most `W / 2` (`W = B x page_size`) | `0.9 (M + N)` to `M + N`; with `LIMIT 1` (first outer row matching), `N` to `N + 6` | 0 | 0 |
| hash join, build payload over `2 W` | at most `M + N` | 0 | at least `n_b - 2B`; at most `2 (n_b + n_o) L + 4 p L + 4`, `p = max(2, B - 2)`, `L = max(1, ceil(log_p (n_b / B)))` |
| `.set join auto`, or index with no qualifying index | at most the block bound | 0 | as hash if it hashes |

### Counting rules for the planner (ch 18)

No new `.stats` key. `P` is the number of pages of the table (the `disk_reads` of a scan that no index can serve, for instance `WHERE id + 0 < 0`), `h` the height of an index,
`m` the rows returned, `k` the key bytes plus 8 (`h_max`, `h_o`, `h_i`, `m_i`, `M`, `N`, `B`, `n_b` as in chapter 18, P.8), `c = floor((page_size - 32) / (k + 16))`, `W = work-mem x page_size`. Measured after `.pool clear` and `.stats reset`, with the catalog
warm and each index opened by one earlier search:

| Statement | `disk_reads` | `disk_writes` |
|---|---|---|
| `EXPLAIN`, `.set opt` | 0 | 0 |
| a source that is `Empty`; `UPDATE` or `DELETE` whose `WHERE` is never true | 0 | 0 |
| `SELECT`, equality on every column of a unique index, 100,000-row table | at most `h + 2`; under 1% of `P` | 0 |
| `SELECT` through a B+tree index, `m` rows | at most `h + 1 + ceil(m / floor(c/2)) + m` | 0 |
| the same with `LIMIT k` and no operator that must see every row | at most `h + ceil(k / floor(c/2)) + k + 2` | 0 |
| `SELECT` through a hash index, unique key | at most 3 (an absent key: 2) | 0 |
| a condition that is not a search condition, or `.set opt off` | at most `P`; at least `P / 2` when the whole table is read | 0 |
| `UPDATE` or `DELETE` of one row found by primary key | at most `(h + 2) + 2 (h_max + 2) + 4`; under 5% of `P` | no bound |
| `.set join hash` where the inner condition leaves a build side of at most `W / 2` | at most `M + N`; `temp_pages_written` 0 | 0 |
| the same with `.set opt off` and a build side over `2 W` | at most `M + N`; `temp_pages_written` at least `n_b - 2B` | 0 |
| `.set join auto`, one outer row by primary key, probe of an index | at most `(h_o + 2) + (h_i + 2)` for a unique probe; `(h_o + 2) + h_i + 1 + ceil(m_i / floor(c/2)) + m_i` for `m_i` matches | 0 |

An unselective range through an index may cost a heap read per entry; no bound below `m` is promised.

### Counting rules for statistics and cost-based planning (ch 19)

No new `.stats` key. `P`, `h`, `m`, `c`, `M`, `N`, `B` are as in chapters 17 and 18; `pages` is the `pages=` of `.stats table`. Measured after `.pool clear` and `.stats reset`, with the catalog, the
statistics and every index warm:

| Statement | `disk_reads` | `temp_pages_written` |
|---|---|---|
| `ANALYZE t` | at least `pages - 1`, at most `pages + 8` | 0 |
| `.stats table <t>`, `EXPLAIN`, `.set` | 0 (and 0 writes) | 0 |
| a `SELECT` over one analyzed table whose condition keeps at least `P` rows | at most `P + 10` | 0 |
| a `SELECT` through an index chosen by cost | at most `h + 1 + ceil(m / floor(c/2)) + m` | 0 |
| a chain `items JOIN orders JOIN cust` with one customer chosen, with an index on each join column | at most `(h_c + 2) + (h_o + 2) + m_o + m_o (h_i + 2) + m_i`; at least 10 times fewer than before `ANALYZE` | 0 |
| a star join whose first dimension keeps one row, indexes on the fact table's foreign keys | at least 10 times fewer than before `ANALYZE` | 0 |
| hash join of a large and a small table (`.set join auto`) | at most `M + N + 8` | 0 |
| `.set join auto` of two equal tables, `--work-mem 3` or the default | at most the block nested loop's `M + ceil(M / (B - 2)) N` (the larger of the two orders) plus 8 | |

No bound is promised for a statement planned from statistics that are out of date.

## `.stats table <t>` keys (ch 19, ch 26)

`.stats table <t>` (chapter 19) prints one `key=value` row line per key, then a plain `OK`; an unknown table is `ERR name`, a missing or extra argument `ERR syntax`. It reads and writes no page.

| Key | Meaning |
|---|---|
| `analyzed` | `true` or `false`. If `false` it is the only line. |
| `rows` | rows of the table when it was last analyzed |
| `pages` | pages a cold sequential scan read then (within 4 of the harness's measurement) |
| `<column>.distinct` | number of different non-`NULL` values |
| `<column>.nulls` | number of `NULL`s |
| `<column>.min`, `<column>.max` | smallest and largest non-`NULL` value, formatted as in a result row; `\N` if the column has none |

The four per-column keys come together, in that order, for each column in the table's column order, after `analyzed`, `rows` and `pages`. The numbers are those of the last `ANALYZE` and do not change
until the next. Chapter 26 adds `live_versions` and `dead_versions` after them.

## EXPLAIN format (ch 18)
### Operator names

Chapters 15 to 18 introduce these operator names; `EXPLAIN` (chapter 18) prints them.

| Operator | Chapter | Meaning |
|---|---|---|
| `SeqScan` | 15 | every row of a table, in scan order: `SeqScan(<table>)` |
| `IndexScan` | 15 (concept), 18 (chosen by the planner) | rows found through an index: `IndexScan(<table>.<index>)` |
| `Filter` | 15 | keeps the rows for which a condition is true |
| `Project` | 15 | computes the select list |
| `Limit` | 15 | skips `OFFSET` rows, passes at most `LIMIT` rows, then stops asking its child |
| `Sort` | 16 | external merge sort by the `ORDER BY` keys; ties keep scan order |
| `TopN` | 16 | the first `LIMIT + OFFSET` rows in key order, from a bounded heap |
| `HashAggregate` | 16 | groups with a hash table that spills by partitioning |
| `SortAggregate` | 16 | sorts by the group key, then folds consecutive equal keys |
| `HashDistinct` | 16 | returns a row the first time it is seen; spills by partitioning |
| `NestedLoopJoin` | 17 | for each outer row, scans the inner table |
| `BlockNestedLoopJoin` | 17 | scans the inner table once per block of outer rows |
| `IndexNestedLoopJoin` | 17 | probes an index of the inner table for each outer row: `IndexNestedLoopJoin(<table>.<index>)`; one child, the outer input |
| `HashJoin` | 17 | builds a hash table on the inner table, probes it with the outer rows; partitions when the build side exceeds the budget |
| `Empty` | 18 | a row source known to return nothing (a condition that is never true); no children, reads no page |
### Indentation and annotations (`rows=<estimate>`, ch 19)

`EXPLAIN SELECT ...` (chapter 18) answers one row line per operator in tree order from the root, then a plain `OK`. A row line is `<indent><Name>(<detail>)`, optionally followed by a
space and annotations; the indent is two spaces per level of depth, none for the root; one column, escaped as every row is. `<Name>` is an operator of the table above, letters only. The detail
is free text on one line except for `SeqScan(<table>)`, `IndexScan(<table>.<index>)` and `IndexNestedLoopJoin(<table>.<index>)`. Chapter 19 appends `rows=<n>` to every line of a statement planned by cost (`.set opt on` and statistics for every table; otherwise no annotation): the number of rows the operator is expected to
return, a whole number, at least 1 except under an `Empty` source (0); the annotation comes after any other annotation, separated by a space. The harness compares it with the real count (within a factor of 2) and ignores the free text.

Operators above the source, from the root, each exactly when the statement has the feature: `Limit`, `Sort` or `TopN`, `HashDistinct`, `Project`, a `Filter` for `HAVING`, `HashAggregate` or
`SortAggregate`. The source below them has one scan line per range variable (none for the inner table of an `IndexNestedLoopJoin`) and one join line per join, left-deep: a join's first
child is its outer input, its second child the inner table's scan; a statement planned by cost (chapter 19) may join the tables in an order other than the `FROM` order. A `Filter` of the source has one child, the scan it filters; with the optimizer on no `Filter` is an ancestor of a join.
`Empty()` replaces the whole source when a condition is never true. Chapter 18 gives the exact rules.

## `.wal stats`, `.recovery stats`, `.replication status` keys

### `.wal stats` and `.wal dump` (ch 20)

`.wal stats` prints five row lines in this order, then a plain `OK`; no page is read or written.

| Key | Meaning |
|---|---|
| `lsn` | LSN of the last record appended (0 if none was ever written; LSNs survive restarts) |
| `flushed_lsn` | LSN of the last record on disk; `<= lsn` |
| `records` | records in the retained log, what recovery would replay (0 after a graceful restart) |
| `bytes` | total size of those records, equal to the sizes of the files in `wal/` added up |
| `flushes` | log flushes since the process started or `.stats reset` (the `flushes` key of `.stats`) |

`.wal dump [n]` prints `| <lsn>|<TYPE>|<page>|<size>` per record, oldest first (the last `n` if given), then `OK <count> rows`. `<TYPE>` is `PAGE`, `ALLOC`, `FREE` or `COMMIT` (chapter 21 adds `FPI`, `CLR`, `ABORT`, `CKPT_BEGIN`, `CKPT_END`; chapter 23 adds `TIMELINE`; chapter 24 adds `BEGIN`); `<page>` is the page the record names, `-` for `BEGIN`, `COMMIT`, `ABORT`, `CKPT_BEGIN`, `CKPT_END` and `TIMELINE`; `<size>` is the record's size in bytes.
`.page lsn <id>` answers `OK <lsn>` (the page-LSN, kept in the page since chapter 21; `ERR io` past the end of the file).

### Counting rules for the log (ch 20)

The log's I/O is not counted in `disk_reads`, `disk_writes` or any pool counter. Measured with `--group-commit-us 0`, after the catalog is warm; `P` is the page size (4096 or 16384 for the volume rule):

| Command | `flushes` | log `bytes` |
|---|---|---|
| a command that changes nothing (`SELECT`, `EXPLAIN`, `.scan`, `.wal ...`, a refused command) | 0 | 0 |
| a single-row `INSERT` into a table with a primary key, average over 300 | between 1.0 and 1.25 | at least 40 and at most 1,024 |
| one statement that dirties far more pages than the pool holds | at least 2 (the WAL rule flushes before each early write-back) | no bound |
| `.pool flush` right after a commit | 0 | 0 |
| `--group-commit-us 2000`, 300 pipelined single-statement commits | at most `0.8 x commits` | |

Segments: more than `3 MiB` of log is at least 3 files of at most 1,048,576 bytes.

### `.recovery stats` and `.checkpoint` (ch 21)

`.recovery stats` describes the recovery that ran when this process started, in five row lines in this order, then a plain `OK`; no page is read or written. A start after a graceful shutdown shows all zeros.

| Key | Meaning |
|---|---|
| `redo_records` | records redo applied (a page that lacked them) |
| `redo_skipped` | records redo found already in their page (page-LSN at least the record's LSN), full-page images of intact pages included |
| `undo_records` | records undo reverted: the `CLR`s this recovery wrote |
| `start_lsn` | where redo began: the LSN of the last complete `CKPT_BEGIN`, else of the first retained record, 0 with no log |
| `torn_pages` | pages whose checksum failed during recovery |

`.checkpoint` answers a bare `OK` after logging `CKPT_BEGIN`, writing every dirty frame, logging `CKPT_END` and deleting the older segments. `--checkpoint-bytes N` takes one by itself when N bytes of log were written since the last (0: never; default 67,108,864). The three fault flags `--crash-after-wal-flushes N`, `--crash-after-page-writes N` and `--torn-write-at N` (0: off) kill the process at the Nth log flush, the Nth page write, or half way through the Nth page write, counted from process start, recovery included.

## `.replication status` and `.replication stats` (ch 22)

`.replication status` prints five row lines in this order, then a plain `OK`; no page is read or written. Later chapters may add rows after these five. Any argument other than `status` or `stats` is `ERR syntax`.

| Key | On a primary | On a secondary |
|---|---|---|
| `role` | `primary` (any process without `--replicate-from`) | `secondary` |
| `connected` | `true` if at least one secondary has completed its handshake and is connected, else `false` | `true` while the connection to the primary is up and accepted |
| `primary_lsn` | its own last LSN (`lsn` of `.wal stats`) | the highest last LSN the primary has reported, never below `received_lsn` |
| `received_lsn` | the smallest `received_lsn` acknowledged by a connected secondary (its own LSN if none) | the last LSN in its own log (`lsn` of `.wal stats`) |
| `applied_lsn` | the smallest `applied_lsn` acknowledged by a connected secondary (its own LSN if none) | the last LSN applied: always that of a `COMMIT`, `ABORT`, `CKPT_BEGIN` or `CKPT_END` record, of an installed snapshot, or 0 |

On a secondary `applied_lsn <= received_lsn <= primary_lsn` at all times.

`.replication stats` prints six counters in this order, then a plain `OK`; no page is read or written. They start at 0 when the process starts and are not zeroed by `.stats reset`. They are not `.stats` keys: `.stats` is unchanged by chapter 22.

| Key | Meaning |
|---|---|
| `records_sent` | log records the primary has sent, summed over secondaries and connections (records inside a snapshot excluded) |
| `bytes_sent` | the sizes of those records as `.wal dump` shows them (message headers excluded) |
| `snapshots_sent` | base snapshots the primary has sent |
| `snapshot_pages_sent` | pages in those snapshots: the data file's page count at each |
| `records_applied` | records a secondary has applied, every type, each once, when its batch is applied |
| `snapshots_installed` | base snapshots a secondary has installed |

Measured with `.replication stats` and `.wal dump` (chapter 22, Performance): a secondary that connects once and never falls out is sent each record once (`records_sent = lsn`, `bytes_sent` = the total of the sizes in `.wal dump`) and applies each once (`records_applied = lsn`); one that returns after missing `m` records is sent between `m` and `m + 64` records and no snapshot while the log still holds them; a snapshot carries exactly the page count; a secondary's retained log after the primary's checkpoint is at most two segments and 200 KiB.


## `.replication` additions (ch 23)

`.replication status` prints five more rows after those of chapter 22, ten in all, in this order:

| Key | On a primary | On a secondary |
|---|---|---|
| `timeline` | the timeline of its last log record (1 until a `TIMELINE` record) | the same, for its own log |
| `lag` | `primary_lsn - applied_lsn`: the distance to its slowest connected secondary, 0 if none is connected | `primary_lsn - applied_lsn` |
| `secondaries` | the number of secondaries whose handshake completed and whose connection is up | 0 |
| `sync_commit` | `on` if `--sync-commit` has effect (a process that listens on a port from 1 to 65535, promoted ones included), else `off` | `off` |
| `diverged` | `false` | `true` only in the diverged state: refused by the primary because its last record is not in the primary's history |

`.replication stats` prints seven counters, the six of chapter 22 and then `sync_waits`: the number of commands whose reply had to wait for a secondary (once per command however long it waits; 0 on a process that never waited; over a run of commands on a synchronous primary it grows by at least the number that changed a row, table or index and at most the number that appended log records).

`.promote` answers `OK` on a secondary that is not diverged, `ERR replication` on anything else, `ERR syntax` with any argument. After it, `role=primary`, `timeline` is one more than the greatest timeline known, and `primary_lsn = received_lsn = applied_lsn` is the LSN of the `TIMELINE` record, the LSN after the last batch-ending record the secondary had received (its `applied_lsn + 1` once complete batches still waiting are applied). The record is listed by `.wal dump` as `<lsn>|TIMELINE|-|<size>`.

A diverged process answers `.ping`, `.echo`, `.exit`, `.replication`, `.wal` and `.recovery` normally and every other command with `ERR replication: diverged`.


## `.txn status` and `.fail` (ch 24)

`.txn status` prints eight rows in this order, then a plain `OK`; it reads and writes no page, and any other argument is `ERR syntax`.

| Key | Meaning |
|---|---|
| `active` | `true` between a successful `BEGIN` and the `COMMIT` or `ROLLBACK` that ends it |
| `txid` | the open transaction's id (positive, larger than every earlier one, also across restarts); 0 if none is open |
| `first_lsn` | LSN of the open transaction's `BEGIN` record; 0 if none is open or it has logged nothing |
| `records` | log records the open transaction has appended (`BEGIN` and `CLR`s included); 0 if none is open or it has logged nothing |
| `commits` | successful `COMMIT`s since the process started |
| `rollbacks` | successful `ROLLBACK`s since the process started |
| `statement_undos` | commands reverted at run time (in a transaction or in autocommit); a command that logged nothing does not count |
| `undo_records` | page-changing records (`PAGE`, `ALLOC`, `FREE`) reverted at run time, by statement undo and by `ROLLBACK` (recovery's are in `.recovery stats`) |

The counters are not reset by `.stats reset` and are 0 after a restart. No `.stats` key changes in chapter 24.

Log shape (read with `.wal dump`): a committed transaction is `BEGIN`, its records, `COMMIT`; a rolled-back one is `BEGIN`, its records, one `CLR` per page-changing record not already reverted, `ABORT`; a command that failed after logging, in autocommit, is its records, its `CLR`s, `ABORT`. A transaction that logged nothing has no record. Measured with `.stats` and `.wal dump`: a transaction's log flushes (from the `OK` of `BEGIN` through the `OK` of `COMMIT`) number at most `1 + A + W`, where `A` is the number of `ALLOC` and `FREE` records it appended plus its raw `.page write` commands and `W` the increase of `dirty_writes` (the harness adds a margin of 2).

`.fail after <n>`, `n` a positive decimal integer: the n-th `PAGE`, `ALLOC` or `FREE` record that would be appended from now on is not appended and the command that needed it answers `ERR io`; the count is cumulative over commands (it does not restart at each command) and the failure happens once. `.fail off` disarms. Both answer a bare `OK`; any other form is `ERR syntax`. Compensation records are not counted. When the failing command is the first to log after `.fail after <n>`, `undo_records` grows by exactly `n - 1`.

## `.session`, `.locks` and lock counters (ch 25)

`.locks` takes no argument (`ERR syntax` otherwise), reads and writes no page, and prints one row line per lock **held or requested** by any session, in any order, then a bare `OK`:

    | <session> <resource> <mode> <state>

`<resource>` is `catalog`, `writer`, `table:<name>` or `row:<table>:<page>:<slot>`; `<mode>` is `IS`, `IX`, `S`, `SIX` or `X`; `<state>` is `granted` or `waiting` (for a waiting request, the mode requested after the upgrade). A session holds one lock per resource. With nothing locked the reply is a bare `OK`.

Counting rules for `lock_grants` (one per lock first taken or upgraded; the harness checks these exact numbers, each statement on its own in autocommit):

| Statement | `lock_grants` |
|---|---|
| `SELECT` that is not a point access, per table in `FROM` | 2 for one table (catalog `IS`, table `S`) |
| point `SELECT` that finds its row | 3 (catalog `IS`, table `IS`, row `S`) |
| point `UPDATE` or `DELETE` that finds its row | 4 (catalog `IS`, table `IX`, row `X`, `writer`) |
| `UPDATE` or `DELETE` by scan that finds `k > 0` rows, below escalation | `3 + k` (catalog `IS`, table `SIX`, `k` rows, `writer`) |
| `INSERT` of `n` rows, below escalation | `3 + n` |

`lock_waits` grows by one per request that waits, and `deadlocks` by one per victim. `--lock-escalation N` (default 1000, 0 = off) is described in chapter 25 P.8. `.session <n>` (a positive integer, `OK`) selects the current session; `.txn status` answers for it, with process-wide counters.

## Versions: `VACUUM` and `.stats table` (ch 26)

With `--concurrency mvcc`, `.stats table <t>` (chapter 19) prints two more rows after the rows it printed before (after `analyzed=false` when the table has no statistics, otherwise after the column rows), and reads the table to count them:

    | live_versions=<n>
    | dead_versions=<n>

`dead_versions` counts the stored versions whose deleter (`xmax`) is set and is not a transaction in progress; `live_versions` counts all other stored versions, including those a transaction in progress has deleted. In the default mode the two keys are not printed.

`VACUUM` and `VACUUM <table>` answer `OK <n>` where `n` is the number of versions removed (each with its index entries): those whose deleter ended before the snapshot of every open transaction and of the `VACUUM` itself. An unknown table is `ERR name`; inside a transaction `ERR txn` (mvcc). In the default mode `n` is always 0. After a `VACUUM` with no other transaction open, `dead_versions` is 0 and every index holds exactly `live_versions` entries. `.stats`, `.index stats` and `.page count` show the effect on I/O and space: a table without `VACUUM` has `(R + 1)` versions per row after `R` rounds of updating all rows, and a cold scan reads about `(R + 1)` times as many pages; with `VACUUM` after each round the page count settles. Chapter 26 gives the exact rules.

`.txn status` in mvcc mode: `txid` and `first_lsn` are the transaction's id (0 until its first row change), `records` is the length of its undo list (one per version created and one per deleter mark set).

## Cursors: `.cursors`, `.cursor plan` and the plan of a cursor (ch 27)

`.cursors` lists the open cursors of the current session, sorted by name, one row each: `| <name>|<fetched>|<exhausted>` (`fetched`: rows returned so far; `exhausted`: `true` once a `FETCH` returned fewer rows than asked for), then `OK`; a bare `OK` if there are none. `.cursor plan <name>` prints the plan of the cursor's `SELECT` in the `EXPLAIN` format above, then `OK` (`ERR name` for an unknown cursor, `ERR syntax` for a missing name or extra arguments). No new operator name: a cursor with an `ORDER BY` that the leading ascending columns of a B+tree index deliver, over a table the optimizer would scan sequentially, shows `IndexScan(<table>.<index>)` with no condition note and no `Sort`, `TopN` or `SeqScan` (chapter 27, P.7); `EXPLAIN` of the same `SELECT` is unchanged.

Counting rules for cursors (cold pool, catalog warm; `r` rows per heap page, `P` pages, `h` index height, `c` leaf capacity): `DECLARE` and `CLOSE` read no row page; the first `FETCH 10` of a 100,000-row table scan reads at most `ceil(10 / r) + 6` pages; `FETCH k` on a streaming plan at most `ceil(k / r) + 4`; the table through `F` `FETCH`es at most as many pages as one `SELECT` of it plus `F`; each `FETCH k` of an ordered index cursor at most `h + 1 + ceil(k / floor(c/2)) + k`; a cursor that sorts does its reading and its `temp_pages_written` in the first `FETCH`, and later `FETCH`es read no table page and write no temp page. Cursor commands write no log record and no page.
