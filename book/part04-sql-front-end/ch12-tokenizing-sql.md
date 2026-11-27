# Chapter 12. Tokenizing SQL

## Where we are

![The ByoDB architecture with the SQL front end layer highlighted](figures/ch12-architecture.svg)

*Figure 12.1. The ByoDB architecture. This chapter starts the SQL front end, the layer that turns text into something the engine can run.*

For eleven chapters you have talked to your database in meta-commands: `.heap insert 68656c6c6f`, `.btree range t 10 20`, `.index create ix t a,b unique`. They are easy to parse (split on spaces, look at the first word) and they let the harness poke one layer at a time. They are also nothing a person would want to type. Everything below the front end already works, so Part IV builds the layer that accepts the language people actually use:

```
SELECT name FROM users WHERE id >= 10 ORDER BY name
```

This chapter does the first third of that job. A **tokenizer** (also called a lexer or scanner) reads the characters of one SQL statement and cuts them into **tokens**: the smallest pieces that carry meaning, such as a keyword, a name, a number, a string or an operator. Chapter 13 will arrange the tokens into a tree and chapter 14 will check the tree against the catalog. Nothing in this chapter touches a page: the tokenizer is a pure function from text to a list, and it is the first piece since chapter 2 that you can write and test without a disk. Its project is `.tokens`, a meta-command that prints the token list so the harness (and you) can see exactly what your lexer decided.

## Goals

By the end of this chapter you will be able to:

- explain what a token is, why a parser works on tokens and not on characters, and where the line between lexing and parsing falls;
- write a **single-pass, linear-time** scanner that picks its action from the next character and never backs up;
- apply the **longest-match** rule to operators and numbers, and use a small finite automaton for numeric literals;
- implement SQL's quoting rules: case-folded identifiers, quoted identifiers, `''` inside strings, and two kinds of comments;
- report a lexical error with the exact line and column of the offending text;
- argue why lexing costs almost nothing next to a single page read, and what would make it quadratic.

## Concepts

### 1. Why a front end starts with a tokenizer

A parser could, in principle, read characters directly. It would then have to answer questions like "is the `-` at this position the start of a comment, a minus sign or part of a number?" at every step of every grammar rule. Splitting the work in two keeps each half simple.

- The **tokenizer** knows about characters: white space, quotes, digits, the shape of a number. It does not know what a `SELECT` statement is.
- The **parser** knows about grammar: a `WHERE` clause follows a `FROM` clause. It does not know that `>=` is two characters long, that `--` starts a comment, or that `'it''s'` is one string.

![The front end as three stages; the tokenizer is highlighted and turns SQL text into a list of tokens](figures/ch12-pipeline.svg)

*Figure 12.2. The tokenizer reads text once and produces tokens; the parser (chapter 13) and the binder (chapter 14) never look at characters again.*

The interface between the halves is small: a **token** is a kind plus a piece of text. Everything the tokenizer discards, white space and comments, is by definition irrelevant to the grammar, and everything it keeps is already classified. A parser that gets `KEYWORD FROM` does not care whether the source said `from`, `FROM` or `From`.

A tokenizer does three jobs at once, and a good one does them in a single left-to-right pass:

1. **Group** characters into tokens (`1`, `.`, `5` become `REAL 1.5`).
2. **Classify** each token (`select` is a keyword, `users` is a name).
3. **Normalize** what the grammar should not have to know (fold identifier case, remove the quotes and doubled quotes of a string).

It also **locates**: when something is wrong, it must say where, in the line and column the person typed.

### 2. The tokens of ByoDB SQL

The SQL subset that chapter 13 parses needs eight kinds of token.

| Kind | What it is | Token text | Examples of source |
|---|---|---|---|
| `KEYWORD` | a reserved word | the word in capitals | `select`, `FROM`, `Not` |
| `IDENT` | a name: table, column, index, alias, function | the name, case-folded unless quoted | `users`, `Users`, `"Order"` |
| `INTEGER` | a whole-number literal | the digits as written | `42`, `007` |
| `REAL` | a number with a fraction or exponent | the text as written | `1.5`, `.5`, `1.`, `1e-3` |
| `STRING` | a text literal | the value, quotes removed | `'ann'`, `'it''s'` |
| `OP` | an operator | the operator | `<=`, `<>`, `+`, `*` |
| `PUNCT` | a punctuation mark | the character | `(`, `)`, `,`, `;`, `.` |
| `EOF` | the end of the input | none | (always last) |

Three design decisions in this table deserve a sentence each, because other systems choose differently.

**Numbers keep their text.** The tokenizer does not convert `1.5e3` to a number. Converting needs a range check (is `9223372036854775808` an `INTEGER`?) and a decision about rounding, and both are semantic questions with error messages that talk about types, so they belong to the binder. The tokenizer only decides where a number starts and ends and whether it has a fraction or an exponent. The same applies to the sign: `-5` is the operator `-` followed by `INTEGER 5`. If the lexer glued the sign on, `a-5` would become `a` followed by `-5` and no longer subtract, a classic bug. Negative literals are the parser's business.

