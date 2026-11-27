# Chapter 9. B+Trees II: Delete, Range Scans, Bulk Loading

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch09-architecture.svg)

*Figure 9.1. The ByoDB architecture. Part III stays in the access-methods layer: this chapter finishes the B+tree of chapter 8.*

Chapter 8 gave you a tree that grows: you can create it, insert keys, find them, and check its invariants. Three things are still missing, and each is the reason people choose a B+tree over a hash table or a sorted array.

- **It cannot shrink.** There is no way to remove a key, so a table that deletes rows keeps its index forever at its high-water mark.
- **It cannot be read in order.** Leaves are chained in key order since chapter 8, but nothing walks the chain yet. Without that, "all keys between 100 and 200" costs a lookup per key, or a scan of everything.
- **It is loaded slowly.** Putting a million sorted keys into a tree one insert at a time is correct, and wasteful.

This chapter adds `.btree delete`, `.btree range` and `.btree bulkload`. The tree is still free-standing: pairs of a key and a 64-bit integer, no tables yet. Chapter 10 attaches trees to tables, and then every one of the three operations here is used by `DELETE`, by `WHERE x BETWEEN ...`, and by `CREATE INDEX` on a table that already holds rows.

## Goals

By the end of this chapter you will be able to:

- delete a key from a B+tree and repair any node that becomes too empty, by **borrowing** from a sibling or **merging** with it;
- explain how a merge can cascade to the root, why the tree then loses a level, and why freed pages must go back to the allocator;
- answer a range query with one descent and a walk along the leaf chain, and compute its cost in page reads;
- build a tree bottom-up from sorted input at a chosen **fill factor**, and say why that costs far fewer writes than inserting;
- state the space guarantees of a tree that has seen deletes, and the trade-off that lazy deletion makes.

## Concepts

### 1. Deleting from a leaf

Deleting a key starts like a lookup: descend to the leaf, **remembering the path**. If the key is not there, nothing happens. If it is, remove the entry from the leaf and rewrite the leaf. Often that is all.

Separators in internal nodes are only *signposts*, not copies that must stay in step with the data. Chapter 8 invariant 2 says child `i` holds keys with `s[i-1] <= k < s[i]`; removing a key from a leaf can never break that, even if the removed key *is* a separator. A separator that no longer matches any leaf entry is harmless: it still divides the key space correctly. So a delete does **not** go back to fix separators.

The trouble is not correctness but **space**. Chapter 8 invariant 6 says every non-root node is reasonably full, and inserts keep it true by construction. Deletes erode it: a leaf can lose entries until it is nearly empty, and a tree that is full of nearly empty leaves is tall, slow, and a waste of disk. So after each delete we test the leaf, and if it has become too empty (we say it **underflows**) we repair it.

**What is "too empty"?** The textbook answer is "less than half full", and chapter 8 spoke of nodes being "about half full". This chapter uses a slightly weaker rule on purpose:

> A node **underflows** when the bytes it uses are fewer than **one third of the page**. Every non-root node must be at or above that line whenever a command has finished.

The reason is **hysteresis**. A split leaves two nodes about half full. If the line were at one half, a single delete from either half could push it under the line and merge the pair back into a full page, which the next insert splits again: a tree could thrash between the two states on every operation. With the line at one third, a freshly split node must lose a sixth of a page before it can merge, so splits and merges are far apart. The price is that a tree that has seen deletes is guaranteed only to be one-third full, against about one-half for a tree that has only seen inserts.

The root is exempt: it has no minimum, which is how an empty tree is legal.

### 2. Borrowing and merging

A node that underflows has a **sibling**: another child of the same parent, next to it. The parent of a non-root node always has at least two children, so a sibling always exists. Take the right neighbour when there is one, otherwise the left. Call the left node of the pair `a`, the right one `b`, and the separator between them in the parent `s`.

There are exactly two repairs, chosen by one question: **do the contents of both nodes fit in one page?** (Count the entries of `a` and of `b`, plus the pulled-down separator `s` and its length for internal nodes, plus one node header, not two.)

- **Merge** if they fit. Move everything into `a`, free `b`'s page, and remove `s` and the pointer to `b` from the parent. For leaves, `a.next` takes over `b.next`, so the leaf chain skips the freed page. For internal nodes, the separator `s` is *pulled down*: it becomes a separator between `a`'s last child and `b`'s first child, and the merged node holds `a`'s keys, then `s`, then `b`'s keys.
- **Borrow** (redistribute) if they do not fit. Pool the entries of both nodes, cut the pool in two so the halves have nearly equal bytes (the same cut as a split in chapter 8), and put the halves back in `a` and `b`. The parent's separator changes to match the new cut: for leaves, the first key of the new `b`; for internal nodes, the pooled key at the cut, which moves *up* and out of both children, as in an internal split.

![Three outcomes of a delete: plain, borrow, merge](figures/ch09-delete-cases.svg)

*Figure 9.2. Leaves of capacity 6 and a minimum of 2. Deleting 22 leaves its leaf healthy. Deleting 15 leaves one key; the right sibling is too full to merge with, so keys move across and the parent's separator changes. Deleting 75 leaves the last leaf with one key; it has no right sibling, so it pairs with its left one, the two fit in one page, and they merge while the parent loses a separator.*

