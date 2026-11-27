# Chapter 2. Encoding Values and Rows

## Where we are

![The ByoDB architecture with the disk manager layer highlighted](figures/ch02-architecture.svg)

*Figure 2.1. The ByoDB architecture. This chapter builds the encoding that every layer above the disk will use to turn values into bytes. The codec is not a layer of its own; it is drawn with the disk manager box ("values and rows (ch 2)") because every layer above uses it. The disk manager itself is chapter 3.*

Chapter 1 gave you a process that speaks the protocol but stores nothing. Before anything can be stored, the database must answer a more basic question: what are the bytes? A file, a page, a log record, and a network packet are all sequences of bytes. A SQL value such as `-17`, `3.14`, `'héllo'`, or `NULL` is not. Something has to convert one into the other and back, and it has to do so in a way that is compact, fast to decode, and in one special case (index keys) sortable without decoding at all.

This chapter builds that something. It has no disk, no pages and no SQL. It is a small library, a *codec*, and a handful of meta-commands that let the harness inspect it. Everything built later (slotted pages in chapter 4, B+trees in chapter 8, the write-ahead log in chapter 20) uses it.

## Goals

By the end of this chapter you will be able to:

- explain the trade-offs between fixed-width and variable-width encodings, and between length prefixes and terminators;
- encode and decode unsigned varints and zigzag-encoded signed integers, byte for byte as Appendix C specifies;
- encode a row of typed, possibly NULL values with a null bitmap, and decode it again;
- design an encoding whose byte-wise order matches the value order, for integers, reals, text and composite keys;
- estimate the space a row takes and the cost of reading one column from it;
- implement `.encode`, `.decode`, `.encode_row`, `.decode_row` and `.encode_key`, and pass the chapter 2 tests.

## Concepts

### 1. Why the database picks its own encoding

Your programming language has its own in-memory representation of an integer or a string. It cannot simply be copied to disk. A string in memory may be a pointer to a heap block; an integer may be 4 or 8 bytes depending on the machine; a struct may contain padding the compiler chose. Persisted bytes must mean the same thing next year, on another machine, read by another build of your program. So the database defines a **wire format** (the on-disk byte layout) and converts at the boundary.

Three goals pull against each other.

- **Compactness.** The fewer bytes per row, the more rows per page (chapter 4), and the fewer page reads per scan. Space is I/O.
- **Decode speed.** Every row read pays the cost of decoding it. A format that needs a branch per byte is slower than one that can read a machine word.
- **Order preservation (keys only).** An index compares keys millions of times. If comparing two keys is a plain byte-by-byte comparison, the index never needs to know what types it holds. This is such a large win that ByoDB uses a *second*, separate encoding just for keys (sections 10 to 14).

So there are two encodings with two different jobs:

| | **Value encoding** | **Key encoding** |
|---|---|---|
| Used for | Row storage in heap pages | Index keys in B+trees and hash indexes |
| Optimized for | Space and decode speed | Byte-wise comparison |
| Must be decodable? | Yes, always | Not for comparison: a key is only compared, and this chapter's tests never decode one. (The recommended layout is invertible anyway; chapter 10 uses that. The index entry also stores the row's RID, and the heap row holds the actual value.) |
| Integer byte order | Little-endian or varint | Big-endian |
| Chapter | This chapter, sections 2 to 9 | This chapter, sections 10 to 14 |

### 2. Bytes, integers and byte order

A byte is 8 bits and is written in this book as two hexadecimal digits: `ac` is 172. A byte string is written as hex with or without spaces: `ac 02` and `ac02` are the same two bytes. The harness exchanges all binary data as **lowercase hex**, two digits per byte, no separators.

An integer wider than one byte can be laid out in two orders. **Big-endian** puts the most significant byte first, the way people write numbers: 258 is `01 02`. **Little-endian** puts the least significant byte first: 258 is `02 01`. Neither is better in the abstract.

- Little-endian is native on x86 and ARM, so a fixed-width integer can be loaded without swapping bytes. It also has a property that varints exploit: the low bits come first, so a decoder can start accumulating before it knows the length.
- Big-endian is what makes byte-wise comparison match numeric comparison for unsigned numbers: the most significant byte is compared first, exactly like digits in a decimal number.

ByoDB uses little-endian for values (as in Appendix C) and big-endian for keys. This is a common split. The two never mix: a key is built from a value, never fed to the row decoder.

### 3. Fixed versus variable width

An `INTEGER` is a signed 64-bit value. The obvious encoding is 8 bytes, always. It is simple, decodes with one load, and lets you compute the offset of column *k* from the schema alone if every column is fixed width. But look at what typical data contains: row ids below a million, small counters, ages, years, status codes. Most integers in real tables are small. Spending 8 bytes on a value that needs 1 wastes 7.

A **variable-width encoding** spends only as many bytes as the value needs. The price is that the decoder no longer knows where the next field starts until it has read the current one. The book recommends these encodings for the four ByoDB types:

| Type | Encoding | Size |
|---|---|---|
| `INTEGER` | zigzag varint (sections 4 and 5) | 1 to 10 bytes |
| `REAL` | 8 bytes, IEEE-754 binary64, little-endian | 8 |
| `BOOLEAN` | 1 byte, `00` or `01` | 1 |
| `TEXT` | varint byte length, then the UTF-8 bytes | 1 + n or more |

