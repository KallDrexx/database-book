# Chapter 28. Benchmarking and Tuning the Whole System

## Where we are

![The ByoDB architecture with every layer highlighted](figures/ch28-architecture.svg)

*Figure 28.1. The ByoDB architecture. This chapter adds no layer. A benchmark drives the whole stack from the front door, and every layer shows up in its numbers.*

Twenty-seven chapters have each ended with a measurement: page reads of a B+tree lookup, temp pages of a sort, log flushes of a commit, pinned frames of a cursor. Each measurement isolated one layer, under conditions chosen to make that layer's formula visible (a cold pool, an idle system, one statement at a time). A real workload is not like that. It mixes reads and writes, keeps some pages hot and others cold, commits thousands of times, and lets every layer's cost land on top of every other's. A buffer pool that looked perfect for a point lookup may be too small for a join that runs beside it; a log flush that was a rounding error in a test is the whole latency of a busy writer.

This chapter changes the question from "does this layer obey its formula?" to "where does the time of a whole workload go, and which setting changes it?" You add no engine feature. You run experiments on the database you built, read the counters it already keeps, and change it only when the data says to. The harness gains a benchmark mode that runs the same workloads against any configuration you choose and reports throughput, latency percentiles and I/O per operation. It never fails because a number is low. It reports, and you decide.

## Goals

By the end of this chapter you will be able to:

- design a benchmark that can be repeated: a workload with a fixed data set, operation mix and key distribution; a warm-up; a measured window; and a seed;
- report throughput, latency percentiles and I/O per operation, and say why a mean alone misleads;
- read `.stats` to name the bottleneck of a workload (pool, log, sort memory, locks, or your own code) before changing anything;
- explain what each tuning knob trades away (page size, pool size, eviction policy, work-mem, group commit, fsync, checkpoint interval, concurrency mode) and predict the direction of its effect;
- run a tuning experiment that changes one thing, compares like with like, and separates a real effect from noise;
- profile your own implementation in your own language to find the cost that no counter shows.

## Concepts

### 1. Why measure the whole system

A layer's formula tells you what its cost should be when the layer is used the way the formula assumes. Whole-system measurement answers what the cost is when everything is used at once, and there are three reasons the two differ.