Both repairs are chosen because they are the *smallest* change. Borrowing touches two leaves and one separator. Merging touches one leaf, frees one page and removes one separator.

Neither repair can leave a node under the line. A merge produces a node that contains the whole sibling, and the sibling was already at or above one third. A borrow happens only when the pooled entries do not fit in one page, so an even cut by bytes gives each half at least half of a page minus half an entry; since no entry exceeds a quarter page (chapter 8), that is more than three eighths of a page.

### 3. Cascades, and a root that disappears

A merge removes a separator and a child from the parent, and so the *parent* may now underflow. Treat it exactly like a leaf: find its sibling under the grandparent, merge or borrow, and so on upward. The repair walks up the remembered path and stops at the first node that is healthy after the change.

At the top there is one special case. When the root is an internal node whose last separator has just been removed, it has a single child and no keys. A root with one child is a useless level: every search passes through it and learns nothing. So the root is **freed and its only child becomes the new root**. The tree loses a level, and the registry of chapter 8 must record the new root page (the same step as when a root *splits* and the tree grows). A leaf root is the opposite limit: it may be empty, and then the tree is a single empty leaf of height 1, exactly as `.btree create` made it.

![A merge cascading to the root: the tree loses a level](figures/ch09-merge-cascade.svg)

*Figure 9.3. Deleting 15 leaves the leaf `[10]` under its minimum. It merges with its neighbour, then their parent merges with its own sibling (pulling the root separator 50 down), and the root, left with one child, is freed. Height 3 becomes height 2.*

The whole delete fits in one routine. Only the flow is important; the node surgery is the two repairs above.

```
delete(key):
    leaf, path = descend(key)              # path = list of (node, child index)
    if key not in leaf: return NOT_FOUND
    remove key from leaf
    node = leaf
    loop:
        if node.bytes > page:              # a longer separator made it grow
            split node as in chapter 8, using the rest of path
            (a root split creates a new root); return DELETED
        if path is empty:                  # node is the root
            if node is internal and has no keys:
                root = node.child[0]; free(node.page); record new root
            else: write(node)
            return DELETED
        if node.bytes >= page/3:           # healthy: not under the line
            write(node); return DELETED
        parent, i = pop(path)
        a, b, s = the pair (node and a sibling) and their separator
        if entries(a) + entries(b) (+ s, for internal nodes) + one header
                fits in a page: merge b into a; free(b.page)
                                               remove s and b's pointer from parent
        else: redistribute a and b evenly; set s in parent to the new cut
        node = parent                      # the parent changed: test it too
```

Notice the first test, `node.bytes > page`: a node can be overfull after a repair, and the next section says why.

### 4. Variable-length keys make borrowing awkward

With fixed-size keys every operation above is arithmetic on counts. With TEXT keys two details matter.

**Cuts are by bytes.** A leaf of ten 100-byte keys and a leaf of two 5-byte keys are not "balanced" by count. Pool the entries and cut where the byte totals are closest, as in chapter 8. The "fits in one page" test is also in bytes.

**A new separator can be longer than the old one.** When leaves are redistributed, the new separator is the first key of the new right leaf. It may be longer than the separator it replaces, so the parent can *grow*, and may no longer fit in its page. This is the one case where a delete can **split** a node. Handle it with the code you already have: after changing a separator, if the parent is overfull, split it exactly as chapter 8 does (an internal split, with its path of ancestors), and stop. The same can happen one level up, and the loop above handles it by testing every node it reaches against the page size (the split branch, which also covers a root that grew) before it tests the lower bound. Key size limits from chapter 8 (no key over a quarter page) keep this safe: a split always has enough entries to make two valid halves.

Production systems avoid the problem with **suffix truncation** (separators only as long as needed to tell two leaves apart), which makes a separator at most as long as the keys it separates.

### 5. Lazy deletion, and what real systems do

Everything above is **eager** rebalancing. The cheaper alternative is **lazy deletion**: remove the entry from the leaf and do nothing else, unless the leaf becomes *completely empty*, in which case unlink and free it. Trees stay correct and every delete costs one descent and one write. What suffers is space: a leaf holding a single key still costs a page and a read, and a table whose keys are deleted by age (the oldest 90% of a time-ordered index) keeps most of its index pages half empty or worse until something rebuilds it.

Real systems sit at different points on that spectrum, and the reasons are instructive.

- **PostgreSQL** deletes lazily: a `DELETE` leaves the index entry in place and only marks the heap row (chapter 26 will show why, since other transactions may still see the row); later index scans and vacuum mark and remove dead entries, and pages are recycled only when completely empty. It does not merge half-empty pages; the usual repair is `REINDEX`.
- **InnoDB** merges: when a page falls below a configurable threshold (`MERGE_THRESHOLD`, 50% by default) it tries to merge with a neighbour.
- **SQLite** frees emptied pages and balances neighbouring pages on delete, redistributing across up to three siblings.

