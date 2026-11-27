# Chapter 8. B+Trees I: Search and Insert

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch08-architecture.svg)

*Figure 8.1. The ByoDB architecture. Part III stays in the access-methods layer: this chapter adds the first index structure, the B+tree, next to the heap files of Part II.*

Part II gave you tables: typed rows in heaps, cached by a buffer pool, described by a catalog. Finding a row in such a table means reading the whole heap. That is fine for a hundred rows and ruinous for a hundred million. Every serious database answers the question "which row has `id = 42`?" with an **index**, a second structure that maps keys to places and costs a handful of page reads instead of a scan.

The index that nearly every relational database uses first is the **B+tree**. It is a balanced search tree whose nodes are pages, so that one step down the tree is one page read, and whose nodes are so wide (hundreds of children) that even a billion keys sit only five levels deep. This chapter builds the part you need to *use* one: create a tree, insert keys, look keys up, and check that the structure is sound. Chapter 9 adds deletion, range scans and bulk loading, chapter 10 attaches trees to tables, and chapter 11 builds the alternative, a hash index.

For now the tree is free-standing: the `.btree` commands store pairs of a key and a 64-bit integer value, and nothing connects them to tables yet. That keeps the chapter about one thing, the tree.

## Goals

By the end of this chapter you will be able to:

- explain why a balanced tree with a huge fanout suits block storage, and compute a tree's height and the cost of a lookup from the page size and the key size;
- distinguish internal nodes from leaves, and state the invariants that make a B+tree correct;
- search a tree, one page per level, comparing raw bytes of order-preserving keys;
- insert a key, split a full leaf or internal node, and grow the tree by splitting the root;
- store tree nodes in pages that go through the buffer pool, and keep a persistent registry of named trees;
- verify a tree's invariants with a checker, and measure its height, space use and I/O with `.stats`.

## Concepts

### 1. Why a tree, and why a wide one

Suppose a table's keys are kept in one sorted array on disk. A lookup could binary-search it: for a million keys of 25 bytes each, about 6,000 pages at 4 KiB, a binary search costs about 13 page reads. That sounds fine until you try to *insert*: putting one key in the middle means shifting everything after it, which touches thousands of pages. A sorted file is easy to search and hopeless to update.

A binary search tree solves the update problem (insert by adding a node), but each node holds one key, and each step down is a separate page read. A million keys need twenty levels, twenty reads, and the nodes are scattered over the file.

The B-tree family fixes both problems with one idea: **make each node as big as a page**. A page of 4 KiB holds well over a hundred small keys, so a node can have well over a hundred children, and the tree is shallow. Looking at it from the other side, the cost of a lookup is the number of nodes visited, which is the height, and the height is a logarithm whose base is the fanout. With a fanout of 100 the base is 100, not 2.

| Structure | Keys per node | Height for 10^6 keys | Update cost |
|---|---|---|---|
| Sorted array | n/a | 13 reads (binary search) | shift ~half the pages |
| Binary search tree | 1 | about 20 | cheap, but scattered |
| B+tree, 4 KiB pages, 9-byte keys | about 110 on average | 3 | a few pages |

A B+tree is also **balanced**: every leaf is at the same depth, always. No sequence of inserts can make one lookup much slower than another, and the guarantee needs no rebalancing pass, because the tree grows at the top rather than at the bottom (section 7).

### 2. Anatomy of a B+tree

![A three-level B+tree: one root, two internal nodes, six chained leaves](figures/ch08-tree-structure.svg)

*Figure 8.2. A tiny B+tree. Real nodes hold hundreds of keys; this one holds three, so the whole tree fits on a page of the book. The `v` boxes are the values stored with the keys in the leaves.*

A B+tree has two kinds of node, and the difference between them is the whole design.

- A **leaf** holds the data: a sorted list of `(key, value)` entries. In this chapter the value is a 64-bit integer; from chapter 10 it will be a RID. Leaves are chained by a **next-leaf pointer**, so that in key order, leaf after leaf, the entire tree can be read without climbing back up (chapter 9 uses this for range scans).
- An **internal node** holds only **separator keys** and **child pointers** (page IDs): `n` separators and `n + 1` children. It carries no values. Its job is to say, for a search key, which child to read next.

The name distinguishes it from the older **B-tree**, which stores values in internal nodes as well. Dropping values from internal nodes makes them smaller, so more of them fit in a page, so the fanout is higher and the tree shallower. And because *all* data is in leaves, a lookup always ends at a leaf: every lookup costs exactly the same number of reads.

The tree satisfies these **invariants**. The checker of this chapter's project (section 11) verifies the first five; the sixth is a consequence of how splits work.

