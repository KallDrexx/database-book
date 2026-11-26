# Reference implementation (private)

`byodb.py` is the private reference implementation of ByoDB, written in Python 3
(standard library only). It exists to verify the test harness in `harness/`:
every chapter's tests must pass against it, and fail against deliberately broken
variants. It is **not** reader-facing material; the book text must never refer to it.

Run the harness against it:

    python3 harness/run.py --cmd "python3 reference/byodb.py" --chapter 1

It grows chapter by chapter, alongside the harness.

Chapter 21 adds `recovery.py` (analysis, redo, undo with CLRs, checkpoints), the page prefix in `pager.py`
and `pool.py` (page-LSN and CRC-32 on every page; the pool presents the payload to the layers), the new record
types in `wal.py`, and the fault-injection flags in `byodb.py`.

Chapter 22 adds `replication.py` (replication server on `--listen`, secondary on `--replicate-from`, base snapshots, `.replication status|stats`), log helpers in `wal.py` (flush hook, `read_from`, `append_received`, `cut_unfinished`, `reset_to`), `pool.invalidate/reset`, `pager.reopen`, and the event loop in `byodb.py` that serves the sockets between commands.

Chapter 23 adds `timeline.py` (the timeline history file), `ERR readonly` on secondaries and `ERR replication: diverged` in `byodb.py`, `--sync-commit` (the reply of a command waits in `Replication.wait_applied`), `.promote` (`Replication.promote`), the `TIMELINE` record in `wal.py`, and the timeline in the HELLO.

Chapter 24 adds `txn.py` (BEGIN/COMMIT/ROLLBACK, statement-level and transaction-level run-time undo through the buffer pool, `.txn status`), `BEGIN` in `wal.py` (written lazily; `Wal.track` is the undo list of the open transaction; `.fail after n` hooks in the `log_*` calls), `undo_runs/forget` in `pool.py`, `undo_alloc/undo_free/undo_page0` in `pager.py`, the transaction-aware `finish_command` in `byodb.py` (no COMMIT between the commands of a transaction; a failed command is reverted; rollback at exit), the deferred snapshot handshake in `replication.py`, and `.checkpoint` refusing while a transaction with changes is open.

Chapter 25 adds `locks.py` (the lock manager: modes, compatibility, FIFO queues, upgrades, waits-for search), sessions in `txn.py` (one `Txn` per session, shared counters, the writer lock decides who may log), the locking calls in `executor.py` (`lock_statement`, `lock_select`, `lock_changes`, `new_row_lock`; a lock that cannot be granted raises `locks.Wait` before anything changes), and in `byodb.py` the session table, `.session`, `.locks`, `WAIT`, the re-run of woken statements with `[sN]` output (`wakeups`), `ERR deadlock`, `--lock-escalation` and the three `.stats` keys.
