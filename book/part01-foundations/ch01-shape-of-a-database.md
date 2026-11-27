# Chapter 1. The Shape of a Database

## Where we are

![The ByoDB architecture with the front door layer highlighted](figures/ch01-architecture-frontdoor.svg)

*Figure 1.1. The whole of ByoDB. Only the top layer, the front door, is built in this chapter. Everything beneath it is what the next 27 chapters add.*

This is the first chapter, so there is nothing yet to connect to. By the end of the book you will have written a persistent, indexed, replicated, transactional SQL database. This chapter builds the smallest thing that can talk to the outside world: a process that reads one line at a time, answers in a fixed format, and stops cleanly. It stores nothing and understands no SQL. It is still the most important program you will write, because every later feature is reached through it and checked through it.

The chapter has two halves. The first explains what a database management system (DBMS) is made of and why it is built the way it is. The second specifies the front door and tells you how to build and test it.

## Goals

By the end of this chapter you will be able to:

- name the layers of a relational database and say what each one is responsible for;
- trace a query from the characters the user typed to the bytes on disk and back;
- explain why a database manages its own pages instead of leaving caching to the operating system;
- put numbers on the cost hierarchy (CPU cache, RAM, SSD, network) and explain why the rest of the book counts page I/Os instead of seconds;
- implement the ByoDB process skeleton: standard flags, a request loop, response framing, `.ping`, `.echo`, `.exit`, and `ERR syntax` for everything else;
- run the test harness against your program and read its output when a test fails.

## Concepts

### 1. What a database is for

Suppose you must keep a list of customers. The simplest program keeps them in an array and writes the array to a file when it exits. It works until it does not. A real data store has to cope with all of these at once:

- **Data outlives the process.** The program crashes, the machine reboots, the power fails. The customers must still be there afterwards, and not half-written.
- **Data is larger than memory.** A table of a billion rows does not fit in RAM, so only the part you need can be in memory at any time.
- **Answers must be fast.** Finding one customer among a billion cannot mean reading a billion records.
- **Many users at once.** Two people updating the same account must not corrupt it, and a reader must not see a half-finished update.
- **Questions change.** Today you want customers by id, tomorrow by city and last purchase date. You do not want to write and tune a new program for each question.

A DBMS is the software that provides these properties once, for everyone, behind a small, general interface. Relational databases put a declarative language, SQL, on that interface. You say *what* you want ("customers in Oslo who ordered last month") and the system decides *how* to get it.

Four guarantees behind several of these properties are usually grouped as **ACID**: atomicity (a change happens entirely or not at all), consistency (declared rules such as `NOT NULL` or a unique key are never violated), isolation (concurrent work does not interfere), and durability (acknowledged work survives crashes). You will build each property in the part of the book where it belongs: Part VI gives durability and Part VIII gives atomicity and isolation.

### 2. The layers

A database is not one clever algorithm. It is a stack of modest components, each hiding a hard problem from the one above it. ByoDB uses ten (nine inside the process, plus replication beside it), shown in Figure 1.1. The table lists them from the bottom up. You will not build them in exactly that order: the SQL layers come after storage and indexing so that you can test the lower layers with simple meta-commands first.

| Layer | The problem it hides | Part |
|---|---|---|
| Disk manager | Files are byte streams; the database needs fixed-size pages it can read and write by number. | I |
| WAL and recovery | A crash can leave the file half-updated; the log makes every change redoable or undoable. | VI |
| Buffer pool | Disk is slow; keep hot pages in a fixed number of memory frames and decide what to evict. | II |
| Access methods | Records inside pages, and B+tree and hash indexes that find them without a full scan. | II, III |
| Transactions and locking | Several statements as one unit; several users without interference. | VIII |
| Executor | Turn a plan into a stream of rows using small composable operators. | V |
| Planner and optimizer | Choose among many equivalent ways to answer a query using statistics and a cost model. | V |
| SQL front end | Turn text into a validated, typed tree. | IV |
| Front door | Receive requests, return results in a format a program can parse. | I |
| Replication | Copy the log to other machines so reads scale and failures can be survived. | VII |

Two rules keep this manageable.

**Each layer uses only the layers below it.** The executor asks the buffer pool for a page; the buffer pool does not know that an executor exists. Because of this you can test the lower layers on their own, long before SQL exists. That is exactly how the harness works: chapters 2 to 11 are tested with meta-commands that poke the storage layers directly.

