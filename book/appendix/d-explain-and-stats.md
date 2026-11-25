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

## `.stats table <t>` keys (ch 19, ch 26)
## EXPLAIN format (ch 18)
### Operator names
### Indentation and annotations (`rows=<estimate>`, ch 19)
## `.wal stats`, `.recovery stats`, `.replication status` keys