Eager rebalancing buys bounded space and costs extra writes and, in a concurrent engine, more locking (a delete now touches siblings). Lazy deletion buys speed and simplicity and costs space. This book chooses eager, because it gives the harness something exact to check (the space bound of Performance 2), and because it is the natural way to learn how the node surgery works. Going further suggests measuring the other choice.

### 6. Freed pages go back to the allocator

When a merge or a root collapse leaves a page unreferenced, give it back with the `free` of chapter 3, through the buffer pool. The pool must drop that page's frame without writing it (a freed page has nothing worth saving). The effect shows up in the page count: a database where a million keys were deleted and then a million inserted again must not be twice as large. The harness measures exactly that.

Two details. First, any cache of parsed nodes you keep next to the pool (chapter 8, section 8) must forget a freed page, or a later allocation of the same page ID could see stale contents. Second, a page freed in the middle of a delete is never visited again by that delete; but be careful in your own code not to write it back after freeing it.

### 7. Range scans

An **ordered scan** is the capability a hash table lacks. `.btree range <name> <lo> <hi>` returns every entry whose key is at least `lo` and at most `hi`, in key order. Either bound can be `*`, meaning open. Bounds are **inclusive**, and need not be keys in the tree.

The algorithm uses both halves of the structure: the internal nodes to find the start, and the leaf chain to move on.

1. Descend to the leaf where `lo` would be, exactly as a lookup would. With `lo = *`, take child 0 at every level, which ends at the leftmost leaf. This costs `height` reads, and it is the *only* descent: the internal nodes are never read again.
2. In that leaf, skip the entries below `lo` (binary search) and emit the entries until the leaf ends or a key above `hi` appears.
3. If the leaf ended and its last key is still below `hi`, follow the **next-leaf pointer** and repeat step 2 on that leaf. Otherwise stop.

![A range scan reads a path to the first leaf and then walks the leaf chain](figures/ch09-range-scan.svg)

*Figure 9.4. The scan for 45 to 70 reads the root, an internal node and the leaf where 45 would be (`[41 49 55]`), which is a descent of three reads; the next-leaf pointer then leads to the leaf with 60 to 70, a fourth read, where it stops at 74. The other leaves are never read.*

```
range(lo, hi):
    if lo > hi: return nothing
    leaf = descend(lo)                      # leftmost leaf when lo is open
    loop:
        for entry in leaf, starting at the first key >= lo:
            if entry.key > hi: return
            emit entry
        if leaf.next == 0 or leaf's last key >= hi: return
        leaf = read(leaf.next)
```

Four details make the difference between correct and almost correct.

- **Inclusive on both ends.** The usual bug is `<` where `<=` is wanted, and it hides until a bound equals a key. The harness tries bounds equal to, one below and one above every key.
- **Bounds that are not keys, or fall in a gap.** `lo` between two leaves belongs to the leaf that the descent reaches, and it may hold no entry at or above `lo`. Then the answer starts in the next leaf. The loop handles this, because step 2 simply emits nothing and the chain moves on.
- **Stop as early as you can.** The check "last key `>= hi`" prevents reading one leaf too many when `hi` is exactly the last key of a leaf.
- **An empty interval is not an error.** `lo > hi` answers `OK 0 rows` and need not read anything.

Keys come back as bytes, in the order-preserving encoding of chapter 2; the command prints them as the values they encode. Order-preserving encoding is why one byte comparison serves for all types, and why TEXT keys come out in UTF-8 byte order, not in any language's collation.

On a cold pool each leaf the scan visits is one read. The leaves are consecutive in the *tree*, but not necessarily on disk: a split takes whatever page the allocator offers. A tree built by bulk load (next section) has its leaves in file order, so a scan of it is a sequential read; a tree grown by random inserts has them scattered. That is one more reason to rebuild an aged index.

### 8. Bulk loading

Suppose you have a million keys already in sorted order, as you do when `CREATE INDEX` scans a table that has been sorted, or when you restore an index from a backup. Inserting them one at a time performs a million descents, a million leaf rewrites, and about a million divided by half a leaf splits, and the splits are *wrong* for sorted input: every split of the rightmost leaf leaves the left half at 50% forever (chapter 8, Performance 5).

**Bulk loading** builds the tree from the bottom up, using the fact that the input is sorted.

1. **Fill leaves.** Take the keys in order and fill a leaf until it holds the **fill factor** (a fraction of the page, here 0.9). Write it once. Start the next leaf. Link each finished leaf to the next one. Remember the first key of every leaf.
2. **Build the level above.** The leaves are the children of the next level. Fill internal nodes the same way: each node takes as many children as fit within the fill factor, and its separators are the first keys of every child *except the first*. Remember the first key of each new node.
3. **Repeat** level by level, until one node is left. It is the root.

![Bulk loading: leaves filled to 90 percent, then the level above](figures/ch09-bulk-load.svg)

*Figure 9.5. Twenty-seven sorted keys go into three leaves of ten slots, each filled with nine (90%). Next-leaf pointers link them, the first keys of the second and third leaf, 10 and 19, become the separators of the root, and every page is written exactly once.*