1. **Order.** Within every node the keys are in strictly ascending order. There are no duplicate keys in the tree.
2. **Separators.** Child `i` of an internal node with separators `s[0] .. s[n-1]` holds only keys `k` with `s[i-1] <= k < s[i]`. (Child 0 has no lower bound, and the last child has no upper bound, apart from what the node's own parent says.)
3. **Uniform depth.** Every leaf is at the same depth. That depth is the tree's **height**; a tree that is a lone leaf has height 1.
4. **Shape.** An internal node has between 2 and its capacity in children (`n + 1`), where `n` is its separator count.
5. **Leaf chain.** Following next-leaf pointers from the leftmost leaf visits every leaf exactly once, in key order, and ends.
6. **Fill.** Every node except the root is at least about half full. In this chapter this follows from how splits work (section 6); chapter 9 must enforce it when deleting.

The **root** is the node where every search starts. It is an internal node, or a leaf while the tree is small. The root has no minimum fill, which is how an empty tree is legal.

### 3. Keys are bytes

Chapter 2 gave you an **order-preserving key encoding**: bytes whose byte-wise comparison matches the ordering of the values, for every type and for composite keys. A tree built on it never needs to know the type of its keys. Every comparison in every node, whether INTEGER or TEXT or REAL, is the same function: compare two byte strings, byte by byte, the first difference decides, and a string that is a prefix of another sorts first.

This is why the harness lets you create a tree with `.btree create <name> <TYPE>`: the type is recorded so that a literal such as `42` or `'ann'` can be converted to key bytes, and from then on the tree's code is type-blind. It also settles what "equal" means. The encoding of chapter 2 maps `-0.0` and `0.0` to the same bytes, and INTEGER `1` as a REAL key to the same bytes as `1.0`, so they are one key. NULL has an encoding for composite keys, but NULL is never a key *by itself* in this chapter: a key is a value, and `.btree insert t NULL 1` is a type error.

Keys come in two shapes. INTEGER, REAL and BOOLEAN keys are **fixed length** (9, 9 and 2 bytes: a tag byte, then the value). TEXT keys are **variable length**: 1 + the UTF-8 bytes (with each zero byte doubled) + 2. Fixed-length keys let a node be a plain array of equal-size slots; variable-length keys force a more careful layout and make capacity a number of *bytes* rather than a number of entries. The project asks for both, and this chapter points out where the second case changes the code.

### 4. Nodes are pages

![Byte maps of a leaf page and an internal page](figures/ch08-node-layout.svg)

*Figure 8.3. One possible layout for each node kind. The harness never reads your pages, so the layout is yours; this one is simple and sufficient.*

Each node occupies exactly one page, identified by its page ID. A node has a small **header** (what kind it is, how many keys it holds, and for a leaf the page ID of the next leaf) and then its entries.

The simplest workable layout is a **sorted array of entries**. A leaf entry is `key length | key | value`; an internal node is `child 0`, then repeated `key length | key | child`. To find a key inside a node you binary-search the array. With fixed-length keys the array is directly indexable; with variable-length keys you either parse the node into an in-memory array of offsets when you read it (simple, and what a first implementation should do), or keep an offset table in the page the way the slotted pages of chapter 4 do (what a production system does, and why chapter 4's performance section promised that binary search over slots would matter again).

Two design rules save trouble later.

- **Measure capacity in bytes.** A node is full when one more entry would not fit in the page. Never fix a capacity of "100 keys"; you would waste space on short keys and overflow on long ones.
- **A node is read and written whole.** Read the page through the pool, parse or copy it into an in-memory form, change that, and write the page back (marking it dirty). Editing page bytes in place is an optimization for later. The pool of chapter 6 makes the read and write cheap; the logic stays simpler.

The next-leaf pointer is a page ID, 0 meaning "none" (page 0 is the file header and is never a tree node).

**Space overhead budget.** As in chapter 4, the project pins down how thrifty your nodes must be, so that the harness's height and space bounds are fair. With `P` the page size and `k` the encoded key size, your nodes must have room for at least:

- a leaf: `floor((P - 32) / (k + 16))` entries (32 bytes of header, 8 bytes of value, and at most 8 bytes of per-entry overhead);
- an internal node: `floor((P - 32) / (k + 12))` separators, hence one more child (4 bytes of child pointer and at most 8 bytes of overhead).

The layout of Figure 8.3 spends 8 bytes of header and 2 bytes of overhead per entry, so it beats the budget comfortably.

### 5. Searching

To find a key `K`:

```
search(K):
    node = read(root)
    while node is internal:
        i = number of separators s[j] with s[j] <= K        # binary search
        node = read(child[i])
    i = binary search for K among the leaf's keys
    if the leaf has K at position i: return its value
    else: return "not found"
```

![The search path for key 58, one page per level](figures/ch08-search-path.svg)

*Figure 8.4. A lookup of key 58 reads the root, one internal node and one leaf: three pages, numbered in the order they are read. The thick borders mark the path.*

Two details cause most of the bugs. First, the rule for choosing a child: with separators `s[0..n-1]`, you want the number of separators that are *less than or equal to* `K`, because the child on the right of a separator holds keys equal to it (invariant 2 says `s[i-1] <= k`). Searching for exactly 50 in Figure 8.4 must go right of the separator 50, not left. A binary search that finds "the first separator greater than `K`" returns that index directly.

Second, the search always runs to a leaf, even when `K` is equal to a separator. A separator is only a signpost, a copy of a key that lives in a leaf. It may even refer to a key that has since gone (chapter 9); only leaves are the truth.

The cost is one page read per level, including the leaf: `height` reads on a cold cache. With the pool, the root and the upper internal nodes are touched by *every* lookup, so they never leave the pool and the practical cost is close to one read, for the leaf (Performance 3).

### 6. Inserting and splitting a leaf

To insert `(K, V)`:

1. Search for `K` down to its leaf, **remembering the path** (the internal nodes you passed, and for each, which child you took).
2. If the leaf already has `K`, refuse: the key is a duplicate (`ERR constraint`). Nothing may have changed.
3. Put the entry into the leaf at its sorted position. If the leaf still fits in its page, write it and stop. This is the common case: a split leaves two half-full leaves, so a leaf with room for 160 entries takes about 80 inserts before it splits again.
4. Otherwise the leaf is **overfull**, and must be **split**.

![Splitting a full leaf: the new key is merged in memory, the sorted entries are cut in half, and the first key of the right half is copied up as a new separator](figures/ch08-leaf-split.svg)

*Figure 8.5. A leaf of capacity 4 receives key 28. The five sorted entries become two leaves, and the separator 31 is inserted in the parent.*

A leaf split works on the sorted entries including the new one, in memory:

```
split_leaf(leaf):
    entries = leaf.entries                    # already includes the new entry, sorted
    cut = position that divides the bytes of the entries as evenly as possible
    right = new page
    right.entries = entries[cut ..]
    leaf.entries  = entries[.. cut]
    right.next = leaf.next
    leaf.next  = right.page_id
    write(leaf); write(right)
    return separator = right.entries[0].key   # COPIED up: it stays in right
```

The new leaf `right` takes the upper half, and the old page keeps the lower half, so the old page's ID stays valid for the parent's existing pointer, and the parent needs one new entry: the separator, and a pointer to `right`. The separator is a **copy** of the right leaf's first key, because a leaf has to keep every key with its value. It tells later searches that keys `>= separator` live on the right.

Choose the cut so the two halves have nearly equal *bytes*. With fixed-size entries this is the middle; with TEXT keys of mixed length it must be computed. Either way both halves must be non-empty and both must fit in a page. An overfull leaf has at most one entry too many, and no entry is bigger than a quarter page (see the key-size rule in section 9), so a cut near the byte midpoint always works.

A split halves the node, and that is what invariant 6 needs: after a split each half is about half full, and from then on a node only gets fuller until it splits again. The usual fill of a B+tree built by random inserts converges to about 69% (`ln 2`), and for ascending inserts to 50% (every split leaves the left half behind, never touched again).

**Order of writes.** Write the new right leaf and the updated left leaf, then update the parent. If the process stops in between, the tree is damaged. Chapter 20 will handle that with the log; in this chapter an operation that finishes is whole, and an operation that does not is not your concern. (The harness only stops your database between commands.)

### 7. Splitting an internal node, and growing the root

Inserting a separator into a parent can overfill the parent, and then the parent splits in the same manner, which may overfill *its* parent, and so on. The path you remembered in step 1 is what lets you climb: you do not search again.

![An overfull internal node splits; the middle key moves up, and when the node was the root a new root is created](figures/ch08-internal-split.svg)

*Figure 8.6. Splitting an internal node of capacity 4 that has received a fifth key, 25. The middle key moves up to the parent (or becomes the new root), and the children are divided between the two halves.*

An **internal split** differs from a leaf split in one way. The middle separator goes **up** and is *removed* from both halves. In a leaf the separator had to stay, because the leaf holds data; here the separator is only a signpost, and the two new nodes already carry the information that the middle key gave: everything left of it is in the left node, everything right in the right node. With `n` separators and `n + 1` children, a node that has received one more has `n + 1` separators and `n + 2` children. Keep the lower half of each, move the middle separator up.

When the split reaches the **root**, there is no parent. Create one: a new page holding one separator (the one that moves up) and two children (the old root, now the left half, and its new sibling). **The root is the only node whose page ID changes**, and this is how a B+tree grows: from the top, one level at a time, never from the bottom. Every leaf's depth rises by one together, which is why the tree is always balanced, and why the invariants hold without any rebalancing.

Since the root's page ID changes, it must be recorded somewhere that survives a restart: a tree is a name, a key type and a **root page ID**, stored in a registry (section 10), and that stored ID must be updated in the same operation. A bug in this step shows up as a tree that works until the first restart after a root split, and then reads the old root, a node that holds half the keys.

The whole insert, in one place:

```
insert(K, V):
    path = descend to the leaf, recording (node, child index) pairs
    if leaf contains K: fail with "constraint"
    add (K, V) to the leaf
    node = leaf
    while node does not fit in its page:
        (separator, right) = split(node)      # leaf: copy up; internal: move up
        if path is empty:
            make a new root with one separator and children node, right
            record the new root ID in the registry
            return
        parent = pop(path)
        insert separator and child pointer `right` into parent, after node's slot
        node = parent
    write(node)
```

### 8. The tree and the buffer pool

Every node access goes through the pool of chapter 6: `read` a page, `write` a page, `alloc` a page. The tree itself needs no page cache of its own, and must not hold pins between commands. Three practical points.

- **Pins.** Operations that parse a node into memory and release the page at once, as the loop above does, hold no pins across the descent, so a tiny pool never fills with pinned frames. If you pin the whole path (the textbook crabbing needed for concurrency, chapter 25), you need up to `height + 2` frames. The project requires your tree to work with `--pool-size 8` for trees of height up to 4.
- **Freshly allocated pages.** A page from the allocator is all zeros; a naive pool reads those zeros from disk before you overwrite them. A split allocates a page, so that read is a pure waste. The cost bounds of this chapter leave room for it (Performance 4), but a pool that can install a new page without reading it is a worthwhile improvement.
- **Parsing is the CPU cost.** In a slow language, parsing a 4 KiB node on every read dominates run time. Cache the parsed form next to the pool, keyed by page ID, and validate it against the frame's bytes or invalidate it when the frame is written. Your I/O counters must not change: the pool is still asked for every page, and `.stats` counts what it counts.

### 9. Variable-length keys and the key size limit

With TEXT keys a node holds many short keys or few long ones. The code is the same, except for the split cut (by bytes) and the fit test (by bytes). One rule keeps the splits safe: **a key may not be bigger than a quarter of a page**. If a node could hold fewer than 3 or 4 entries, splitting might leave a half with no room for the entry that triggered it, and the tree could not be balanced at all. The project requires:

- every key whose encoded size is at most `floor(P / 8)` is accepted, at every page size;
- inserting a key whose encoded size is over `floor(P / 4)` is refused with `ERR capacity`, before anything is read or written (looking one up simply finds nothing: such a key cannot be in the tree);
- between the two, the choice is yours and the harness does not test it.

Production systems face the same problem and solve it in two other ways: they store only a **prefix** of long keys in internal nodes (**suffix truncation**: the separator need only be long enough to distinguish the two sides, so for `'smith'` and `'smithson'` the separator `'smiths'` will do), and they spill very long keys into overflow storage. Both are optimizations that you can add later; neither changes the shape of the algorithm.

### 10. Naming trees: the registry

`.btree create orders INTEGER` makes a tree, and later commands refer to it by name, across restarts. So something must durably map **name → (key type, root page ID)**. This is the same chicken-and-egg problem as the catalog of chapter 7, and the same answer works: a small table stored in the database itself.

The recommended design is a third catalog heap, next to `sys_tables` and `sys_columns`: one row per tree with `name TEXT`, `key type TEXT`, `root INTEGER`, whose directory page is found from page 0 at offset 44 (the catalog used offsets 36 and 40). The heap's RIDs are stable (chapter 5), so a tree remembers the RID of its row and rewrites it when the root splits. Cache the registry in memory after the first use, as the catalog is cached, and keep it lazy: a database in which no tree was ever created must not allocate a page for the registry.

The registry is not part of the byte-exact contract of Appendix C; you may choose any scheme with the same behavior. What you may not do is keep the roots only in memory.

### 11. Checking a tree

A B+tree is a pointer structure, and a bug in a split corrupts it quietly: everything works until a particular key is looked for. So build a **checker** early; `.btree check` is the command, and you will run it constantly. It walks the whole tree once, passing down for each node the half-open interval `[lo, hi)` its keys must lie in:

```
check(node, lo, hi, depth):
    keys are strictly ascending, and each lies within [lo, hi)
    if leaf: record its depth; remember it in the list of leaves
    else:    it has n+1 children for n keys, n >= 1
             check(child[i], bound below, bound above, depth + 1) for each child
after the walk:
    all leaves have the same depth
    the leaf chain from the leftmost leaf equals the list of leaves in order
    the number of entries over all leaves equals the count the tree reports
```

If an invariant fails, the command answers `ERR constraint` with a message that names the page and the invariant; the message is for you, and the harness matches only the category. A harness that cannot corrupt your pages (it does not know your layout) tests only the passing case, so your checker's quality is up to you, and a strong one is the cheapest debugging tool of this part of the book.

## Performance

### 1. Fanout and height

The **fanout** `f` is the number of children of an internal node. A tree with fanout `f` and `N` keys has height about `log_f(N)`. At worst, with every non-root node only half full, the base is `f / 2`, giving the bound the harness uses:

```
height <= ceil( log_{f/2}(N) ) + 1
```

![Height of a tree for four sizes and three page sizes](figures/ch08-fanout-height.svg)

*Figure 8.7. Expected heights for 9-byte keys at the usual 69% fill. Growing the page from 4 KiB to 16 KiB saves one level at 10^7 keys; shrinking to 1 KiB costs one.*

Put numbers on it for INTEGER keys (`k = 9` bytes) at the capacities of the overhead budget in section 4:

| Page size | Leaf entries (budget) | Internal fanout `f` (budget) | Avg. leaf fill (69%) | Worst-case height, 10^5 keys | Typical height, 10^5 keys |
|---|---|---|---|---|---|
| 1024 | 39 | 48 | 27 | 5 | 4 |
| 4096 | 162 | 194 | 112 | 4 | 3 |
| 16384 | 654 | 779 | 451 | 3 | 2 |

Your nodes can beat the budget (the layout of Figure 8.3 holds 215 entries per leaf at 4 KiB), and then the tree is lower still. The point is the scale: a tree of 100,000 keys has three levels, and a tree of a billion has five.

### 2. The capacity budget and the space bound

Besides the height bound, the harness checks a **space bound** for fixed-size keys: with `c` the leaf capacity of the budget, every leaf but a lone root holds at least about `c / 2` entries, so

```
leaves <= ceil( N / floor(c / 2) )
```

It is the same idea as the packing bound of chapter 7: the bound is what any implementation within the budget can promise, and a tree that wastes a lot of space (one key per leaf, for instance) fails it. Ascending inserts are the worst realistic case, because each split leaves the left leaf at 50% for good; they must still pass.

### 3. Lookups: height reads, and why the pool makes it one

A lookup on a cold pool costs `height` reads. On a warm pool it can cost fewer, because the pool keeps whatever it has seen. And it is *skewed* toward the top: every lookup reads the root, one lookup in `f` reads a given node of the second level, one in `f^2` a given node of the third. The pool's replacement policy (LRU or Clock, chapter 6) keeps frequently used pages, so the top of the tree stays resident however large the tree is.

Take 100,000 keys with 4 KiB pages: about 900 leaves, and fewer than ten internal nodes. A pool of 256 frames holds all the internal nodes and a quarter of the leaves. A random lookup then costs about one read (the leaf), not three, and "one read per lookup" is the cost to remember: *the height of a cached B+tree is invisible*, and the number of leaf pages versus the size of the pool is what matters. The harness measures it: after a cold start, 1,000 random lookups must read at most `1,000 + 3 × (internal nodes)` pages.

### 4. Inserts and the cost of a split

An insert is a lookup plus a write, so it reads `height` pages (cold), and the leaf becomes dirty. A split adds work, but little:

- A leaf splits roughly once per `c/2` inserts into it (about 80 at 4 KiB), because a split leaves two half-full leaves.
- A leaf split dirties 3 pages (both leaves, the parent) and allocates one; an internal split happens once per `f/2` leaf splits.
- The allocation of a new page costs one read in a pool that reads fresh pages (section 8).

So the average cold insert reads `height + small` pages: the harness allows `height + 1` on average over 300 inserts. Writes are deferred by the pool: a page dirtied by many inserts is written once, when evicted or flushed (chapter 6). A random insert workload over a tree larger than the pool is the *worst* case: every insert touches a random leaf that is probably not resident, so it costs a read and, later, a write for that leaf. This is the problem that **bulk loading** (chapter 9) and log-structured designs address.

### 5. Fill factor

Random inserts leave nodes about 69% full on average; the other 31% is slack that makes the next insert cheap (no split yet). Ascending inserts leave the left half of each split at 50% for good, because the next inserts go right. Real systems detect the ascending case and split asymmetrically (PostgreSQL fills a rightmost leaf to 90%), and offer a **fill factor** setting for loads where the tree will be read more than written; chapter 9 builds that for bulk loading.

### 6. Page size

A bigger page raises the fanout and lowers the height, but each read moves more bytes, each split rewrites more, and the pool holds fewer pages. SSDs favor 4 to 16 KiB; spinning disks favored bigger. Chapter 3's page-size discussion applies: InnoDB uses 16 KiB, PostgreSQL 8 KiB, SQLite 4 KiB by default. The harness runs this chapter at 1024, 4096 and 16384.

### 7. What real systems do

- **PostgreSQL** (`nbtree`) is a Lehman-Yao B+tree: every page has a **right-link** and a **high key**, so a reader can follow a split that is in progress without locking the whole path. It truncates suffixes in internal pages and de-duplicates equal keys.
- **InnoDB** stores the whole table in a B+tree on the primary key (a **clustered index**) with 16 KiB pages, and secondary indexes hold the primary key as their value. Chapter 10 discusses why this book keeps tables in heaps instead.
- **SQLite** stores each table in a B+tree keyed by `rowid` (rows only in leaves, with overflow pages for big cells) and each index in a plain B-tree whose interior pages also hold keys.
- **LMDB** and other copy-on-write trees never modify a page in place; they write a new path from leaf to root, which makes snapshots free at the price of write amplification.

### 8. What the harness measures

All checks use the I/O counters of chapter 6 and the tree's own `.btree stats`, with the bounds above: height and leaf count from the budget formulas, `disk_reads <= height` for a cold lookup, `<= height + 1` on average for a cold insert, `lookups + 3 × internal` reads for 1,000 random lookups, and no I/O at all for a command that fails before it consults the tree.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **B+tree** over order-preserving keys, a **registry** of named trees, and the meta-commands `.btree create`, `.btree insert`, `.btree get`, `.btree stats` and `.btree check`. No new flags and no new `.stats` keys. Everything from earlier chapters keeps working.

### P.2 Trees, keys and values

1. **Names.** A tree name matches `[A-Za-z_][A-Za-z0-9_]*`, at most 64 characters, compared byte for byte. Tree names live in their own namespace: a tree may have the same name as a table. No name is reserved.
2. **Key type.** A tree has one key type: `INTEGER`, `REAL`, `TEXT` or `BOOLEAN`, given at creation in any letter case.
3. **Keys.** A key is one literal of the tree's type in the notation of chapter 2. An INTEGER literal is accepted as a REAL key. NULL is never a key. Keys are compared as the bytes `.encode_key` of chapter 2 gives for the type, so `-0.0` and `0.0` are one key, `1` and `1.0` are one key in a REAL tree, and TEXT sorts by UTF-8 bytes.
4. **Values.** A value is an INTEGER literal that fits a signed 64-bit integer.
5. **Uniqueness.** A tree holds at most one entry per key.
6. **Key size.** A key of at most `floor(P / 8)` encoded bytes must be accepted. Inserting a key of over `floor(P / 4)` bytes answers `ERR capacity`; a `.btree get` of such a key answers `OK 0 rows`. In between: your choice, not tested. (An INTEGER or REAL key is 9 bytes, a BOOLEAN key 2, a TEXT key 3 + its UTF-8 length + one per zero byte.)

### P.3 Structure and storage

1. A tree and its entries survive a graceful shutdown, and `kill -9` after `.pool flush`. Nothing is promised for a crash without a flush until chapter 20.
2. Every node is one page, taken from the page allocator of chapter 3 and accessed only through the buffer pool of chapter 6.
3. Nodes follow the invariants of Concepts 2. In particular leaves are chained in key order by a next-leaf pointer.
4. **Overhead budget.** With `P` the page size and `k` the encoded key size, a leaf holds at least `floor((P - 32) / (k + 16))` entries and an internal node at least `floor((P - 32) / (k + 12))` separators.
5. **Registry.** Names, key types and root pages persist (Concepts 10). In a database in which no tree has ever been created, `.btree` commands that fail with `ERR name` allocate no page: `.page count` stays 1.
6. **Pool.** Every `.btree` command works with `--pool-size 8` on trees of height up to 4, and does not leave frames pinned after it answers.
7. There is no `.btree drop` and no deletion in this chapter. Chapter 9 adds deletion.

### P.4 Commands

Arguments are separated by one or more spaces or tabs, except that a quoted literal may contain spaces. Subcommand names are lower case.

| Request | Effect and response |
|---|---|
| `.btree create <name> <TYPE>` | Creates an empty tree: a single empty leaf. Response `OK`. |
| `.btree insert <name> <key> <value>` | Adds the entry. Response `OK`, no row lines. |
| `.btree get <name> <key>` | The value of the key. If present: one row line `\| <value>` (decimal), then `OK 1 rows`. If absent: no row lines, `OK 0 rows`. |
| `.btree stats <name>` | Four row lines then `OK`: `\| height=<n>`, `\| nodes=<n>`, `\| leaves=<n>`, `\| keys=<n>`, in this order. `height` is the number of levels (1 for a lone leaf), `nodes` counts every page of the tree (leaves included), `keys` is the number of entries. |
| `.btree check <name>` | `OK` if invariants 1 to 5 of Concepts 2 hold. Otherwise `ERR constraint: <what is wrong>`. |

### P.5 Errors

Check in this order (for `create` alone, the type is checked before the name). An error response has no row lines, the process keeps running, and nothing changes: no entry, no page, no tree.

1. **`ERR syntax`.** A missing or unknown subcommand; the wrong number of arguments (`create` two; `insert` three; `get` two; `stats` and `check` one); for `create`, a tree name that is not a valid identifier; any argument of `insert` or `get` that is not a literal, or an unterminated string. This is checked before the tree is looked up, so `.btree insert nope notaliteral 1` is a syntax error.
2. **`ERR name`.** For `create`, a tree of that name already exists (checked after the type). For every other command, the tree does not exist.
3. **`ERR type`.** For `create`, a type that is not one of the four (including a list such as `INTEGER,TEXT`). For `insert` and `get`, a key that is not a literal of the tree's key type (NULL, a text for an INTEGER tree, a REAL literal for an INTEGER tree, an INTEGER literal out of 64 bits, an `x'..'` literal that is not UTF-8). For `insert`, a value that is not an INTEGER literal in 64 bits. A well-formed literal of the wrong type is reported only after the tree is found: `.btree get nope x'ff'` is `ERR name`.
4. **`ERR capacity`.** For `insert`, a key over `floor(P / 4)` encoded bytes (P.2.6).
5. **`ERR constraint`.** For `insert`, the key is already in the tree; the stored value is unchanged.

### P.6 I/O costs and space

The pool counters of chapter 6 are the measure. *Warm* means that the registry has been used since the process started: the harness issues `.btree stats <name>` after each start before it measures. Measured after `.pool clear` and `.stats reset` unless stated. `height` is what `.btree stats` reports.

| Command | `disk_reads` | `disk_writes` |
|---|---|---|
| `.btree get`, cold pool, any key (present or not) | at most `height` | 0 |
| `.btree get` of a key whose path is resident | 0 | 0 |
| `.btree insert`, `.pool clear` and `.stats reset` before each of 300 random inserts, mean of `disk_reads` | at most `height + 1` on average | no bound |
| a command that fails with `ERR syntax`, `name`, `type` or `capacity` | 0 | 0 |
| 1,000 random `.btree get`s on a cold default pool, tree with more leaves than frames | at most `1000 + 3 × (nodes - leaves)` in total | 0 |

Tree pages follow the write-back rule of chapter 6: a dirtied page is written when it is evicted or flushed, not when it is changed. So, in the harness scenario (page size 4096, a pool large enough for the whole tree, a tree of 5,000 keys that has just been flushed, then 50 *consecutive ascending* keys larger than every existing key, so they land in the rightmost leaf and cause at most one split), 50 inserts write at most 4 pages before the next `.pool flush` (room for whatever your page allocator writes), and that flush writes at most `height + 6` pages (the pages the inserts changed or allocated, and the registry).

Size, for INTEGER keys:

- **Height.** `.btree stats` reports `height <= ceil(log_{f/2}(N)) + 1` where `f = floor((P - 32) / (k + 12)) + 1` (P.3.4) and `N` is the number of keys.
- **Leaves.** `leaves <= ceil(N / floor(c / 2))` with `c = floor((P - 32) / (k + 16))`, also after ascending and descending inserts.
- **Keys.** `keys` equals the number of successful inserts.

### P.7 Interaction with earlier chapters

1. `.heap`, `.pool`, `.slot`, `.page`, `.stats`, `.table`, `.insert`, `.scan` and the codec commands keep their behavior. `.pool flush` and `.pool clear` also cover tree pages and the registry. `.stats` counts the I/O of `.btree` commands like any other.
2. The harness never sends `.page alloc|free|write` or `.slot` commands to a database that holds trees, as chapter 5 never did for `.heap`.
3. Trees and tables do not know each other until chapter 10.

### P.8 Example session

Fresh data directory, `--page-size 1024 --pool-size 16`. Counts such as `nodes` depend on your layout. Lines starting with `#` are annotations; the 200 inserts of keys 10, 20, ... 2000 are abbreviated.

```
> .btree create users INTEGER
OK
> .btree insert users 42 4200
OK
> .btree insert users 7 700
OK
> .btree insert users 42 1
ERR constraint: duplicate key
> .btree get users 7
| 700
OK 1 rows
> .btree get users 8
OK 0 rows
> .btree stats users
| height=1
| nodes=1
| leaves=1
| keys=2
OK
> .btree insert users 10 1          # ... 200 inserts in all (keys 10, 20, ..., 2000)
OK
> .btree stats users
| height=2                          # one root and seven leaves: the root has split
| nodes=8
| leaves=7
| keys=202
OK
> .btree check users
OK
> .pool clear
OK 10
> .stats reset
OK
> .btree get users 1000
| 100
OK 1 rows
> .stats
| disk_reads=2                      # the root and one leaf: height 2
| disk_writes=0
| pool_hits=0
| pool_misses=2
| evictions=0
| dirty_writes=0
OK
> .btree insert users NULL 1
ERR type: NULL has no standalone encoding
> .btree insert users 'x' 1
ERR type: expected an INTEGER literal
> .btree get nope 1
ERR name: no such btree: nope
> .btree create words TEXT
OK
> .btree insert words 'apple' 1
OK
> .btree insert words 'apple' 2
ERR constraint: duplicate key
```

### P.9 What you must keep working

Everything chapters 1 to 7 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 8` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 8
```

Use `--through 8` to include chapters 1 to 7. The tests are in `harness/chapters/ch08/`: five `.dbt` scripts and three Python files, 21 tests in all. In a `.dbt` script a status line `ERR <category>` matches the category only. The 100,000-insert test is the slowest; allow it about ten seconds in a fast language and a few minutes in a slow one, or use `--timeout` generously.

| Test | What it checks |
|---|---|
| `basic` | Create, insert, get, stats, check on a small tree; INT64 extremes as values; duplicates refused with the old value kept; REAL, TEXT and BOOLEAN trees; type names in lower case; coexistence with tables. |
| `errors` | The classification of P.5, every case and its order, and that nothing changed afterwards. |
| `types` | Key equality and edge cases: `-0.0` and `0.0`, `1` and `1.0`, INT64 limits, the empty string, a prefix key, a key with a zero byte, quotes, bars, backslashes, newline, multi-byte UTF-8. |
| `restart` | Trees, keys and the registry survive graceful restarts; a name cannot be reused. |
| `pagesize_1024` | 90 keys at the smallest page size, so the root splits; every key found, also after a restart. |
| `test_model.test_a_hundred_thousand_random_inserts` | 100,000 seeded random inserts (with repeats) against a dictionary, with `.btree check`, stats and the height bound every 20,000, and 23,000 lookups at the end. |
| `test_model.test_sequential_and_reverse_sequential_orders` | 20,000 ascending and 20,000 descending keys at page size 1024, including the leaf-count bound, then a restart. |
| `test_model.test_every_key_type_against_the_model` | Random workloads on INTEGER, REAL, TEXT and BOOLEAN trees, with edge keys. |
| `test_model.test_variable_length_text_keys_with_a_tiny_pool` | TEXT keys of 0 to 120 bytes, page size 1024, an 8-frame pool; afterwards all 8 frames can be pinned (P.3.6: no pin leaked). |
| `test_model.test_trees_are_independent` | Four trees in one database receive interleaved inserts of the same keys. |
| `test_costs.test_height_and_leaf_count_obey_the_fanout_formulas` | P.6 height and leaf bounds at page sizes 1024, 4096 and 16384; larger pages never give taller trees. |
| `test_costs.test_a_cold_point_lookup_reads_at_most_height_pages` | P.6, row 1. |
| `test_costs.test_a_lookup_on_a_warm_pool_reads_nothing` | P.6, row 2. |
| `test_costs.test_the_pool_keeps_the_upper_levels_hot` | P.6, row 5. |
| `test_costs.test_insert_costs_height_plus_a_little` | P.6, row 3. |
| `test_costs.test_an_insert_into_a_resident_leaf_writes_nothing_until_flush` | P.6, the write-back rule: 50 consecutive ascending inserts into a resident 5,000-key tree write at most 4 pages, and the flush at most `height + 6`. |
| `test_costs.test_sequential_inserts_stay_compact_enough` | The space bound for ascending inserts. |
| `test_persistence.test_trees_survive_graceful_restarts_while_they_grow` | Four rounds of inserts and restarts on an INTEGER and a TEXT tree, with a 16-frame pool. |
| `test_persistence.test_flushed_work_survives_a_crash` | P.3.1: `.pool flush`, `kill -9`, restart. |
| `test_persistence.test_an_empty_database_with_no_trees_owns_one_page` | P.3.5. |
| `test_persistence.test_key_size_limits` | P.2.6 at page sizes 1024 and 4096 (including a `get` of an oversized key), and zero I/O for refused commands. |

### Debugging tips

- **Run `.btree check` after every insert** in your own tests until splits work, on a tree small enough to print. Use page size 1024 and a few thousand keys (about 2,000 or more): that is already a three-level tree. A few hundred keys give a two-level tree whose root has just split.
- **Keys vanish after a restart but not before.** The registry kept the old root: the root changed (section 7) and its stored page ID did not. Check the first restart after the first root split.
- **Some key is "not found" but `check` passes.** Your child choice is off by one at a separator: a key *equal* to a separator must go to the child on its right.
- **`check` fails with "leaves at different depths".** A root split put the new root's children at different levels; or an internal split did not carry the children across.
- **The leaf-count bound fails on ascending inserts.** Your split puts too few entries in the right-hand leaf, or too many separators were added; print the entry counts of the leaves.
- **A cold lookup reads more than `height` pages.** Something besides the path is read: the registry (it should be cached), a sibling leaf, or both children of a separator.
- **Pool errors (`ERR capacity`) with a small pool.** A pin leaks, or you hold the whole path. Release each page after you have parsed it.
- **Use `--seed N`** to replay a random run exactly, `--keep-data` to look at the file, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Do not read new pages.** Teach the pool to install a freshly allocated page without reading it, and measure the cut in `disk_reads` per insert (Performance 4).
- **Asymmetric splits.** When an insert lands at the right edge of the rightmost leaf, split 90/10 instead of 50/50, and measure the leaf count after ascending inserts. This is the heuristic PostgreSQL uses.
- **Suffix truncation.** Store the shortest separator that tells two leaves apart in internal nodes, and measure the fanout gained on long TEXT keys.
- **Offset tables.** Give each node an offset table so a lookup can binary-search without parsing the whole page, and compare it with the parse-and-cache approach in your language.
- **Prefix compression** inside a node for long common prefixes, as WiredTiger (MongoDB) does for keys, MyISAM does with packed keys, and RocksDB and LevelDB do with restart points in their blocks.
- **A B-tree** that stores values in internal nodes too; compare the height and the space.
- **Reading.** Bayer and McCreight, "Organization and Maintenance of Large Ordered Indices" (1970); Comer, "The Ubiquitous B-Tree" (1979); Lehman and Yao, "Efficient Locking for Concurrent Operations on B-Trees" (1981); Graefe, "Modern B-Tree Techniques" (2011), the most complete survey; the PostgreSQL source file `src/backend/access/nbtree/README`.