(`REAL` stays fixed width: a double's bits are essentially random, so no cheap scheme compresses them. `BOOLEAN` could be a single bit; the null bitmap of section 8 hints at how, and the "Going further" section mentions the packing.)

You are free to choose the encoding of `REAL`, `BOOLEAN` and `TEXT` differently, provided that your encodings are self-delimiting (section 7) and stay within the size budget of the Project section. The integer encoding, however, is fixed by Appendix C, because the harness checks it byte for byte. The table above is the book's recommendation and the one the rest of this chapter assumes.

### 4. Varints

A **varint** is an integer written in as many bytes as it needs. ByoDB uses **LEB128** (Little Endian Base 128), the same scheme used by Protocol Buffers, WebAssembly, DWARF and many file formats.

The idea: split the number into groups of 7 bits, least significant group first. Write each group in one byte. The eighth, high bit of each byte is a **continuation bit**: 1 means "another byte follows", 0 means "this is the last byte". Figure 2.2 works through the number 300.

![The number 300 split into two 7-bit groups and written as ac 02](figures/ch02-varint-groups.svg)

*Figure 2.2. Encoding 300. In binary 300 is `100101100`. Group 0 is the low seven bits, `0101100`; group 1 is `0000010`. Group 0 is written first with its continuation bit set (`ac`); group 1 follows with the bit clear (`02`).*

The encoder:

```
function encode_uvarint(n):          # n is an unsigned 64-bit value
    repeat:
        group = n AND 0x7f
        n = n shifted right by 7
        if n != 0:
            append byte (group OR 0x80)
        else:
            append byte group
            stop
```

The decoder reverses it, and must do some checking:

```
function decode_uvarint(bytes, pos):
    value = 0; shift = 0
    repeat:
        if pos is past the end:          fail "truncated"
        b = bytes[pos]; pos = pos + 1
        value = value OR ((b AND 0x7f) shifted left by shift)
        if (b AND 0x80) == 0:
            return value, pos
        shift = shift + 7
        # also fail if more than 10 bytes were read
```

Appendix C.1 pins down the details the harness checks.

- **Canonical form.** The encoding of a value is unique. There is no `80 00` for zero. A decoder must reject non-canonical input, because two byte strings for one value would break any code that compares or hashes encoded bytes.
- **Length bound.** A 64-bit value needs at most ten bytes (ten groups of seven bits cover 70 bits). The tenth byte can only be `01`: anything larger overflows 64 bits, and `00` would be a redundant zero group (non-canonical). Both must be rejected, as must an eleventh byte.
- **Truncation.** A varint whose last byte still has the continuation bit set is truncated and must be rejected.

The size of a varint is `ceil(b / 7)` bytes for a value of `b` significant bits, with a minimum of 1. Values below 128 take one byte, values below 16,384 two, and so on.

Why is a varint decoded one byte at a time? Because there is no way to know the length in advance. Fast decoders exist (they test eight bytes at once with bit tricks), and they are a good "Going further" project, but the byte loop is the baseline.

### 5. Signed integers: zigzag

A varint encodes an *unsigned* number. If you feed it a negative `INTEGER` reinterpreted as an unsigned 64-bit value, `-1` becomes `0xFFFF_FFFF_FFFF_FFFF`, which is nearly the maximum, and takes ten bytes. Small negative numbers would be the most expensive values.

**Zigzag encoding** fixes this by interleaving positives and negatives: 0, -1, 1, -2, 2, ... map to 0, 1, 2, 3, 4, ... (Figure 2.3).

![A table of numbers from -3 to 3 and their zigzag values 5, 3, 1, 0, 2, 4, 6](figures/ch02-zigzag.svg)

*Figure 2.3. Zigzag maps signed numbers to unsigned ones so that small magnitudes of either sign stay small. The varint of the result is the byte string Appendix C defines for an INTEGER.*

The formula uses a shift that replicates the sign bit (an *arithmetic* shift):

```
zigzag(n)   = (n shifted left by 1) XOR (n arithmetic-shifted right by 63)
unzigzag(z) = (z logically-shifted right by 1) XOR (0 - (z AND 1))
```

For non-negative `n` the right shift gives all zeros and the result is `2n`. For negative `n` it gives all ones, so the XOR flips every bit of `2n`: `-1` becomes `1`, `-2` becomes `3`. `INT64_MIN` becomes `2^64 - 1`, still ten bytes. The word "arithmetic" matters: in languages where `>>` on a signed type is logical, or where integers are arbitrary precision, take care that the shift copies the sign bit and that the result stays within 64 bits.

Putting this together, the standalone encoding of an `INTEGER` is the varint of its zigzag value, and the harness checks it exactly:

| `INTEGER` | zigzag | bytes |
|---|---|---|
| 0 | 0 | `00` |
| -1 | 1 | `01` |
| 1 | 2 | `02` |
| -64 | 127 | `7f` |
| 64 | 128 | `80 01` |
| 150 | 300 | `ac 02` |
| `INT64_MAX` | 2^64 - 2 | `fe ff ff ff ff ff ff ff ff 01` |
| `INT64_MIN` | 2^64 - 1 | `ff ff ff ff ff ff ff ff ff 01` |

### 6. Real numbers, booleans, text

**REAL.** A double has 1 sign bit, 11 exponent bits and 52 fraction bits. The simplest storage is those 64 bits, written as 8 little-endian bytes. Three points are worth knowing.

- `-0.0` and `0.0` are different bit patterns but equal as numbers. A value encoding must preserve the sign of zero so that decode returns exactly what was stored. (Key encoding will do the opposite, section 11.)
- **NaN** ("not a number") has many bit patterns and is not equal to itself, which breaks equality, sorting, and unique indexes. Real systems define special rules for it. ByoDB sidesteps the problem: **a `REAL` value is always finite**. There is no literal for NaN or infinity; a literal that overflows (such as `1e999`) is an error; a decoder given NaN or infinity bits rejects them.
- The text form of a REAL must round-trip: reading it back gives exactly the same double. Every modern language can print the *shortest* decimal string that round-trips; use it.

**BOOLEAN.** One byte, `00` or `01`. A decoder rejects any other byte.

**TEXT.** Text has a length that varies, so a decoder must learn where it ends. Two classic solutions:

- A **length prefix**: write the byte length (as a varint), then the bytes. The decoder knows how many bytes to take and can skip the string without looking at it. Strings may contain any byte.
- A **terminator**: write the bytes and then a delimiter, such as a zero byte. Simple and streamable, but the string can no longer contain the terminator (unless it is escaped) and skipping requires scanning every byte.

Value encoding uses the length prefix, since values are skipped constantly. (Key encoding will use a terminator, for a reason explained in section 13.) The length counts *bytes*, not characters: `'é'` is one character and two UTF-8 bytes, so its prefix is `02`. Text is UTF-8, and a decoder should reject byte strings that are not valid UTF-8 (overlong forms, surrogate halves and truncated sequences) rather than hand garbage to the layers above.

An empty string is a valid value, distinct from NULL. It is encoded as a length of zero and nothing else: the single byte `00`.

### 7. Self-delimiting values

Every encoding above is **self-delimiting**: given the type and a position in the bytes, a decoder can tell where the value ends, without outside help. Varints end at the first byte with a clear high bit. Reals and booleans have fixed sizes. Text starts with its length.

That one property is what lets rows be concatenations of values. Without it, a row would need a separate directory of lengths. With it, the row is simply the values, one after another.

### 8. NULL and the row format

SQL's `NULL` means "no value". It is not zero and not the empty string, and any column may hold it unless declared `NOT NULL`. A row encoding must represent it, preferably for free.

The standard solution is a **null bitmap** at the start of the row: one bit per column, packed eight to a byte, in column order. Bit *i* is 1 if column *i* is NULL. A NULL column then takes no bytes at all in the body. The bitmap itself occupies `ceil(n / 8)` bytes for `n` columns, so an all-NULL row of up to 8 columns is a single byte.

The row layout the book recommends (Figure 2.4) is just:

```
row = null_bitmap  ||  value(col_i) for each column i whose bit is 0, in column order
```

![An eight-byte row: a null bitmap, then the INTEGER, the TEXT and the BOOLEAN; the NULL column takes no bytes](figures/ch02-row-layout.svg)

*Figure 2.4. The row (300, 'ann', NULL, true) for a schema of INTEGER, TEXT, REAL, BOOLEAN is eight bytes: `04 d8 04 03 61 6e 6e 01`. Bit 2 of the bitmap marks the NULL REAL. Bit 0 is the least significant bit of the first byte.*

Decoding walks the schema. For each column: if its bit is set, the result is NULL, and no bytes are consumed. Otherwise decode one value of the column's type at the current position. At the end, the position should equal the length of the row. A decoder that finds bytes left over, or runs out too early, should reject the row: it means the schema and the bytes disagree, which is a bug somewhere (or corruption), and silently ignoring it hides the problem.

Notice what the row does *not* contain: column names, column types, or the number of columns. Those live in the catalog (chapter 7). Storing them in every row would multiply the space cost. The cost of this thrift is that **a row cannot be decoded without its schema**, and that changing the schema (adding a column, say) must be done carefully. Real systems handle this either by rewriting rows or by recording a schema version with each row. The project does not need it.

### 9. Reading one column

A query such as `SELECT name FROM users` needs only one column from each row. With the sequential layout, to reach column *k* the decoder must pass over columns 0 to *k − 1*. An integer is skipped by scanning until a byte with a clear high bit; a text value by reading its length and jumping. Skipping a column is cheaper than decoding it, but it is still work proportional to *k*.

An **offset table** removes that dependence. After the null bitmap, the row stores the byte offset of each column (or each variable-width column), so column *k* is found with one lookup. Figure 2.5 compares the two layouts.

![Two row layouts: sequential values and a layout with an offset table](figures/ch02-column-access.svg)

*Figure 2.5. Reaching column 3. In the sequential layout the decoder walks columns 0, 1 and 2 to find where 3 begins. With an offset table it reads one entry and jumps.*

The cost is the table itself: typically 2 bytes per column in a page-sized row (offsets fit in 16 bits when rows are under 64 KiB), added to every row. On a table with 16 columns that is 32 bytes per row; if the average row is 100 bytes, 32% more space. Systems choose differently. SQLite stores a header of per-column type codes and decodes sequentially. PostgreSQL stores neither offsets nor lengths for fixed-width columns, and caches the offset of the last column it decoded. Column stores take the idea to its limit and store one column at a time.

ByoDB uses the sequential layout. It is the smallest, simplest, and fast enough for the page-oriented work ahead, since a page must be read anyway and a few dozen bytes of skipping is cheap next to that. The harness does not test the layout beyond its size budget, so you can build the offset-table variant as an experiment (see "Going further").

A related choice is **alignment**. Some CPUs fault on, and others are slower at, reading an 8-byte value at an address that is not a multiple of 8. PostgreSQL pads its tuples so that every value begins on its natural boundary, trading a few wasted bytes for direct memory access. ByoDB's rows are unaligned byte strings that decoders read byte by byte (or with an unaligned load). The padding is saved; the price is a little decode work.

### 10. Keys: encoding for comparison

Now the second encoding. An index (Part III) stores keys in sorted order and looks them up by comparison. Suppose that each comparison first had to decode both keys using the table's schema and then compare typed values. That costs a function call, a type switch and some memory traffic, a million times per query.

There is a better way: choose an encoding such that

> **for any two values `a` and `b` of the same type list: `a < b` if and only if `key(a) < key(b)`, comparing the bytes as unsigned numbers from the first byte to the last, a shorter string being smaller when it is a prefix of the longer one.**

This is the byte-wise lexicographic order of `memcmp`. When it holds, a B+tree can compare keys with `memcmp` (or the language equivalent) and know nothing about types. The tree code is simpler and faster, and, as a bonus, hash and equality checks of keys are plain byte comparisons. A good key encoding also satisfies `a == b` if and only if `key(a) == key(b)`.

A key does not have to be decodable, because an index entry also locates the row (by RID, chapter 5), and the row holds the real values. That frees the key encoding to distort values in whatever way helps ordering. The harness tests the key encoding only through order and equality; there is no `.decode_key`.

Each type needs its own trick.

### 11. Integers and reals as keys

**Integers.** Take the 64-bit two's complement value and write it big-endian. Positive numbers then sort correctly: `1` is `00..01`, `256` is `00..0100`, and the most significant byte is compared first. Negative numbers have the top bit set, so their first byte is large (`ff` for small negatives), and they sort *after* the positives. The fix is to **flip the sign bit**: XOR the value with `0x8000_0000_0000_0000` before writing it. Negative numbers then start with `7f` or below, and positive numbers with `80` or above (Figure 2.6, top).

![Integer keys before and after flipping the sign bit; the rules for transforming real keys](figures/ch02-key-numbers.svg)

*Figure 2.6. Top: written as plain big-endian two's complement, -2 and -1 sort after 0 and 1; flipping the sign bit repairs the order. Bottom: the three rules for real keys. (A key part also carries a tag byte, section 14.)*

**Reals.** An IEEE-754 double puts the sign first, then the exponent, then the fraction. For non-negative doubles, that layout already compares correctly as an unsigned integer: a larger exponent means a larger number, and for equal exponents a larger fraction does. For negative doubles the sign bit is set and the magnitude is stored directly, so more negative numbers have a *larger* bit pattern: the order is reversed. The standard transform (Figure 2.6, bottom):

```
function real_key_bits(x):                  # x is finite
    if x == 0: x = +0.0                     # makes -0.0 and 0.0 identical
    bits = the 64 bits of x as an unsigned integer
    if the sign bit of bits is set:         # negative
        bits = NOT bits                     # invert every bit: reverses the order
    else:
        bits = bits OR 0x8000_0000_0000_0000    # put non-negatives above negatives
    write bits big-endian
```

Check it: `-1.5` has bits `bff8...`, which inverts to `4007...`; `1.5` has bits `3ff8...`, which becomes `bff8...`. So `-1.5` < `1.5` in key order, as it should be.

The first line deserves a comment. In value encoding we kept the sign of zero. In key encoding `-0.0` and `0.0` compare **equal** as numbers (`-0.0 < 0.0` is false), and the rule "equal values have equal keys" means they must map to the same bytes. Without the canonicalization, an index would store `-0.0` and `0.0` as different keys and a lookup for `0.0` would miss a row holding `-0.0`.

**Booleans.** One byte: `00` for `false`, `01` for `true`.

### 12. Why you cannot just compare UTF-8 bytes (but nearly can)

For text, the natural idea is to use the UTF-8 bytes themselves. UTF-8 was designed so that comparing bytes gives the same order as comparing Unicode code points. So `"a" < "b" < "é" < "日"` falls out directly.

Two caveats are important. First, this is **code point order, not human order**. `"Z" < "a"` (uppercase letters sort before lowercase), and `"é"` sorts after `"z"`. A real database offers *collations*, rules like "case-insensitive English", which transform the string into a *sort key* with the same trick (this is what the Unicode Collation Algorithm does). ByoDB uses binary order only; "Going further" suggests collations as an exercise. Second, the same visible text can have more than one code point sequence (an `é` can be one code point or `e` plus a combining accent). ByoDB treats those as different strings. Normalization is, again, a topic for real systems.

### 13. Variable-length keys: the prefix problem

Now the real difficulty. Keys are compared as byte strings, and strings have variable length. The simplest encoding, the raw UTF-8 bytes, already orders single strings correctly, because byte-wise comparison treats a prefix as smaller: `"ab" < "abc"`. The trouble comes with **composite keys**: a key over `(name, id)` is the concatenation of the encoded columns, and the second column starts where the first ends. If a text column is written without any marker of its end, then `("ab", 9)` and `("abc", 1)` could produce bytes that compare in the wrong order, or even the same bytes, because the text and the following bytes bleed together. A text key part needs an **end marker**, and the marker must sort *below* every real continuation, so that `"ab"` still sorts before `"abc"` and before `"ab\0"`.

A zero byte is the smallest byte value, so it is the natural terminator. But a string may itself contain a zero byte (`"ab\0"` is legal), and it would then be mistaken for the end. The classic fix is **escaping**: write each zero byte inside the string as `00 ff`, and end the string with `00 00`, as Figure 2.7 shows.

![Three strings as keys: ab, ab followed by NUL, abc, and a composite key](figures/ch02-key-text.svg)

*Figure 2.7. Text keys. The terminator `00 00` sorts below the escape `00 ff`, which sorts below any ordinary continuation byte, so "ab" < "ab\0" < "abc". Below: a composite key, built by concatenating self-delimiting parts, each with a tag byte.*

Check the three strings the harness uses:

| String | Key bytes (text part only) |
|---|---|
| `"ab"` | `61 62 00 00` |
| `"ab\0"` | `61 62 00 ff 00 00` |
| `"abc"` | `61 62 63 00 00` |

Compare byte by byte. All three begin `61 62`. The third byte is `00`, `00`, `63`: so `"abc"` is largest. Then `"ab"` versus `"ab\0"`: the fourth bytes are `00` and `ff`, so `"ab"` is smaller. The order is `"ab" < "ab\0" < "abc"`, as the string order demands.

The cost is size: ordinary text grows by 2 bytes (the terminator), and text with many zero bytes can double. Real text rarely contains zeros, so the typical overhead is the 2 bytes.

FoundationDB's tuple layer uses the same escape (`00 ff`) with a one-byte `00` terminator; ByoDB spends a second byte to keep the argument simple. Other systems use different fixes: some pad every key to a fixed width, some store the length at the front and give up byte-wise order across different lengths (and then need a smarter comparator), and some compare with a custom function and accept the cost.

### 14. Composite keys and NULL

A **composite key** covers several columns, as in `CREATE INDEX ... ON t (a, b)` (chapter 10). Its order is lexicographic by column: compare `a`, and only if equal compare `b`. If every column's key part is self-delimiting and order-preserving, then **concatenating the parts gives an order-preserving key for the tuple**. That is the entire trick, and it is why section 13 insisted on terminators: a part must tell the comparison where it ends.

Fixed-width parts (integers, reals, booleans) are self-delimiting by construction. Text has its terminator. What remains is `NULL`. SQL leaves the position of NULL in an ordering to the implementation; ByoDB puts **NULL first**, which is also what chapter 16's `ORDER BY` will document. In a key every part starts with a **tag byte**: `00` for NULL, `01` for a present value. A NULL part is the tag alone. Since `00` is below `01`, NULL sorts before every value, and two NULLs compare equal in a key. (This is about *keys*, not about SQL's comparison: in a `WHERE` clause `NULL = NULL` is still not true, as chapter 15 explains.)