- **Interaction.** Layers share resources. The buffer pool serves heap pages, index pages and catalog pages at once; one large scan can push out the index pages that point lookups need (chapter 6's sequential flooding). The log is shared by every writer. Work-mem is shared by every sort and aggregate in a statement.
- **Mix.** Real traffic is a blend. A system tuned for one kind of statement may be slow for another. The right setting is the one that is best for the blend you care about, and that is a statement about a workload, not about a database.
- **Everything outside the formulas.** Parsing, planning, encoding, locking, copying, and the language runtime cost time that the I/O counters do not see. A database that never touches the disk can still be slow.

The book counts I/O because counts are deterministic: the same operations give the same counts on any machine. Time is not, and it is what users feel. Report both, and use the counts to explain the time.

### 2. What a benchmark is made of

A benchmark has four parts, and a result is meaningful only together with all four.

1. **The data**: how many rows, how wide, which indexes. The ratio of data size to pool size matters more than either number, so a benchmark that fits entirely in memory measures the CPU and one that does not measures the disk.
2. **The workload**: the statements run, their mix (what fraction are reads, updates, scans) and their **key distribution** (which rows they touch). Section 4 describes the ones the harness uses.
3. **The configuration**: the flags the database was started with (page size, pool size, eviction policy, work-mem, fsync, group commit, concurrency mode) and, equally, the code you are running.
4. **The protocol**: what is measured and when. Section 3.

Change exactly one of them between two runs when you compare. Two numbers measured with different data sets or mixes cannot be compared, however similar the headings look.

**Closed loop and open loop.** The harness is a *closed-loop* client: it sends one operation, waits for the answer, then sends the next. The rate of operations is therefore set by the database's own speed, and a slow database is offered less work. An *open-loop* client sends operations at a fixed rate regardless of the answers, so a database that cannot keep up with that rate builds a queue, and latency grows for as long as the overload lasts. Real users are closer to open loop. A closed-loop benchmark understates tail latency under overload because the client slows down together with the server (this is called *coordinated omission*). For this chapter that is acceptable, because the question is "how fast can it go" and "which setting is better", not "what do users see at 80 percent load".

### 3. The phases of a run

![A run in five phases, with the pool hit ratio climbing during warm-up and flat in the measured window](figures/ch28-run-phases.svg)

*Figure 28.2. The phases of one run. Only the last one is measured. Everything before it exists to make the last one representative.*

1. **Load.** Create the tables and indexes and insert the data. This is not measured: bulk loading is a different workload (chapter 9). The data is built once per workload and page size, flushed, and copied for each run so every configuration starts from the same bytes.
2. **Start cold.** Start the database on the copy. The pool is empty. Nothing has been read.
3. **Warm up.** Run a number of operations and ignore their timings. They fill the pool with the pages the workload actually uses, load the catalog, and let the first checkpoint or the first eviction burst happen. Without a warm-up, a short benchmark mostly measures how fast an empty cache fills.
4. **Reset.** `.stats reset` zeroes the counters, so that what is read afterwards belongs to the measured window and nothing else.
5. **Measure.** Run the measured operations. Time each one with a monotonic clock around the request and its status line. Afterwards read `.stats` once.

How long must the warm-up be? Long enough that the hit ratio has stopped climbing. A rule of thumb: the warm-up should touch every hot page a few times; for a pool that holds `F` frames, a few times `F` page accesses is about right. If the measured window still shows a hit ratio that rises from the first operation to the last, the warm-up was too short. Cold-start behavior is a legitimate thing to measure (how long does a restarted replica take to be useful?), but then call it that and measure it on purpose.

The measured window is the steady state: the average cost of an operation once nothing new is being learned. It has to be long enough that rare, expensive events (a checkpoint, a page split cascade, a vacuum) occur at their true frequency. A window of 1,000 operations that contains one 50 ms checkpoint and one that contains none give different means; the percentiles tell you which you saw.

### 4. Workloads

The harness has three families. Each stresses a different part of the system, and the same configuration can be best for one and worst for another.

**Key-value operations (YCSB-style).** One table, `usertable`, with an integer primary key and a few payload columns. The Yahoo Cloud Serving Benchmark defines a small set of mixes over such a table, and the harness uses four.

| Workload | Mix | What it stresses |
|---|---|---|
| `ycsb-a` | 50% point read, 50% point update | write path: log flushes, dirty pages, write-back |
| `ycsb-b` | 95% point read, 5% point update | the read path with a trickle of writes |
| `ycsb-c` | 100% point read | the pool and the index; no writes at all |
| `ycsb-e` | 95% short range scan (1 to 20 rows), 5% insert | scan cost, leaf chains, planning of `ORDER BY ... LIMIT` |

**Transactions (TPC-C-lite).** Five tables (`district`, `customer`, `orders`, `order_line`, `history`) and three kinds of transaction: *new-order* (read and bump a counter, insert an order and several lines), *payment* (two updates and an insert) and *order-status* (a read-only join of an order with its lines). The mix is 45, 43 and 12 percent. Every one is wrapped in `BEGIN` and `COMMIT`, so this workload stresses chapters 24 to 26: commit cost, lock acquisition overhead, index maintenance on several tables, and the join algorithms.

**Reporting queries.** Two tables, a large `facts` table and a small `dim` table, and three read-only queries run in turn: a join with `GROUP BY`, a `GROUP BY` with `ORDER BY ... LIMIT`, and a sort of a range. They stress the executor, work-mem and the planner's choice of join and aggregate. A report query does a lot of work per operation, so a benchmark of it runs few operations.

**Key distributions.** Which key an operation touches decides how much of the data is hot. Two are offered.

- *Uniform*: every key is equally likely. The working set is the whole table. Nothing is cacheable except by being big enough for everything.
- *Zipfian*: the probability of the key of rank `r` is proportional to `1 / r^0.99`. A few keys take most of the traffic. For 5,000 keys the hottest 1 percent get about 48 percent of the accesses, the hottest 10 percent get about 74 percent, and the hottest half get about 92 percent. The harness scatters the ranks over the key space, so the hot keys are not neighbours and live on many different pages.

Real traffic is skewed far more often than uniform, so zipfian is the default. Skew is what makes caching worth having: a pool far smaller than the table can still catch most accesses. A hot key drags in a whole page of cold neighbours, though, so the hot *page* set is larger than the hot *key* set. This is one reason page size is a tuning knob.

### 5. What to report

**Throughput** is operations completed per second of the measured window. It is the quantity people quote and the easiest to misuse, because it depends on the mix, the client, and the machine.

**Latency** is the time of one operation, from sending the request to reading its status line. Report **percentiles**, not just the mean. The `p`-th percentile is the value that `p` percent of operations were not slower than. With the measured latencies sorted ascending in a list of `n` values, the harness uses the **nearest-rank** definition:

```
percentile(sorted, p):
    k = ceil(p / 100 * n)         # at least 1
    return sorted[k]              # the k-th smallest value, counting from 1
```

So `p50` of 1,000 operations is the 500th smallest, `p99` the 990th, and `max` the largest.

![A latency histogram with two humps and markers for p50, mean, p95, p99 and max](figures/ch28-latency-shape.svg)

*Figure 28.3. A latency distribution of a mixed workload has two humps: operations served from memory, and operations that wait for the log or the disk. The mean lies between them, where almost no operation is.*

Figure 28.3 is the reason for percentiles. When most operations are fast and some wait (for a log flush at `COMMIT`, for a page read, for a sort to spill), the mean describes nobody. The median `p50` describes the typical operation, `p95` and `p99` describe the waits that users notice and complain about, and `max` describes one unlucky operation (often a checkpoint or a garbage collection pause in your own language runtime).

**I/O per operation.** Divide a counter of `.stats` (`disk_reads`, `disk_writes`, `flushes`, `temp_pages_written`) by the number of measured operations. These are the deterministic numbers: run the same seed twice and they match exactly, on any machine, whatever else the computer is doing. They are also the cause of latency, so a time that changed with no change in I/O per operation points at the CPU, and an I/O change with no change in time points at a cost that the cache hid.

**Hit ratio.** `pool_hits / (pool_hits + pool_misses)`. It says what fraction of page requests the pool satisfied. It is the first number to look at when reads per operation are high.

**How the numbers relate.** For a closed-loop client with one operation in flight, throughput is the inverse of the mean latency (Little's law with one customer: `throughput = 1 / mean latency`). That identity is a useful check: if your report says 2,000 operations per second and a mean of 2 ms, the client or the clock is wrong. With pipelining (several operations in flight) the identity becomes `throughput = in-flight / mean latency`, and the harness reports, for each operation of a pipelined batch, the time of the whole batch, since that is how long it waited.

**Noise.** Time varies from run to run, with the other processes on the computer, the clock speed of the processor, the state of the OS cache. Run each configuration at least three times and look at the spread. A difference smaller than the spread between two identical runs is not a result.

### 6. Reading the counters: finding the bottleneck

Before changing a setting, find out what the slow operation is waiting for. Figure 28.4 lists the questions in the order that usually pays off.

![A decision chart from a slow operation to disk reads, log flushes, temp pages, lock waits or CPU](figures/ch28-bottleneck-chart.svg)

*Figure 28.4. From a slow operation to a suspect. Each branch is a counter that `.stats` already keeps; the last branch is the case where no counter is high.*

- **`disk_reads` per operation is high.** The pool misses. Split by hit ratio. A low hit ratio with plenty of operations means the working set does not fit in the pool (grow it, shrink the working set with a narrower row or a better index, or accept it). A high hit ratio with high reads per operation means each operation touches many pages even when they are cached: a scan, a join without an index. `EXPLAIN` shows the plan behind it.
- **`flushes` per operation is close to 1 for writing operations.** Each commit waits for the log to reach the disk. Batch statements into one transaction (chapter 24), or let commits share a flush with group commit (chapter 20), or, for an experiment, turn the flush off to see how much of the latency it is. `--fsync off` changes durability, so it is a measurement tool, not a tuning choice.
- **`temp_pages_written` is above 0.** A sort, a hash aggregate or a join spilled (chapter 16 and 17). Give work-mem more pages, add an index that makes the sort unnecessary, or add a `LIMIT` that lets a top-N sort run in memory.
- **`lock_waits` is above 0.** Operations wait for each other (chapter 25). The harness's benchmark drives one session, so `lock_waits` stays 0 in its runs; this branch matters once several sessions run (Going further). Shorten the transactions, touch rows in a consistent order, or try `--concurrency mvcc`, where readers do not wait.
- **No counter is high, and the operation is still slow.** The time is spent in your own code: the parser, the planner, row encoding and decoding, a copy in a hot loop, a lock that is held too long inside the process, or the language runtime's memory management. No database counter sees this, and the next tool is a profiler (section 9).

The chart gives a suspect, not a verdict. The test of a suspicion is to change the one setting it points at and see whether the numbers move as predicted.

### 7. The knobs, and what each one trades

Every knob moves a cost from one place to another. The table gives the direction and the counter that shows it; the sections after it say why.

| Knob (direction) | What it buys | What it costs | Counter that shows it |
|---|---|---|---|
| `--pool-size` (larger) | hit ratio; fewer reads; fewer write-backs of hot dirty pages | memory; slower start of a cold cache; longer checkpoint | `disk_reads`, `pool_misses`, `evictions` |
| `--page-size` (larger) | fanout (lower trees), fewer I/Os for scans; fewer pages to track | bytes moved per point access; write amplification; fewer frames for the same memory; bigger full-page images in the log | `disk_reads` and `disk_writes` per operation |
| `--eviction clock` or `lru` (choice of policy) | clock: cheaper bookkeeping, slightly less vulnerable to a one-pass scan; lru: exact recency | neither is scan-resistant (chapter 6), and neither is best for every pattern | `evictions`, hit ratio under a mixed scan and lookup workload |
| `--work-mem` (larger) | sorts and aggregates stay in memory; hash joins fit | memory per concurrent statement | `temp_pages_written` |
| `--group-commit-us` (larger window) | commits per second at the same `fsync` cost | latency of each commit by up to the window | `flushes` per commit; `p50` of writes |
| `--fsync on` (instead of off) | durability of every acknowledged commit | commit latency and writer throughput | throughput and `p50` of writers (`flushes` counts the same either way) |
| `--checkpoint-bytes` (larger) | less checkpoint write traffic, fewer full-page images, fewer `p99` spikes | longer recovery after a crash, more retained log | `disk_writes`, `p99` (a checkpoint is a spike) |
| `--concurrency mvcc` (instead of locking) | readers never wait (visible only with several sessions) | version bloat, vacuum work, a larger row | `lock_waits`, `dead_versions`, page count |

**Pool size** is the knob that matters most, and Figure 28.5 shows its typical shape. With a pool far smaller than the working set, almost every access misses and every miss throws out a page needed soon. As the pool grows, reads per operation fall steeply, then bend at a **knee**, where the pool holds the hot part of the data, and beyond it more frames buy nothing. Find the knee with two or three measurements, then stop. Memory past the knee is memory the rest of the system could use, including the OS page cache and the other processes on the machine.

![Reads per operation against pool size on a doubling scale, falling to a knee and then flat](figures/ch28-pool-sweep.svg)

*Figure 28.5. Sweeping the pool size. The knee is where the working set fits; the flat part after it is wasted memory.*

**Page size** trades the fanout of chapter 8 against the cost of moving a page. A large page gives a shallower B+tree and reads more rows per I/O, which suits scans. For a point lookup it reads and caches 8 KiB to use 100 bytes, and for an update it writes the whole page back and puts more bytes in a full-page image. With a fixed amount of memory for the pool, larger pages mean fewer frames, so fewer *distinct* pages are cached, which hurts a skewed workload whose hot rows are scattered. Small pages do the opposite. There is no best page size; the right one depends on whether the workload is dominated by scans or by scattered point accesses, and the default of 4 KiB matches the OS page and the common device block size. SQLite uses it too; PostgreSQL uses 8 KiB and InnoDB 16 KiB, the same compromise struck a little further toward scans.

**Eviction policy** matters when the access pattern has two components with different reuse: hot pages that are touched again and again, and a scan that touches many pages once. LRU lets the scan wash the hot pages out of the pool; a Clock approximation with a reference bit does somewhat better, and the scan-resistant policies of chapter 6 better still. On a skewed point workload alone the two policies behave almost identically, and a benchmark that reports a difference between them there is reporting noise. Use a mix that has both (run a report query beside the key-value workload) to see the effect.

**Work-mem** is a per-statement budget. The formula of chapter 16 shows the cliff: while the data fits, a sort writes no temp page; once it does not, the sort writes everything at least once. The cost curve is a step, not a slope, so the useful experiment is to find the input size where the step is and decide whether the statement is worth the memory.

**Group commit and fsync** are the knobs of a writer. A transaction that must be durable pays one flush, and a flush costs the same whether it carries one commit or fifty. A client that sends one commit at a time cannot benefit from group commit, because there is never a second commit to share with; the benefit appears when several commands are in flight, which is why the harness has a pipelining option. The window is a deliberate delay: you are trading up to `--group-commit-us` of latency for throughput.

**Checkpoint interval** has no effect on a read-only workload and a visible effect on a writing one. A short interval keeps the log small and recovery fast, at the price of writing dirty pages more often (and of a full-page image after each checkpoint, chapter 21). The cost shows as periodic latency spikes, so look at `p99` and `max`, not the mean.

**Indexes** are a tuning knob too, and the biggest one. The change from a scan to an index lookup, or from a sort to an ordered index scan, moves reads per operation by orders of magnitude, far more than any flag. Chapter 18 already made that point; the benchmark is how you find which statement needs it. The cost is chapter 10's write amplification, which a write-heavy workload makes visible.

### 8. Tuning is an experiment

![A cycle of six steps: observe, hypothesize, change one thing, rerun with the same seed, compare, keep or revert](figures/ch28-tuning-loop.svg)

*Figure 28.6. The tuning loop. Each pass changes one thing and compares like with like.*

The loop in Figure 28.6 is dull on purpose.

1. **Observe.** Run the baseline and read the whole report, not just the throughput column.
2. **Hypothesize.** Name a counter and a cause: "`ycsb-a` is limited by log flushes (about one per update) so group commit with 16 pipelined clients should cut flushes per operation by an order of magnitude and raise throughput."
3. **Change one thing.** One flag or one code path. If you change two, you cannot say which one helped, and the interaction may hide both.
4. **Rerun, same seed.** The same seed gives the same operations in the same order, so the difference between two runs is the difference between two configurations, and not between two samples.
5. **Compare.** Use ratios of the same measurements, not differences of different ones. State the noise: run twice and see how much identical runs differ. The I/O counters are exact; the times are not.
6. **Keep or revert.** Keep the change if the numbers moved as predicted and nothing else got worse. Then run the full regression. A tuning change that breaks correctness is not a tuning change.

Three habits prevent most mistakes. *Predict before you measure*: a result you did not predict is one you do not understand yet. *Beware of the benchmark you tune on*: a setting that wins with 2,048 frames may lose on a machine with a tenth of the memory, so report the conditions with the setting. *Record trade-offs*: "the larger page size made scans 30 percent faster and updates 20 percent slower" is a complete result.

### 9. Profiling your own implementation

Counters measure what the database *does*; they cannot measure what your program *wastes*. When the I/O per operation is small and the time per operation is large, the cost is in your code. The tool is a **profiler**: a program that samples where your process is executing and tells you which functions take the time. Every mainstream language has one, and the workflow is the same in all of them.

1. Run a workload long enough to sample (a few seconds of `ycsb-b` is enough) under the profiler.
2. Look at the functions with the most **self time** (time in the function itself) and the most **cumulative time** (including what it calls). A flame graph draws both at once.
3. Look for the usual suspects in a database.
   - **Parsing and planning on every statement.** A key-value operation should spend most of its time on the page, not on tokenizing. Chapter 13 explained why parsing is rarely the bottleneck in a large system; in a small, fast one that does no I/O it may be the largest cost. A cache of plans keyed by statement text, even without prepared statements, removes it.
   - **Encoding and decoding rows.** Decoding every column of a row to read one (chapter 2) shows up as time in the decoder.
   - **Copying pages.** Copying a 4 KiB page to a new buffer on every access, or converting a page to an object tree and back, turns a pool hit into an allocation: at three page accesses per operation and 3,000 operations a second, that is about 35 MiB copied and allocated every second, nearly all of it garbage at once. Converting each page to an object tree costs far more.
   - **Allocation and garbage collection.** Many short-lived objects per row make the language runtime's memory management a visible fraction of the time, and show up as the occasional large value of `max`.
   - **Needless I/O calls.** A system call per page when the pool misses is expected; a system call per *access* is not. Check that a pool hit makes no system call at all.
   - **Output.** Formatting rows into text and writing to a pipe a line at a time; buffer the output of one response and flush it once (the protocol only needs a flush after each response).
4. Fix the largest cost, measure again, and profile again. After the largest cost is gone the next one is the largest.

## Performance

This chapter's performance section is about the cost of the benchmark itself and about predicting what a run will report, since a number you cannot predict is one you cannot trust.

### 1. What to expect from the counters

For the key-value workloads, the formulas of earlier chapters combine into a few predictions. Let `P` be the pages of the data file (the answer of `.page count`), `h` the height of the primary key's B+tree, `F` the frames of the pool, and `n` the measured operations.

- **A pool larger than the file reads each page at most once.** With `F > P`, and the process started cold, `disk_reads` over the whole run (warm-up and measured window together) is at most `P`, and nothing is ever evicted. After a long enough warm-up reads are close to 0 in the measured window. The harness checks the measured-window form of this bound: `disk_reads <= P` and `evictions = 0`. When the pool is large enough, the only costs are CPU and the log.
- **A point read through the primary key** costs at most `h + 1` page reads when the cache is cold (chapter 10's bound). With the upper index levels always resident, a warm read costs about 1 (the leaf) plus 1 (the heap page) times the miss ratio of those pages.
- **Hit ratio under a skewed workload** is the share of accesses that land on pages in the pool, and the skew of keys does not carry over to pages. A page's share is the sum of the shares of the keys on it, and because the harness scatters hot keys over the key space (section 4), the hottest 10 percent of keys (about 74 percent of accesses) sit on most of the pages. The page distribution is therefore much flatter than the key distribution, and a pool holding a tenth of the heap pages catches less than 74 percent of the row accesses; the upper index levels, which every lookup touches and which stay resident, add to the ratio. Measure it rather than infer it: in P.5, `pool-small` (32 frames for a table of a few hundred pages) hits 78 percent.
- **Write-back.** An update dirties a page, and the page is written back when it is evicted or at a checkpoint. A page updated `u` times while it is resident costs one write, not `u`. So `disk_writes` per update is rarely more than 1 (a split or a checkpoint adds a few) and usually far less on a skewed workload, where the same hot pages are dirtied again and again. This is the buffer pool's gift to write-heavy workloads.
- **Log flushes.** With one-at-a-time autocommit statements and `--fsync on`, each writing statement flushes at least once: `flushes >= updates`. Read-only operations flush nothing and, on data that was flushed before the start, write no page: `flushes = 0` and `disk_writes = 0` in `ycsb-c`. In `oltp` each writing transaction flushes at `COMMIT`: `flushes >= new-orders + payments`. The flush counter counts log flushes whether or not `--fsync` is on (chapter 20), so these bounds hold under the harness's default `--fsync off` too.

### 2. Commit-bound throughput and group commit

If one `fsync` takes `f` seconds and every transaction must have its own, a single writer cannot exceed `1 / f` commits per second, whatever else is fast. On an SSD where `f` is 100 microseconds that is 10,000 per second; on a disk where `f` is 8 ms it is 125. With group commit and `c` commits in flight in each window, one flush covers `c` of them, so the bound becomes `c / f`, and the latency of each is at most the window plus `f`.

A pipelined run shows the effect without needing real concurrency. The two configurations `fsync-on` and `group-commit` differ only in `--group-commit-us 2000`, so the comparison changes one thing. A sample from one implementation (`--bench ycsb-a --bench-pipeline 16 --bench-ops 480 --bench-warmup 200 --seed 1`; numbers from a laptop, not a target):

```
config         ops/s   p50 ms ...  reads/op writes/op  hit%  flush/op
fsync-on      3609.3    4.389 ...      0.09      0.00  98.4     0.477
group-commit  3664.4    4.355 ...      0.09      0.00  98.4     0.062
```

Flushes per operation fall from 0.477 (one for each update, about half the operations) to 0.062, exactly one per pipelined batch of 16. That is a detail of this implementation: once the window has expired it still executes the commands already waiting in its input before it flushes, so a whole batch shares one flush. An implementation that flushes as soon as the window expires (chapter 20, P.10) flushes two or three times per batch, because a batch takes about 4.4 ms, twice the window, and the count falls by less (still by more than half). Throughput barely changes, because on this machine an `fsync` costs little next to the implementation's own work per statement; where `fsync` is slow, the same drop in flushes is a drop in latency. The counter shows that group commit worked; the time shows whether it mattered on this machine.

### 3. Page size and pool memory

A pool of `F` frames of `S` bytes holds `F * S` bytes, so two configurations that differ only in page size also differ in how *many* pages they can keep. Compare at equal memory: `--page-size 4096 --pool-size 256` is 1 MiB, the same as `--page-size 8192 --pool-size 128`. The 8 KiB version has half as many frames, which helps scans and hurts scattered point reads. When a report says one page size wins, check that the comparison held memory fixed; if it did not, you measured pool size, not page size.

The size of the data file changes too, in the other direction: the same rows need about half as many 8 KiB pages as 4 KiB ones, and a B+tree over them is a level shallower once the table is large enough that the fanout matters (chapter 8: `height <= ceil(log_{f/2}(N)) + 1`, with `f` growing with the page).

### 4. Sorting and work-mem

For the report workload, the sort query's `temp_pages_written` is 0 while the input fits in `--work-mem` pages and positive once it does not. The input here is the 3,000 rows of the range, around a few dozen pages; chapter 16's bound `2N * (1 + ceil(log_{B-1}(N/B)))` applies where it spills. This makes work-mem a step function: you choose between a size that fits and a size that does not, and measuring in between teaches nothing.

### 5. The cost of the benchmark

A benchmark is also a program, and it adds its own cost to every number it reports.

- **Round trips.** Each operation is one write and one read on a pipe, and each statement of a transaction is another. In the `oltp` workload a new-order transaction has six commands, so six round trips. This cost is the same for every configuration, so ratios between configurations are meaningful and absolute times are not comparable with another system's.
- **The harness is a Python program.** It parses each response and records a timestamp, which takes tens of microseconds. A database that answers in 20 microseconds will be reported as slower than it is. Take absolute times as upper bounds and trust the ratios and the counters.
- **The OS cache.** The data file you just copied is in the OS page cache, so a `disk_read` is often not a physical read. The counters measure requests; whether the device was touched depends on the machine. This is why the book bounds counters, not milliseconds.

### 6. What real systems do

- **PostgreSQL** ships `pgbench`, a TPC-B-like transaction mix with scripts you can modify, and reports transactions per second and latency average; `--log` writes per-transaction times from which percentiles can be computed. `EXPLAIN (ANALYZE, BUFFERS)` reports the pages hit and read per plan node, the per-statement counterpart of `.stats`. The extension `pg_stat_statements` aggregates time and I/O per statement text over a whole workload, which is the profile of a database rather than of a program.
- **InnoDB** (MySQL) exposes the buffer pool hit ratio, pages read and written, and a setting, `innodb_flush_log_at_trx_commit`, whose values choose between an fsync at every commit (1), a write at every commit with an fsync about once a second (2), and both about once a second (0), the same durability-for-latency trade as `--fsync`. A common first tuning step on a MySQL server is to size `innodb_buffer_pool_size` to hold the working set, the knee of Figure 28.5.
- **SQLite** has `PRAGMA cache_size`, `PRAGMA page_size` and `PRAGMA synchronous`, the same three knobs. The same rule applies: measure with your own workload, and change one pragma at a time.
- **Benchmark suites**: YCSB for key-value stores, TPC-C and TPC-E for transactions, TPC-H for analytic queries, `sysbench` for quick OLTP measurements. The official ones have rules for generating data, run length and reporting, because the numbers compare products. The usual cheats are a data set that fits in memory, a warm-up of the wrong length, and a mean that hides the tail.

## Project

This section is normative. The harness checks exactly what is written here. Because the chapter adds no engine feature, most of what is specified is the behavior of the harness's benchmark mode, which you can read and rerun, and what the database must keep doing for it to work.

### P.1 What to build

1. **Nothing in the engine is new.** The benchmark drives your database with SQL and `.stats` and relies on behavior chapters 1 to 27 already specified. It requires that every workload of P.2 run to the end, with no error answer, under every configuration of P.3, and leave the data it would have left on any correct database (P.4, step 8).
2. **Experiments and a tuning change.** Run the benchmark on your database and make at least one change (a flag default, a code path, an index in your schema) justified by data (P.9). This part is yours and is not tested.

New harness option: `--bench [WORKLOAD,...]` with the options of P.7. No new flag or meta-command of the database. No new `.stats` key. Chapter 28 uses these existing keys: `disk_reads`, `disk_writes`, `pool_hits`, `pool_misses`, `evictions`, `dirty_writes`, `temp_pages_written`, `flushes`, `lock_waits` and `deadlocks`. A key that your database does not print is reported as `-`, and the benchmark goes on.

### P.2 Workloads

Names: `ycsb-a`, `ycsb-b`, `ycsb-c`, `ycsb-e`, `oltp`, `report`. `--bench` without a name or with `all` runs all six in this order. A comma-separated list runs those. An unknown name is a usage error (P.6).

**Key-value workloads** (`ycsb-a`, `ycsb-b`, `ycsb-c`, `ycsb-e`). One table, created and loaded before the run:

```
CREATE TABLE usertable (ycsb_key INTEGER PRIMARY KEY, field0 TEXT, field1 TEXT, counter INTEGER)
```

The load is `R` rows, `ycsb_key` 0 to `R - 1`, `field0` and `field1` 40-character text values derived from the key, and `counter` 0, inserted with multi-row `INSERT` statements of 500 rows. An operation is one statement:

| Kind | Statement (with `K` a key, `V` a 40-character text, `L` a number from 1 to 20) |
|---|---|
| read | `SELECT ycsb_key, field0, field1, counter FROM usertable WHERE ycsb_key = K` |
| update | `UPDATE usertable SET field0 = 'V', counter = counter + 1 WHERE ycsb_key = K` |
| scan | `SELECT ycsb_key, counter FROM usertable WHERE ycsb_key >= K ORDER BY ycsb_key LIMIT L` |
| insert | `INSERT INTO usertable VALUES (K, '...', '...', 0)` with `K` the next key beyond the table (`R`, `R + 1`, ...) |

Each is its own transaction (autocommit). The mixes are in section 4. The update replaces `field0` by a text of the same length, so the row width, and with it the page count, stays constant.

**`oltp`.** Tables and indexes:

```
CREATE TABLE district (d_id INTEGER PRIMARY KEY, next_o_id INTEGER NOT NULL, ytd INTEGER NOT NULL)
CREATE TABLE customer (c_id INTEGER PRIMARY KEY, c_d_id INTEGER NOT NULL, name TEXT, balance INTEGER NOT NULL)
CREATE TABLE orders (o_id INTEGER PRIMARY KEY, o_d_id INTEGER NOT NULL, o_c_id INTEGER NOT NULL, lines INTEGER NOT NULL)
CREATE INDEX orders_by_customer ON orders (o_c_id)
CREATE TABLE order_line (ol_id INTEGER PRIMARY KEY, ol_o_id INTEGER NOT NULL, item INTEGER NOT NULL, qty INTEGER NOT NULL, amount INTEGER NOT NULL)
CREATE INDEX order_line_by_order ON order_line (ol_o_id)
CREATE TABLE history (h_id INTEGER PRIMARY KEY, h_c_id INTEGER NOT NULL, amount INTEGER NOT NULL)
```

The load has ten districts, `R` customers with balance 1000, `R` orders (one per customer) and three order lines per order. Three kinds of transaction, each as `BEGIN`, its statements, `COMMIT`:

- *new-order* (45%): `SELECT next_o_id FROM district WHERE d_id = D`; `UPDATE district SET next_o_id = next_o_id + 1 WHERE d_id = D`; `INSERT INTO orders VALUES (...)`; one `INSERT INTO order_line VALUES (...), ...` of 3 to 8 lines.
- *payment* (43%): `UPDATE customer SET balance = balance - A WHERE c_id = C`; `UPDATE district SET ytd = ytd + A WHERE d_id = D`; `INSERT INTO history VALUES (H, C, A)`.
- *order-status* (12%, read-only): `SELECT balance FROM customer WHERE c_id = C`; `SELECT o.o_id, l.item, l.qty FROM orders o JOIN order_line l ON l.ol_o_id = o.o_id WHERE o.o_c_id = C`.

The customer `C` follows the key distribution. One operation is one whole transaction.

**`report`.** Tables:

```
CREATE TABLE dim (dim_id INTEGER PRIMARY KEY, region INTEGER NOT NULL, label TEXT)
CREATE TABLE facts (id INTEGER PRIMARY KEY, dim_id INTEGER NOT NULL, amount INTEGER NOT NULL, note TEXT)
```

`dim` has 100 rows (`region = dim_id mod 8`) and `facts` has `R` rows. The three queries, run in turn:

```
SELECT d.region, COUNT(*), SUM(f.amount) FROM facts f JOIN dim d ON f.dim_id = d.dim_id GROUP BY d.region ORDER BY d.region
SELECT dim_id, AVG(amount) FROM facts GROUP BY dim_id ORDER BY dim_id LIMIT 10
SELECT id, amount FROM facts WHERE id < 3000 ORDER BY amount, id
```

**Sizes.** `R` is the `--bench-rows` value, or per workload by default: 5,000 for the key-value workloads, 2,000 for `oltp` and 20,000 for `report`. Operations measured (`--bench-ops`) default to 1,000 (`ycsb-a`, `-b`, `-c`), 200 (`ycsb-e`), 300 (`oltp`) and 12 (`report`). Warm-up operations (`--bench-warmup`) default to 200, 40, 60 and 2 respectively. Keys follow `--bench-dist` (P.7): `zipf` (default) or `uniform`, as in section 4.

**Determinism.** The operations are a function of the workload, the sizes, the distribution and `--seed`. Two runs with the same options issue exactly the same statements in the same order.

### P.3 Configurations

A **configuration** is a name and extra launch flags, appended after `--data-dir` (and after the harness's own `--fsync off`, unless the configuration names `--fsync`). The built-in ones:

| Name | Flags |
|---|---|
| `baseline` | none |
| `pool-small` | `--pool-size 32` |
| `pool-large` | `--pool-size 2048` |
| `clock` | `--eviction clock` |
| `lru` | `--eviction lru` |
| `page-small` | `--page-size 2048` |
| `page-large` | `--page-size 8192` |
| `work-mem-small` | `--work-mem 8` |
| `work-mem-large` | `--work-mem 256` |
| `fsync-on` | `--fsync on` |
| `group-commit` | `--fsync on --group-commit-us 2000` |
| `mvcc` | `--concurrency mvcc` |

With no `--bench-config`, the run uses `baseline`, `pool-small`, `pool-large`, `lru` and `page-large`. The `mvcc` configuration runs the one-session benchmark, so it shows the cost of versions, not the benefit of readers that never wait. No built-in configuration varies `--checkpoint-bytes`; to see its effect, run `ycsb-a` with `--bench-config "ckpt=--checkpoint-bytes 262144"`, since under the default no automatic checkpoint happens in a short run. A configuration can also be written `NAME=FLAGS` (for example `--bench-config "mine=--pool-size 64 --eviction lru"`): the text after `=` is split at spaces. Names must be distinct. This is how you measure your own tuning change.

### P.4 Measurement protocol

For each workload, then for each configuration, in the order given:

1. Build the data for `(workload, R, page size, concurrency mode)` once, with the flags `--page-size` and `--concurrency` of the configuration and no others (besides the harness's `--fsync off`). Flush it and stop the database gracefully. (The key-value workloads share one data set.)
2. Copy that data directory, start the database on the copy with the configuration's flags, and wait for `.ping`.
3. Generate the `warm-up + measured` operations from the seed.
4. Run the warm-up operations. Timings are discarded.
5. Send `.stats reset`.
6. Run the measured operations, one at a time (or, for the key-value workloads with `--bench-pipeline N`, `N` at a time), taking `t_start` before the request is written and `t_end` after the status line of the operation's last statement is read, with a monotonic clock. A transaction's latency is the time from `BEGIN` through `COMMIT`. In a pipelined batch every operation of the batch gets the time of the whole batch.
7. Send `.stats` once, and `.page count`.
8. Unless `--no-verify`: check the data. A key-value run must end with exactly the rows a model that applied every operation holds; an `oltp` run with the counts and sums the transactions imply (orders, lines, history rows, the sum of `next_o_id`, of `ytd`, of balances); a `report` run with its row count and the sum of its amounts.
9. Stop the database. An exit code other than 0 after stdin is closed makes the run incomplete.

A statement that answers an error counts one **error** for its operation. Inside a transaction the harness then sends `ROLLBACK` and goes on with the next operation. A run with errors is *incomplete* (P.6), and so is a run in which the database stops answering, a command times out, or verification differs. The harness uses the larger of `--timeout` and 30 seconds for the commands of a run, and 300 seconds for each statement of the load and of the verification, since these legitimately take longer than a protocol command.

### P.5 The report

For each workload the harness prints a header with the options, then one line per configuration:

```
== ycsb-b: 95% point reads, 5% point updates ==
   rows=5000 ops=1000 warmup=200 dist=zipf pipeline=1 seed=1
config                ops/s   p50 ms   p95 ms   p99 ms    max ms |  reads/op writes/op   hit% flush/op errors
baseline             3001.5    0.324    0.390    0.464     0.571 |      0.04      0.00   99.4    0.058      0
pool-small           2673.6    0.344    0.492    0.536     0.769 |      1.31      0.06   78.0    0.058      0
lru                  3068.7    0.321    0.353    0.386     0.438 |      0.04      0.00   99.4    0.058      0
best throughput: lru (1.02x baseline); fewest reads per op: baseline
```

The definitions:

| Column | Meaning |
|---|---|
| `ops/s` | measured operations divided by the seconds of the whole measured window |
| `p50`, `p95`, `p99`, `max` | nearest-rank percentiles and the largest latency, in milliseconds (section 5) |
| `reads/op`, `writes/op` | `disk_reads` and `disk_writes` after the reset, divided by the measured operations |
| `hit%` | `100 * pool_hits / (pool_hits + pool_misses)` after the reset |
| `flush/op` | `flushes` after the reset, divided by the measured operations |
| `errors` | operations that answered an error |

The header's second line repeats the options (`dist=` names the key distribution). A counter your database does not print appears as `-`. A run that could not complete prints `FAILED` and the reason in place of numbers. A run that completed but with errors or wrong data prints its numbers followed by `<- ERRORS` or `<- WRONG` and the reason. With at least two completed configurations a workload ends with the `best throughput` line, which names the fastest completed configuration and its ratio to the first completed one, and the completed configuration with the fewest reads per operation. The line is a convenience, not a judgement.

After the last workload the harness prints `bench: <runs> runs, <incomplete> incomplete (seed <seed>)`. With `--bench-json FILE` it also writes `{"seed": S, "runs": [...]}`, one object per run with the keys `workload`, `config`, `flags`, `rows`, `ops`, `warmup`, `dist`, `seed`, `pipeline`, `status` (`ok`, `errors`, `wrong` or `failed`), `message`, `seconds`, `throughput`, `p50`, `p95`, `p99`, `max`, `mean`, `errors`, `counters` (the keys of P.1 with their raw values after the reset), `per_op`, `kinds` (the number of operations of each kind in the window) and `pages` (the answer of `.page count`).

### P.6 Exit codes and what a benchmark may not do

- **A benchmark never fails on performance.** A slow run, a run with high latency, or one that is slower than the baseline is reported, not refused.
- Exit code **0**: every run completed. Exit code **1**: the regression of P.8 failed, and no benchmark was run. Exit code **2**: a usage error (unknown workload or configuration, duplicate configuration names, a count below its minimum), or the benchmark ran and at least one run was incomplete.
- A usage error is reported before any database is started.
- A run that fails does not stop the others.

### P.7 Options

| Option | Meaning |
|---|---|
| `--bench [WORKLOAD[,WORKLOAD...]]` | run benchmark mode (`all` if no name is given) |
| `--bench-config NAME` or `NAME=FLAGS` | add a configuration (repeatable); replaces the default set |
| `--bench-rows N` | rows to load, at least 1 |
| `--bench-ops N` | measured operations, at least 1 |
| `--bench-warmup N` | warm-up operations, 0 or more |
| `--bench-dist zipf\|uniform` | key distribution, default `zipf` |
| `--bench-pipeline N` | key-value workloads only: send `N` autocommit operations at once, default 1 |
| `--bench-json FILE` | also write the results as JSON (P.5) |
| `--no-regression` | skip the regression of P.8 (for quick experiments) |
| `--no-verify` | skip step 8 of P.4 |
| `--seed N`, `--timeout S` | as for the tests |

### P.8 The regression comes first

Unless `--no-regression` is given, `--bench` first runs chapters 1 to 27, exactly as `--through 27` does, and stops at the end of the first chapter with a failing test. If any test failed, it prints `bench: the regression failed, so no benchmark was run (...)` and exits with code 1. Only a database that passes the regression is benchmarked: a fast database that is wrong measures nothing, and a tuning change that breaks an earlier chapter has to be found before its speed is celebrated. Run the regression after every tuning change, not just once.

### P.9 Your tuning change (not tested)

Make at least one change to your database or its defaults that the benchmark shows to be an improvement, and write down, in a file of your own, four things: the **hypothesis** (which counter, which cause), the **change**, the **evidence** (the report lines before and after, the seed, and the spread of two identical runs), and the **cost** (what became worse, in which workload). Candidates that are usually worth it: an index that turns a scan into a lookup for `ycsb-e` or the order-status join; a plan cache; a row decoder that decodes only the columns a query reads; a pool default that suits your hardware; buffering output; not copying a page on a pool hit; a cheaper `LIMIT` on an ordered index.

### P.10 Example session

```
$ python3 harness/run.py --cmd "./byodb" --bench ycsb-b,oltp --bench-config baseline \
      --bench-config "bigpool=--pool-size 2048" --bench-rows 1000 --bench-ops 100 --no-regression --seed 1
== ycsb-b: 95% point reads, 5% point updates ==
   rows=1000 ops=100 warmup=200 dist=zipf pipeline=1 seed=1
config                ops/s   p50 ms   p95 ms   p99 ms    max ms |  reads/op writes/op   hit% flush/op errors
baseline             2848.7    0.332    0.479    0.492     0.507 |      0.00      0.00  100.0    0.070      0
bigpool              2958.6    0.333    0.377    0.396     0.406 |      0.00      0.00  100.0    0.070      0
best throughput: bigpool (1.04x baseline); fewest reads per op: baseline

== oltp: TPC-C-lite: 45% new-order, 43% payment, 12% order-status, in transactions ==
   rows=1000 ops=100 warmup=60 dist=zipf pipeline=1 seed=1
config                ops/s   p50 ms   p95 ms   p99 ms    max ms |  reads/op writes/op   hit% flush/op errors
baseline              246.2    2.776   17.018   20.748    22.773 |      0.14      0.16   99.7    0.980      0
bigpool               237.1    2.785   17.439   20.222    27.386 |      0.14      0.16   99.7    0.980      0
best throughput: baseline (1.00x baseline); fewest reads per op: baseline

bench: 4 runs, 0 incomplete (seed 1)
```

(The numbers are from one run of a Python implementation on a laptop; yours will differ.) Reading the `oltp` rows: `p50` is 2.8 ms and `p95` 17 ms, the two humps of Figure 28.3. Candidates for the slow ones are the transactions that wait for the log at `COMMIT` and the order-status join; the next step is to test each with `EXPLAIN` and `.stats`, not to assume. In this run 90 of the 100 transactions write (45 new-orders and 45 payments, as the JSON's `kinds` field shows; the long-run mix is 88 percent), and each flushes once at `COMMIT`, while order-status logs nothing and does not flush. That is 0.90 of the 0.980; the rest are the extra flushes of page allocations (chapter 24's `1 + A + W`). The data fits in the pool here, so the larger pool changes no counter, and the 4 percent "win" of `bigpool` on `ycsb-b` is noise: run the same configuration twice and see.

## Validation

```
python3 harness/run.py --cmd "<your launch command>" --chapter 28
python3 harness/run.py --cmd "<your launch command>" --through 28
python3 harness/run.py --cmd "<your launch command>" --bench
```

`--chapter 28` tests the workloads, the measurements and the benchmark command with small sizes (a few hundred rows and operations) so that it takes seconds. `--through 28` runs all chapters. `--bench` is the real thing: it runs the regression and then reports. Its validation is that it completes and reports: it fails only for the reasons in P.6.

**Scripted scenarios** (`.dbt`; deterministic):

- `ycsb_schema`, `oltp_schema` and `report_schema`: the SQL of P.2, one statement of each kind, with exact answers on a handful of rows, so a missing feature (a `JOIN` with aliases, `LIMIT` after `ORDER BY`, `UPDATE` with an expression) shows up as one failing line instead of a failing benchmark.

**Python tests:**

- `test_workloads`: every workload runs with no error answer and ends with the data of its model; the numbers of a run follow from each other (percentiles ascend, `ops/s` times the seconds is the operation count, per-operation values are counters divided by the operations, the hit ratio is hits over requests); the nearest-rank percentile on known lists; a seed repeats a run and another seed changes it, and the same operations leave the same data twice; the key distributions (zipfian keys concentrated and scattered, uniform keys not); every named configuration starts and completes a workload, including `mvcc` for `oltp` and a small `--work-mem` for `report`; a pipelined run is correct, and with group commit has fewer flushes than commits; one-at-a-time autocommit writes flush at least once each, a read-only workload flushes and writes nothing, every writing transaction flushes; a pool larger than the file reads at most each page once and evicts nothing, a 16-frame pool reads far more and evicts; a small work-mem makes the report's sort write temp pages while a large one writes none; the end-of-run check detects data that differs from the model; and the report prints `-` for a counter the database does not print, marks a run with wrong data, and prints the `best throughput` line only over completed runs.
- `test_cli`: the report command line with named and `NAME=FLAGS` configurations, its JSON file, its `best throughput` line and its summary line; the bare `--bench`, which runs all six workloads; usage errors that exit 2 before anything runs; a database that cannot start, which is reported as `FAILED` with exit code 2; and a failing regression, which prints the message of P.8, runs no benchmark and exits 1.

**Tips.** `--verbose` prints every command and answer of a failing test, `--seed` reproduces a random run and `--keep-data` keeps the data directory. If a workload test reports an error answer, the statement is in the transcript: the usual causes are a SQL feature your parser accepts in a simpler form (an alias on a joined table, `ORDER BY` of two columns), a statement that works alone and fails inside a transaction, and a flag that your program rejects instead of ignoring. If `hit%` is 100 and `reads/op` is 0 for every configuration, the data fits in your pool: raise `--bench-rows`, or measure `pool-small`. If the numbers of a repeated run differ in their I/O counters, something in your database is nondeterministic (the order of eviction among equal candidates, a hash table with a random seed), which will also make the crash tests of chapter 21 flaky. The time columns will differ, and that is expected.

## Going further

- **An open-loop client.** Send operations at a fixed rate and measure each one from the time it *should* have been sent, not from when it was. Compare the tail latency with the closed-loop numbers as the rate approaches the maximum throughput of your database, and see coordinated omission appear.
- **Several clients.** Run the `oltp` workload on `N` sessions at once (chapter 25's `.session` is a logical session, so the harness would interleave them) under both concurrency modes, and plot throughput against `N`. Where does locking collapse, and where does MVCC overtake it?
- **Mixed workloads.** Run a report query beside `ycsb-b` under `clock` and `lru`, and see chapter 6's sequential flooding in the point-read hit ratio.
- **A tuning search.** Sweep pool size, page size and work-mem together. Does each knob have the same best value whatever the others are?
- **Percentile accuracy.** Replace the sorted list with a histogram of logarithmic buckets (HDR histogram) and measure the error against the exact percentile. This is what a system that records millions of latencies a second does.
- **Replication under load.** Run `ycsb-a` on a primary with `--sync-commit` and a secondary, and read the lag of chapter 23 under write bursts; then send the reads of `ycsb-b` to the secondary.
- **A cost model check.** Compare chapter 19's `rows=` estimates and costs with the measured reads per operation of the report queries, and find the query where the estimate is furthest off.
- Reading: Cooper et al., *Benchmarking Cloud Serving Systems with YCSB* (2010); the TPC-C specification; Gil Tene's talks on latency measurement and coordinated omission; Brendan Gregg, *Systems Performance*, on the USE method and flame graphs; Hellerstein, Stonebraker and Hamilton, *Architecture of a Database System* (2007), on the interaction of components; the PostgreSQL manual pages for `pgbench` and `pg_stat_statements`.