**Each layer exposes a narrow interface.** The disk manager offers "read page *n*" and "write page *n*". It does not offer "read the file from byte *x*". When a layer's interface stays narrow, you can replace its internals (a different eviction policy, a different tree) without touching its neighbors.

The book will also, at times, break the neat picture. The WAL must be consulted when the buffer pool evicts a dirty page, so these two layers reach across. A good design shows its seams honestly. When one appears, the chapter will point at it.

### 3. The life of a query

The best way to keep the layers straight is to follow one request through all of them. Take this statement, typed by a user:

```
SELECT name FROM users WHERE id = 7
```

![A query travelling down through seven stages and its result returning](figures/ch01-query-life.svg)

*Figure 1.2. One SELECT statement on its way to disk. Each stage changes what the query looks like; the answer returns by the same path.*

1. **Front door.** The process reads a line of UTF-8 text. At this point it is only characters. (This is the layer you will build now.)
2. **Tokenizer.** The characters are cut into tokens: a keyword `SELECT`, an identifier `name`, a keyword `FROM`, an identifier `users`, and so on. Whitespace and comments disappear. (Chapter 12.)
3. **Parser and binder.** The tokens are arranged into a tree that follows the grammar, then every name is looked up in the **catalog**, the database's own table of tables. `users` must exist, `name` must be a column of it, and `id = 7` must compare an integer to an integer. (Chapters 13 and 14.)
4. **Planner.** Many different physical plans produce the same rows. Reading every row of `users` and keeping those with `id = 7` is one. Probing an index on `id` is another and, on a big table, thousands of times cheaper. The planner picks one and writes it as a tree of operators. (Chapters 18 and 19.)
5. **Executor.** Operators are objects with a "give me the next row" method. The root asks its child, which asks its own child, until a leaf produces a row. Rows flow upward one at a time. (Chapters 15 to 17.)
6. **Access methods and buffer pool.** The leaf operator asks for a record, which lives in some page. The buffer pool checks whether that page is already in memory. If so, the request costs nanoseconds. If not, it goes down a layer. (Chapters 4 to 11.)
7. **Disk manager.** Page 412 lives at byte offset 412 times the page size. The disk manager reads one page-sized block there. (Chapter 3.)

The return trip is shorter. The matching row travels back up the operators and arrives at the front door, which writes it in the response format described in section 6.

Three observations come out of this walk-through, and the rest of the book keeps returning to them.

*First*, the expensive step is almost always at the bottom. Steps 1 to 5 take microseconds. Step 7, when it happens, takes tens or hundreds of microseconds or, on a spinning disk, milliseconds. A database engineer's main job is to avoid step 7: by caching (the buffer pool), by reading fewer pages (indexes, good plans), and by reading them in an order the hardware likes (sequential I/O).

*Second*, the same text can touch one page or a million, depending on decisions made in the middle layers (step 4 above).

*Third*, in this chapter only step 1 exists. The rest of the book fills in the others, and at every stage you test what you built through the same front door.

### 4. Why a database manages its own pages

The operating system already caches files in RAM (the *page cache*), reads ahead when you scan, and writes dirty data back when it likes. Why does a database duplicate all of that with its own buffer pool and its own page-sized I/O?

Because the OS does not know what the database knows.

- **Eviction.** The OS sees file blocks and guesses with a general-purpose policy, usually a variant of least-recently-used. The database knows that the root of a B+tree is touched by every query, that a table scan will touch each page exactly once, and that a page which was just read for a scan should be the first to go. A generic cache can be flooded and ruined by one big scan. A database's cache can be told better (chapter 6).
- **Write ordering.** Durability requires that the log record describing a change reach disk *before* the changed page does. The OS may write pages back in any order, at any moment. The database must control that order, so it must be the one who decides when pages are written (chapters 20 and 21).
- **Failure handling.** If a write fails, a database wants to know right away, with the exact page and the chance to stop safely. A write that is merely queued in the OS cache fails later, possibly silently, possibly in a way that cannot be retried. There are real production incidents where a database believed data was safe because the OS had accepted it.
- **Prefetching.** The OS can only guess that you will read the next block. The database knows that a scan will read pages 100 to 200 and can ask for them in one batch.
- **Predictable cost.** The harness counts page reads. That is only meaningful if "a page read" is an action the database initiates and counts, not a side effect of memory-mapped access.