The tag costs one byte per column. An integer key part is therefore 9 bytes.

The final layout, for the composite `("ab", -1, NULL)` with types `TEXT, INTEGER, BOOLEAN`, is the one in Figure 2.7:

```
01  61 62 00 00     01  7f ff ff ff ff ff ff ff     00
tag text+term       tag integer -1 (sign flipped)    tag (NULL)
```

Two lists of values are only comparable if they have the same list of types, which is always the case for the keys of a single index.

## Performance

### 1. Space per row

The space a row occupies is the number the rest of the book depends on, because the number of rows per page is `floor(usable_page_bytes / (row_bytes + per_record_overhead))`. With the layout above:

```
row_bytes = ceil(n / 8)                                 # null bitmap
          + sum over non-NULL integers:   ceil(bits(zigzag(v)) / 7)   (at least 1)
          + 8 per non-NULL real
          + 1 per non-NULL boolean
          + sum over non-NULL text:       byte_length + varint_size(byte_length)
```

A worked example: `users(id INTEGER, name TEXT, score REAL, active BOOLEAN)` with an `id` under 8,192 (two bytes), a 20-byte name (21 bytes with its length), a real and a boolean:

```
1 (bitmap) + 2 + 21 + 8 + 1 = 33 bytes
```

A 4096-byte page with a 64-byte header and an 8-byte slot entry per record (chapter 4) holds `floor((4096 - 64) / (33 + 8)) = 98` such rows. A fixed-width design (a byte for each of the 4 null flags, an 8-byte integer, a 4-byte length prefix and the 20 name bytes, an 8-byte real and a 1-byte boolean) would use `4 + 8 + 24 + 8 + 1 = 45` bytes plus the 8-byte slot, which gives `floor(4032 / 53) = 76` rows per page. The compact design fits 29% more rows into each page, so a scan of a million-row table reads about 22% fewer pages.