```
bulkload(keys in sorted order):
    level = []                               # (page id, first key) of the nodes just built
    for each run of keys that fills a leaf to the fill factor:
        write leaf; link it to the previous leaf; append (page, first key) to level
    while len(level) > 1:
        parents = []
        for each run of children that fills an internal node to the fill factor:
            node.children = their pages; node.separators = first keys of all but the first
            write node; append (page, first key of the run) to parents
        level = parents
    root = level[0]
```

**The last node of a level.** Cutting a sequence into runs of a fixed size leaves a short run at the end, possibly with one entry, or in an internal level with *one child* (illegal). Do not leave it. **Always divide the last two runs of a level evenly** between two nodes: the last two nodes of every level share the remainder. Then every node on a level except the last two holds the fill factor, and the last two hold at least half of it. This keeps every non-root node above the one-third line of section 1, and in particular guarantees that no internal node has a single child.

**The fill factor** is a bet about the future. A tree loaded at 100% is as small as it can be, and the first insert into any leaf splits it. At 70% the tree is bigger and the leaves absorb inserts without splitting, which resembles a tree that grew from random inserts. At 90% there is slack for some growth, and scans cost fewer pages. This book fixes 0.9; real systems make it a parameter (`fillfactor` in PostgreSQL).

![Leaf fullness after different histories](figures/ch09-fill-factor.svg)

*Figure 9.6. The fill of leaves after different histories. Deletes keep every non-root node above one third, whatever else happens.*

**The command and the general procedure.** `.btree bulkload` of this chapter makes a tree of consecutive INTEGER keys, a deliberate simplification so that the harness can predict the result without sending a million lines. The general procedure takes any sorted stream of `(key, value)` pairs, which is what you will give it in chapter 10.

### 9. What changes in the pool, and the tree's invariants

Nothing structural: every page still moves through the pool, no command may leave a frame pinned, and `--pool-size 8` must work for trees of height up to 4. Deletes read a sibling in addition to the path, so keep each parsed node alive only while you need it. The invariants of chapter 8 hold after every command, and one is now enforced by deletion as well as by splitting: **every non-root node uses at least a third of its page**. `.btree check` still verifies invariants 1 to 5; you may add the fill rule to your checker.

## Performance

### 1. Delete

A delete costs a descent (`height` reads on a cold pool) plus the repairs. The common case needs none: the leaf is written and that is all, so the cost is that of a point lookup and one dirty page. A repair reads one sibling and writes up to three pages (two nodes and the parent). It is rare: a leaf underflows only after it has lost a large part of its entries, so most deletes are repair-free, and a cascade to the next level is rarer by a factor of the fanout. The harness allows `height + 2` reads on average for random deletes, which leaves room for the occasional sibling read.

An **absent** key costs a lookup and nothing else; it neither reads a sibling nor writes.

### 2. Space after deletes

With the line at one third, a non-root node of `P` bytes holds at least `P/3` bytes. For INTEGER keys, a leaf holds at least

```
m_min = max(1, floor((P/3 - 32) / (k + 16)))        entries
```

where `k` is the encoded key size and the `32` and `16` are the overhead budget of chapter 8. Hence for a tree of `N` keys

```
leaves <= ceil( N / m_min )
```

and the height bound of chapter 8 becomes `height <= ceil(log_{f/3}(N)) + 1`, since an internal node now has at least about `f/3` children. Example at `P = 4096`, `k = 9`: `m_min = 53` entries (against 81 for a tree that only grew). If you delete 90% of a 100,000-key tree, about 10,000 keys remain, in at most 189 leaves instead of the 900 or so before. The harness checks that the node count falls by at least half after such a purge; the bound above is the guarantee, and the typical result is much better.

Pages freed by merges return to the free list of chapter 3. Later inserts reuse them before the file grows, but the file itself never shrinks (chapter 3); giving space back to the operating system needs an offline rebuild of the file.

### 3. Range scans: height plus the leaves covered

A range that returns `k` entries reads `height` pages to find the start, and then one page for each further leaf it touches. A leaf holds at least `m` entries, with `m = floor(c/2)` in a tree that only saw inserts and `m_min` after deletes. When both bounds are keys of the tree, the `k` results lie in at most `ceil(k / m) + 1` consecutive leaves (the first and last may be partly used), and the first of them is the end of the descent, so

```
disk_reads <= height + ceil( k / m )        (bounds that are keys)
```

A bound that falls in the gap between two leaves can cost one more leaf at that end: the descent may land on a leaf with no entry at or above `lo`, and the scan reads the leaf after the last match to learn that its first key is above `hi`.

For `m` replaced by the *typical* leaf capacity the formula reads `height + ceil(k / leaf_capacity)`: a short range is one lookup, a long range is a sequential read of its leaves.

Compare the alternatives for `k = 10,000` consecutive keys in a tree of height 3 with `m = 100`:

| Method | Reads |
|---|---|
| `k` separate lookups, cold pool | up to `3 × 10,000`; about `10,000` with the upper levels cached |
| a full table scan | every page of the table |
| a range scan | `3 + 100 = 103` |

A **full scan** (`* *`) reads every leaf once and the internal nodes on the leftmost path once: at most `(height - 1) + leaves` pages. Tests that count reads of a full scan have an exact upper bound.