Real systems take different positions. InnoDB and Oracle are usually configured to bypass the OS cache with *direct I/O* and run entirely on their own pool. PostgreSQL deliberately uses both: a modest shared buffer pool plus the OS cache underneath, which keeps the code simpler at the price of caching some pages twice. SQLite, aimed at being small and embedded, relies on the OS cache and keeps its own page cache modest. A few newer engines tried `mmap` and many later moved away from it because of the control problems listed above. You will study these trade-offs in chapters 3 and 6. For now: the database owns its pages because it has information and responsibilities that the OS does not.

The unit of ownership is the **page**: a fixed-size block of the data file (4096 bytes by default in ByoDB) addressed by number. Everything above the disk manager thinks in pages. A page is also the unit of cost: reading one byte or all 4096 costs the same.

### 5. The process boundary

How does anything outside get at a database? Real systems speak a network protocol (the PostgreSQL wire protocol, MySQL's) or are linked into the program as a library (SQLite). ByoDB uses neither. It is an ordinary process that reads **standard input** and writes **standard output**, one text line per request.

![The harness and the ByoDB process connected by stdin, stdout and stderr](figures/ch01-process-boundary.svg)

*Figure 1.3. The client interface. Flags go in at launch, requests go in on stdin, responses come out on stdout, and log text goes to stderr. Files in the data directory are touched only by the process itself.*

This has several advantages for a book like this one.

- **Language-neutral.** Every language can start a subprocess, write to a pipe, and read from one. The harness is written in Python and does not care whether your database is written in Rust, Go, C, Java or OCaml.
- **Human-friendly.** You can run your database in a terminal and type to it. You can save a session as a text file and replay it with redirection. When a test fails, the transcript is readable.
- **Deterministic.** A single stream of lines in, a single stream of lines out. When we reach concurrency in chapter 25, simulating multiple users inside this one stream makes tests repeatable. Real sockets and threads would make them flaky.
- **A clean crash story.** The harness can kill the process at any instant and start a new one on the same files. That is exactly the situation recovery must handle.

The price is that this is not how production databases are used. That is acceptable: the wire format is the least interesting layer of a database, and nothing in later chapters depends on it. When replication arrives in chapter 22, you will use a TCP connection between two ByoDB processes, but clients still talk over stdin and stdout.

The process has four ways to communicate and you must keep them separate:

| Channel | Direction | Content |
|---|---|---|
| Command-line flags | harness to process, once at launch | configuration (section 7) |
| Standard input | harness to process | requests, one per line |
| Standard output | process to harness | responses, **protocol lines only** |
| Standard error | process to harness | diagnostics, free-form |

The rule that surprises people is the third: *stdout carries nothing but protocol.* No startup banner, no prompt, no debug print, no "goodbye". A single stray line shifts every later response by one and makes every test fail in a confusing way. Anything you want to tell yourself belongs on stderr. The harness captures stderr and prints it when a test fails.

### 6. The line protocol

The protocol has three parts: how requests are framed, how responses are framed, and how errors are classified.

**Requests.** A request is one line of UTF-8 text ending in `\n`. A trailing `\r` before the `\n` is part of the terminator, so a client that sends Windows line endings works. SQL statements, when they arrive in Part IV, will always occupy a single line. Lines starting with a dot are **meta-commands**: commands to the database engine itself, not SQL. You will use them heavily in the next ten chapters (2 to 11), because they let the harness poke an individual layer ("allocate a page", "insert into this B+tree") before SQL exists to do it.

**Responses.** Every request that is not blank gets exactly one response. A response is zero or more **row lines** followed by exactly one **status line**.

![One request and its framed response, with the escape table](figures/ch01-response-frame.svg)

*Figure 1.4. A response: row lines start with a pipe and a space, and the final status line ends the response.*

- A **row line** starts with `| ` (pipe, space). The rest of the line is a **row body**: columns separated by `|`.
- The **status line** is either `OK` (optionally followed by a space and a detail such as `pong` or `3 rows`) or `ERR <category>: <message>`.

A client reads lines until it sees one that starts with `OK` or `ERR`, and then it knows the response is complete. That is the entire framing logic: there are no length prefixes and no end-of-message markers, so it is simple to implement and simple to read by eye. For it to be unambiguous, no row line may be mistaken for a status line. Row lines always begin with `| `, so the property holds no matter what the data contains.

**Escaping.** Rows can contain arbitrary text, including text that contains the separator or a newline. Inside a TEXT cell, three characters are written as two-character sequences:

| Character | Written as |
|---|---|
| backslash `\` | `\\` |
| pipe `\|` | `\\|` |
| newline | `\n` |

A cell that is exactly `\N` means NULL. (The text `\N` is therefore written `\\N`.) Because the escape sequences begin with a backslash and a backslash is itself escaped, the encoding is unambiguous in both directions. In chapter 1 only `.echo` produces rows, and it produces a single column, so a pipe in the echoed text is escaped even though there is no neighboring column to confuse it with. That is deliberate: the escaping rule is a property of *text in a row*, not of how many columns the row happens to have. Later chapters will print rows with many columns, integers, reals, and `\N`.

**Error categories.** A failure is reported as `ERR <category>: <message>`. The category comes from a fixed set (`syntax`, `name`, `type`, `constraint`, `capacity`, `io`, `readonly`, `txn`, `deadlock`, `conflict`, `replication`). The message is free text for humans, and the harness never compares it. Tests match the category, so you can word your messages however helps you debug. This chapter uses only `syntax`.

A few design choices deserve defending.

*Why one status line instead of an exit-code-like integer?* Because a response must be self-describing in a stream. The status line is both the end marker and the verdict.

*Why is a result's row count not announced up front?* Because a streaming executor does not know how many rows it will produce until it has produced them. A header such as "3 rows follow" would have to be written before the first row, when the count is not yet known. The count is reported afterwards, in the status line (`OK 3 rows`). ByoDB nevertheless holds a response back until it knows whether it will succeed, so that an `ERR` is never preceded by row lines (P.5); only the cursors of chapter 27 stream rows as they are produced.

*Why plain text and not a binary format?* Because the goal is for you to see what is happening. A real database would use a binary protocol for speed and for typed results.

### 7. Standard flags

The harness appends flags to your launch command. Chapter 1 does not use any of them, but a real database accepts configuration at launch, and the harness will pass the full set of flags, as the book introduces them, to every future version of your program. So your argument parser must accept them from day one:

```
<cmd> --data-dir DIR [--page-size B] [--pool-size N] [--eviction clock|lru]
      [--work-mem N] [--fsync on|off] [--group-commit-us N]
      [--listen PORT] [--replicate-from HOST:PORT] [--sync-commit]
      [--concurrency locking|mvcc]
      [--crash-after-page-writes N] [--crash-after-wal-flushes N] [--torn-write-at N]
      [--checkpoint-bytes N] [--lock-escalation N]
```

All take a value except `--sync-commit`, which is a switch. In this chapter you accept them and ignore them. Otherwise a harness run of chapter 3 would stop with "unknown flag" on the first launch. The list is complete: the harness never passes a flag that is not in it.

`--data-dir` names the directory that will hold all the database's files. The harness gives every test a fresh, empty, existing directory. A directory that is empty or does not exist means "create a new database"; chapter 3 covers the case where the flag itself is missing. Nothing is written there until chapter 3.

### 8. The shape of the loop

The core of the process is short. Read this section as a description of behavior, not a recipe; the code is yours.

![A flowchart of the request loop](figures/ch01-repl-loop.svg)

*Figure 1.5. The front door as a loop. Every path either loops back to read the next line or ends the process; an `ERR` is written and flushed like any other frame.*

The steps, in order:

1. Read bytes from stdin up to the next `\n`. If stdin is at end-of-file, flush and exit with code 0. A final line that lacks its newline is still a request: process it, then exit.
2. Strip a trailing `\r`. Check that the bytes are valid UTF-8; if not, answer `ERR syntax` and read the next line.
3. If the line is empty or contains only spaces and tabs, produce no output at all and read the next line.
4. If the line does not start with `.`, answer `ERR syntax`. (When SQL arrives, this is the branch that hands the line to the tokenizer.)
5. Split the command name from its argument at the first space. Look the name up in a table of meta-commands. If it is not there, answer `ERR syntax`.
6. Run the handler. It produces zero or more row lines and a status line.
7. Write the response and **flush**. Go to step 1.

Three implementation details cause most first-chapter bugs.

**Flush after every response.** Standard output is usually block-buffered when it is a pipe. If you print `OK pong` and do not flush, the text sits in your process's buffer, the harness waits for a response that never comes, and the test times out. Flush once per response, after the status line. Flushing per line is correct but wasteful; flushing once per response is the sweet spot.

**Read lines, not buffers, and do not assume short lines.** Some language runtimes read stdin through fixed-size buffers or helper functions that limit line length (a few kilobytes is common). The harness sends requests of up to 1 MiB, because chapter 12 will tokenize megabyte-long statements. Use an API with no line-length limit, or read bytes yourself and split on `\n`.

**Keep the layers separate even now.** Parse the line into a command name and an argument string in one function; look up handlers in a table keyed by name; let handlers return their results (rows and a status) rather than printing them. The final write-and-flush then lives in one place. Every later chapter adds entries to the table and nothing else changes. If you instead print from inside handlers, you will rewrite the loop in chapter 7 when you need to buffer a response, and again in chapter 25 when output from one session must be deferred.

Dispatch by table also settles a subtle point about names. `.ping` is a command; `.pingg` and `.PING` are not. Command names are matched exactly and case-sensitively, and the name ends at the first space. A command that takes no arguments rejects any it is given: `.ping extra` is a syntax error, not a `.ping` that ignores a surplus word. Strictness is cheap now and avoids ambiguity when later chapters add commands with subcommands (`.page alloc`, `.page free 3`).

### 9. Shutdown

A database must shut down without losing anything. In chapter 1 there is nothing to lose. In chapter 6 there will be dirty pages in the buffer pool that must be written first. Practice the correct shape from the start: there are two ways to stop, and both mean *flush everything, then exit with status 0*.

- The `.exit` command replies `OK` and then exits.
- End-of-file on stdin, which is how the harness asks for a graceful restart, exits the same way without a reply.

A crash is the third way to stop, and the only abnormal one. The harness simulates it with `SIGKILL`, to which a process cannot respond. Chapters 20 and 21 exist to make a crash harmless. This chapter's `restart` test already kills the process once with `SIGKILL` and relaunches it; with nothing stored, surviving it only requires that startup works on a reused data directory.

### 10. Choosing your implementation language

You must pick a language now, and the book will not pick it for you. Some considerations, none decisive:

- **Control over bytes.** Later chapters encode integers into byte arrays, compare byte strings, and lay out pages. Languages with first-class byte buffers and explicit integer widths (Rust, Go, C, C++, Zig, Java with `ByteBuffer`, C#) make this natural. Dynamic languages work too (Python's `struct` and `bytes`), at a cost in speed.
- **Memory management.** Tracking which pages are pinned in the buffer pool is easier when ownership is explicit. Garbage-collected languages remove one class of bugs and add pauses, which are unlikely to matter at this scale.
- **Test speed.** The harness has default timeouts of five seconds per command. Chapters 8 and 9 insert 100,000 keys. A very slow implementation can pass, but you will notice.
- **Standard library.** You need file I/O with explicit `fsync`, a way to read stdin as bytes, and something to run threads or at least cooperative tasks (chapters 20 and 22). Every mainstream language has these.
- **What you want to learn.** The book is deliberately language-neutral, so choose something you will enjoy working in for a long time.

Nothing in the book depends on this choice, and nothing in the harness does either.

## Performance

Every chapter from here on has a section like this one. It asks: what does the thing we just built cost, and what would make it cost less? This chapter's feature costs almost nothing, so the section mostly explains why the book measures cost the way it does.

### 1. The cost hierarchy

Different operations differ by many orders of magnitude, and a database exists to keep the expensive ones off the critical path.

![A logarithmic bar chart of latencies from CPU cache to cross-continent network](figures/ch01-latency-ladder.svg)

*Figure 1.6. Typical latencies on a log scale. From a cache hit to a cross-continent round trip is eight orders of magnitude.*

| Operation | Typical time | Scaled so that 1 ns is 1 second |
|---|---|---|
| CPU cache hit | ~1 ns | 1 second |
| RAM access | ~100 ns | under 2 minutes |
| Read one 4 KiB page from an NVMe or SATA SSD | ~100 us | about 1 day |
| Network round trip inside a data center | ~500 us | about 6 days |
| `fsync` on an SSD | ~1 ms (0.1 to several ms) | about 12 days |
| Seek on a spinning disk | ~10 ms | about 4 months |
| Round trip across a continent | ~100 ms | about 3 years |

These are orders of magnitude, not benchmarks. A particular machine can differ by a factor of three either way, and `fsync` in particular varies enormously with the drive's cache and firmware. What matters is the ratios.

Two lessons follow.

**Memory versus storage is a factor of a thousand.** A page found in the buffer pool costs about 100 ns to touch. The same page fetched from an SSD costs about 100 us. If an index lookup needs four pages and the buffer pool holds the top three levels of the tree, the lookup does one I/O instead of four, and the speed-up is nearly fourfold. This is the entire argument for the buffer pool (chapter 6), and it is also why the *hit ratio* is the first number a database engineer looks at.

**Making a write durable is a separate and larger cost.** Writing into the OS cache is fast, like a RAM write. Making sure the data has reached stable storage requires `fsync`, which waits for the device. A transaction that must be durable pays about a millisecond per commit unless the system batches commits (group commit, chapter 20). Hence the strong preference for appending to a log sequentially and fsyncing once, instead of fsyncing a dozen scattered page writes.

### 2. Why the rest of the book counts page I/Os

The unit of cost for the remainder of the book is the **page I/O**: a page read from or written to the data file. Why not just time things?

- **Time is noisy.** On a laptop the same query varies by a factor of two between runs depending on caches, CPU frequency, and what the machine is doing. A test that fails one time in twenty is worse than no test.
- **Time depends on your language and your skill.** A correct database written in Python is a hundred times slower than one written in Rust. Both are fine. A performance check that punishes the slower language teaches nothing about databases.
- **Page I/O dominates anyway.** For data that does not fit in memory, run time is approximately

  `time ≈ (page reads × read latency) + (page writes × write latency) + (fsyncs × fsync latency) + CPU`

  and CPU is a small term. Counting the first three is a good model of the whole.
- **It is deterministic.** Given the same data, the same page size, the same pool size, and the same operations, a correct implementation reads the same number of pages (within the slack the tests allow). That makes bounds possible: "a point lookup costs at most *height* reads" is something you can assert exactly.

From chapter 3 the database exposes counters (`disk_reads`, `disk_writes`, later `pool_hits`, `evictions`, `flushes`, and others) through `.stats`. The harness resets the counters, runs an operation on a cold cache, reads the counters, and compares the result to a bound derived from a formula in the chapter's Performance section. Wall-clock time is used only as a loose timeout, to catch algorithms that are quadratic where they should be linear.

### 3. What this chapter's code costs

The front door has two per-request costs, and both are negligible next to what lies below.

**Per-request overhead.** A request involves reading a line, a table lookup, formatting a response, and one flush, which is one `write` system call. That is a few microseconds on any language. A client that sends one request, waits for the answer, then sends the next pays one round trip per request, so its throughput is about 1 / (round-trip time + service time) requests per second. With local pipes the round trip is tens of microseconds, so even a slow implementation handles thousands of requests per second.

**Pipelining.** A client that writes many requests before reading any answer does not pay the round trip per request. The database reads requests as they arrive and answers in order, so the pipe stays full. This works only if you flush correctly and never assume that a request arrives alone. The harness tests it with 1,500 requests written at once. Real databases rely on the same idea: PostgreSQL's pipeline mode and Redis pipelines exist for the same reason. The flush after each response is the cost: one system call per request, which a production engine would reduce by flushing only when it has run out of input to read. You do not need that optimization in this book.

**Line length.** Reading a line must take time proportional to its length. A reader that re-scans its buffer from the start after every chunk is quadratic: a 1 MiB line read in 4 KiB chunks needs 256 chunks, each rescanning up to 1 MiB, which adds up to roughly 130 MB of byte comparisons. Scan only the new bytes. The harness's 1 MiB request is large enough to expose a quadratic reader on a slow runtime.

### 4. What real systems do differently

- **Protocol.** PostgreSQL and MySQL use binary protocols over TCP or Unix sockets, with length-prefixed messages and typed result columns. A length prefix removes the need for escaping and lets the client skip a message without parsing it. Our text protocol trades efficiency for readability.
- **Concurrency at the front door.** Production servers accept many connections, each served by a thread or event loop. ByoDB has one input stream, and chapter 25 will simulate several users on top of it.
- **Linking instead of talking.** SQLite is a library. There is no process boundary and no protocol; the application calls the database as a function. The layers below the front door are identical.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A program that you launch from a command line, which reads requests from standard input and answers on standard output as specified below. Your launch command may be anything the harness can run, such as `./target/release/byodb` or `python3 mydb.py`. The harness appends the flags of section P.2.

### P.2 Flags

Accept all of the following. In this chapter their values have no effect. A flag that takes a value is followed by that value as a separate argument.

| Flag | Takes |
|---|---|
| `--data-dir` | directory path |
| `--page-size` | integer |
| `--pool-size` | integer |
| `--eviction` | `clock` or `lru` |
| `--work-mem` | integer |
| `--fsync` | `on` or `off` |
| `--group-commit-us` | integer |
| `--listen` | port number |
| `--replicate-from` | `HOST:PORT` |
| `--sync-commit` | (a switch, no value) |
| `--concurrency` | `locking` or `mvcc` |
| `--crash-after-page-writes` | integer |
| `--crash-after-wal-flushes` | integer |
| `--torn-write-at` | integer |
| `--checkpoint-bytes` | integer |
| `--lock-escalation` | integer |

Launching with any combination of these flags must not change the behavior specified below. Starting with a data directory that already exists, empty or not, must work.

### P.3 Startup

- The process must be ready to answer its first request within **15 seconds** of being launched. It signals readiness only by answering requests; there is no ready message.
- Before reading its first request the process writes nothing to standard output. No banner, no prompt.

### P.4 Requests

- A request is a sequence of bytes ending in `\n`. If the final request before end-of-file has no `\n`, it is still a request.
- One `\r` immediately before the `\n` is part of the terminator and is not part of the request text.
- A request must be valid UTF-8. Otherwise the response is `ERR syntax: <message>`.
- Requests of at least 1 MiB (1,048,576 bytes) must be accepted. (Chapter 5 raises the limit to 4 MiB, because a 1 MiB record is a 2 MiB hex string.)
- A request that is empty, or consists only of spaces and tabs, is ignored: nothing is written in response.
- Every other request produces exactly one response, written and flushed before the next request is read. Responses appear in request order, and requests may arrive faster than the client reads responses (pipelining).

### P.5 Responses

A response is zero or more row lines followed by exactly one status line.

- A **row line** is `| ` followed by a row body, then `\n`. Within a TEXT cell, `\` is written `\\`, `|` is written `\|`, and a newline is written `\n`.
- A **status line** is one of `OK`, `OK <detail>`, or `ERR <category>: <message>`, then `\n`. The message must fit on one line.
- A response that ends with an `ERR` status contains no row lines.

### P.6 Meta-commands

A request whose first byte is `.` is a meta-command. The command name is everything up to the first space (or the whole request if there is none). Names are matched exactly, with case.

| Request | Response |
|---|---|
| `.ping` | `OK pong` |
| `.echo <text>` | one row line `\| <escaped text>`, then `OK` |
| `.exit` | `OK`, then the process exits with code 0 |

Details:

- `.echo`: the text is everything after the **single** space following `.echo`, taken verbatim. Leading, trailing, and repeated spaces, tabs, backslashes and pipes in it are part of the text. Escape it as described in P.5 for the row line. The text is *not* unescaped on input: the request `.echo a\nb` (backslash, `n`) is the text `a`, backslash, `n`, `b`, and its row is `| a\\nb`. A bare `.echo` (no space, no text) produces one row line containing the empty text, `| `, then `OK`.
- `.ping` and `.exit` take no arguments: the request must be exactly the name. Anything after it, even a single trailing space, gives `ERR syntax`, and `.exit` then does not exit.
- Any other request produces `ERR syntax: <message>` and nothing else. This includes unknown meta-commands (`.nope`, `.`, `.PING`), requests that do not start with `.` (`SELECT 1`, `hello`; from chapter 15 on such a line is SQL, and only text that is not a statement is `ERR syntax`), and invalid UTF-8. The process then keeps running.

### P.7 Shutdown

- On `.exit` the process writes `OK`, flushes, and exits with code 0.
- On end-of-file on standard input the process finishes the request in progress (if any) and exits with code 0. It writes nothing further.

### P.8 Standard output and standard error

Standard output carries protocol lines only. Everything else goes to standard error.

### P.9 Example sessions

Requests are marked `>`; everything else is the process's output.

```
> .ping
OK pong
> .echo héllo | wörld
| héllo \| wörld
OK
> .echo
| 
OK
> .echo  two spaces
|  two spaces
OK
> .echo back\slash and \N
| back\\slash and \\N
OK
> SELECT 1
ERR syntax: not a meta-command
> .pong
ERR syntax: unknown command .pong
> .ping please
ERR syntax: .ping takes no arguments
>
> .ping
OK pong
> .exit
OK
```

The line with a lone `>` is a blank request: it produced no output. After `.exit` the process is gone.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 1
```

The harness needs only Python 3.10 or later. Each test starts a fresh process on a fresh temporary data directory. The tests are in `harness/chapters/ch01/`: files ending in `.dbt` are plain-text scripts you can read to see exactly which requests and responses are expected, and `test_protocol.py` holds the tests that need more than a script can express.

| Test | What it checks |
|---|---|
| `ping` | `.ping` gives `OK pong`, repeatedly, with no rows. |
| `echo_escapes` | `.echo` round-trips plain text, pipes, backslashes, the text `\N`, multi-byte UTF-8, text that looks like a command, and the empty argument. |
| `syntax_errors` | Unknown meta-commands, SQL, punctuation, wrong case, extra arguments to `.ping` and `.exit`: each gives `ERR syntax`, and the process keeps answering. |
| `restart` | Graceful restart (stdin closed, exit code 0) and a crash restart both work on the same data directory, including a relaunch with different `--pool-size` and `--eviction` values. |
| `startup_is_silent_and_prompt` | Nothing appears on stdout before the first request; the first `.ping` is answered within the startup limit. |
| `echo_round_trip_random` | 400 seeded random strings, built from escape characters, UTF-8 and whitespace, come back exactly as P.5 specifies. |
| `echo_whitespace_is_preserved` | Only one space separates `.echo` from its text. |
| `blank_lines_are_ignored` | Empty and whitespace-only lines produce no output at all. |
| `garbage_does_not_stop_the_process` | About 120 junk lines (including seeded random ones, and `.ping` with a trailing space) each give `ERR syntax: ...` as a single status line with no rows. |
| `invalid_utf8_is_a_syntax_error` | Raw bytes that are not UTF-8 give `ERR syntax`, and the next request works. |
| `crlf_line_endings` | A `\r` before the `\n` is not part of the command. |
| `long_lines` | A 1 MiB `.echo` comes back intact, within a generous timeout. |
| `pipelined_requests` | 1,500 requests written before any answer is read are answered one frame each, in order. |
| `exit_command` | `.exit` replies `OK`, exits with code 0, and prints nothing afterwards. |
| `eof_exits_cleanly` | Closing stdin exits with code 0, with or without earlier errors. |
| `eof_without_trailing_newline` | A final request without `\n` is still answered. |
| `all_standard_flags_are_accepted` | Every flag in P.2 except `--replicate-from` is accepted. (That flag makes the process a secondary that needs a reachable primary, so it is first exercised in chapter 22.) |
| `data_dir_may_be_empty_or_reused` | Start on a fresh data directory, stop, start again. |

Chapter 1 has no performance counters yet, since `.stats` arrives in chapter 3. The performance checks here are the generous timeouts: the 15-second startup limit, the five-second default per-command timeout, and 20 seconds for the 1 MiB line and the 1,500 pipelined requests.

### Debugging tips

- **`--verbose`** prints the full transcript of every test, not only the failing ones. **`--keep-data`** keeps the temporary data directories of failed tests so you can inspect them. **`--seed N`** replays a randomized test with the same generated input. A failure always prints its seed.
- **No response within the timeout** almost always means a missing flush, or that your loop is waiting for more input than the request contains (for example, reading until a blank line).
- **"stdout carried non-protocol output"** means something other than a protocol line reached stdout: a banner, a debug print, a stack trace. Move it to stderr.
- **Responses shifted by one** point to a response that was printed for a blank line, or two responses to one request.
- **Failures only in the 1 MiB test** point to a line-length limit in your stdin reader, or to a quadratic read loop.
- **Exit code failures** mean your process exited with a non-zero code on EOF or `.exit`, or crashed after printing `OK`. Check the exit path as carefully as the request path.
- To try things by hand, run your program in a terminal and type requests; end the session with `.exit` or Ctrl-D.

When all 18 tests pass, you are done with chapter 1.

## Going further

These are optional and untested.

- **A binary protocol.** Design a length-prefixed framing for requests and responses and compare its parsing code with the line protocol. What do you gain? What do you lose for debugging?
- **Pipelining measurements.** Time 100,000 `.ping` requests sent one at a time and sent all at once. Then reduce flushes: flush only when your input buffer is empty. Where does the time go? (This is a first, small instance of the profiling skill chapter 28 asks for.)
- **A line editor.** Add history and editing when stdin is a terminal and keep plain behavior when it is a pipe. (Detecting a terminal is a standard-library call in most languages.)
- **Reading.** For the system view of "why not just trust the OS", read Crotty, Leis and Pavlo, *Are You Sure You Want to Use MMAP in Your Database Management System?* (CIDR 2022). For the architecture of a full DBMS, read Hellerstein, Stonebraker and Hamilton, *Architecture of a Database System* (Foundations and Trends in Databases, 2007). Both are short compared with how much they teach.
- **Latency numbers.** Jeff Dean's well-known "numbers every programmer should know" list is a good thing to rebuild on your own machine: write small programs that time a cache miss, a page read, and an `fsync`, and compare with Figure 1.6.