At a larger scale the saving is easier to feel. A table of 100 million rows whose `INTEGER` ids average three varint bytes instead of eight stores 100,000,000 x 5 = 500 MB less, which is about 122,000 fewer 4 KiB pages to read on every full scan.

### 2. Varints and decode speed

Varints save space and cost CPU: a branchy byte loop instead of a load. For a column of small integers the loop executes once or twice and a modern CPU predicts the branch well. For a column of large values (nanosecond timestamps, 64-bit hashes) the loop executes nine or ten times, the space saving vanishes, and a fixed-width format is faster *and* no larger. Real systems therefore choose per column: Protocol Buffers uses varints for all integers; SQLite picks the smallest of several fixed widths per value and uses varints for record headers and rowids; PostgreSQL and InnoDB use fixed-width integers (with 4-byte or 8-byte column types) and offer smaller types if you know your data is small. ByoDB has a single integer type, which makes varints the right default.

### 3. Cost of reaching a column

To read column *k* sequentially costs *k* skips: for each preceding column, one varint scan or one text-length read. That is about *k* × 2 to 10 byte reads. With an offset table the cost is one table lookup, plus the cache cost of the table. For a typical row of a dozen columns and a query touching one or two of them, the saving is not large next to the cost of fetching the page, but for wide rows (50 columns and more) and CPU-bound scans it becomes the dominant per-row cost. This is the reason analytic databases use column stores and vectorized execution (chapter 15 discusses the idea).

