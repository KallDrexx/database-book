# Appendix D: EXPLAIN Operators and `.stats` Keys

> Skeleton. Each chapter that introduces a `.stats` key or EXPLAIN operator adds it here
> in the same change (AGENTS.md section 6.5).

## `.stats` keys

Output is one `key=value` per row line. Keys a chapter has not reached yet may be omitted.

| Key | Introduced in | Meaning |
|---|---|---|
| `disk_reads` | ch 3 | pages read from the data file |
| `disk_writes` | ch 3 | pages written to the data file |
| `pool_hits`, `pool_misses`, `evictions`, `dirty_writes` | ch 6 | buffer pool counters |
| `heap_reads` | ch 10 | heap fetches caused by index lookups |
| `temp_pages_written` | ch 16 | pages spilled to `DATA_DIR/tmp/` |
| `flushes` | ch 20 | WAL flushes |

(Later chapters complete this table; the above are the keys named in AGENTS.md.)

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

## `.stats table <t>` keys (ch 19, ch 26)
## EXPLAIN format (ch 18)
### Operator names
### Indentation and annotations (`rows=<estimate>`, ch 19)
## `.wal stats`, `.recovery stats`, `.replication status` keys
