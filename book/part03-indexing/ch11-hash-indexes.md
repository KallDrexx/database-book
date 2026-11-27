# Chapter 11. Hash Indexes

## Where we are

![The ByoDB architecture with the access methods layer highlighted](figures/ch11-architecture.svg)

*Figure 11.1. The ByoDB architecture. This chapter adds a second index structure to the access-methods layer, next to the B+tree.*

Your tables can now carry B+tree indexes: any number of them, kept in step with the heap, answering equality, prefix and range questions in `height` page reads. For the most common question of all, "give me the row whose key is exactly this", a B+tree does more work than it needs to. It descends a tree of three or four levels to find one entry, because it keeps all the keys in order, and an equality lookup does not use the order.

This chapter builds the structure that gives up the order and gets rid of the descent: an **extendible hash index**. Its lookup is one hash computation and two page reads, however many keys it holds. You build it twice, first as a standalone key-to-value table you can poke at with `.hash` commands (the same shape as chapter 8's `.btree`), and then as a second kind of table index behind the commands of chapter 10: `.index create ... hash`. The harness learns one fact about your implementation, the hash function, because it has to build keys that collide on purpose.

## Goals

By the end of this chapter you will be able to:

- explain why a hash index answers equality in a constant number of page reads, and what it cannot answer;
- choose and test a hash function for order-preserving key bytes, and say why the **top** bits of the hash pick the bucket;
- build an **extendible hash table** on pages: a directory with a global depth, buckets with local depths, bucket splits, and directory doubling;
- handle keys that cannot be separated (equal keys in a non-unique index, a directory at its size limit) with overflow pages;
- attach hash indexes to tables, with unique constraints, `NULL` handling and index-only answers, and say when to choose them over a B+tree;
- measure the cost of a lookup, of an insert and of a split with `.stats`.

## Concepts

### 1. What a hash index is for

A B+tree orders its keys, so it can find the next key, the previous one, everything between two keys, and everything that starts with a prefix. A **hash index** does not order anything. It applies a function to the key, gets a number, and uses the number to decide which page the entry lives on. Finding a key is then arithmetic plus one page read. Nothing in the structure says which key comes after which.

| | B+tree (ch 8 to 10) | Hash index (this chapter) |
|---|---|---|
| Equality lookup `x = v` | `height` reads (3 or 4 at 100,000 keys) | 2 reads, independent of `N` while the directory has room (the capacity limit is in section 6) |
| Range `x BETWEEN a AND b`, `x > a` | one descent plus the leaves in range | impossible: scan every bucket |
| `ORDER BY x`, `MIN(x)`, `MAX(x)` | leaf order | impossible |
| Leftmost prefix of a composite key | yes (chapter 10) | no: all columns or nothing |
| Entries come back in key order | yes | no |
| Growth | splits, height grows now and then | splits, directory doubles now and then |

So a hash index is worth having for exactly one situation: a column (or column list) that is almost always compared with `=`, such as a user ID, an order number or a session token, in a table large enough that a saved page read matters. The planner of chapter 18 will use that rule: a hash index qualifies only for an equality predicate that covers **every** column of the index.

### 2. Hashing the key bytes

A **hash function** maps a key to a fixed-size number so that equal keys always give equal numbers and different keys give numbers that look random. ByoDB hashes the key's **bytes**, not its value. Chapter 2 gave you the order-preserving key encoding, and a hash index reuses it: every type is already bytes, and the key of a composite index is already the concatenation of its columns' encodings. One function works for `INTEGER`, `TEXT`, `REAL`, `BOOLEAN` and any list of them. The encoding also makes `-0.0` and `0.0` the same key, so they hash equal for free.

The function is fixed by this book (Project P.3.1), because the harness must be able to compute it. It has two steps.

1. **FNV-1a, 64 bit.** Start with `h = 0xcbf29ce484222325`. For each byte `b` of the key: `h = (h xor b) * 0x100000001b3`, modulo 2^64. It is one multiply per byte and has no tables.
2. **A finalizer.** Three rounds of "xor with a right shift, then multiply" (the murmur3 `fmix64` function, constants in P.3.1) that spread every input bit across all 64 output bits.

Why is the second step there? FNV-1a is a fine byte mixer, but its **last** step multiplies by a constant whose set bits are, apart from one at bit 40, all in the low nine bits, so a change in the last input byte reaches the top of the word only weakly. Compare the raw FNV-1a values of the keys `INTEGER 0` and `INTEGER 1` (their encodings differ in the last byte only):

```
key             encoding             FNV-1a (raw)       after the finalizer
INTEGER 0       018000000000000000   cffdb162079a442c   20d9c5c3638916f3
INTEGER 1       018000000000000001   cffdb262079a45df   485473ae9f4f49ed
TEXT 'a'        01610000             cb03a577e9802b6f   d63a48238bbe2e31
TEXT ''         010000               d0a397186727310c   e9cd489c9adbdb8d
```

The raw values of the first two keys agree in the top 16 bits (`cffd`). A table that used them to pick a bucket would put all small integers in one bucket, and consecutive IDs are the most common keys there are. After the finalizer, the two values share nothing. Use the four rows above as a self-check before you wire the function into anything.

**Which bits pick the bucket?** The **top** bits. A hash table with `2^g` slots needs `g` bits, and you could take the low `g` bits or the high `g` bits. This chapter takes the high ones: the slot of a key is `h >> (64 - g)` (and 0 when `g = 0`). With high bits, the keys of one slot form a **prefix** of the hash space, so a slot's keys split cleanly into two sub-slots by the next bit, and the slots that share a bucket are always adjacent in the directory. Both properties make the next sections simpler (Figures 11.3 and 11.4).

### 3. Static hashing, and why it is not enough

The textbook hash table has `M` buckets, fixed at creation. A key goes to bucket `h mod M`. Each bucket is a page; when it fills, you chain an overflow page behind it. This works until the table outgrows its `M`: with `N` entries and a bucket capacity of `c`, the average chain holds `N / (M c)` pages, and a lookup reads that many. Past a load of one page per bucket, the cost grows linearly with `N`, which is a worse curve than the B+tree's logarithm.

The cure for a growing table is to grow `M`, but changing `M` changes the bucket of almost every key (`h mod M` is not `h mod 2M`), so the table must be rewritten, all pages, while nobody reads it. For a database that has to stay up, that is not acceptable.

Two families of **dynamic hashing** fix this by growing one bucket at a time.

- **Linear hashing** (Litwin, 1980) splits the buckets in a fixed round-robin order, whether or not the one that is full is the next in line. There is no directory, and the cost is chains for the buckets that wait their turn. PostgreSQL's hash index is of this family.
- **Extendible hashing** (Fagin, Nievergelt, Pippenger and Strong, 1979) splits exactly the bucket that is full and keeps a small **directory** that says which page holds which part of the hash space. There are no chains in the normal case, and the price is one directory read per lookup. This is what you build.

### 4. Extendible hashing: a directory and buckets

The structure has two kinds of page (Figure 11.2).

![A directory of four slots pointing at three buckets, one of them shared by two slots](figures/ch11-directory-and-buckets.svg)

*Figure 11.2. An extendible hash index with global depth 2. The slot of a key is the top two bits of its hash. Buckets A and B own one slot each, and bucket C, whose local depth is 1, is shared by slots 10 and 11.*

- The **directory** is an array of `2^g` slots, each holding a page ID, where `g` is the **global depth**. The slot of a key is the first `g` bits of its hash, read as a number.
- A **bucket** is a page of `(key, value)` entries. Each bucket has a **local depth** `d <= g`: the number of leading hash bits that every key in it shares. A bucket of local depth `d` is the home of one prefix of `d` bits, and so of `2^(g - d)` consecutive directory slots; all of them hold its page ID.

Three invariants follow, and the harness tests their consequences.

1. Every key of a bucket of local depth `d` has the bucket's `d`-bit prefix.
2. The slots that point at a bucket are consecutive, and there are `2^(g - d)` of them.
3. The directory has `2^g` slots and every bucket is in it, so `buckets <= 2^g`.

A lookup, the whole of it:

```
function lookup(key):
    h    = hash(key_bytes(key))
    slot = h >> (64 - g)                     // 0 if g = 0
    page = directory[slot]                   // read one directory page
    return the entry of key in bucket page   // read one bucket page
```

Two page reads, no loop, and no dependence on `N`. The directory is a flat array, so there is nothing to search; the bucket is the only page that must hold the key.

A new table starts with `g = 0`: one slot, one empty bucket of local depth 0, which owns the whole hash space.

### 5. Insert and the bucket split

To insert, find the bucket exactly as a lookup does. If it has room, add the entry and you are done, which is the case for nearly every insert. If it is full, **split** it (Figure 11.3).

![A full bucket shared by two slots is split in two by the next hash bit, and the directory slot of the new bucket is rewritten](figures/ch11-split-no-doubling.svg)

*Figure 11.3. Splitting bucket C. Its local depth (1) is lower than the global depth (2), so it owns two slots. C keeps the keys whose next bit is 0, a new bucket D takes the ones with a 1, and slot 11 is repointed to D. The directory does not change size.*

```
procedure insert(key, value):
    h = hash(key_bytes(key))
    repeat:
        chain = the bucket page for h and its overflow pages
        if some page of chain has room:  add the entry there; return
        if local_depth(chain) = MAX_DEPTH or every entry of chain has hash h:
            append the entry to chain, adding an overflow page if needed; return
        split(chain)                         // then try again: the key may need another split

procedure split(bucket):
    d = local_depth(bucket)
    if d = global_depth:  double_directory()
    new = a freshly allocated bucket with local depth d + 1
    local_depth(bucket) = d + 1
    for each entry e in bucket:
        if bit number d + 1 (counting from the top) of hash(e) is 1:  move e to new
    slots = the 2^(global_depth - d) slots that held bucket
    point the upper half of slots at new
    splits = splits + 1
```

The "try again" matters. All the entries of a full bucket may agree on the next bit as well, in which case one side of the split is still full and the new key still has no room. The loop splits again, one more bit deeper, and it rarely runs more than once. If it keeps failing, either the hashes are really identical or the depth limit has been reached, and the chain rule of section 7 takes over.

A split reads the bucket, allocates a page, and writes two buckets and one or a few directory pages. About one insert in `c ln 2` splits, so the cost is spread thin.

### 6. Doubling the directory

If the bucket to split has local depth `d` equal to the global depth `g`, there is only one slot for it, and no slot to give to a sibling. The directory must first **double**: `g` becomes `g + 1`, and slot `i` of the old directory becomes slots `2i` and `2i + 1` of the new one, both holding the old slot's page ID (Figure 11.4).

![The directory doubles from two to four slots, then a bucket is split](figures/ch11-directory-doubling.svg)

*Figure 11.4. Doubling, then splitting. Doubling copies each slot into two adjacent slots and changes no bucket. The split that triggered it is then the ordinary one of Figure 11.3.*

Because the slot number is the top bits, a bucket's old prefix is still a prefix of the new, longer slot numbers, and every key finds the same bucket as before. That is the advantage of using the top bits: doubling is a copy of the array in which each element appears twice, and no entry has to move. Doubling reads and rewrites the whole directory, `2^g` slots of 4 bytes, so it is the one expensive operation; it happens once per doubling of the table and not at all on reads.

**A directory that spans pages.** At 100,000 keys the directory has one or two thousand slots (about 890 buckets need a global depth of at least 10, and in practice 11), and each takes 4 bytes: more than fit comfortably in one page, so the directory spans pages. This design keeps `E = P / 8` of them per page (512 at `P = 4096`): a power of two, so that the page and offset of slot `i` are just `i / E` and `i mod E`, and half the page is left free for headers that chapter 20 and 21 will add. The page IDs of the directory pages are stored in the catalog (section 10). A lookup reads **one** directory page, the one that holds its slot, and then the bucket.

**A limit on depth.** The directory has at most `2^12 = 4096` slots (`MAX_DEPTH = 12`), which is `4096 / E` pages: 8 at `P = 4096` and 32 at `P = 1024`. A cap keeps one pathological bucket from doubling the directory without end, but it also caps the **capacity**: with at most 4096 buckets, each about 69% full, the table stays free of overflow chains only up to about `4096 × c × ln 2` entries, roughly 460,000 `INTEGER` keys at `P = 4096` (`c = 162`) and roughly 110,000 at `P = 1024` (`c = 39`). Beyond that, buckets cannot split any more and every bucket grows an overflow chain whose length rises linearly with `N`, which is exactly the failure of static hashing. An uncapped extendible hash table has no such limit; ByoDB trades it for a bounded directory, and an engine meant for larger tables would raise the cap. What happens at the cap is the topic of the next section.

### 7. Overflow pages

Splitting a bucket separates keys by their hash bits. Some keys cannot be separated.

1. **Equal hashes.** A non-unique table index stores one entry per row, and rows with the same column values have identical keys and identical hashes. Five hundred rows of one city cannot be split into two buckets by any number of bits.
2. **A directory at its limit.** Keys that agree in their top 12 bits cannot be told apart by a directory of 4096 slots, however the rest of the bits differ. An adversary can choose such keys, and the harness will.

In both cases the bucket **chains**: when no page of the chain has room, a new **overflow page** is appended and the entry goes there (Figure 11.5).

![A bucket page, then two overflow pages linked by a next pointer](figures/ch11-overflow-chain.svg)

*Figure 11.5. An overflow chain. The directory slot leads to the bucket page, whose next pointer leads to overflow pages. A lookup reads the directory page and every page of the chain.*

The rule of the insert procedure above is exact and tested: a full chain is split unless all of its entries (and the new key) have the same 64-bit hash or its local depth is `MAX_DEPTH`. In particular, 500 equal keys never make the directory grow: `splits` stays 0.

A lookup in a chain reads the directory page plus the chain's pages, in order, until it has seen the whole chain (non-unique) or found the key (unique). A delete that empties an **overflow** page unlinks and frees it at once, so chains shrink when their entries are removed. The first (bucket) page of a chain is never freed.

### 8. Deleting, and why nothing merges

Delete finds the entry like a lookup and removes it. That is all this chapter requires: there is **no merging** of sparse buckets and **no shrinking** of the directory. After deleting 15,000 of 16,000 keys the directory is as large as it was, and `buckets` and `splits` have not changed.

A full implementation merges: a bucket of local depth `d` has a **buddy**, the bucket whose prefix differs only in the last bit, and when the two together fit in one page they can be merged into one bucket of depth `d - 1`. If every local depth is then below the global depth, the directory can be halved. This is the mirror image of the split. It is left out because it is rarely worth its cost: a table that shrank is likely to grow again, and merging costs I/O at the moment the system is busy deleting. Most systems merge lazily or never (chapter 9 discussed the same trade-off for B+tree nodes). It is listed under *Going further*.

### 9. Hash indexes on tables

A table index (chapter 10) wants three things from its structure: non-unique keys, a RID per entry, and a unique check. The B+tree of chapter 10 solved them by appending the RID to the key. A hash index does it differently, because the RID must **not** be hashed:

```
entry = (key bytes of the indexed columns  ,  RID packed into the 64-bit value)
bucket of the entry = directory[ top g bits of  hash(key bytes of the columns) ]
```

The hash covers the column bytes only. All the rows of one column value therefore hash to the same bucket and form a group inside its chain, which is what an equality lookup wants: "give me every row with city = `'oslo'`" reads one directory page and one chain. The consequences:

- **Duplicates are allowed** in the structure. The unique check of chapter 10 (refuse a second row with equal non-`NULL` columns) is made by a lookup before the insert, as before, and the structure itself never refuses an entry.
- **An entry is `(key, RID)`.** A delete or an update that changes the key removes exactly that pair and inserts the new one. An update that leaves the indexed columns alone does not touch the index (the RID is stable).
- **`NULL` is indexed.** As in chapter 10, a row with a `NULL` in an indexed column has an entry, and `.index stats` counts one entry per live row. A lookup with a `NULL` value matches nothing.
- **Equality on every column, or nothing.** The hash of `('oslo')` has no relation to the hash of `('oslo', 30)`, so a hash index on `(city, age)` cannot answer "city = `'oslo'`" with one lookup. `.lookup` with fewer values than the index has columns is `ERR type`. If you need both, create a second index on `city` alone: this is the price of giving up the leftmost-prefix rule.
- **Order.** Rows come back in RID order, the order a chapter 10 equality lookup gives for rows with equal columns, so a hash index and a B+tree on the same columns give identical answers.
- **Covering.** The key bytes are stored whole, so a hash index on all the columns of a table is covering, with `heap_reads` staying 0, exactly as in chapter 10.
- **The primary key stays a B+tree.** `:pk` columns still create the B+tree index `<table>_pk`. A table can have both kinds on the same columns.

### 10. Where the metadata lives

Like a B+tree's root page, a hash structure has a few numbers that must survive a restart: its global depth, its split count, and the page IDs of its directory pages. Keep them in a **hash registry**, the same idea as chapter 8's tree registry: a catalog heap with one row per structure, rewritten when the depth changes (a doubling) or a split happens. The registry is read once and cached; the page-0 pointer that finds it follows the other catalog roots. A database in which no hash structure has ever been created must not allocate a registry page.

A table index needs one more row: chapter 10's index catalog records that the index is a hash index (a flag) and the registry holds its structure, under a name of its own so that `.hash` names and index names never clash.

![A directory page, a bucket page and the entry layout](figures/ch11-page-layouts.svg)

*Figure 11.6. A reference layout. A directory page is an array of 4-byte page IDs; a bucket is a small header followed by variable-length entries in no particular order. You may choose any layout with the same behavior.*

Bucket entries need no order inside a page: a bucket holds tens or hundreds of entries, one read already brought them all into memory, and scanning 200 entries costs less than one page I/O. The layout of Figure 11.6 (an 8-byte header holding the entry count, the local depth and the next-overflow page ID, then `u16 key length, key bytes, i64 value` per entry) is a suggestion, not part of the contract. Nothing about the format is byte-exact.

The one thing you must do atomically is the **split**: write the two buckets and the directory slots before you answer. Until chapter 20 there is no log, so a crash in the middle of a split can lose data; the harness only crashes after `.pool flush`.

### 11. Hash quality, skew and attacks

A hash index is only as good as its hash function, and this shows in three ways.

- **Bad mixing** piles keys into a few buckets, and the directory doubles and doubles to separate them. Section 2 showed how the raw FNV-1a does it with consecutive integers. The harness inserts 20,000 consecutive integers and 20,000 strings that differ only in a numeric suffix, and checks that the bucket count stays near `N / c`.
- **Skewed keys** (many rows with one popular value) cannot be helped by any function: equal keys hash equal. They chain (section 7). This is a property of the data, and it is the reason a non-unique hash index on a low-cardinality column (a `status` or a `country`) is a poor choice: a B+tree index on the same column reads the same rows, but a hash index with 300 rows behind one key reads a chain.
- **Adversarial keys.** A client who knows the hash function can choose keys that all land in one bucket (the so-called hash-flooding attacks on web frameworks). Real systems add a per-process random **seed** to the hash, so that the attacker cannot predict it. ByoDB fixes the hash so that the harness can predict it. Nothing a client does can corrupt the index, but it can make a chain long.

## Performance

### 1. Capacity, and the directory arithmetic

The **overhead budget** of this chapter is the one of chapter 8's leaves: with `P` the page size and `k` the encoded key size, a bucket page holds at least

```
c = floor((P - 32) / (k + 16))
```

entries (`k + 8` for the key and the 8-byte value, 8 more for a length and bookkeeping), and the harness uses nothing larger. For an `INTEGER` key (`k = 9`) that is `c = 162` at `P = 4096`, `c = 39` at `P = 1024`. A real layout will usually do a little better. A directory page holds `E = P / 8` slots: 512 at `P = 4096`, 128 at `P = 1024`.

### 2. A lookup: two reads, or `1 + chain`

A lookup reads one directory page and the pages of one chain. With no overflow (and the harness checks `overflow_pages = 0` before it asserts this) that is **2** reads, cold. A B+tree on the same 100,000 keys has height 3 at page size 4096, so it reads 3.

![A B+tree descent reads three pages, a hash lookup two](figures/ch11-lookup-cost.svg)

*Figure 11.7. One point lookup, cold. The hash index trades the B+tree's root-to-leaf path for a directory page and one bucket. The hash cost stays 2 while the table is within the directory's capacity (about 460,000 keys at `P = 4096`); the B+tree's grows by one read each time the table multiplies by the fanout.*

This is a smaller win than it looks, and it is worth saying why. A B+tree's upper levels are tiny and hot (chapter 8): the root is read by every lookup, so the buffer pool keeps it, and a warm lookup reads only the leaf. The directory of a hash index is **also** small, `4096 / E` pages at most (8 at 4 KiB, 32 at 1 KiB), and just as hot. With a warm pool both structures read about one page per lookup (the leaf or the bucket), and the hash index's advantage is its CPU cost (one multiplication loop against a binary search per level) and its flat cold-start cost. What the hash index wins is the cold, large, uniformly random case: with a directory that can keep growing (not ByoDB's capped one), say 100 million keys, a working set several times the pool, every lookup missing. There it costs 2 reads and the B+tree 4 or 5. ByoDB's own index reaches its flat 2 reads only up to the capacity given in Concepts 6.

### 3. Space and the load factor

The theory of extendible hashing says that with uniformly random keys, a bucket is on average **ln 2 = 69%** full: a bucket that has just split is about half full, one about to split is full. A table of `N` entries therefore needs about

```
buckets  ~  N / (c ln 2)           (a table of 100,000 INTEGER keys at c = 162: about 890)
```

and a directory of at least `buckets` slots, in practice between one and two times `buckets` rounded up to a power of two. The expected directory size actually grows slightly faster than linearly in `N` (as `N^(1 + 1/c)`), which is invisible for `c` in the hundreds. A B+tree built by inserts is also about 69% full on average (chapter 8), so there is no space argument either way.

The harness checks loose bounds, not the average. The upper bounds are not guaranteed by the algorithm (a split can leave one side nearly empty, and the depth depends on the luckiest and unluckiest hash prefixes); they hold for the harness's key sets under the fixed hash, and with overwhelming probability for random keys. The lower bounds and the last line are invariants. For `N` entries of key size `k`:

```
ceil(N (k + 8) / P)  <=  buckets  <=  floor(2N / c) + 1       (no overflow pages)
ceil(log2(buckets))  <=  global_depth  <=  min(12, ceil(log2(N / c)) + 3)
buckets = splits + 1     and     buckets <= 2^global_depth
```

The lower bound on `buckets` is the physical one: an entry takes at least its key and its 8-byte value. The upper bound is "at most about twice the ideal packing", a statistical bound and not a deterministic one like chapter 5's space amplification. The last line holds exactly, because every split adds exactly one bucket page and starts from one.

### 4. Insert, split and doubling costs

A cold insert into a bucket that has room reads the directory page and the bucket (2 reads, and the second read doubles as the duplicate check) and writes the bucket (1 write, deferred by the buffer pool until eviction or a flush, as in chapter 6). One insert in about `c ln 2` splits, and a split adds a read or two and writes a new bucket, the old one and a directory page: perhaps 3 or 4 extra page writes. A doubling rewrites the whole directory, `2^g / E` pages. Averaged over inserts, the cost is a bit over 2 reads and a bit over 1 write; the harness bounds them loosely (Project P.5).

A split has one more feature that the B+tree lacks: it never cascades. When a B+tree leaf splits, the parent might split, and so on to the root. A bucket split changes only the directory, which is a flat array. The worst insert in a hash index is the doubling, one rewrite of at most `4096 / E` directory pages (8 at 4 KiB).

### 5. Skew, chains and the cost of equal keys

A key with `m` entries that do not fit one page needs `ceil(m / c)` pages to be read, so a lookup that returns `m` rows costs `1 + ceil(m / c)` for the structure plus the heap fetches (up to `m`, one per distinct page, as in chapter 10). That is the same as the B+tree's `height + ceil(m / c)` for the leaves. The chain is a straight list, and a lookup that may return several entries must read it **entirely**. Section 7's two cases are the only chain makers.

### 6. What a hash index cannot do

A range predicate, `ORDER BY`, `MIN` and `MAX` and a leftmost-prefix lookup have no hash-index plan. The only way to answer "x between 10 and 20" from a hash index is to read **all** buckets and filter, which costs `buckets` page reads, a full scan of the index, which is never better than a scan of the table. The planner (chapter 18) therefore considers a hash index only for equality, on every column of the index.

### 7. What real systems do

- **PostgreSQL** has hash indexes (`CREATE INDEX ... USING HASH`) built on **linear hashing**: a meta page, bucket pages with overflow pages chained behind them, and bitmap pages that track free overflow pages. An entry holds only the 32-bit hash code of the key and the tuple ID, **not** the key itself, so a lookup rechecks the key in the heap; that keeps entries small and fixed-size. Hash indexes have been WAL-logged and crash-safe since version 10. They support neither unique constraints, nor multicolumn indexes, nor index-only scans.
- **InnoDB** (MySQL) has no hash index on disk. It builds an **adaptive hash index** in memory, automatically, over the B+tree pages that are read most often, so that hot equality lookups skip the descent: the hash index as a cache over the tree, not a second structure. The MEMORY engine has real hash indexes, in RAM only.
- **SQLite** has none: a B-tree (or the `rowid` B-tree) answers equality.
- **Oracle** offers **hash clusters**, in which the hash of the key picks the block where the row itself is stored, which fuses the index and the table the way a clustered B+tree does.
- **Distributed stores** (Dynamo, Cassandra, Redis Cluster) use a hash function to choose the node that owns a key. The directory there is the ring or the slot map; the cost model is the same: a lookup is one hop because the location is computed.
- **Hash joins** (chapter 17) build an in-memory hash table over one input. It is the same idea, with no directory, no pages and no splits.

### 8. What the harness measures

The cost tests read `.stats` after `.pool clear` and `.stats reset`, as in chapters 8 and 10, with the registry warm. Project P.5 lists every bound; each one is a formula of this section with slack for the rare split.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. **An extendible hash table** with the meta-commands `.hash create`, `.hash insert`, `.hash get`, `.hash delete` and `.hash stats`.
2. **The hash function** of P.3.1, the same for `.hash` and for table indexes.
3. **Hash indexes on tables**: the optional word `hash` in `.index create`, with `.lookup` and `.index stats` working on them, maintained by `.insert`, `.update`, `.delete` and `.table drop` as chapter 10's indexes are.

No new flags and no new `.stats` keys. Everything from chapters 1 to 10 keeps working.

### P.2 Commands

Arguments and literals are as in chapters 7 and 8; subcommand names are lower case.

| Request | Effect and response |
|---|---|
| `.hash create <name> <TYPE>` | Creates an empty hash table with one `INTEGER`, `REAL`, `TEXT` or `BOOLEAN` key type: global depth 0, one empty bucket. Response `OK`. |
| `.hash insert <name> <key> <value>` | Adds the entry. The value is an `INTEGER` (64 bit). Response `OK`, no row lines. |
| `.hash get <name> <key>` | If present, one row line `\| <value>` then `OK 1 rows`. If absent, no row lines and `OK 0 rows`. |
| `.hash delete <name> <key>` | Removes the key. Response `OK 1` if it was present, `OK 0` if not. |
| `.hash stats <name>` | Five row lines then `OK`: `\| global_depth=<n>`, `\| buckets=<n>`, `\| splits=<n>`, `\| entries=<n>`, `\| overflow_pages=<n>`, in this order. |
| `.index create <name> <table> <col>[,<col>...] [unique] [hash]` | As in chapter 10, and now also: after the column list come up to two optional words, `unique` and `hash`, each at most once, in either order. `hash` makes the index a hash index. Response `OK`. |
| `.index stats <name>` | For a B+tree index the four rows of chapter 10. For a hash index the five rows of `.hash stats`, with `entries` equal to the table's row count. |
| `.lookup <table> <index> <value>...` | As in chapter 10. For a hash index, **one value for every column** of the index is required. |

Details.

1. **Names.** A `.hash` name follows the identifier rules of `.btree` names (chapter 8). Hash tables have a namespace of their own: they do not clash with `.btree` names, table names or index names. There is no `.hash drop`.
2. **Keys and values.** As `.btree` (chapter 8): the key is a literal of the table's key type (an `INTEGER` literal is accepted for `REAL`; `-0.0` and `0.0` are the same key; `TEXT` is compared by its UTF-8 bytes), the value an `INTEGER` literal. A duplicate key is `ERR constraint`, and the stored value is unchanged.
3. **`.hash stats`.** `entries` is the number of keys. `buckets` is the number of distinct bucket pages in the directory (overflow pages not counted); `splits` is the number of bucket splits since the table was created; `overflow_pages` counts the pages of all chains other than each bucket's first page. They always satisfy `buckets = splits + 1` and `buckets <= 2^global_depth <= 4096`.
4. **Hash index.** An index with `hash` follows chapter 10's rules for entries (one per live row, `NULL` indexed), for uniqueness (`unique` refuses a second row with equal non-`NULL` columns, `NULL` never conflicts) and for `.delete` and `.update`. It differs in three points: a lookup needs a value for **every** column (fewer, as well as more, is `ERR type`); matching rows come back in **RID order** (page, then slot); and `.index stats` has the five rows of a hash structure. A hash index on every column of the table is covering.
5. **The word list.** `unique hash` and `hash unique` are the same. A repeated word, a word that is neither `unique` nor `hash` (also `HASH`, `btree`), or a third word is `ERR syntax`. The primary key index of `:pk` columns is a B+tree and cannot be dropped, as before.
6. **`.lookup`.** A `NULL` value matches nothing (`OK 0 rows`), after the count of values has been checked.

### P.3 Structure and storage

1. **The hash function.** `H(key)` is a 64-bit number computed from the key bytes: for `.hash`, the chapter 2 key encoding of the single key; for an index, the concatenated chapter 2 encodings of its columns (not the RID). Let `M = 2^64`.
   ```
   h = 0xcbf29ce484222325
   for each byte b:   h = ((h xor b) * 0x100000001b3) mod M          // FNV-1a
   h = h xor (h >> 33);   h = (h * 0xff51afd7ed558ccd) mod M
   h = h xor (h >> 33);   h = (h * 0xc4ceb9fe1a85ec53) mod M
   h = h xor (h >> 33)                                               // finalizer
   ```
   The slot of a key at global depth `g` is `H >> (64 - g)`, and 0 for `g = 0`. The test vectors of Concepts 2 apply.
2. **Directory.** `2^g` slots, `0 <= g <= 12`; the invariants of Concepts 4 hold.
3. **Buckets.** Every bucket and overflow page is one page from the allocator of chapter 3, accessed only through the buffer pool. A bucket page holds at least `c = floor((P - 32) / (k + 16))` entries, for `k` the encoded key size.
4. **Split rule.** An insert that finds the chain of its bucket full splits it, unless all entries of the chain and the new key have the same 64-bit hash, or the bucket's local depth is 12; then it appends an overflow page. No other event splits a bucket, and a split adds exactly one bucket. After a split, each of the two chains is rewritten compactly: entries fill the bucket page first, then as few overflow pages as needed, and overflow pages that are no longer needed are freed, so `overflow_pages` after a split depends only on the entries and not on the history. A directory at global depth `g` doubles only to split a bucket of local depth `g`.
5. **Delete.** Removes the entry. An overflow page that becomes empty is unlinked and freed. Buckets are never merged and the directory never shrinks: `buckets`, `splits` and `global_depth` do not change on delete.
6. **Persistence.** Hash tables, hash indexes (with their uniqueness) and their entries survive a graceful restart and `kill -9` after `.pool flush`, with `.hash stats` unchanged. A dropped index stays dropped. In a database in which no hash table has ever been created, `.hash` commands that fail with `ERR name` allocate no page: `.page count` stays 1.
7. **Pages.** The directory pages, buckets and overflow pages of a dropped index or table go back to the allocator and are reused: after repeated cycles of create, fill and drop, `.page count` stops growing (at most its value after the second cycle plus 4 for tables and plus 2 for indexes). Failed builds leak nothing (at most 4 pages after ten failures).
8. **Key size.** As in chapter 8: a key (for an index, the encoded columns) larger than `floor(P / 4)` bytes is refused with `ERR capacity`.
9. **Pool.** Everything works with `--pool-size 8`, and no frame stays pinned after a command answers.
10. **Atomicity of a refusal.** A command refused with an error changes nothing: no entry, no split, no page, no index.

### P.4 Errors

Check in this order; the first that applies decides (for `.hash create` alone, the type is checked before the name). An error response has no row lines and the process keeps running.

1. **`ERR syntax`.** A missing or unknown subcommand (there is no `.hash drop`); the wrong number of arguments (`create` two, `insert` three, `get` two, `delete` two, `stats` one); a hash table name that is not a valid identifier; any argument of `insert`, `get` or `delete` that is not a literal, or an unterminated string; for `.index create`, a word after the columns that is not `unique` or `hash`, a repeated word or a third one. This is decided before any name is looked up: `.hash insert nope notaliteral 1` is a syntax error.
2. **`ERR name`.** For `.hash create`, a hash table of that name exists (checked after the type). For every other `.hash` command, the table does not exist; a `.btree` of the same name does not count. For `.index create` and `.lookup`, the errors of chapter 10.
3. **`ERR type`.** For `.hash create`, a type that is not one of the four (including a list). For `insert`, `get` and `delete`, a key that is not a literal of the key type (`NULL`, a text for an `INTEGER` table, `x'..'` that is not UTF-8, ...); for `insert`, a value that is not a 64-bit `INTEGER` literal. For `.lookup` on a hash index: fewer or more values than columns, or a value of the wrong type. A well-formed literal of the wrong type is reported only after the table is found: `.hash get nope x'ff'` is `ERR name`.
4. **`ERR capacity`.** An insert of a key over `floor(P / 4)` encoded bytes (`.hash insert`, `.insert`, `.update` and `.index create` on a hash index).
5. **`ERR constraint`.** `.hash insert` of a key that exists; a unique hash index that `.insert`, `.update` or `.index create` would violate.

### P.5 I/O costs and space

Measured after `.pool clear` and `.stats reset`, with the registry warm (the harness issues one command on the structure after each start). `c`, `k` and `P` as in Performance 1; `m` is the number of matches of a lookup; a **chain** is the bucket page plus its overflow pages.

| Command | `disk_reads` | `disk_writes` | `heap_reads` |
|---|---|---|---|
| `.hash get`, present or absent, 100,000 `INTEGER` keys, `P = 4096`, no overflow pages | at most 2 (and fewer than a B+tree `.btree get` on the same keys) | 0 | |
| `.hash get`, a chain of `p` pages | at most `1 + p` | 0 | |
| `.hash insert` of a new key, `.pool clear` and `.stats reset` before each of 300 inserts into 30,000 keys, mean | at most 2.5 | written by the `.pool flush` that follows: average at most 2 | |
| `.hash insert` refused with `ERR constraint` | at most 2 | 0 | |
| any `.hash` command refused with `ERR syntax`, `name`, `type` or `capacity` | 0 | 0 | |
| `.lookup` on a unique hash index, average over 300 random keys | at most 3 | 0 | 1 |
| `.lookup` of an absent key | at most 2 | 0 | 0 |
| `.lookup`, covering hash index | at most 2 | 0 | 0 |
| `.lookup`, `m` matches, no overflow pages in the structure | at most `2 + m` | 0 | `m` |

Space, for a hash table of `N` entries with no overflow pages, with the formulas of Performance 3: `buckets` and `global_depth` are inside the bounds given there; `buckets = splits + 1`. Deleting entries changes none of `buckets`, `splits`, `global_depth`. After deleting every key of an adversarial chain, `overflow_pages` is 0.

### P.6 Interaction with earlier chapters

1. `.btree`, `.heap`, `.pool`, `.page`, `.slot`, `.table`, `.insert`, `.scan`, `.delete`, `.update` and the codec commands keep their behavior. `.index create` accepts the new word `hash`; before this chapter it was `ERR syntax`. B+tree indexes (also the primary key) are unaffected.
2. `.stats` counts the I/O of hash commands like any other, and `heap_reads` counts the heap fetches of `.lookup` through hash indexes. `.pool flush` and `.pool clear` cover directory, bucket and overflow pages.
3. SQL arrives in Part IV. `CREATE INDEX ... USING HASH` will call this code; chapter 18's planner will use a hash index for equality on all its columns and never for ranges or ordering.

### P.7 Example session

Fresh data directory, `--page-size 1024`. Lines starting with `#` are annotations. Your RIDs, `.hash stats` numbers (they depend on your bucket capacity) and pool counts may differ.

```
> .hash create ids INTEGER
OK
> .hash insert ids 42 4200
OK
> .hash insert ids 7 700
OK
> .hash get ids 42
| 4200
OK 1 rows
> .hash get ids 8
OK 0 rows
> .hash insert ids 42 1
ERR constraint: duplicate key
> .hash delete ids 7
OK 1
> .hash delete ids 7
OK 0
> .hash stats ids
| global_depth=0
| buckets=1
| splits=0
| entries=1
| overflow_pages=0
OK
# a second table, big, created the same way and given the keys 1 to 200: at this page size it has split five times
> .hash stats big
| global_depth=3
| buckets=6
| splits=5
| entries=200
| overflow_pages=0
OK
> .table create people id:INTEGER:pk name:TEXT age:INTEGER city:TEXT
OK
> .insert people 1 'ann' 30 'oslo'
OK 20:0
> .insert people 2 'bob' 25 'rome'
OK 20:1
> .insert people 3 'cy' 30 'oslo'
OK 20:2
> .insert people 4 'dee' NULL 'rome'
OK 20:3
> .index create by_name people name hash
OK
> .index create by_city people city hash
OK
> .index create by_name_age people name,age unique hash
OK
> .lookup people by_name 'bob'
| 20:1|2|bob|25|rome
OK 1 rows
# equal keys, in RID order
> .lookup people by_city 'oslo'
| 20:0|1|ann|30|oslo
| 20:2|3|cy|30|oslo
OK 2 rows
> .lookup people by_name_age 'cy' 30
| 20:2|3|cy|30|oslo
OK 1 rows
# a hash index cannot answer a prefix
> .lookup people by_name_age 'cy'
ERR type: hash index by_name_age needs a value for each of its 2 columns
> .lookup people by_city 'paris'
OK 0 rows
# NULL matches nothing
> .lookup people by_city NULL
OK 0 rows
> .insert people 5 'cy' 30 'x'
ERR constraint: duplicate key in unique index by_name_age
> .index stats by_city
| global_depth=0
| buckets=1
| splits=0
| entries=4
| overflow_pages=0
OK
> .stats reset
OK
> .lookup people by_name 'ann'
| 20:0|1|ann|30|oslo
OK 1 rows
> .stats
| disk_reads=0
| disk_writes=0
| pool_hits=3
| pool_misses=0
| evictions=0
| dirty_writes=0
| heap_reads=1
OK
# the same column, through a B+tree: 'hash' is a choice per index
> .index create by_age people age
OK
> .lookup people by_age 30
| 20:0|1|ann|30|oslo
| 20:2|3|cy|30|oslo
OK 2 rows
```

### P.8 What you must keep working

Everything chapters 1 to 10 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 11` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 11
```

Use `--through 11` to include chapters 1 to 10. The tests are in `harness/chapters/ch11/`: four `.dbt` scripts and three Python files, 22 tests in all. The randomized tests are seeded (`--seed N` replays a run). The two slowest build 100,000 keys and 30,000 rows and take about ten seconds each against a Python implementation. Because the test scripts cannot know your RIDs, a `.dbt` file writes `<rid>` in a cell where the database chooses the RID.

| Test | What it checks |
|---|---|
| `basic` | `.hash` on small tables of every key type: insert, get, delete, `-0.0`, duplicates, `OK 1`/`OK 0`, `.hash stats` when nothing has split. |
| `errors` | The classification of P.4 in its order, for `.hash`; nothing changes; the capacity check; failing commands in a fresh database allocate no page (P.3.6). |
| `index` | Hash indexes on a table: equality, `NULL`, the all-columns rule, the word list of `.index create`, unique, covering, `heap_reads`, drop, the five-row and four-row `.index stats`. |
| `restart` | Hash tables, hash indexes, their constraints and drops survive restarts; a table drop takes its hash indexes. |
| `test_model.test_random_inserts_deletes_and_gets_match_the_model` | 12,000 seeded operations at page size 1024 with a 16-frame pool, against a dictionary; the invariants of `.hash stats` after every 400. |
| `test_model.test_every_key_type` | `INTEGER`, `REAL`, `TEXT` (with NUL and UTF-8) and `BOOLEAN` keys. |
| `test_model.test_sequential_and_clustered_keys_spread_over_the_buckets` | 20,000 consecutive integers and 20,000 `user00000123`-style strings: the bucket and depth bounds, no overflow pages (the finalizer works). |
| `test_model.test_keys_with_one_hash_prefix_chain_in_overflow_pages` | 150 keys with equal top 12 hash bits (computed with P.3.1): depth 12, overflow pages, correct gets, the cold-get bound, restart, deleting back to no overflow pages. |
| `test_model.test_random_dml_with_hash_indexes_matches_the_model` | 3,000 inserts, updates and deletes over a primary key, three hash indexes (two unique) and a B+tree index, against a full-scan model; refusals predicted. |
| `test_model.test_random_dml_with_a_tiny_pool_and_restarts` | The same with 8 frames and a restart every 300 steps. |
| `test_model.test_an_index_built_over_existing_rows_equals_an_incremental_one` | Same rows with the hash index created before and after; also equal to a B+tree on the same columns. |
| `test_model.test_refused_statements_leave_no_partial_state` | 120 refused inserts and updates against four unique and plain hash indexes; nothing changes. |
| `test_model.test_equal_keys_share_one_bucket_chain_and_never_split_it` | 500 rows with one value: `splits=0`, `global_depth=0`, a chain; lookups in RID order; other keys split normally next to it. |
| `test_costs.test_a_cold_get_reads_two_pages_where_a_btree_reads_its_height` | P.5 row 1 at 100,000 keys, present and absent, against a B+tree of the same keys. |
| `test_costs.test_buckets_and_depth_follow_the_formulas_as_the_table_grows` | Performance 3 from 500 to 16,000 keys; deletes change no `buckets`, `splits` or depth. |
| `test_costs.test_an_insert_costs_a_directory_read_and_a_bucket_read` | P.5 rows 3 and 4. |
| `test_costs.test_refused_commands_read_and_write_nothing` | P.5 row 5 (syntax, name, type, capacity errors) and the duplicate of row 4. |
| `test_costs.test_a_hash_index_lookup_costs_two_reads_plus_the_row` | P.5 rows 6 to 9 on a 30,000-row table, compared with a B+tree index. |
| `test_costs.test_dropping_hash_indexes_and_tables_returns_every_page` | P.3.7: create/drop cycles with deep directories and long chains; ten failed builds. |
| `test_persistence.test_hash_tables_survive_graceful_restarts` | `.hash stats` and every key unchanged over three restarts, with an overflow chain, while the tables keep changing. |
| `test_persistence.test_a_flushed_hash_structure_survives_a_crash` | `.pool flush` then `kill -9`; constraints still enforced. |
| `test_persistence.test_many_tables_with_hash_and_btree_indexes_interleaved` | Eight tables, three kinds of index, restart, one table dropped, restart. |

### Debugging tips

- **`.hash get` misses keys after a split.** The directory slots of the new bucket are wrong, usually because the upper half of the old bucket's slots was not repointed, or because the range was computed from the *old* global depth after a doubling. After a split, the bucket of local depth `d` owns slots `prefix * 2^(g-d)` to `(prefix + 1) * 2^(g-d) - 1`.
- **`global_depth` is 12 after a few thousand sequential keys.** The hash is not mixing: keys that differ in the last byte land together. Check the finalizer, and compare your hash of `INTEGER 0` and `INTEGER 1` with the table in Concepts 2.
- **The adversarial test fails with `global_depth` below 12.** Your hash differs from P.3.1 (the harness chose the keys with the real one), or you take the low bits instead of the top bits. Check the four test vectors.
- **500 equal keys make the directory double.** Your split rule does not check for identical hashes. Test that before splitting, using the hashes of all entries of the chain, not just of the bucket page.
- **`buckets` and `splits` disagree.** A split that moved nothing, or a bucket allocated before the decision to chain. Exactly one new bucket per split.
- **Lookups read more than 2 pages with no overflow.** The directory is read in full (all its pages) rather than the one page that holds the slot, or the registry is read from disk each time.
- **A lookup of a prefix of a hash index's columns works.** It must be `ERR type`. Count the values before you hash anything.
- **Entries of a unique index pile up after an update.** An update that leaves the key unchanged must not delete and re-insert, and one that changes it must delete exactly the old `(key, RID)` pair: the old key from the *old* row.
- **Pages leak.** Dropping an index must free the directory pages and every bucket once (several slots point at one bucket, so deduplicate the page IDs) and every overflow page.
- **The registry forgets the depth after a restart.** The depth and directory page list changed in a doubling and the catalog row was written only at creation.
- **Use `--seed N`** to replay a random run exactly, `--keep-data` to look at the file, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Merging and shrinking.** On delete, merge a bucket with its buddy when the two fit in one page, and halve the directory when every local depth is below the global depth. Measure how much space a delete-heavy workload then returns, against the extra I/O.
- **Linear hashing.** Replace the directory by a split pointer that visits the buckets in order (Litwin). Compare lookup cost (no directory read, but chains) and split smoothness (no doubling spike) on a growing table.
- **Hash codes in the entries.** Store the 32-bit hash with each entry, as PostgreSQL does, and compare it before the key: a bucket scan then costs fewer byte comparisons, and a bucket can keep only the hash and the RID with the key recheck in the heap.
- **Seeded hashing.** Add a per-database random seed in the file header, and observe that the adversarial test of the harness stops working: the defense against hash flooding, and the reason the book fixes the hash only for the harness.
- **Prefix hash indexes.** Build the missing piece: a composite hash index that can also answer a prefix lookup, by hashing each leftmost prefix into the same structure. Count the extra entries per row.
- **Adaptive hashing.** Keep a small in-memory hash table from key to leaf page, filled as a B+tree is searched, as InnoDB's adaptive hash index does, and measure how many descents it saves on a skewed workload.
- **Reading.** Fagin, Nievergelt, Pippenger and Strong, "Extendible Hashing: A Fast Access Method for Dynamic Files" (1979); Litwin, "Linear Hashing: A New Tool for File and Table Addressing" (1980); the PostgreSQL source `src/backend/access/hash/README`; Austin Appleby's MurmurHash3, the source of the finalizer; and Mitzenmacher and Upfal, *Probability and Computing*, chapter on balls and bins for why a bucket fills to about `ln 2`.