### 4. Cost of keys

A key part costs one tag byte, plus 8 bytes for integers and reals, 1 for booleans, and `n + 2` bytes for text without zero bytes (worst case `2n + 2`). A key of one integer is 9 bytes. In a B+tree page of 4096 bytes whose entries are a 9-byte key plus a 4-byte child pointer (13 bytes), roughly 300 entries fit in an internal page, which is the *fanout* of the tree. Chapter 8 shows how little each extra key byte costs in height: with fanout 300, three levels address 27 million keys. With entries twice as long the fanout drops to about 150, and a fourth level is needed beyond about 3.4 million keys. Keeping keys short matters for the upper levels of the tree, which every lookup touches.

Comparing keys costs a `memcmp`: one pass over the bytes until the first difference, at most the length of the shorter key (9 bytes for an integer key, whose small values differ only in the last bytes), with no type dispatch. This is the performance argument for the whole key encoding.

### 5. What real systems do differently

- **SQLite** writes each record as a header of varints (a "serial type" per column that encodes both type and length) followed by the values. It decodes sequentially. Its index keys are compared by a function that decodes both records column by column, with collation support. This is flexible and slower than byte comparison. The experimental SQLite4, abandoned and never released, used an order-preserving key encoding much like this chapter's.
- **PostgreSQL** stores a 23-byte tuple header, a null bitmap, and values aligned to their natural boundary; variable-length values carry a 1-byte or 4-byte length header ("varlena"). Index comparison uses a per-type comparison function.
- **InnoDB (MySQL)** stores a null bitmap and variable-length field lengths (1 or 2 bytes) before the row data; key comparison uses a type-aware function. Its integer storage flips the sign bit and stores big-endian, as in section 11, for exactly the reason given above.
- **RocksDB and LSM-based stores** treat keys as raw byte strings and leave it to the layer above to design an order-preserving encoding, which is what this chapter does. FoundationDB's tuple layer and CockroachDB's key encoding are well-known examples.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