**Strings carry their value.** A string token's text is the content with the quotes removed and `''` replaced by `'`, because the parser should never see escape syntax. This is the one place where the token text is not the source text. Quoted identifiers behave the same way.

**`*` and `.` are not special.** `*` is an `OP` and `.` is `PUNCT`, whether they appear in `SELECT *`, in `COUNT(*)`, in `t.*` or in `a.b`. A tokenizer that tried to tell "star as multiplication" from "star as wildcard" would need to know the grammar. Longest match (section 6) and context-free rules keep the lexer ignorant of the parser, which is the point of the split.

### 3. Words: keywords, identifiers and case

A **word** is a letter or underscore followed by any number of letters, digits and underscores. ASCII only: `[A-Za-z_][A-Za-z0-9_]*`. The tokenizer reads the whole word, then asks one question: is it a keyword?

**Keywords** are the words the grammar uses as punctuation: `SELECT`, `FROM`, `WHERE`, `ORDER`, `BY`. SQL is case-insensitive for them, so `select`, `SELECT` and `SeLeCt` are the same keyword, and the token prints it in capitals. ByoDB reserves 57 words (the full list is in P.3.3 and in Appendix A). They are exactly the words the statements of the SQL subset need (the grammar is in chapter 13 and Appendix B), including the four type names, `NULL`, `TRUE` and `FALSE`. A reserved word cannot be used as a table or column name without quoting; that is the price of keeping the grammar simple, and it is the standard trade (real databases reserve more words, not fewer, and each also keeps a longer list of "non-reserved" words that work in some positions).

The function names `COUNT`, `SUM`, `MIN`, `MAX` and `AVG` are deliberately **not** keywords. To the grammar a function call is `IDENT (`, and chapter 14 will look up the name. If they were keywords, a column called `count` would need quotes for no benefit.

**Identifiers** are all other words. SQL treats an unquoted identifier as case-insensitive, which requires picking one canonical form. The standard folds to upper case; PostgreSQL folds to lower case, and so does ByoDB. `Users`, `USERS` and `users` all become `IDENT users`, and from this point on the rest of the database compares names with plain byte equality. (Chapter 7's catalog is case-sensitive and never folds, because it did not have a tokenizer yet; the folding happens here, before names reach it.)

**Quoted identifiers** are the escape hatch. Inside double quotes any characters are allowed (spaces, punctuation, non-ASCII, even a keyword), the case is kept, and a doubled `""` stands for one `"`. `"Order"` is `IDENT Order`, `"say ""hi"""` is `IDENT say "hi"`. A quoted identifier is never a keyword, and an empty one, `""`, is an error: a name must have at least one character.

The lookup "is this word a keyword" runs once per word in the input, so it should be cheap (Performance 3). Semantically it is a set-membership test on the upper-cased word.

### 4. Numbers

A numeric literal in ByoDB has this shape:

```
number   = digits [ "." [ digits ] ] [ exponent ]
         | "." digits [ exponent ]
digits   = one or more of 0 1 2 3 4 5 6 7 8 9
exponent = ( "e" | "E" ) [ "+" | "-" ] digits
```

So `42`, `007`, `1.`, `1.5`, `.5`, `1e3`, `1E-3`, `1.5e+10` and `.5e2` are numbers, and `1.e2` is too (a dot with no digits after it, then an exponent). The token is `INTEGER` when the text is only digits and `REAL` otherwise. There is no hexadecimal, no underscore separator (`1_000` is an error, not a number), no `+` sign and no `Infinity` or `NaN`: chapter 2 rejected NaN as a value, and there is no literal syntax that could produce it.

The easiest way to get the grammar exactly right is to draw it as a finite automaton and implement the picture. Each state means "what the scanner has seen so far", and each arrow is "the next character".

![A state machine for numeric literals: start, integer digits, dot, fraction, leading dot, exponent marker, exponent sign, exponent digits](figures/ch12-number-states.svg)

*Figure 12.3. The number automaton. States with a double ring may end a number; the others may not. `L` (a leading dot) and `E`, `S` (an exponent without digits yet) are the states that make `.` alone, and `1e`, not numbers.*

Three consequences follow from the picture, and each is a place where first implementations go wrong.

- **A dot alone is punctuation, not the start of a number.** The scanner enters state `L` only when the dot is followed by a digit. `t.c` is `IDENT t`, `PUNCT .`, `IDENT c`, and `1 . 5` is `INTEGER 1`, `PUNCT .`, `INTEGER 5`.
- **The scanner stops at the first character that cannot extend the number.** `1..2` is `REAL 1.` then `REAL .2`; `1.2.3` is `REAL 1.2` then `REAL .3`. Longest match applies (section 6): the first token takes as much as the automaton allows.
- **A number glued to a word is malformed.** Once the automaton stops in an accepting state, the next character must not be a letter, a digit or an underscore. `12abc`, `0x1F`, `3_000`, `1e` (the automaton accepts `1`, then sees `e` that does not lead to a number) and `1e5e5` are all errors. Real systems differ here: older PostgreSQL versions lexed `12abc` as `12` then `abc`, so `SELECT 12abc` silently meant `SELECT 12 AS abc` (version 15 made it an error), and SQLite reports an unrecognized token. ByoDB reports the problem in the lexer instead, because it is the one place that can say "this looks like a number but is not one" at the right column.

The error position is the **first character of the literal**, not the offending letter (P.4).

### 5. Strings

A string literal starts with a single quote and ends at the next single quote that is not doubled. Inside, a doubled `''` stands for one quote, and everything else is literal: spaces, `--`, `/*`, `;`, `|`, backslashes, newlines, any UTF-8.

```
'ann'        value: ann
'it''s'      value: it's
''''         value: '          (open, doubled quote, close)
''           value: empty string
'-- no'      value: -- no      (a string swallows comment markers)
```

There are **no backslash escapes**. In standard SQL, `'a\nb'` is a string of four characters. MySQL (by default) and C-like languages read `\n` as a newline, which is a frequent source of both bugs and injection holes, so ByoDB follows the standard and gives backslash no meaning at all. (The protocol layers add their own escapes, which section 9 sorts out.)

A string may contain a newline; how one reaches the tokenizer is explained in Concepts 7.

A string that reaches the end of the input without a closing quote is an error located at its **opening** quote. That is where a human would look: the closing quote is missing, so any position after the opening one is a guess.

### 6. Operators, punctuation and longest match

Operators are few: `=  <>  !=  <  <=  >  >=  +  -  *  /  %`. Punctuation is five characters: `( ) , ; .`. Four of the operators have two characters, and they create the first real lexical decision: when the scanner sees `<`, it must look one character ahead. `<=` and `<>` are single tokens; `<` is a token only when neither follows.

The rule that makes this unambiguous everywhere is **longest match** (also called maximal munch): at each position, take the longest token that any rule allows. `a<=b` is `a`, `<=`, `b`; `a<>=b` is `a`, `<>`, `=`, `b` (the lexer does not go back to try `<` then `>=`); `a==b` is `a`, `=`, `=`, `b` (there is no `==`, so each `=` stands alone and the parser will complain). The same rule resolved the numbers of section 4.

![Four inputs showing the tokens longest match produces: <>=, 1.5.5, a--b and 'a''b'](figures/ch12-longest-match.svg)

*Figure 12.4. Longest match on four inputs. In each case the scanner never backs up: it decides at the first character and takes everything that belongs.*

Longest match has a price, and it appears in the places the tokenizer cannot fix. `a!=b` is fine, but a lone `!` is not a token, so `a ! = b` is an error: the `!` has no meaning on its own. `||`, `&`, `~`, `^`, `:`, `?`, `$`, `@`, `#`, `[`, `{`, the backtick and every non-ASCII character outside strings, quoted identifiers and comments are also errors. `!=` is kept as `!=` in the token text; it is the parser's job to know that it means the same as `<>`.

### 7. Comments and white space

White space is space, tab, carriage return and line feed. The tokenizer skips it and emits nothing. It matters in exactly one way: it separates tokens that would otherwise merge (`1 2` is two numbers, `12` is one).

Two comment forms exist, and both count as white space.

- A **line comment** starts with `--` and runs to the end of the line.
- A **block comment** starts with `/*` and ends at the first `*/` after it. **Block comments do not nest.** `/* a /* b */ c */` is the comment `/* a /* b */` followed by the tokens `c`, `*`, `/`. PostgreSQL nests block comments; MySQL and SQLite do not. ByoDB takes the simple rule because it keeps the comment scanner a single `find`.

The one subtlety is the order of the checks. A minus sign and a comment start both begin with `-`; the scanner must test for `--` **before** it decides the character is the operator `-`, and `/*` before the operator `/`. That is why `a--b` is the identifier `a` followed by a comment, and `a - -b` is `a`, `-`, `-`, `b`. It also explains why `1--2` is just `INTEGER 1`. A comment that is unterminated is an error at its `/*`. An unterminated line comment is not an error: the end of the input ends it.

Since a statement arrives on a single line, a line comment can only be the last thing on the line, and a real newline never reaches the tokenizer through the normal protocol. The `\n` escape of `.tokens` (P.2) exists so that the harness can test multi-line input anyway.

### 8. The scanner loop

Now the pieces can be put together. The tokenizer keeps one number, the **cursor**: the index of the next unread character. Each iteration looks at the character under the cursor, chooses a scanner, and the scanner advances the cursor past what it consumed.

![A table mapping the first character of the unread text to the scanner that runs and the token it produces](figures/ch12-dispatch.svg)

*Figure 12.5. One look at the next character decides everything. Only the comment, number and operator rows look past the first character, and the two comment rows must be tested before the operators.*

```
function tokenize(text):
    tokens = []; i = 0
    while i < length(text):
        c = text[i]
        if c is white space:                      i += 1
        else if text[i..i+2] == "--":             i = index of next newline, or end
        else if text[i..i+2] == "/*":
            j = index of "*/" at or after i+2
            if none: error("unterminated comment", at i)
            i = j + 2
        else if c is letter or "_":               (kind, word, i) = scan_word(text, i); emit
        else if c is digit, or "." before a digit: (kind, lexeme, i) = scan_number(text, i); emit
        else if c == "'":                         (value, i) = scan_quoted(text, i, "'"); emit STRING
        else if c == '"':                         (name, i) = scan_quoted(text, i, '"'); emit IDENT
        else if c is one of ( ) , ; .             emit PUNCT c; i += 1
        else if two-character operator at i:      emit OP; i += 2
        else if c is one of = < > + - * / %:      emit OP c; i += 1
        else:                                      error("unexpected character", at i)
    emit EOF
    return tokens
```

Three properties of this loop matter later.

1. **The cursor only moves forward.** Every branch either advances `i` by at least one or raises an error. There is no backtracking, no lookahead beyond two characters, and no state kept between tokens. This is why lexing is linear in the input (Performance 1).
2. **The first character determines the scanner.** Only three choices peek at one more character: the comment rows (`--`, `/*`, tested before the operators), a `.` followed by a digit, and the two-character operators. Every other row of Figure 12.5 is chosen by the first character alone, so the loop is a `switch` on a character class, and a table of 128 entries makes it a single memory read.
3. **Errors stop the scan.** The first error ends the tokenization and nothing after it is examined. Reporting several errors per statement is a parser concern (it needs recovery rules); a lexer just says where the first one is.

`scan_quoted` is the one scanner worth spelling out, because it is where `''` is handled. It looks for the next quote, and if that quote is immediately followed by another, it keeps one of them and continues; otherwise the string ends. Searching for the next quote with a library routine (rather than character by character in the interpreter of your language) is the right granularity.

### 9. Errors, positions and three layers of escaping

A lexical error carries a **position**: the line and column where the offending token starts. Both count from 1. The **line** increases by one at every line feed. The **column** is the number of characters since the last line feed, plus one, and it counts *characters*, not bytes: in `'日本' é` the `é` is the sixth character but starts at the tenth byte (byte offset 9), and it is column 6; a lexer that counts bytes would say column 10. A tab counts as one column. Counting bytes is the classic mistake in a UTF-8 system, and the harness tests for it.

![Two examples of positions: an unterminated string at 2:3 in a three-line input, and an unexpected character at column 6 after two multi-byte characters](figures/ch12-positions.svg)

*Figure 12.6. Positions count lines and characters from 1. The error for an unterminated string is the opening quote, not the end of the input.*

Which position does each error report? One rule covers all of them: **the position where the token that failed would have started.** Section P.4 lists them. The consequence for implementers is that the tokenizer must remember where a token began until the token is complete (or has failed), which is natural, since it needs the start anyway to take the lexeme.

The cheap way to compute a position is **after** the fact: when an error happens, count the line feeds before the failing offset and subtract the offset of the last one. This costs O(n) once, on the error path. Tracking a line and column for every token as you go costs a little on every character and is not needed, since valid statements never ask for positions. (Real systems that report positions for *semantic* errors, chapter 14, store the start offset in every token and do the same computation on demand.)

Finally, `.tokens` is a command on a line, and its output is lines, so three layers of escaping meet in one example. Take the SQL string `'a''b|c\d'`, a string whose value contains a quote, a pipe and a backslash:

![One string shown as the request line, the SQL text, the token value, and the output row, with the rule that links each stage to the next](figures/ch12-escapes.svg)

*Figure 12.7. Escaping layers. The request-line escape (P.2) and the row escape (chapter 1's response framing) are protocol rules; the doubled quote is SQL.*

1. **The request line.** A request is one line, so a newline inside SQL cannot be typed. `.tokens` therefore reads `\n` as a newline and `\\` as one backslash in its argument. In the figure the backslash was typed doubled.
2. **The SQL string rule.** The tokenizer turns `''` into `'`.
3. **The row rule.** Output rows escape `\`, `|` and newline, as every row in the book does. The pipe in the value becomes `\|` and the backslash `\\`.

The harness applies the inverse of rule 3 when it reads the row, so the cell it sees is the token text. When a test fails on a string with a backslash, check which layer is wrong before you check the tokenizer.

## Performance

A tokenizer has no pages, no pool and no log, so this chapter's performance section is about CPU and memory, with one question to keep in view: *how much does lexing cost a query?* Almost nothing, and the interesting part is why, and what could change that.

### 1. Linear time, and how to lose it

A correct scanner does a constant amount of work per character: it looks at the character, picks a branch, advances. The total time is `O(n)` for a text of `n` characters, with a small constant (a few nanoseconds per character in a compiled language, tens in an interpreted one). That is the whole algorithm, and the cursor of section 8 is why: nothing the scanner has already passed is looked at again.

It takes some effort to make a tokenizer quadratic, but the ways are instructive, and the harness tests each of them with 1 MB inputs.

| Mistake | Why it is quadratic | Input that exposes it |
|---|---|---|
| Rebuilding a string with `value = value + char` while reading a literal | each append copies the whole value so far (in languages with immutable strings) | one 1 MB string |
| Slicing the rest of the text, `rest = rest[1:]`, after every token | each slice copies the remainder | 300,000 small tokens |
| Computing line and column for every token by counting from the start | each count rereads the text so far | many tokens on many lines |
| A regular expression with backtracking for strings or comments | an unterminated item makes the engine retry from every position | 1 MB with no closing quote |
| Searching for `*/` from the start of the text, not from after the `/*` | each comment rescans the earlier text | 200,000 short comments |

![Two bar charts of the work per token for eight tokens: constant for a single cursor, growing with each token for a scanner that recomputes its position](figures/ch12-linear-scan.svg)

*Figure 12.8. One cursor does `n` units of work in total. A scanner that recomputes its position from the start does about `n^2 / 2`, so a statement 1,000 times longer costs a million times more.*

Why test with a megabyte when real statements are a hundred bytes? Because the one place where SQL text is large is a bulk `INSERT ... VALUES (...), (...), ...` with thousands of rows, and because an adversary may send anything. A quadratic lexer is a denial-of-service hole: a 1 MB request taking minutes ties up the single-threaded engine for everyone. The harness's bound is generous (the timeout of a test run) and a second test checks the ratio: eight times the input must cost less than 25 times the time, while a quadratic scanner costs 64 times.

### 2. Avoiding copies

A token needs its text. The cheap representation is not a copy but a **slice**: the start offset and length (or two offsets) into the original text. With it, a token is `(kind, start, length)`, which fits in 12 to 16 bytes, and the scan allocates nothing per token. Copying each lexeme into its own string costs an allocation and a copy per token; for the 1 MB statement of 666,000 tokens that is far more memory traffic than the text itself.

Two kinds of token cannot be a plain slice. A string with `''` inside, and a quoted identifier with `""`, have a value that differs from the source. Handle them lazily: scan to find the end and record whether a doubled quote was seen; build the unescaped value only when the token's text is asked for, and share the slice when no doubled quote occurred (the common case). Case folding of identifiers works the same way: fold only if the slice contains an upper-case letter.

The harness, which prints every token, forces you to produce all the text anyway. The saving matters when the next stage can work on slices (a parser comparing a keyword token against a constant needs only the kind).

### 3. Keyword lookup

Every word goes through "is this a keyword?". The options form a small hierarchy.

| Method | Cost per word | Notes |
|---|---|---|
| Linear scan of the 57 keywords | up to 57 comparisons | fine for a toy; the slowest |
| Hash map from upper-cased word to kind | one hash of the word, one comparison | the usual choice (SQLite generates its table at build time); allocates if you upper-case into a new string |
| Switch on length, then on the first letter, then compare | 1 to 3 comparisons | fast; tedious to maintain |
| Perfect hash (a hash function with no collisions on this fixed set) | one hash, one comparison | generated by a tool such as gperf; PostgreSQL does this since version 12 |
| Trie or a hand-written state machine | one step per character | no hashing at all; the most code |

Two cheap filters help whatever you pick. Keywords are 2 to 8 characters long, so a word longer than 8 characters is an identifier without a lookup. And compare case-insensitively without allocating: fold bytes one at a time into a small fixed buffer.

For a 100-byte statement with 15 words the choice is invisible. It becomes measurable only on very long statements, and the honest advice is: write the map, measure, and only then reach for something else (Going further).

### 4. Memory

Token storage is proportional to the number of tokens, not their text: at 16 bytes per slice token, the 666,000 tokens of a 1 MB `SELECT 1, 1, 1, ...` take about 10 MB, ten times the input. That is the first cost of lexing everything up front, and it suggests the alternative design: a **pull** lexer that the parser asks for one token at a time, holding a few tokens of lookahead. It uses constant memory, and PostgreSQL's parser works this way. ByoDB's `.tokens` returns the whole list because it must print it, and chapter 13's parser is free to either call the same function or pull; the observable behavior is the same.

### 5. How much lexing costs a query

Chapter 1 gave the numbers: a page read from an SSD takes on the order of 100 microseconds, a main-memory access about 100 nanoseconds. A typical statement of 100 characters is tokenized in a few microseconds even in a slow language. A single cold page read is therefore worth lexing dozens of such statements (hundreds in a compiled language). Parsing and planning (chapters 13 and 18) cost more than lexing but are also rarely the bottleneck; what dominates a real system's CPU time for small queries is **repeating** that work. That is what **prepared statements** fix: lex, parse and plan once, then execute many times with different parameters. Chapter 13 discusses them without building them; the token stream is the cache key, in a sense, because two statements with the same tokens are the same statement.

The one case where lexing matters is bulk loading by SQL: PostgreSQL's `COPY` and MySQL's `LOAD DATA` exist partly to avoid lexing a million `INSERT` statements (ByoDB's subset has no such command).

### 6. What real systems do

- **PostgreSQL** generates its scanner with `flex` (`scan.l`), folds unquoted identifiers to lower case, truncates identifiers to 63 bytes, and has several kinds of quoted string (standard, escape strings `E'...'` and dollar quoting `$$...$$`). Its keyword lookup is a generated perfect hash. Block comments nest.
- **SQLite** has a hand-written tokenizer (`tokenize.c`) with the switch-on-first-character structure of Figure 12.5, and a generated keyword hash table. It accepts `[name]` and backticks as quoted-identifier syntax for compatibility with other systems.
- **MySQL** quotes identifiers with backticks (and with double quotes only in `ANSI_QUOTES` mode), and by default reads backslash escapes in strings.
- **The SQL standard** folds unquoted identifiers to upper case, has `''` and `""` doubling, and defines delimited identifiers as exactly what section 3 describes.

ByoDB's rules are the intersection a reader would expect from the standard and PostgreSQL: lower-case folding, `''` and `""` doubling, no backslash escapes, non-nesting block comments (the one place it follows SQLite and MySQL), and a lexer that rejects malformed numbers.

### 7. What the harness measures

Performance checks in this chapter are about what `.tokens` must **not** do and about how time grows.

- **No page I/O.** After a mix of tokenize requests (including 50,000-character inputs and errors), every `.stats` counter equals its value before, and after `.stats reset` a request leaves all counters at 0. A tokenizer that touched the disk manager or the pool would show up here.
- **Large requests.** 1,000,000-byte statements of many shapes (one huge string, one huge comment, 333,000 `1, ` items) are answered within a generous timeout (60 seconds per request, far above what a correct scanner needs), with the right tokens or the right position.
- **Linearity.** Eight times the text takes less than 25 times as long, for seven shapes that include the quadratic traps of section 1. The measure is wall-clock time, one of the few wall-clock assertions before chapter 28 (chapters 13 and 14 make the same check for parsing and binding), and it is a ratio with a floor so that a slow language does not fail it.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. A **tokenizer**: a function from a text to a list of tokens or to a lexical error with a position.
2. The meta-command **`.tokens <sql>`**, which prints the list in the format of P.2.

No new flags and no new `.stats` keys. The tokenizer reads and writes no page. Everything from chapters 1 to 11 keeps working.

### P.2 The `.tokens` command

**Request.** `.tokens` followed by one space and the SQL text, or `.tokens` alone (the text is then empty). As with `.echo`, the text is everything after the single separating space, and every later space, tab or comment belongs to the SQL text. The command name is case-sensitive.

**Argument decoding.** A request is one line, so the text of a statement that spans lines is written with escapes. Before tokenizing, decode the argument once, left to right:

| Written | Becomes |
|---|---|
| `\\` (backslash, backslash) | one backslash |
| `\n` (backslash, `n`) | one line feed |
| a backslash followed by any other character, or by nothing | unchanged (the backslash stays) |

Each pair is decoded once and its result is not examined again: `\\n` is a backslash followed by the letter `n`, not a newline.

**Response on success.** One row line per token, in source order, then one row line `| EOF`, then the status line `OK` (no count).

- A token row is `| ` followed by the **kind**, one space, and the **token text**, with the row escapes applied to the cell, that is, everything after the leading `| ` (kind, space and text): `\` to `\\`, `|` to `\|`, line feed to `\n`. The kinds are the eight names of Concepts 2.
- The `EOF` row is exactly `| EOF` (no trailing space).
- A token whose text is empty (the empty string `''`) is the kind and one space, so its row ends in a space: `| STRING ` followed by nothing.
- An empty text, or one holding only white space and comments, gives `| EOF` and `OK`.

**Response on error.** A single status line `ERR syntax: <message> at <line>:<col>`, and no row lines: the whole text is tokenized before anything is printed. The message is free text on one line; it must end with ` at ` and the position of P.4. The process keeps running.

A request that is not valid UTF-8 never reaches the tokenizer (chapter 1 answers `ERR syntax`).

### P.3 Lexical rules

The text is a sequence of Unicode characters. The tokenizer reads it from left to right and at each position applies the first rule below that matches, taking the longest token that rule allows.

#### P.3.1 White space and comments

1. **White space**: space, tab, carriage return and line feed. Skipped.
2. **Line comment**: `--` to the next line feed (not included) or the end of the text. Skipped. Tested before the operator `-`.
3. **Block comment**: `/*` to the first `*/` that begins at or after the third character of the comment (so `/*/` is not a complete comment). Skipped. Not nested. A block comment with no `*/` is an error (P.4). Tested before the operator `/`.

#### P.3.2 Words

A **word** is `[A-Za-z_][A-Za-z0-9_]*`, read in full. If its upper-case form is in the keyword list of P.3.3, the token is `KEYWORD` with the upper-case form as text. Otherwise it is `IDENT` with the **lower-case** form as text. Case folding is ASCII only.

#### P.3.3 The keyword list

Exactly these 57 words, in any combination of cases:

```
ANALYZE  AND      AS       ASC      BEGIN    BETWEEN  BOOLEAN  BTREE    BY
CLOSE    COMMIT   CREATE   CURSOR   DECLARE  DELETE   DESC     DISTINCT DROP
EXPLAIN  FALSE    FETCH    FOR      FROM     GROUP    HASH     HAVING   IN
INDEX    INNER    INSERT   INTEGER  INTO     IS       JOIN     KEY      LIKE
LIMIT    NOT      NULL     OFFSET   ON       OR       ORDER    PRIMARY  REAL
ROLLBACK SELECT   SET      TABLE    TEXT     TRUE     UNIQUE   UPDATE   USING
VACUUM   VALUES   WHERE
```

Every other word is an identifier, including `COUNT`, `SUM`, `MIN`, `MAX`, `AVG`, `ALL`, `INT`, `DATE`, `LEFT`, `CASE`, `WITH` and `UNION`. A word that only contains a keyword (`selects`, `select1`, `_select`) is an identifier.

#### P.3.4 Quoted identifiers

`"` starts a quoted identifier. It runs to the next `"` that is not immediately followed by another `"`; each `""` inside stands for one `"`. The token is `IDENT` with the content (quotes removed, `""` replaced) as text, **case preserved**, never a keyword. Any character may appear inside, including line feeds. The content must have at least one character. No closing quote, or empty content, is an error (P.4).

#### P.3.5 Numbers

A number starts with a digit, or with a `.` followed by a digit. Its text is the longest match of

```
digits [ "." [ digits ] ] [ exponent ]   |   "." digits [ exponent ]
```

where `digits` is one or more of `0-9` and `exponent` is `e` or `E`, an optional `+` or `-`, and `digits`. The token is `INTEGER` if the matched text consists of digits only, otherwise `REAL`; the token text is the matched text **unchanged** (`007`, `1.E+2`). No range or value checks are made. If the character right after the match is an ASCII letter, a digit or `_`, the literal is malformed (P.4).

A `.` that does not start a number is the punctuation mark of P.3.7.

#### P.3.6 Strings

`'` starts a string. It runs to the next `'` that is not immediately followed by another `'`; each `''` inside stands for one `'`. The token is `STRING` with the content as text. Everything else, including backslashes, `--`, `/*` and line feeds, is literal. No closing quote is an error (P.4).

#### P.3.7 Operators and punctuation

- `OP`, two characters: `<=` `>=` `<>` `!=`. Tried first.
- `OP`, one character: `=` `<` `>` `+` `-` `*` `/` `%`.
- `PUNCT`: `(` `)` `,` `;` `.`.

The token text is the characters as written (`!=` stays `!=`). A `!` that is not followed by `=` is not a token.

#### P.3.8 Anything else

Any other character outside a string, a quoted identifier or a comment is an error (P.4), including every non-ASCII character, `!` alone, `|`, `&`, `~`, `^`, `:`, `?`, `$`, `@`, `#`, `[`, `]`, `{`, `}`, `\`, and the backtick.

### P.4 Errors and positions

A lexical error is `ERR syntax: <message> at <line>:<col>`. The tokenizer stops at the **first** error, scanning left to right, and reports only that one.

A **position** is `<line>:<col>`, both counted from 1. `line` is 1 plus the number of line feeds before the character; `col` is the number of **characters** (Unicode code points, not bytes) since the last line feed, plus 1. A tab is one column. A carriage return is one column and does not start a line.

| Situation | Reported position |
|---|---|
| `'` with no closing quote | the opening `'` |
| `"` with no closing quote | the opening `"` |
| `""` (empty quoted identifier) | the opening `"` |
| `/*` with no `*/` | the `/` of the `/*` |
| malformed number (P.3.5) | the first character of the literal |
| any character of P.3.8 | that character |

The error must carry no row lines. After it the process continues with the next request.

### P.5 Costs

`.tokens` reads and writes no page: every `.stats` counter is unchanged by it. Time is linear in the length of the text, for any shape of input. The harness sends statements of 1,000,000 bytes; the largest line your REPL must accept is already specified in Appendix E (4 MiB).

### P.6 Interaction with earlier chapters

- **Lines that do not start with a dot** are still `ERR syntax` (chapter 1). They run through the SQL front end from chapter 15; until then only `.tokens`, and later `.ast` and `.bind`, use it.
- **Identifiers in the catalog.** `.table create` (chapter 7) keeps its own rule: names are case-sensitive and not folded. A table created as `Users` is therefore reached from SQL only as `"Users"`; a table created as `users` is reached as `users`, `Users` or `USERS`. A name that is a keyword (a column called `key`) can be made with `.table create` but only reached in SQL with quotes. Chapter 14 sorts out the lookup.
- **`.tokens` changes nothing.** It does not alter, create or read any table, index or counter, and it answers the same in an empty database as in a full one.
- **The hex-text form is for meta-commands only.** The `x'..'` form of chapter 2 is argument syntax of meta-commands; in SQL, `x'6162'` is the identifier `x` followed by the string `6162`.
- Argument handling is specific to `.tokens`. `.echo` and every other meta-command still take their text raw.

### P.7 Example session

Lines starting with `#` are annotations.

```
> .tokens SELECT name FROM users WHERE id >= 10
| KEYWORD SELECT
| IDENT name
| KEYWORD FROM
| IDENT users
| KEYWORD WHERE
| IDENT id
| OP >=
| INTEGER 10
| EOF
OK
# case: keywords in capitals, plain identifiers folded, quoted identifiers kept
> .tokens Select "First Name", Id From "Users"
| KEYWORD SELECT
| IDENT First Name
| PUNCT ,
| IDENT id
| KEYWORD FROM
| IDENT Users
| EOF
OK
# numbers keep their text; a minus is its own token
> .tokens x=-1.5e-3 .5 7.
| IDENT x
| OP =
| OP -
| REAL 1.5e-3
| REAL .5
| REAL 7.
| EOF
OK
# strings: '' is one quote; | and \ are escaped by the row rule; comment markers are text
> .tokens 'it''s' 'a|b' '--x' 'c\\d'
| STRING it's
| STRING a\|b
| STRING --x
| STRING c\\d
| EOF
OK
# the argument escape: \n becomes a line feed, so the string value spans two lines; the comment runs to the end
> .tokens 'two\nlines' -- gone
| STRING two\nlines
| EOF
OK
# the empty string: the row ends in a space
> .tokens ''
| STRING 
| EOF
OK
# comments are white space and block comments do not nest
> .tokens a/*x*/b -- c
| IDENT a
| IDENT b
| EOF
OK
> .tokens /* a /* b */ c */
| IDENT c
| OP *
| OP /
| EOF
OK
# longest match
> .tokens a<>=b
| IDENT a
| OP <>
| OP =
| IDENT b
| EOF
OK
# errors: one line, no rows, position of the start of the failing token
> .tokens select 'oops
ERR syntax: unterminated string literal at 1:8
> .tokens a\n  12abc
ERR syntax: malformed number at 2:3
> .tokens x /* never closed
ERR syntax: unterminated comment at 1:3
> .tokens a ! b
ERR syntax: unexpected character '!' at 1:3
> .ping
OK pong
```

### P.8 What you must keep working

Everything chapters 1 to 11 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 12` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 12
```

Use `--through 12` to include chapters 1 to 11. The tests are in `harness/chapters/ch12/`: seven `.dbt` scripts holding 289 golden inputs, and three Python files, 23 tests in all. The randomized tests are seeded (`--seed N` replays a run) and build their expected output by construction, not with a second tokenizer: they generate a list of tokens first and then write SQL that must produce it. The whole chapter runs in about ten seconds against a Python implementation, most of it in the large-input tests.

An error test in a `.dbt` file uses a directive added for this chapter, `@at <line>:<col>`, which checks that the `ERR` message ends with ` at <line>:<col>`.

| Test | What it checks |
|---|---|
| `words` | Keywords in any case, identifier folding, words that merely contain a keyword, function names, quoted identifiers with spaces, pipes, quotes and keywords, empty input. |
| `numbers` | Every number shape of P.3.5, and where one number ends and the next token begins (`1..2`, `1.2.3`, `a.5`, `1-2`). |
| `strings` | `''` escapes, comment markers and `\|` in strings, the protocol escapes of backslashes and newlines, adjacent strings. |
| `operators` | Every operator and punctuation mark alone; longest match (`<>=`, `=<`, `!==`); `*/` outside a comment; operators next to words and numbers. |
| `comments` | Line and block comments in odd places; `/*/`, `/***/`, no nesting; comments as separators; white space and tabs. |
| `statements` | 22 whole statements of the SQL subset, tokenized. |
| `errors` | 64 errors with the exact `line:col`: unterminated strings, identifiers and comments, illegal characters, malformed numbers, positions after newlines, tabs and multi-byte characters, first-error-wins. |
| `test_model.test_random_token_streams_come_back_exactly` | 1,500 seeded sources of random tokens, whitespace and comments; rows equal the generating list. |
| `test_model.test_every_error_is_reported_at_its_line_and_column` | 1,500 seeded valid prefixes (with newlines, tabs, multi-byte characters) followed by one broken piece; the position is tracked while writing the source. |
| `test_model.test_every_keyword_in_every_case` | All 57 keywords in four spellings; quoted, prefixed, suffixed and plural forms are identifiers. |
| `test_model.test_words_that_are_not_keywords_are_identifiers` | 48 common SQL words that ByoDB does not reserve. |
| `test_model.test_whitespace_and_comments_around_a_stream_change_nothing` | The same token list with leading and trailing comments and white space. |
| `test_protocol.test_the_argument_is_everything_after_one_space` | The `.echo`-style argument rule, empty argument, tabs, spaces inside strings. |
| `test_protocol.test_the_two_escapes_of_the_argument` | `\n`, `\\`, `\\n`, `\t`, `\N` and a trailing backslash. |
| `test_protocol.test_output_rows_use_the_row_escapes` | `\|`, `\\` and `\n` in output rows; each row is one cell. |
| `test_protocol.test_errors_carry_no_rows_and_the_process_continues` | `ERR syntax`, no row lines, next request answered. |
| `test_protocol.test_tokens_is_a_meta_command_like_the_others` | Case-sensitive name, `.tokensx`, plain SQL still `ERR syntax`. |
| `test_protocol.test_crlf_and_pipelined_requests` | A `\r` before `\n` is the terminator; pipelined requests answered in order. |
| `test_protocol.test_state_survives_nothing_and_changes_nothing` | `.tokens` leaves tables alone; works after a restart. |
| `test_costs.test_tokenizing_reads_and_writes_no_pages` | P.5: every `.stats` counter unchanged, including for 50,000-character inputs and errors. |
| `test_costs.test_one_megabyte_statements_in_every_shape` | Twelve 1,000,000-byte inputs (one huge string, escapes only, identifier, comment, integer, unterminated items, 500,000 lines, one long line) answered correctly within 60 seconds. |
| `test_costs.test_a_statement_of_a_third_of_a_million_tokens` | `SELECT 1, 1, ...` of 1,000,000 bytes: 333,000 items, about 666,000 token rows in order. |
| `test_costs.test_time_grows_linearly_with_the_input` | Performance 7: seven shapes, 8x the input costs under 25x the time. |

### Debugging tips

- **Start with `.tokens`.** It is the only window into the tokenizer, and a failing golden test prints the input and the expected and actual rows. Run the same input by hand.
- **`ERR syntax` at the wrong column on non-ASCII input.** You are counting bytes. Count characters.
- **Positions off by one after a newline.** With 0-based offsets, the column is the offset minus the offset of the last line feed before it (take that as -1 when there is none). The first character of every line is column 1.
- **`a--b` gives `a - - b`.** The comment test must come before the operator test. Same for `/*` and `/`.
- **`<>=` lexed as `<` and `>=`.** Try the two-character operators before the single ones, and take the first that matches.
- **`1.5.5` or `1..2` is an error in your lexer.** The scanner should stop at the first character that cannot extend the number, and then start again. Only a letter, digit or `_` right after the number is an error.
- **`'it''s'` gives two strings.** After the closing quote, check whether the next character is another quote before you end the string.
- **A backslash in a string appears doubled in the row.** That is correct: the output row escapes it. If the *value* has two backslashes, your argument decoder is not decoding `\\`.
- **A 1 MB input times out.** Look for the quadratic traps in Performance 1: string concatenation in a loop, slicing the remaining text, recomputing the line number per token, a backtracking regular expression.
- **The empty-string row.** `| STRING ` needs the trailing space; an editor or a `strip()` in your output code may remove it.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **A pull lexer.** Change the tokenizer so that it yields one token at a time and keeps only a cursor, and let `.tokens` drain it. Measure the memory for the 1 MB statement against the list version.
- **A table-driven scanner.** Replace the branching of section 8 with a 256-entry table of character classes and a transition table for numbers and operators. Measure throughput in MB/s against your first version.
- **Keyword lookup.** Implement three of the methods of Performance 3 and time them on a text of 10 million words. Generate a perfect hash by hand for the 57 keywords.
- **Positions for the parser.** Give each token a start offset and a length, so that chapter 13's errors can underline the source. Compute line and column only when an error is printed.
- **Nested comments and `E'...'` strings.** Add nested block comments, or PostgreSQL-style escape strings, and list which of this chapter's golden tests change and why. Each extension makes a case for the rule of keeping the lexer context-free.
- **Fuzzing.** Feed random bytes to `.tokens` (valid UTF-8 only), and check three invariants: it never crashes, it always answers `OK` or `ERR syntax`, and when `OK`, concatenating the sources of the tokens in order, with one space between them, tokenizes to the same list.
- **Reading.** Aho, Lam, Sethi and Ullman, *Compilers: Principles, Techniques, and Tools*, chapter 3 (lexical analysis, finite automata, longest match); the PostgreSQL source `src/backend/parser/scan.l` and its comments on the lexer states; the SQLite source `src/tokenize.c`; the "Lexical Structure" chapter of the PostgreSQL manual, a precise description of the same rules in a real system.