Two costs the formula does not show. A range scan reads leaves in *tree order*, which is file order only if the tree was built that way (section 8 above): SSDs hardly care, spinning disks care a lot. And a scan that is slow to consume (a cursor, chapter 27) keeps its place in the leaf chain, and must cope with that leaf being merged away between fetches, which chapter 27 returns to.

### 4. Bulk load versus inserts

The cost of inserting `N` sorted keys one at a time, with a pool smaller than the tree, is a descent per key. For ascending input the descent hits the same rightmost path every time and the pool keeps it hot, so reads stay modest; but each split halves a leaf that will never be touched again, so the tree keeps about `2 × N / c` leaves that are half empty. For *random* order input, every insert is a miss on a random leaf, so a read and, once the pool is full of dirty pages, a write back:

```
inserts, random order:  about N reads and N writes, tree 69% full
bulk load:              about N / (c × fill) page writes, tree `fill` full
```

The ratio is about the leaf capacity: with `c` of 150, more than a hundred times fewer writes. That is O(N) **sequential** writes versus O(N log N) **random** writes, and it is why every database offers a bulk path for `CREATE INDEX` and restores. The harness requires at least four times fewer writes in a deliberately harsh setup (a 16-frame pool and 20,000 keys); a good implementation is far past it. It also bounds the whole load at `4 × nodes + 8` writes (the allocator's header update, the zeroed page, and the one write-back of each page) and `nodes + 8` reads, so a loader that searches the tree for each key fails.

The leaves it produces follow the fill factor:

```
leaves <= ceil( N / floor(0.8 × c) ) + 1
```

which holds because all leaves but the last two hold at least `floor(0.8 c)` entries (the factor 0.8 rather than 0.9 leaves room for a layout that rounds down), and for `N = 100,000` at 4 KiB (`c = 162`, so 129) gives at most 777 leaves, where the half-full bound of an insert-built tree allows 1,235.

### 5. Fill factor and the next insert

A bulk-loaded tree is a bet on how many inserts come next. At 90%, a leaf of 200 entries absorbs 20 inserts before it splits; at 100% the first insert splits it, and a freshly loaded tree briefly pays a split per leaf touched. At 50%, scans read twice the pages. For a read-only index (a finished table, an archive) 100% is right; for an index that keeps being inserted into at random, about 70 to 90%.

### 6. What real systems do

- **PostgreSQL** builds an index with a sort followed by a bottom-up load (`CREATE INDEX` and `REINDEX`), at `fillfactor` 90 by default for B-trees; splitting the rightmost page 90/10 on ascending inserts approximates the same fill for trees that grow in order.
- **InnoDB** builds indexes bottom-up from sorted input since MySQL 5.7 (sorted index build), filling pages to `innodb_fill_factor` percent; its pages also **merge** when they fall below `MERGE_THRESHOLD`, which can be set per table.
- **LSM engines** (RocksDB) avoid in-place deletes altogether: a delete writes a *tombstone* and compaction removes both later. That trades space and read cost for write speed, the same bargain as lazy deletion.

### 7. What the harness measures

Everything uses the pool counters of chapter 6 and `.btree stats`: leaves after deletes against `m_min`; a purge of 90% halving the node count; page count after delete-all and re-insert; cold range reads, with bounds that are keys, against `height + ceil(k / m)`; full scans against `height - 1 + leaves`; average cold delete reads against `height + 2`; bulk-load leaves against `ceil(N / floor(0.8 c)) + 1`; bulk-load writes and reads against `nodes`, and against random inserts; and no I/O for a refused command.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

Three new subcommands of `.btree`: **`delete`**, **`range`** and **`bulkload`**, the rebalancing, page reclamation and bulk-loading code behind them, and the new space and cost guarantees below. No new flags and no new `.stats` keys. Everything from chapters 1 to 8 keeps working; the commands of chapter 8 behave exactly as before.

### P.2 Commands

Arguments, literals, names and key types are as in chapter 8 (P.2). The new subcommands are:

| Request | Effect and response |
|---|---|
| `.btree delete <name> <key>` | Removes the entry. `OK 1` if it was present, `OK 0` if not (not an error). No row lines. |
| `.btree range <name> <lo> <hi>` | Every entry with `lo <= key <= hi`, in ascending key order: one row line `\| <key>\|<value>` each, then `OK <n> rows`. Either bound may be `*` (open). If `lo > hi`, or nothing matches, `OK 0 rows`. |
| `.btree bulkload <name> <start> <count>` | For an **empty INTEGER** tree: inserts the keys `start`, `start + 1`, ..., `start + count - 1`, each with the value equal to its key. Response `OK <count>`. `count = 0` is accepted and changes nothing. |

Details.

1. **Row format of `range`.** The key is printed as the value its encoding stands for, in the canonical format of chapter 7's `.scan`: INTEGER in decimal, REAL in shortest round-trip form, BOOLEAN as `true` or `false`, TEXT escaped (`\` as `\\`, `|` as `\|`, newline as `\n`). The value is printed in decimal. A REAL key given as an INTEGER literal prints as a real (`100` is stored and printed as `100.0`), and `-0.0` and `0.0` are one key, which prints as `0.0`.
2. **Bounds.** A bound is a literal of the tree's key type (an INTEGER literal for a REAL tree is accepted), or `*`. A quoted `'*'` is the text `*`, not the open bound. A bound need not be a key of the tree, and it is not subject to the key size limit of chapter 8; a bound longer than a quarter page is simply compared like any other.
3. **Order.** Rows come in ascending order of the encoded key bytes: numeric for INTEGER and REAL, `false` before `true`, and UTF-8 byte order for TEXT.
4. **Delete of a key that cannot be in the tree.** A key of more than `floor(P / 4)` encoded bytes is not an error for `delete`: the answer is `OK 0`, as for `get`, and nothing is written.
5. **Bulk load.** The loaded tree is an ordinary tree: later inserts, deletes, ranges and checks work on it. The values equal the keys. A load never searches the tree and never touches the keys of another tree.

### P.3 Structure and storage

1. **Persistence.** As in chapter 8: deletes and bulk loads survive a graceful shutdown, and `kill -9` after `.pool flush`. Nothing is promised for a crash without a flush until chapter 20.
2. **The fill rule.** After any command has answered, every **non-root** node uses at least one third of its page (header, entries and all). An internal node always has at least two children. The root may be anything: an internal node with at least two children, or a leaf, which may be empty.
3. **An emptied tree** (every key deleted) is a single empty leaf: `.btree stats` reports `height=1`, `nodes=1`, `leaves=1`, `keys=0`, as a new tree does, and the tree accepts inserts, ranges and bulk loads again. When the root has lost its last separator, the tree loses a level (Concepts 3), and the registry records the new root.
4. **Overhead budget for deleted-from trees.** With `P` the page size and `k` the encoded key size, a leaf of a non-root position holds at least `max(1, floor((P/3 - 32) / (k + 16)))` entries (`m_min` of Performance 2), so a tree of `N` keys has at most `ceil(N / m_min)` leaves, and `height <= ceil(log_{f/3}(N)) + 1` with `f` as in chapter 8.
5. **Bulk load shape.** The fill factor is 0.9 of the page. With `c = floor((P - 32) / (k + 16))`, every leaf of a bulk-loaded tree except the last two holds at least `floor(0.8 c)` entries and each of the last two at least `floor(0.4 c)`; the tree has `ceil(N / floor(0.8 c)) + 1` leaves at most, and obeys the height bound of chapter 8. Internal levels follow the same rule, and no internal node has a single child.
6. **Pages.** Pages that a merge or a root collapse leaves unused are returned to the page allocator of chapter 3, and reused before the file grows: after every key of a tree of `N` keys has been deleted and `N` keys inserted again, `.page count` is at most `1.1 ×` its earlier value `+ 8`.
7. **Pool.** All three commands work with `--pool-size 8` on trees of height up to 4, and leave no frame pinned.
8. **`.btree check`** as in chapter 8. It may also verify the fill rule; the harness tests only the passing case.

### P.4 Errors

As in chapter 8 (P.5), check in this order. An error response has no row lines, the process keeps running, and **nothing changes**: no entry, no page, no tree.

1. **`ERR syntax`.** A wrong number of arguments (`delete` two, `range` three, `bulkload` three); an argument that is not a literal, or an unterminated string; `*` anywhere but a bound of `range`. This is decided before the tree is looked up: `.btree delete nope notaliteral` is a syntax error.
2. **`ERR name`.** The tree does not exist.
3. **`ERR type`.** `delete`: a key that is not a literal of the tree's type. `range`: a bound that is not (NULL, a text for an INTEGER tree, a REAL literal for an INTEGER tree, an INTEGER literal out of 64 bits, ...). `bulkload`: the tree is not an INTEGER tree; `start` or `count` is not an INTEGER literal; `count` is negative; or `start + count - 1` exceeds the largest INTEGER (a run ending exactly at it is accepted). A well-formed literal of the wrong type is reported only after the tree is found: `.btree delete nope x'ff'` is `ERR name`.
4. **`ERR constraint`.** `bulkload`: the tree is not empty (also for `count = 0`).

A disk that is full is `ERR io`, as everywhere; it is not tested.

### P.5 I/O costs and space

Measured as in chapter 8 (P.6): after `.pool clear` and `.stats reset`, with the registry warm. `height` and `nodes` are what `.btree stats` reports, `c`, `f`, `m_min` as defined above.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.btree range`, cold, `k` rows, both bounds keys of the tree, tree built by inserts | at most `height + ceil(k / floor(c/2))` | 0 |
| same, tree after deletes | at most `height + ceil(k / m_min)` | 0 |
| same, bulk-loaded tree, range away from the last two leaves | at most `height + ceil(k / floor(0.8 c))` | 0 |
| `.btree range * *`, cold | at most `height - 1 + leaves` | 0 |
| `.btree range`, path resident | 0 | 0 |
| an empty range (`lo > hi`, or past the last key), cold | at most `height` | 0 |
| `.btree delete` of a present key, `.pool clear` and `.stats reset` before each of 300 random deletes, mean | at most `height + 2` on average | no bound |
| `.btree delete` of an absent key, cold | at most `height` | 0 |
| `.btree bulkload` of `N` keys, then `.pool flush` | at most `nodes + 8` | at most `4 × nodes + 8` |
| bulk loading 20,000 keys, `--pool-size 16` | | at most a quarter of the writes of 20,000 random-order inserts into an empty tree |
| a command refused with `ERR syntax`, `name` or `type` | 0 | 0 |
| `bulkload` refused with `ERR constraint` | at most 1 | 0 |

Space, for INTEGER keys:

- After deletes, `leaves <= ceil(N / m_min)`, with `N` the current number of keys (a lone root leaf counts as 1).
- After deleting 90% of 30,000 random keys, or a prefix of them, `leaves` and `nodes` are each at most half of what they were, and `height` has not grown.
- After a bulk load of `N` keys, `leaves <= ceil(N / floor(0.8 c)) + 1`.
- `keys` equals the entries present, also after any mix of inserts, deletes and loads.

### P.6 Interaction with earlier chapters

1. Chapter 8's commands, and every command of chapters 1 to 7, keep their behavior, including `.stats`, `.pool flush` and `.pool clear` covering tree pages.
2. Trees and tables do not know each other until chapter 10.

### P.7 Example session

Fresh data directory, `--page-size 1024 --pool-size 16`. Counts such as `nodes` depend on your layout. Lines starting with `#` are annotations.

```
> .btree create ids INTEGER
OK
> .btree bulkload ids 1 1000
OK 1000
> .btree stats ids
| height=2
| nodes=22                          # one root and 21 leaves, each about 90% full
| leaves=21
| keys=1000
OK
> .btree range ids 998 *
| 998|998
| 999|999
| 1000|1000
OK 3 rows
> .btree delete ids 43
OK 1
> .btree delete ids 43
OK 0
> .btree range ids 41 44
| 41|41
| 42|42
| 44|44
OK 3 rows
> .btree range ids 44 41
OK 0 rows
> .btree bulkload ids 5000 10
ERR constraint: bulkload needs an empty tree
> .btree create w TEXT
OK
> .btree insert w 'pear' 1
OK
> .btree insert w 'apple' 2
OK
> .btree range w * 'b'
| apple|2
OK 1 rows
> .btree range w 1 *
ERR type: expected a text literal
> .btree bulkload w 1 5
ERR type: bulkload needs an INTEGER tree
> .btree bulkload nope 1 1
ERR name: no such btree: nope
> .btree create e INTEGER
OK
> .btree bulkload e 1 30000
OK 30000
> .btree stats e
| height=3
| nodes=637
| leaves=625
| keys=30000
OK
> .pool clear
OK 16
> .stats reset
OK
> .btree range e 20000 20099
| 20000|20000                       # ... 100 rows in all
OK 100 rows
> .stats
| disk_reads=5                      # three for the descent, two more leaves
| disk_writes=0
...
> .pool clear
OK 5
> .stats reset
OK
> .btree delete e 777
OK 1
> .stats
| disk_reads=3                      # the path; no repair needed
| disk_writes=0                     # the leaf is dirty in the pool
...
> .pool clear
OK 3
> .stats reset
OK
> .btree range e * *
| 1|1                               # ... 29,999 rows in all
OK 29999 rows
> .stats
| disk_reads=627                    # height - 1 + leaves = 2 + 625
...
```

### P.8 What you must keep working

Everything chapters 1 to 8 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 9` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 9
```

Use `--through 9` to include chapters 1 to 8. The tests are in `harness/chapters/ch09/`: five `.dbt` scripts and three Python files, 26 tests in all. The randomized tests are seeded (`--seed N` replays a run) and take a few seconds each in a fast language; the whole chapter takes about a minute against a Python implementation, and the slowest tests are the delete-everything ones.

| Test | What it checks |
|---|---|
| `delete` | `OK 1` and `OK 0`; double delete; reinsertion with a new value; emptying a tree to one empty leaf; every key type; a key that is over a quarter page. |
| `range` | Inclusive bounds, bounds that are not keys, open bounds, an empty tree, inverted bounds, INT64 limits, REAL with INTEGER bounds and `-0.0`, TEXT order and escapes (including a quoted `'*'`), BOOLEAN. |
| `bulkload` | Counts 0, 3, 6 and 2,000; negative starts; runs ending at `INT64_MAX` and starting at `INT64_MIN`; the tree takes inserts and deletes afterwards. |
| `errors` | The classification of P.4, every case and its order; refused commands leave the trees unchanged. |
| `restart` | Deletes and bulk loads survive restarts; an emptied tree can be loaded again. |
| `test_model.test_random_insert_and_delete_mix_matches_the_model` | 60,000 seeded inserts and deletes in grow and shrink phases against a dictionary; `.btree check`, stats, the leaf and height bounds and random ranges after every batch. |
| `test_model.test_delete_in_every_order_until_the_tree_is_empty` | Trees emptied from the left, right, middle, in strides and at random: every delete matches the model, the tree never gets taller, and the end state is one empty leaf. |
| `test_model.test_every_key_type_with_deletes_and_ranges` | INTEGER, REAL, TEXT and BOOLEAN trees: delete half, random ranges against the sorted model slice. |
| `test_model.test_text_keys_of_every_length_with_a_tiny_pool` | TEXT keys of 0 to 120 bytes, 8 frames, deletes and ranges; all 8 frames can be pinned afterwards. |
| `test_model.test_range_bounds_on_leaf_boundaries` | Every key, and one off either side, as a bound on a bulk-loaded tree. |
| `test_model.test_bulk_loaded_trees_take_inserts_and_deletes` | Inserts on both sides of a loaded run, deletes inside it. |
| `test_costs.test_a_cold_range_scan_reads_height_plus_the_leaves_it_covers` | P.5, rows 1 and 6. |
| `test_costs.test_a_range_scan_does_not_re_descend_for_every_leaf` | P.5, rows 4 and 2: a full scan, before and after deleting 60%, reads at most `height - 1 + leaves` and at least `leaves`; ranges after the deletes obey `height + ceil(k / m_min)`. |
| `test_costs.test_a_range_on_a_resident_path_reads_nothing` | P.5, row 5. |
| `test_costs.test_a_cold_range_on_a_bulk_loaded_tree_follows_the_fill_factor` | P.5, row 3. |
| `test_costs.test_a_cold_delete_costs_height_plus_a_little` | P.5, rows 7 and 8. |
| `test_costs.test_deleting_most_keys_shrinks_the_tree` | The space bounds after a 90% purge, random and prefix. |
| `test_costs.test_freed_pages_are_reused_before_the_file_grows` | P.3.6. |
| `test_costs.test_bulk_loaded_leaves_follow_the_fill_factor` | Leaf and height bounds of a bulk load at page sizes 1024, 4096 and 16384; a full range returns every key. |
| `test_costs.test_bulk_loading_writes_each_page_about_once` | P.5, row 9: 100,000 keys. |
| `test_costs.test_bulk_loading_beats_inserting_in_random_order` | P.5, row 10. |
| `test_costs.test_failed_commands_cost_nothing` | P.5, rows 11 and 12; P.2.4 (deleting an oversized key writes nothing). |
| `test_persistence.test_deleted_and_loaded_trees_survive_graceful_restarts` | Four rounds of delete, insert and restart; an emptied tree reloaded after a restart. |
| `test_persistence.test_flushed_deletes_and_bulk_loads_survive_a_crash` | P.3.1: `.pool flush`, `kill -9`. |
| `test_persistence.test_refused_commands_leave_no_trace` | P.4: the page count, stats and entries are unchanged after refused commands and a restart. |
| `test_persistence.test_delete_range_and_bulkload_work_with_eight_frames` | P.3.7 on a tree of height 3 or 4. |

### Debugging tips

- **Check after every delete** in your own tests until the repairs work, on a small page size (1024) and a few hundred keys. Delete from the left edge, then the right edge, then the middle: each exercises a different sibling choice.
- **A key is found before a delete and a *neighbour* is missing after it.** A borrow or merge moved entries but left a separator unchanged. For leaves the separator is the first key of the new right node; for internal nodes the key at the cut.
- **`check` fails with "leaves at different depths" after many deletes.** A root collapse promoted the wrong child, or an internal merge did not concatenate the child lists (there is one more child than keys).
- **`check` fails with "the leaf chain ...".** A merge freed `b` but left `a.next` pointing at it. Set `a.next = b.next`.
- **The page count grows across delete-all and re-insert.** Merges free pages but nobody calls `free`, or the root collapse forgets to free the old root.
- **Stale reads after a free.** Your parsed-node cache is keyed by page ID and was not invalidated when the page was freed or reallocated.
- **A range misses the first or last key.** The bounds are exclusive somewhere, or the "stop" check fires on `>=` where `>` is needed. Try `lo` and `hi` equal to a key, and one off.
- **A range returns the right rows but costs too much.** Every leaf is found by a new descent instead of the next-leaf pointer, or a leaf past `hi` is read.
- **Bulk-loaded tree fails `check` at the last leaf or the top.** The short last run: divide it evenly with the one before it, and never leave an internal node with one child.
- **Use `--seed N`** to replay a random run exactly, `--keep-data` to look at the file, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Lazy deletion.** Skip all rebalancing except freeing an emptied leaf, run the harness, and see which tests fail and by how much. Measure the delete cost it saves.
- **Merge across three siblings** before splitting, or borrow from *either* neighbour to avoid reading a second one when the first cannot help (SQLite).
- **A configurable fill factor.** Take it as an argument, and plot leaves and scan cost against it.
- **A general bulk loader** that takes a sorted stream of arbitrary keys and values, reading the sorted run from the temporary files of chapter 16, and use it for `CREATE INDEX` in chapter 10.
- **Reverse scans.** Add a previous-leaf pointer, or walk the path in reverse, so `ORDER BY ... DESC` can stream.
- **Rebuild instead of repair.** Detect an aged index (leaves under 50%) and rebuild it by bulk loading from its own scan.
- **Reading.** Graefe, "Modern B-Tree Techniques" (2011), sections on deletion and on bulk loading; Johnson and Shasha, "B-trees with Inserts and Deletes: Why Free-at-Empty is Better than Merge-at-Half" (1993), the paper behind lazy deletion; the PostgreSQL source file `src/backend/access/nbtree/README` on page deletion.