A **codec** (an encoder and a decoder for the four SQL types, for rows, and for keys) and five meta-commands that expose it. The codec has no state, touches no files, and uses no flags beyond those of chapter 1. You will call it from every later chapter, so write it as a module with a clean interface, not as code inside the command loop. The harness cannot tell which structure you chose.

### P.2 Types and literals

The type names are `INTEGER`, `REAL`, `TEXT`, `BOOLEAN`, written in upper case. A *type list* is type names joined by commas with no spaces: `INTEGER,TEXT,REAL`. The commands also accept one pseudo-type, `VARINT`, only in `.encode` and `.decode`: an unsigned 64-bit integer written as the unsigned varint of Appendix C.1.

The command name ends at the first space, as in chapter 1 (a tab right after the name makes an unknown command); after it, arguments are separated by one or more spaces or tabs. Type names and `NULL` are upper case only (`integer` is an unknown type, `null` is not a literal). Literals use the syntax of Appendix E.4, with one addition described below.

| Literal | Form | Notes |
|---|---|---|
| INTEGER | `42`, `-17`, `0` | Optional leading `-`, decimal digits. No `+`, no underscores. |
| REAL | `1.5`, `-0.25`, `1.`, `.5`, `1e3`, `2.5E-3`, `-0.0` | An integer literal such as `3` is also accepted where a REAL is expected, with the integer's value: `-0` is `0.0`, and only `-0.0` is negative zero (the harness accepts either sign for `-0`). |
| BOOLEAN | `true`, `false` | Lower case only. |
| TEXT | `'text'`, `'it''s'` | Single quotes; `''` is one quote. May contain spaces, `|` and any characters except newline. |
| TEXT, hex form | `x'6162'` | Lower-case hex of the UTF-8 bytes. This is the way to write a NUL character or a newline in a single-line request. `x''` is the empty string. |
| NULL | `NULL` | Upper case. Allowed in `.encode_row` and `.encode_key`, not in `.encode`. |

A TEXT literal is one argument even if it contains spaces. A quote must be followed by a space, a tab or the end of the request.

**Error classification** applies to every command in this chapter. Check in this order.

1. The wrong number of arguments (for `.encode_row` and `.encode_key`, a type list with no literals at all counts as this), a request whose arguments are not literals at all (`abc`, `nan`, `inf`, `Infinity`, `+5`, `1_000`, `TRUE`, an unterminated quote, a closing quote followed by more text, an odd number of hex digits in `x'...'` or in a hex argument, a hex argument with upper-case or non-hex characters): `ERR syntax`.
2. An unknown type name, a count of literals that differs from the count of types, or a well-formed literal that does not fit its type (`'x'` for INTEGER, `1.5` for INTEGER, `42` for TEXT, `1` for BOOLEAN, an integer outside the signed 64-bit range, a REAL that overflows to infinity such as `1e999`, `NULL` for a standalone `.encode`, a `x'...'` literal that is not valid UTF-8): `ERR type`.
3. Bytes that are not a valid encoding of the requested type (truncated, trailing bytes, a non-canonical or over-long varint, invalid UTF-8, a REAL that is NaN or infinite, a BOOLEAN byte other than `00` and `01`): `ERR type`.

An error response has no row lines, and the process keeps running.

### P.3 Value encodings

| Type | Requirement |
|---|---|
| `VARINT` | Unsigned LEB128, exactly as Appendix C.1. |
| `INTEGER` | The unsigned varint of the zigzag value, exactly as Appendix C.1. **Byte-exact.** |
| `BOOLEAN` | At most 1 byte. `true` and `false` differ. |
| `REAL` | At most 8 bytes. Must preserve every finite double exactly, including the sign of zero and subnormals. |
| `TEXT` | At most `n + varint_size(n)` bytes for `n` bytes of UTF-8 (so the empty string is at most 1 byte). Any string, including empty, any Unicode, and the NUL character. |

All five are self-delimiting. For `.decode`, the hex must be exactly one encoded value: truncated input and trailing bytes are both errors. The text forms of decoded values are in P.7.

Because only INTEGER and VARINT are byte-exact, the harness cannot compare your `REAL`, `BOOLEAN` or `TEXT` bytes with any particular bytes; it checks round trips, the size limits above, and that distinct values give distinct bytes. The book's recommendation (section 3) satisfies all of them.

### P.4 Row encoding

An encoded row for a type list of `n` columns must satisfy:

1. **Round trip.** `.decode_row` of `.encode_row` returns the original values, for any combination of values and NULLs.
2. **Size budget.** For a row with values `v1 ... vm` that are not NULL, the encoded size is at most

   ```
   ceil(n / 8)  +  the sum of the sizes allowed in P.3 for each non-NULL value
   ```

   with INTEGER sizes taken as the exact zigzag varint length. In particular, an all-NULL row of `n` columns takes at most `ceil(n / 8)` bytes, and a NULL column costs no bytes beyond its bit.
3. **Strict decoding.** `.decode_row` rejects bytes that are shorter than the schema needs, and rows with bytes left over after the last column (`ERR type`).

The layout in section 8 (bitmap, then values) meets the budget and is recommended.

### P.5 Key encoding

For a type list `T` and two value lists `a` and `b` of that list, with NULL smaller than every other value and values compared in their natural order (numbers numerically, text by its UTF-8 bytes, `false < true`, columns left to right):

1. `a < b` if and only if `hex(key(a)) < hex(key(b))`, comparing hex strings character by character (equivalent to comparing the bytes, with a shorter string smaller than a longer one it is a prefix of).
2. `a = b` if and only if the keys are identical. In particular `-0.0` and `0.0` give identical keys.
3. **Size budget.** At most one tag byte per column, plus 8 for an INTEGER or REAL, 1 for a BOOLEAN, and `2n + 2` for a TEXT of `n` bytes; a NULL column costs no more than its tag byte.

The layout in sections 11 to 14 meets all three and is recommended. Nothing in this chapter decodes a key. The recommended layout is nevertheless invertible (except that `-0.0` comes back as `0.0`), and chapter 10 uses that for covering lookups, so keep the transforms reversible.

### P.6 Sizes at a glance

| What | Allowed size in bytes |
|---|---|
| `.encode INTEGER v` | exactly `ceil(max(1, bits(zigzag(v))) / 7)` |
| `.encode BOOLEAN` | 1 |
| `.encode REAL` | 8 |
| `.encode TEXT` of `n` bytes | `n + varint_size(n)` |
| `.encode_row` | `ceil(n / 8)` plus the value sizes of the non-NULL columns |
| `.encode_key` | per column: 1 + (8, 8, 1, or `2n + 2`), or just 1 for NULL |

### P.7 Meta-commands

All commands answer with zero or one row line and one status line.

| Request | Response |
|---|---|
| `.encode <TYPE> <literal>` | `\| <hex>` then `OK`. `TYPE` is one of the four types or `VARINT`. For `VARINT` the literal must be an integer from 0 to 2^64 - 1. |
| `.decode <TYPE> <hex>` | `\| <value>` then `OK`. The value is in row-cell format (see below). For `VARINT` it is the decimal number. |
| `.encode_row <T1,T2,...> <lit1> <lit2> ...` | `\| <hex>` then `OK`. Exactly one literal per type; `NULL` is allowed. |
| `.decode_row <T1,T2,...> <hex>` | One row line with one cell per type, `\| <c1>\|<c2>...`, then `OK`. |
| `.encode_key <T1,T2,...> <lit1> <lit2> ...` | `\| <hex>` then `OK`. One literal per type; `NULL` allowed. |

The hex in a response is lowercase with no separators and no `0x` prefix. A hex argument is lowercase with an even number of digits; it can be of any length, but every request line must stay within what chapter 1 requires (at least 1 MiB).

Cells in a decoded row use the row format of Appendix E.2: INTEGER in decimal; REAL in the shortest decimal form that reads back as the same double (the harness compares REALs with a relative tolerance of 1e-9, but also checks that `-0.0` is printed with its minus sign, as `-0.0`); BOOLEAN as `true` or `false`; TEXT with `\\`, `\|` and `\n` escapes; NULL as `\N`. A text value that contains a NUL character is printed with that NUL character in the line.

There are no new flags and no new `.stats` keys. The five commands must keep working in every later chapter, and they never touch the data directory.

### P.8 Example sessions

```
> .encode VARINT 300
| ac02
OK
> .encode INTEGER -1
| 01
OK
> .encode INTEGER 150
| ac02
OK
> .decode INTEGER ffffffffffffffffff01
| -9223372036854775808
OK
> .decode VARINT 8000
ERR type: non-canonical varint
> .encode REAL 1e999
ERR type: REAL out of range
> .encode REAL nan
ERR syntax: not a literal: nan
> .encode INTEGER NULL
ERR type: NULL has no standalone encoding
```

Rows. The bytes after the first one depend on your layout choices for REAL, BOOLEAN and TEXT; what follows is the book's layout:

```
> .encode_row INTEGER,TEXT,REAL,BOOLEAN 300 'ann' NULL true
| 04d80403616e6e01
OK
> .decode_row INTEGER,TEXT,REAL,BOOLEAN 04d80403616e6e01
| 300|ann|\N|true
OK
> .encode_row INTEGER,TEXT 1
ERR type: 2 types but 1 literals
```

Keys, with the book's layout:

```
> .encode_key INTEGER -2
| 017ffffffffffffffe
OK
> .encode_key TEXT 'ab'
| 0161620000
OK
> .encode_key TEXT x'616200'
| 01616200ff0000
OK
> .encode_key TEXT,INTEGER,BOOLEAN 'ab' -1 NULL
| 0161620000017fffffffffffffff00
OK
```

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 2
```

Use `--through 2` to include chapter 1. The tests are in `harness/chapters/ch02/`. Four `.dbt` scripts show exact requests and responses; two Python files hold the randomized tests.

| Test | What it checks |
|---|---|
| `varint` | The Appendix C.1 table of unsigned varints, encoding and decoding. |
| `varint_errors` | Truncated, non-canonical, 11-byte and overflowing varints, negative and oversized values, trailing bytes: all `ERR type`. |
| `integer` | The zigzag table of section 5, both directions, including `INT64_MIN` and `INT64_MAX`. |
| `errors` | The classification of P.2: syntax versus type errors for every command, and the process survives. |
| `varint_matches_appendix_c_random` | About 600 seeded random unsigned values of every bit length encode to exactly the model's bytes and decode back. |
| `integer_is_zigzag_varint_random` | The same for signed integers. |
| `boolean_round_trip`, `real_round_trip`, `text_round_trip` | Round trips of edge cases and random values: both booleans; the sign of zero, subnormals, extremes, random bit patterns; empty, quoted, multi-byte, NUL-containing and 300-byte strings. Size budgets hold, and distinct values encode differently. |
| `real_accepts_integer_and_odd_literal_forms` | `3`, `1.`, `.5`, `1e3`, `-0` and friends. |
| `text_literal_forms` | The `''` escape, `x'..'` literals, NUL and newline text, spaces inside quotes. |
| `standalone_size_budgets` | One-byte integers for -64 to 63, two bytes for 64 to 8191, ten for `INT64_MIN`. |
| `nan_and_infinity_are_rejected` | `nan`, `inf`, `Infinity` are syntax errors; `1e999` and a 400-digit number are type errors. |
| `scalar_decoders_reject_damage` | Truncated and over-long INTEGER bytes; malformed hex arguments. |
| `row_round_trip_random` | 500 random rows of up to 20 mixed columns with 30% NULLs, plus rows of 8, 9, 16, 17, 63, 64 and 65 columns (bitmap byte boundaries): exact decode, exact row-line text, size budget. |
| `all_null_rows_are_header_only` | An all-NULL row of up to 255 columns takes at most `ceil(n / 8)` bytes. |
| `rows_of_small_integers_are_compact` | 40 small integers fit in `5 + 40` bytes. |
| `row_errors` | Arity and type mismatches; truncated rows, trailing bytes, wrong schema. |
| `large_text_value` | A 200,000-character text round-trips as a value and inside a row within the timeout. |
| `integer_keys_are_ordered`, `real_keys_are_ordered`, `boolean_keys`, `text_keys_are_ordered` | About 4,000 random pairs per type, drawn partly from edge values (`INT64_MIN`, the sign boundary, subnormals, huge magnitudes, prefix strings and NUL characters). For each pair `a < b` must match `hex(key a) < hex(key b)`, and `a = b` must match equal keys. Lists sorted by value must give strictly increasing keys. |
| `negative_zero_equals_zero` | `-0.0` and `0.0` have identical keys. |
| `text_prefix_cases` | `"ab" < "ab\0" < "abc"`, and the same inside composite keys. |
| `null_sorts_before_every_value` | NULL is smallest for every type. |
| `composite_keys_random` | Random type lists of one to four columns, values drawn from small pools so that early columns often tie. |
| `composite_leftmost_prefix_property` | Sorting by key equals sorting by tuple. |
| `key_size_budget`, `key_errors` | The size limit of P.5 and the error classification. |

Chapter 2 has no I/O counters yet, since `.stats` arrives in chapter 3. The performance checks here are the size budgets: they are the measurable form of the formulas in the Performance section, and they are deterministic. The timing checks are only the generous per-command timeouts.

### Debugging tips

- **A key-order test fails with a pair of values.** Look at the two keys it prints. The first differing byte shows which rule is wrong. If negative integers come after positive ones, you forgot the sign flip. If strings with the same prefix are misordered, check the terminator and escape. If `-0.0` fails, canonicalize it.
- **A round-trip test fails for one value.** Run that value through `.encode` and `.decode` by hand. Values of exactly 7, 14, 21 bits of magnitude (and one bit above) catch most varint boundary errors. Always test `INT64_MIN`.
- **Size budget failures** mean your layout is larger than the book's. Typical causes: a fixed-width length prefix, a byte per NULL flag instead of a bit, or padding.
- **Decoder tests fail** when your decoder is too lenient. Remember that trailing bytes, truncation and non-canonical varints are errors.
- **Output with a text containing a NUL**: some languages end a string at the first NUL when printing. Write the bytes with their length.
- As in chapter 1, `--verbose`, `--seed N` and `--keep-data` help, and a failure prints its seed.

When all 30 tests of chapter 2 pass (and the 18 of chapter 1 still do), you are done.

## Going further

These are optional and untested.

- **Offset-table rows.** Add an offset table after the bitmap and measure the extra space and the time to read the last column of a 40-column row.
- **Bit-packed booleans.** Store BOOLEAN columns in the bitmap itself, one bit each, and measure the space for a table of eight booleans.
- **Fast varints.** Decode a varint with a single 64-bit load and a few bit operations instead of a loop, and measure the speedup on random data.
- **Prefix and delta encoding.** In sorted key pages, adjacent keys share long prefixes. Design a scheme that stores only the difference (chapter 8 will show where it helps).
- **Collations.** Add a `TEXT` variant with a case-insensitive sort key (lowercase the text, then escape and terminate as before) and consider what must happen to uniqueness.
- **Decimal types.** Add an exact decimal type and design its key encoding (the sign, then the exponent adjusted for sign, then the digits).
- **Reading.** The SQLite file-format documentation ("Record Format") is a short, readable description of a varint-based row encoding. Protocol Buffers' encoding guide covers LEB128 and zigzag. For key encoding, read the FoundationDB tuple layer specification and the description of CockroachDB's key encoding. Graefe's *Implementing Sorting in Database Systems* (ACM Computing Surveys, 2006) discusses "normalized keys", the same idea applied to sorting, and Bayer and Unterauer's *Prefix B-Trees* (1977) is the classic on shortening keys inside an index.
