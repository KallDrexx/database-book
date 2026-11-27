# Chapter 13. Parsing to an Abstract Syntax Tree

## Where we are

![The ByoDB architecture with the SQL front end layer highlighted](figures/ch13-architecture.svg)

*Figure 13.1. The ByoDB architecture. The SQL front end is still the layer under construction; this chapter builds its middle stage.*

Chapter 12 cut a line of SQL into tokens: `KEYWORD SELECT`, `IDENT name`, `OP >=`, `INTEGER 10`. A list of tokens is flat, and SQL is not. In `a + b * c` the multiplication happens first, in `WHERE x = 1 OR y = 2 AND z = 3` the `AND` groups before the `OR`, and a `SELECT` is made of clauses that contain expressions that contain more expressions. The **parser** recovers that structure. It reads the tokens once, checks that they follow the grammar of the SQL subset in section 2 below, and builds a tree, the **abstract syntax tree** (AST), whose shape is the structure of the statement.

Nothing executes yet. The parser does not know which tables exist (chapter 14's binder will check that) and it touches no page. Its project is `.ast`, a meta-command that prints the tree as a single-line S-expression, so the harness (and you) can see exactly what your parser decided. By the end of this chapter every statement of the SQL subset becomes a tree, every malformed one becomes an error with a line and a column, and `a - b - c` means `(a - b) - c`.

## Goals

By the end of this chapter you will be able to:

- write a **recursive-descent parser**: one function per grammar rule, one token of lookahead, no backtracking;
- encode **operator precedence and associativity** in the structure of the code, and say what the alternative (precedence climbing, or Pratt parsing) does differently;
- design an AST whose shape is uniform enough to print, compare and later walk, and explain why parentheses, keywords and case do not appear in it;
- parse every statement of ByoDB's SQL: DDL, DML, `SELECT` with joins and all its clauses, `EXPLAIN`, maintenance, transactions and cursors;
- report a syntax error at the first token that cannot continue any valid statement, with its line and column;
- keep parsing linear in the size of the input and survive absurdly deep nesting without a crash.

## Concepts

### 1. From a list to a tree

A tokenizer's output is a sequence. A grammar describes something recursive: an expression contains expressions, a `SELECT` list contains expressions, a `JOIN` condition contains expressions. A tree is the data structure that holds a recursive thing. Look at where the tokens of one statement end up.

![The parser sits between the tokenizer and the binder and turns tokens into a tree](figures/ch13-pipeline.svg)

*Figure 13.2. Tokens in, tree out. The tokenizer decided what each piece is; the parser decides how the pieces fit together.*

The tree is called **abstract** because it drops everything that served only to write the statement down. Parentheses exist to override precedence, and once the tree has the right shape they have nothing left to say. Keywords such as `FROM` and `WHERE` become the names of the nodes they introduce. Commas, a trailing `;`, white space, comments, the case of a keyword, and the difference between `<>` and `!=` all disappear. What stays is the meaning the planner needs: which operation, on which operands, in which order. The older name for the opposite, a tree that keeps every token, is a **concrete syntax tree** or parse tree, and you do not build one.

Why build a tree at all, when a parser could execute as it goes? Because the later consumers each need the whole statement first. The binder looks at a `SELECT` list only after it has seen the `FROM` clause that follows it; the planner rearranges the tree; the optimizer compares alternatives. A tree is data that several passes can walk.

### 2. The grammar

A **grammar** is a finite description of an infinite set of statements. The notation below is the common one: `|` separates alternatives, `[ ]` marks something optional, `{ }` means zero or more repetitions, and words in capitals are the keyword tokens of chapter 12. This is the whole language of ByoDB, in two blocks you will keep open while coding.

```
statement   = ( select | insert | update | delete | create-table | create-index
              | drop | explain | maintenance | txn | declare | fetch | close ) [ ";" ] EOF

select      = SELECT [ DISTINCT ] item { "," item }
              FROM source { "," source }
              [ WHERE expr ]
              [ GROUP BY expr { "," expr } [ HAVING expr ] ]
              [ ORDER BY expr [ ASC | DESC ] { "," expr [ ASC | DESC ] } ]
              [ LIMIT INTEGER [ OFFSET INTEGER ] ]
item        = "*" | IDENT "." "*" | expr [ [ AS ] IDENT ]
source      = table-ref { [ INNER ] JOIN table-ref ON expr }
table-ref   = IDENT [ [ AS ] IDENT ]

insert      = INSERT INTO IDENT [ "(" IDENT { "," IDENT } ")" ]
              VALUES row { "," row }
row         = "(" expr { "," expr } ")"
update      = UPDATE IDENT SET IDENT "=" expr { "," IDENT "=" expr } [ WHERE expr ]
delete      = DELETE FROM IDENT [ WHERE expr ]
```

The data-definition and utility statements:

```
create-table = CREATE TABLE IDENT "(" column-def { "," column-def } ")"
column-def   = IDENT type [ NOT NULL ] [ PRIMARY KEY ]      (the two in either order)
type         = INTEGER | REAL | TEXT | BOOLEAN
create-index = CREATE [ UNIQUE ] INDEX IDENT ON IDENT "(" IDENT { "," IDENT } ")"
               [ USING ( BTREE | HASH ) ]
drop         = DROP ( TABLE | INDEX ) IDENT

explain      = EXPLAIN select
maintenance  = ( ANALYZE | VACUUM ) [ IDENT ]
txn          = BEGIN | COMMIT | ROLLBACK
declare      = DECLARE IDENT CURSOR FOR select
fetch        = FETCH [ INTEGER ] FROM IDENT
close        = CLOSE IDENT
```

Expressions have their own rules, and those are where the interesting problems live (section 4). The shapes of statements are easy: after `SELECT` comes a list of items, after the items comes `FROM`, and every optional clause is announced by its own keyword. Notice what the grammar does *not* contain: no subqueries, no outer joins, no `CASE`, no window functions, no `WITH`. A construct that is not in the grammar is a syntax error, and that is the right answer for it.

Two of these rules deserve a second look.

**Aliases without `AS`.** In `SELECT a b FROM t u` the `b` and the `u` are aliases, because `AS` is optional. The parser can tell an alias from the start of the next clause because a clause starts with a *keyword* and an alias is an `IDENT`. This is why chapter 12 made `FROM`, `WHERE`, `JOIN`, `ON` and so on reserved words: in `SELECT a FROM t` the `FROM` can never be an alias of `a`. A column that has a keyword for a name is written in double quotes, which the tokenizer already turns into an ordinary `IDENT`.

**Commas and joins.** `FROM t, u` is a comma list of sources; `FROM t JOIN u ON ...` is one source built from two tables. Each source may be followed by any number of joins, and in `FROM t, u JOIN v ON c` the join groups `u` with `v` first, because a comma separates whole sources.

### 3. Recursive descent

The simplest parser to write by hand, and the one most real hand-written parsers use, is **recursive descent**: for every rule of the grammar, one function that recognizes exactly that rule. The function for `select` calls the function for `item`, which calls the function for `expr`; alternatives become `if` statements on the next token; repetitions become loops.

The machinery is tiny. The parser holds the token list and a cursor. Three operations are enough for everything:

- **peek**: look at the current token without consuming it (and sometimes the one after it);
- **accept**(token): if the current token is that one, consume it and say so;
- **expect**(token): accept, or fail with an error that names what was expected.

![The select tree: select has five clause children; expressions are subtrees](figures/ch13-select-tree.svg)

*Figure 13.3. One query and its tree. A clause is a child of `select`; an operator is an inner node whose children are its operands; names, numbers and tables are leaves. The keywords of the source are gone.*

The function for `select` is a straight transcription of its rule, and Figure 13.3 shows the tree it builds. In prose: expect `SELECT`; accept `DISTINCT`; parse one item, and while a comma follows, parse another; expect `FROM`; parse a source, and while a comma follows, parse another; then, for each optional clause in order, *if the next token is its keyword*, consume it and parse its body. The decision "is a `WHERE` clause present?" needs one token of lookahead and nothing else. A grammar for which one token always decides is called **LL(1)**, and ByoDB's SQL is LL(1) with one small exception, plus one rule that only looks like one:

- **The exception.** At the start of a select item, `t.*` and `t.col` both start with an `IDENT` followed by `.`. The parser looks at the first three tokens of the item: the third (`*` or an identifier) settles it. That is a bounded extra lookahead, still a constant.
- **Not an exception.** An item `a b` has an alias, and `a FROM` does not. This is decided by the kind of the next token, `IDENT` or `KEYWORD`, which is ordinary one-token lookahead.

A parser that needs more than a fixed look must **backtrack**: try one alternative and, on failure, rewind and try the next. Nested alternatives multiply, so backtracking can make a linear parser exponential (Performance 2). Nothing in this grammar needs it.

Because each function consumes exactly the tokens of its rule, the parser is **predictive**: on valid input it never makes a wrong move, so it never needs to undo one. On invalid input it fails at the first token that does not fit. Section 7 shows that this is also the best place to report.

### 4. Expressions: precedence and associativity

The grammar of expressions is where a naive parser goes wrong. Written the obvious way, as `expr = expr "+" expr | expr "*" expr | ...`, it is **ambiguous**: `a + b * c` has two parse trees, and so does `a - b - c`. The grammar does not say which is meant. The language needs two more rules.

**Precedence** says which operator binds tighter. `*` binds tighter than `+`, so `a + b * c` is `a + (b * c)`. SQL's order, from loosest to tightest, in ByoDB:

| Level (loosest first) | Operators | Grouping |
|---|---|---|
| 1 | `OR` | left to right |
| 2 | `AND` | left to right |
| 3 | `NOT` (prefix) | nests to the right |
| 4 | `=` `<>` `!=` `<` `<=` `>` `>=`, `IS [NOT] NULL`, `[NOT] BETWEEN`, `[NOT] IN`, `[NOT] LIKE` | at most one per operand |
| 5 | `+` `-` | left to right |
| 6 | `*` `/` `%` | left to right |
| 7 | `-` (prefix) | nests to the right |
| 8 | literals, names, `t.name`, `f(...)`, `( expr )` | |

**Associativity** says how operators of one level group. For `-` it matters: `10 - 4 - 3` is `(10 - 4) - 3 = 3` under left associativity and `10 - (4 - 3) = 9` under right associativity.

![Two trees for 10 - 4 - 3](figures/ch13-associativity.svg)

*Figure 13.4. The tree is the meaning. Left grouping (the left tree) is the rule for `+ - * / %`, `AND` and `OR`; the right-grouped tree would compute a different number.*

#### Encoding precedence in the code

The classic way to get both right in a recursive-descent parser is one function per level, each calling the next level down for its operands. Figure 13.5 shows the ladder.

![A ladder of eight parsing functions from expression down to primary](figures/ch13-precedence-ladder.svg)

*Figure 13.5. Precedence as a call structure. A function sees only operators of its own level; everything tighter was already handled by the functions below it. A parenthesis sends `primary` back to the top.*

Take a level with left-associative binary operators, such as `+` and `-`. The function is a loop:

```
additive():
    left = multiplicative()
    while next token is "+" or "-":
        op = consume
        right = multiplicative()
        left = Node(op, left, right)       # the tree so far becomes the LEFT child
    return left
```

The three lines inside the loop are the entire definition of left associativity: the new node takes everything parsed so far as its left child. Run it on `10 - 4 - 3`: the first operand is 10; the loop sees `-`, reads 4, and builds `(- 10 4)`; it sees `-` again, reads 3, and builds `(- (- 10 4) 3)`. Precedence falls out of the call order: `a + b * c` enters `additive`, which calls `multiplicative` for its first operand, which swallows `a`; back in the loop the `+`'s right operand is another call to `multiplicative`, which swallows `b * c` whole. The `*` never reaches `additive`'s loop, because `multiplicative` consumed it first.

`OR` and `AND` work the same way. `*`, `/`, `%` work the same way, calling `unary` for their operands.

Each prefix operator is a short function of its own, and it recurses into itself, which is what makes it nest to the right:

```
unary():
    if next token is "-":
        consume
        return Node(neg, unary())
    return primary()
```

So `- - a` is `(neg (neg a))`. `-x * y` is `(* (neg x) y)`, because unary minus binds tighter than `*`: the minus takes only `x`. The same shape is used for `NOT`: `NOT a = b AND c` is `(and (not (= a b)) c)`, since `NOT` binds tighter than `AND` and looser than a comparison.

#### The comparison level

Level 4 breaks the loop pattern on purpose. In most languages `a < b < c` is legal and means `(a < b) < c`, which compares a boolean with a number. SQL has no sensible meaning for it, and ByoDB follows the standard in making these operators **non-associative**: after one operand, the function accepts at most one predicate operator, and a second one is a syntax error at that token. So `a = b = c`, `a = b IS NULL`, `a BETWEEN 1 AND 2 BETWEEN 3 AND 4` and `a < b LIKE c` are all errors. Parentheses give the intended meaning: `(a = b) = c` parses.

The level has several forms, each starting from an operand parsed at level 5:

| Form | Tree |
|---|---|
| `x op y` for `= <> != < <= > >=` | `(op x y)`; `!=` is stored as `<>` |
| `x IS NULL` / `x IS NOT NULL` | `(is-null x)` / `(is-not-null x)` |
| `x [NOT] BETWEEN lo AND hi` | `(between x lo hi)` / `(not-between x lo hi)` |
| `x [NOT] IN ( e1, e2, ... )` | `(in x e1 e2 ...)` / `(not-in ...)` |
| `x [NOT] LIKE y` | `(like x y)` / `(not-like x y)` |

Two details cause most bugs here.

- The `AND` in `BETWEEN lo AND hi` belongs to the `BETWEEN`. The bounds are parsed at level 5 (additive), which cannot contain an `AND`, so the parser never mistakes the keyword for a conjunction. `a BETWEEN 1 AND 5 AND b` is `(and (between a 1 5) b)`.
- Because the `NOT` of `x NOT IN (...)` follows an operand, it is part of the predicate, not the prefix `NOT` of level 3. The parser tells them apart by position: `NOT` at the start of an operand is prefix; `NOT` right after a complete operand must be followed by `BETWEEN`, `IN` or `LIKE`.

The operands of a predicate are level 5, not level 4. That is why `a = NOT b` is an error: `NOT` is level 3 and cannot be an operand of `=`. You must write `a = (NOT b)`.

#### The primary level

`primary` is where the recursion bottoms out. It parses a literal (`INTEGER`, `REAL`, `STRING`, `NULL`, `TRUE`, `FALSE`), a column reference (`name` or `table.name`), a function call (`name ( args )`, with `*` allowed as the only argument, as in `COUNT(*)`), or a parenthesized expression, for which it consumes `(`, calls the top-level expression function, and expects `)`. The parenthesized case returns the inner tree *as is*. There is no "parentheses" node: they changed the shape of the tree by sending the parser back to the top, and the shape is all that remains.

A name followed by `(` is a call whatever the name is. Whether `COUNT` or `frobnicate` is a real function is the binder's business in chapter 14, so `.ast` accepts both.

#### The alternative: precedence climbing

A ladder of eight functions is easy to read and easy to get right, but it is repetitive. **Precedence climbing**, and its relative **Pratt parsing**, replace the ladder with one function and a table. Each binary operator has a *binding power*, a number. The function `parse(min_power)` parses a primary, then loops: look at the next operator; if its power is below `min_power`, stop; otherwise consume it and parse the right operand with `parse(power + 1)`. The `+ 1` is what makes the operator left-associative: an operator of the same level cannot join the right operand, so it waits for the loop. Parsing the right operand with `parse(power)` instead would group to the right.

The ladder costs one function per level and handles special forms (`BETWEEN ... AND`, `IS NOT NULL`, `NOT IN`) in a few lines each; a Pratt parser adds an operator with one table row but needs the idea of binding power first.

Either is correct and the harness cannot tell them apart. This chapter uses the ladder because its structure shows what precedence *is*; a Pratt parser pays off in a language with many more operators than ByoDB has. PostgreSQL's grammar, written for a table-driven generator, declares precedence in much the same way (a table of `%left` and `%nonassoc` lines).

### 5. Designing the tree

Every node is "a kind plus children". The `.ast` output prints the kind first and the children after it:

```
(select (items (col name)) (from (table users)) (where (>= (col id) (int 10))))
```

This is an **S-expression**: a list in parentheses whose first element is the node's name and whose other elements are atoms or lists. It is the simplest textual form of a tree, it needs no schema, it round-trips, and one line is enough. How you hold the tree in memory is your decision; a class per node kind, a tagged union, or a generic node with a kind and a vector of children all work. The book prescribes the printed form only.

A few design choices make the tree pleasant to use, and the printed format fixes them.

**Operators are named by their symbol or by one word.** `(+ a b)`, `(and a b)`, `(is-null a)`. The two-argument form means every binary node has the same shape, and there is no need for a separate "operator" field.

**Optional parts have a fixed place or are absent.** A `select` lists its clauses in the order of the grammar; a clause that was not written is not present, and `where` never appears without an expression. For lists that have a natural empty form, the empty list is printed: `INSERT` without a column list is `(columns)`, which is different from "absent" because the binder will treat it as "all columns".

**Defaults are made explicit.** `ORDER BY a` and `ORDER BY a ASC` are the same statement, and both print `(asc (col a))`. `CREATE INDEX` without `USING` prints `btree`. A later pass never has to ask "was that written or defaulted?".

**Literals keep their source text.** `(int 007)`, `(real 1e-3)`, `(real 1.)`. Chapter 12 kept the text of numbers on purpose, and the parser must not convert it: the number `99999999999999999999` is a perfectly good `int` node, even though no 64-bit integer holds it. Whether it fits is a question for the binder, which will have a type to check it against. A leading minus is not part of a literal; `-3.5` is `(neg (real 3.5))`. The tokenizer never produces a signed number (chapter 12), so the parser has no choice, and the tree stays simple.

**Names are folded, and quoted when they need it.** The tokenizer has already folded unquoted names to lower case and kept the case of quoted ones. In the printed tree a name is printed bare if it consists only of lower-case letters, digits and underscores and does not start with a digit; otherwise it is printed in double quotes, with `\\`, `\"` and `\n` as the only escapes inside. `Users` and `users` print the same (`users`); `"Users"` prints `"Users"`; `"my table"` prints `"my table"`. A string literal is printed the same way: `(str "it's")`.

The complete vocabulary, with one example per statement, is in Appendix B and in P.4 below.

### 6. Statements

Most statements are short and nearly mechanical. A few points are worth stating.

**`SELECT` item lists.** An item is `*`, `t.*`, or an expression with an optional alias. The star forms are only legal as a whole item; `*` is not an operand in an expression (the single exception, `COUNT(*)`, is a special argument of a call). `SELECT *, a FROM t` is accepted by the parser; it is chapter 14's business whether it makes sense.

**Joins are left-deep.** `FROM t JOIN u ON c1 JOIN v ON c2` is a join of (a join of `t` and `u`) with `v`: `(join (join (table t) (table u) c1) (table v) c2)`. This falls out of the same left-to-right loop as arithmetic, and it is the shape that chapters 17 and 19 want when they pick a join order. The `ON` condition is mandatory; `INNER` is optional and leaves no trace in the tree. A comma list is a list of sources in `(from ...)`, with no `ON`; the optimizer will have to decide what to do with `WHERE` conditions between them.

**`GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`.** The grammar fixes their order. `HAVING` is only legal after `GROUP BY`. `OFFSET` is only legal after `LIMIT`. `LIMIT` and `OFFSET` take integer *literals*, kept as text.

**`INSERT`.** A column list is optional, and each `VALUES` row is a parenthesized list of expressions. Expressions, not literals: `VALUES (1 + 2, UPPER(x))` parses. (What can be *evaluated* in a row is chapter 15's question.)

**`UPDATE` and `DELETE`.** The `SET` list is a list of `column = expression`; the `=` here is punctuation of the statement, not the comparison operator. `SET a = b = c` parses too: the first `=` belongs to `SET`, and the right-hand side is the comparison `b = c`.

**`CREATE TABLE`.** A column has a name, one of four type keywords, and up to two constraints in either order. The tree prints them in one fixed order, `not-null` before `primary-key`, so equal definitions print equally.

**Utility statements.** `EXPLAIN` takes a `SELECT` only. `ANALYZE` and `VACUUM` take an optional table. `BEGIN`, `COMMIT` and `ROLLBACK` take nothing. `DECLARE c CURSOR FOR SELECT ...` embeds a select, `FETCH [n] FROM c` has an optional count, and `CLOSE c` names a cursor. Parsing these now, though the engine will not support them until chapters 18 to 27, means the grammar is finished once and the executor gains features without touching the parser.

**The end of the statement.** A statement is followed by at most one `;` and then the end of the text. Anything else after it, including a second statement, is an error at its first token. The REPL protocol sends one statement per line (Appendix E), so a script of several statements is several requests, and the parser never needs to split.

### 7. Syntax errors

When the tokens do not fit the grammar, the parser must say so, and say where. ByoDB's rule is the one a predictive parser gets for free:

> The error is at the **first token that cannot continue any valid statement**, or at the end of the text if the text ends too early.

A prefix of the input that can still be completed into a valid statement is called **viable**. Every prefix of a valid statement is viable; the first token that makes the prefix non-viable is where the statement went wrong. A recursive-descent parser has this property automatically: at each point it knows what tokens could come next (the set of tokens its `if`s and `expect`s accept), and it fails at the first token outside that set, before consuming it.

![Two syntax errors and their positions](figures/ch13-error-position.svg)

*Figure 13.6. In `select a, from t` the comma promises an expression, and `from` cannot start one, so the error is at the start of `from`. In `select a from t where` the statement stops where an expression is due, so the error is at the end of the text, on the `EOF` token.*

Three details complete the rule.

**The position is that of the token's first character,** in the line and column convention of chapter 12 (counted from 1, columns in characters, only the line feed starts a line). Carry the start offset of every token through the tokenizer, so the parser can name a position without recomputing it. Convert offset to line and column only when an error is printed.

**The end of the text** is the position just after the last character, comments and white space included. For the text `select a from t where` followed by two spaces, the error is at column 24, not 22.

**Lexical errors come first.** The whole text is tokenized before the parser starts, so a broken string or a stray `#` anywhere in the statement is reported in preference to a syntax error that comes earlier in the text. This is simpler than interleaving the two stages, and it makes the position of a lexical error independent of what the parser would have thought of the tokens before it.

The *message* is for people. Good ones say what was found and what was expected: `unexpected keyword FROM, expected an expression at 1:11`. The harness matches the category (`ERR syntax`) and the position, never the words. Because the parser knows what it was trying to parse, it can name the thing (an expression, a table name, `)`) at almost no cost; do it, it saves you hours of debugging when you are the one reading these.

A professional parser also does **error recovery**: after an error it skips to a safe point (the next `;`) and keeps parsing, to report several errors at once. That matters for a 10,000-line file and hardly at all for one statement typed at a prompt, so ByoDB stops at the first error.

### 8. Deep and wide input

A recursive-descent parser uses the call stack of your programming language to hold the unfinished part of the tree. `((((((a))))))` recurses once per parenthesis, `NOT NOT NOT a` once per `NOT`, and `f(f(f(a)))` once per call. Each level also passes through every rung of the ladder (about eight calls). A statement with a million nested parentheses can crash the process with a stack overflow, which is the one way a parser can hurt a database, because a crash loses every other client's work.

The defenses are two:

1. **Use loops for chains.** `a + b + c + ...` with ten thousand terms has no nesting in the grammar: it is a loop, and the *tree* it builds is deep only to the left. Build it iteratively, and, important, *print* it iteratively or with enough stack, since a printer that recurses on a left-deep tree of ten thousand nodes recurses ten thousand times.
2. **Bound the depth.** Count the nesting of parentheses, prefix operators and call arguments, and when the count passes a limit report `ERR syntax` at the offending token. The limit is yours. It must be at least 1,000, because real tools generate deeply parenthesized SQL, and finite, because the alternative is a crash. Choose a limit that fits comfortably in your language's default stack, or run the parser on a thread with a bigger one.

The harness checks both: 1,000 levels of every nesting form must parse, 10,000-term chains must parse, and 100,000 levels must produce either a tree or `ERR syntax`, and the process must still answer the next request.

## Performance

A parser is the cheapest stage of a database. It still has costs worth knowing, and some ways to lose them.

### 1. Linear time

Predictive parsing consumes each token once: every function either consumes the current token or hands it to a function that will. The work is the number of tokens, times a small constant (the ladder adds about eight calls per primary). For a statement of *n* tokens the parser is O(*n*) in time and, apart from the tree itself, O(*d*) in space, where *d* is the nesting depth (the stack).

Together with the tokenizer, `.ast` is O(*n*) in the length of the text. The harness checks the bound the same way as in chapter 12: eight times the input must cost less than 25 times the time. A linear parser costs 8; the slack is for noise and caches. A quadratic one costs 64.

### 2. How to lose it

- **Backtracking.** If a rule tries alternative A, and on failure rewinds and tries B, and A and B contain the same nested rule, the nested rule is parsed twice per level. Three levels of that is 8 times the work; thirty is a billion. A grammar that needs it is usually fixable by **left factoring**: parse the common prefix once, then decide (`primary` does this: it reads an `IDENT`, then looks at the next token to decide between a qualified name, a function call and a plain column), or by a bounded extra lookahead, as the select-item rule does for `t.col` versus `t.*`.
- **Copying the rest of the token list.** `rest = tokens[1:]` at every step is O(*n*) per token. Use an index.
- **Left recursion written as recursion.** `additive = additive "+" multiplicative` is infinite recursion in a recursive-descent parser. It must become the loop of section 4.
- **Repeated string concatenation** while printing, and recomputing the line and column of each token from the start of the text (O(*n*) each). Compute a position once, when an error is printed.
- **A printer that recurses on long chains** is not slow, but dies, as in section 8.

### 3. Memory

The tree has about one node per token, minus the punctuation that disappears, so a 4 MiB statement (the longest request line every database must accept, Appendix E) needs on the order of a hundred megabytes in a naive object-per-node representation. Real databases care more about the cost *per statement*, because they parse millions of short ones. The usual remedy is **arena allocation**: allocate all nodes of one statement from one region and free it in one step when the statement finishes. It removes per-node `free` and improves locality, and it fits a tree whose lifetime is exactly one statement. Interning names and compact index-based nodes help further. For a book project any representation works.

### 4. Parsing is rarely the bottleneck

A well-written parser handles hundreds of thousands of short statements per second per core. A page read from an SSD costs about 100 microseconds (chapter 1); parsing `SELECT * FROM users WHERE id = 42` costs a few microseconds, and the statement then does at least one page read. Parsing dominates only when a statement does no I/O, such as a point lookup that hits the buffer pool, and a service that runs the same few statements ten thousand times a second then pays for parsing ten thousand times.

The fix is not a faster parser but to **parse once**. A **prepared statement** parses, binds and plans a statement with placeholders for the values, then executes it many times with different parameters; a **plan cache** keys plans by statement text so the second client to send the same text skips the front end. Neither is built in this book.

### 5. What real systems do

- **PostgreSQL** generates its parser with *bison* from a grammar of well over 15,000 lines. That is an **LALR(1)** bottom-up parser: it reads tokens and *reduces* them into tree nodes, rather than descending from the root. A table-driven parser handles a far larger grammar than anyone would write by hand; the price is cryptic conflict messages when the grammar is ambiguous. PostgreSQL's precedence declarations (`%left`, `%right`, `%nonassoc`) play the role of this chapter's ladder.
- **SQLite** uses *lemon*, its own LALR(1) generator, with a hand-written tokenizer.
- **MySQL** also uses bison; **CockroachDB** uses goyacc with a grammar derived from PostgreSQL's; **DuckDB** embeds PostgreSQL's parser as a library and converts its output.
- **Hand-written recursive-descent or Pratt parsers**, as in this chapter, are what many newer systems choose, for better error messages and control over recovery. ANTLR and PEG tools are other generator styles.

Whatever the technique, each ends in what is, in effect, an AST like this chapter's.

### 6. What the harness measures

The same discipline as chapter 12: counters, not clocks, except for linearity.

- `.ast` reads and writes no page. Every `.stats` counter and the page count are unchanged after it, including for errors and for 5,000-element lists.
- Time for 8 times the input is at most 25 times as long, for eight shapes of statement: long select lists, long chains of `+`, long `OR` chains, long `IN` lists, many `VALUES` rows, long `ORDER BY` lists, long join chains, long lists of aggregate calls.
- 1,000 nested levels of every form parse; 10,000-operator and 10,000-join chains parse; 100,000 nested levels are answered, not fatal.
- Lists of 50,000 items parse, and a syntax error at the very end of a long statement has the right position.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. A **parser**: a function from the tokens of one SQL statement (chapter 12) to a syntax tree, or to a syntax error with a position.
2. A printer from the tree to the S-expression format of P.4.
3. The meta-command **`.ast <sql>`**, which tokenizes, parses, and prints the tree.

No new flags and no new `.stats` keys. The parser reads and writes no page. Everything from chapters 1 to 12 keeps working.

### P.2 The `.ast` command

**Request.** `.ast` followed by one space and the SQL text, or `.ast` alone (the text is then empty). As with `.tokens`, the text is everything after the single separating space; the command name is case-sensitive.

**Argument decoding.** Exactly as for `.tokens` (chapter 12, P.2): `\\` becomes one backslash, `\n` one line feed, and a backslash followed by anything else stays. This is the only way a statement that spans lines reaches the parser.

**Processing.** Tokenize the whole decoded text first. If that fails, the response is the lexical error of chapter 12, unchanged. Otherwise parse. The parser reads the token list; it needs no catalog, so unknown tables and columns are not errors here.

**Response on success.** Exactly one row line holding the S-expression of P.4, then the status line `OK` (no count). The row is `| ` followed by the S-expression with the row escapes applied to the cell, that is, everything after the leading `| `: `\` to `\\`, `|` to `\|`, line feed to `\n`. (A name containing a vertical bar therefore appears as `\|` in the row; the string `a|b` appears as `(str "a\|b")`.)

**Response on error.** A single status line `ERR syntax: <message> at <line>:<col>` and no row lines. The message is free text on one line and must end with ` at ` and the position of P.5. The process keeps running.

A request that is not valid UTF-8 never reaches the parser (chapter 1 answers `ERR syntax`).

### P.3 The grammar

The grammar is the one in Concepts 2. Statement and clause keywords are those of Appendix A. The additional rules:

**Tokens.** The parser sees the token list of chapter 12 and nothing else: case, white space and comments are already gone. A statement ends with an optional single `;`, then `EOF`. Nothing may follow the `;`.

**Expressions.**

```
expr         = and-expr { OR and-expr }
and-expr     = not-expr { AND not-expr }
not-expr     = NOT not-expr | predicate
predicate    = additive [ predicate-tail ]
predicate-tail = ( "=" | "<>" | "!=" | "<" | "<=" | ">" | ">=" ) additive
               | IS [ NOT ] NULL
               | [ NOT ] BETWEEN additive AND additive
               | [ NOT ] IN "(" expr { "," expr } ")"
               | [ NOT ] LIKE additive
additive     = multiplicative { ( "+" | "-" ) multiplicative }
multiplicative = unary { ( "*" | "/" | "%" ) unary }
unary        = "-" unary | primary
primary      = INTEGER | REAL | STRING | NULL | TRUE | FALSE
             | IDENT | IDENT "." IDENT
             | IDENT "(" [ "*" | expr { "," expr } ] ")"
             | "(" expr ")"
```

The grouping rules follow from the grammar: `OR`, `AND`, `+ - * / %` group to the left, prefix `NOT` and `-` nest to the right, and the `predicate` level takes at most one tail. A `*` is an operand only as the sole argument of a call (so `count(*)` is accepted and `f(*, a)`, `f(a, *)` and `*` anywhere else in an expression are errors). `IN` needs at least one element.

**Select items.** `*`; `IDENT "." "*"`; or an expression with an optional alias, which is `AS IDENT` or a bare `IDENT`. A keyword is never an alias; quote it.

**Everything else** is as in Concepts 2 and 6: `FROM` is mandatory in a `SELECT`; `ON` is mandatory in a join; `HAVING` needs `GROUP BY`; `OFFSET` needs `LIMIT`; `LIMIT`, `OFFSET` and `FETCH` take `INTEGER` tokens only; `EXPLAIN` and `DECLARE ... FOR` take a `SELECT`; `ANALYZE` and `VACUUM` take at most one name; a `CREATE TABLE` column has a name, a type keyword, and at most one `NOT NULL` and at most one `PRIMARY KEY`.

### P.4 The tree and its printed form

**Shape of the output.** A node is printed as `(` *head* *child* ... `)`. Atoms are printed as given in the tables below. The reference implementation prints one space between items and none after `(` or before `)`, and you should do the same; the harness compares answers after normalizing the white space *between* tokens, so only that is flexible: an atom, a name, a string and the order of children must match exactly.

**Atoms.**

| Atom | Printed form | Example |
|---|---|---|
| name | bare if it matches `[a-z_][a-z0-9_]*`, otherwise in double quotes | `users`, `"Users"`, `"my table"` |
| string value | in double quotes | `"it's"` |
| number | the source text of the `INTEGER` or `REAL` token | `007`, `1.`, `1e-3` |

Inside double quotes, a backslash is printed `\\`, a double quote `\"`, a line feed `\n`. Every other character is printed as it is. A quoted name that looks like a bare name (`"from"`, `"a"`) is printed bare.

**Statement nodes.** Children are listed in the order shown; `?` marks a part that is only present when it was written.

| Node | Children |
|---|---|
| `(select` | `distinct`? `(items` *item*... `)` `(from` *source*... `)` `(where` *expr*`)`? `(group-by` *expr*...`)`? `(having` *expr*`)`? `(order-by` *key*...`)`? `(limit` *n*`)`? `(offset` *n*`)`? `)` |
| `(insert` | *table* `(columns` *name*...`)` `(row` *expr*...`)`... `)`; the `columns` list is empty if no column list was written |
| `(update` | *table* `(set` `(`*column* *expr*`)`... `)` `(where` *expr*`)`? `)` |
| `(delete` | *table* `(where` *expr*`)`? `)` |
| `(create-table` | *table* `(column-def` *name* *type* `not-null`? `primary-key`? `)`... `)`; *type* is `integer`, `real`, `text` or `boolean` |
| `(create-index` / `(create-unique-index` | *index* *table* `(columns` *name*...`)` *method*; *method* is `btree` (also when not written) or `hash` |
| `(drop-table` *name* `)`, `(drop-index` *name* `)` | |
| `(explain` *select* `)` | |
| `(analyze)`, `(analyze` *table* `)`, `(vacuum)`, `(vacuum` *table* `)` | |
| `(begin)`, `(commit)`, `(rollback)` | |
| `(declare` *name* *select* `)`, `(fetch` *name* *n*? `)`, `(close` *name* `)` | |

An *item* is `(star)`, `(star` *table* `)`, an expression, or `(as` *expr* *alias* `)`. A *source* is `(table` *name* *alias*? `)` or `(join` *left* *right* *condition* `)`, with *left* a source and *right* a `table`. A *key* is `(asc` *expr* `)` or `(desc` *expr* `)`; an `ORDER BY` key with no direction is `asc`.

**Expression nodes.**

| Source | Node |
|---|---|
| `INTEGER`, `REAL` | `(int` *text* `)`, `(real` *text* `)` |
| `STRING` | `(str` *string value* `)` |
| `NULL`, `TRUE`, `FALSE` | `(null)`, `(true)`, `(false)` |
| `name`, `t.name` | `(col` *name* `)`, `(col` *table* *name* `)` |
| `f(args)` | `(call` *name* *arg*... `)`; the argument `*` is printed as the atom `*`: `(call count *)`; no arguments: `(call now)` |
| `- x` | `(neg` *x* `)` |
| `a + b`, `a - b`, `a * b`, `a / b`, `a % b` | `(+` *a* *b* `)`, ... with the symbol as the head |
| `a = b`, `a <> b`, `a != b`, `a < b`, `a <= b`, `a > b`, `a >= b` | `(=` *a* *b* `)`, `(<>` ...; `!=` is printed `<>` |
| `a AND b`, `a OR b`, `NOT a` | `(and` *a* *b* `)`, `(or` *a* *b* `)`, `(not` *a* `)` |
| `a IS NULL`, `a IS NOT NULL` | `(is-null` *a* `)`, `(is-not-null` *a* `)` |
| `a [NOT] BETWEEN b AND c` | `(between` *a* *b* *c* `)`, `(not-between` ... `)` |
| `a [NOT] IN (b, c, ...)` | `(in` *a* *b* *c*... `)`, `(not-in` ... `)` |
| `a [NOT] LIKE b` | `(like` *a* *b* `)`, `(not-like` ... `)` |
| `( x )` | the tree of *x* |

Binary operators of one level have exactly two children, so `a + b + c` is `(+ (+ (col a) (col b)) (col c))`.

### P.5 Errors and positions

A syntax error is `ERR syntax: <message> at <line>:<col>`. A position is as in chapter 12, P.4: lines and columns count from 1, columns count characters, a tab is one column, only a line feed starts a line.

| Situation | Reported position |
|---|---|
| a lexical error anywhere in the text | as in chapter 12 (the first lexical error, even if a parse error comes earlier) |
| otherwise, a token that cannot continue any valid statement | the first character of that token |
| the text ends before the statement is complete | the end of the text: the line and column just after its last character |
| the text is empty or only white space and comments | the end of the text (`1:1` for an empty text) |
| a statement is followed by something other than `;` and the end | the first character of that token |
| a second `;` | that `;` |
| nesting deeper than your limit (P.6) | the token at which you gave up |

The first row is a consequence of tokenizing first. The second is the rule of Concepts 7: the *first* such token, scanning left to right; the parser stops there. A refused request changes nothing and prints no rows.

### P.6 Limits and costs

- **Nesting.** Parentheses, prefix `NOT`, prefix `-` and nested function-call arguments nest to at least 1,000 levels. Chains of at least 10,000 binary operators (`a - b - c ...`, `a OR b OR ...`) or 10,000 joins parse, and so do lists (select items, `IN` elements, `VALUES` rows, `ORDER BY` keys) of at least 50,000 items. A deeper nesting may be answered with `ERR syntax` (position: the token where you stopped) instead of a tree, but the process must answer and must not crash.
- **Cost.** `.ast` reads and writes no page: every `.stats` counter and the page count are unchanged by it. Time is linear in the length of the text.

### P.7 Interaction with earlier chapters

- **Lines that do not start with a dot** are still `ERR syntax` (chapter 1). SQL statements run through the front end from chapter 15; until then `.tokens`, `.ast` and (chapter 14) `.bind` are the only commands that read SQL.
- **`.ast` changes nothing.** It does not alter, create or read any table, index or counter, and it answers identically in an empty database and a full one. Names in the tree are not looked up.
- **Identifiers.** A table created with `.table create` is not consulted. The folding rules of chapter 12 apply: a `.table create` table named `Users` is reached from SQL as `"Users"`, which `.ast` prints `"Users"`.

### P.8 Example session

Lines starting with `#` are annotations.

```
# a query with five clauses; keywords and parentheses are gone
> .ast SELECT name, price * 2 AS p FROM items WHERE qty > 3 AND NOT hidden ORDER BY name DESC LIMIT 5
| (select (items (col name) (as (* (col price) (int 2)) p)) (from (table items)) (where (and (> (col qty) (int 3)) (not (col hidden)))) (order-by (desc (col name))) (limit 5))
OK

# left associativity; precedence of * over +; != becomes <>
> .ast select a - b - c, a + b * c, a != b from t
| (select (items (- (- (col a) (col b)) (col c)) (+ (col a) (* (col b) (col c))) (<> (col a) (col b))) (from (table t)))
OK

# NOT binds tighter than AND and looser than comparison; unary minus binds tighter than *
> .ast select not a = b and c, -x * y from t
| (select (items (and (not (= (col a) (col b))) (col c)) (* (neg (col x)) (col y))) (from (table t)))
OK

# joins are left-deep; the comma is a separate source
> .ast select * from t join u on t.id = u.id inner join v on u.k = v.k, w
| (select (items (star)) (from (join (join (table t) (table u) (= (col t id) (col u id))) (table v) (= (col u k) (col v k))) (table w)))
OK

# names: folded, quoted when needed; strings; a NULL; defaults made explicit
> .ast insert into "My Table" (a, B) values ('it''s', NULL)
| (insert "My Table" (columns a b) (row (str "it's") (null)))
OK
> .ast create unique index ix on t (a, b)
| (create-unique-index ix t (columns a b) btree)
OK

# the vertical bar in a name is escaped by the row rule, not by the S-expression
> .ast select "x|y" from t
| (select (items (col "x\|y")) (from (table t)))
OK

# errors: one line, no rows, the position of the first token that cannot continue
> .ast select a, from t
ERR syntax: unexpected keyword FROM, expected an expression at 1:11
> .ast select a from t where
ERR syntax: unexpected end of input, expected an expression at 1:22
> .ast select a = b = c from t
ERR syntax: unexpected operator =, expected FROM at 1:14
> .ast select a from t; select b from t
ERR syntax: unexpected keyword SELECT, expected end of statement at 1:18
> .ast select 'abc from t
ERR syntax: unterminated string literal at 1:8
```

### P.9 What you must keep working

Everything chapters 1 to 12 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 13` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 13
```

Use `--through 13` to include chapters 1 to 12. The tests are in `harness/chapters/ch13/`: three `.dbt` scripts with 353 golden requests, and three Python files with 17 tests. The randomized tests are seeded (`--seed N` replays a run) and build the expected answer by construction, not with a second parser: they generate a tree first, write it out as SQL by the precedence rules (the fewest parentheses that keep the meaning, plus random extra ones, random keyword case, random white space and comments), and require your answer to be that tree. The whole chapter runs in about ten seconds against a Python implementation.

The `.dbt` scripts use two directives: `@sexp`, new in this chapter, makes the next command's expected rows compare as S-expressions, ignoring white space between tokens; `@at <line>:<col>`, from chapter 12, checks that an `ERR` message ends with ` at <line>:<col>`.

| Test | What it checks |
|---|---|
| `expressions` | 124 expressions: associativity of every left-grouping operator, precedence between all eight levels, `NOT` and comparison, `IS NULL`, `BETWEEN`, `IN`, `LIKE` and their `NOT` forms, every literal form, qualified names, calls (`count(*)`, no arguments, nested), parentheses that leave no trace, comments between any two tokens. |
| `statements` | 73 whole statements: every statement type of the SQL subset, every clause of `SELECT`, aliases with and without `AS`, joins and comma lists, quoted names, defaults made explicit, optional `;`. |
| `errors` | 156 errors with the exact `line:col`: statements that end too early, tokens that cannot continue, `*` outside `count(*)`, comparisons that do not chain, constructs the grammar does not have, positions after newlines, tabs and multi-byte characters, lexical errors beating earlier parse errors. |
| `test_model.test_random_expressions_come_back_as_their_generating_trees` | 1,500 seeded expression trees, written with minimal parentheses by the precedence rules. |
| `test_model.test_random_statements_of_every_kind` | 1,500 seeded statements of every kind. |
| `test_model.test_a_token_no_statement_can_contain_is_an_error_exactly_there` | A valid statement with a stray statement keyword inserted at a random place: the error is at that token. |
| `test_model.test_a_lexical_error_is_reported_even_after_a_parse_error` | A parse error followed by a broken string, comment or character: the lexical error is reported. |
| `test_model.test_the_same_statement_in_many_spellings_gives_one_tree` | One tree, written four ways (case, white space, comments). |
| `test_protocol.*` (7 tests) | The argument rule and the two escapes; one row and bare `OK`; row escapes; no rows with `ERR`; exact command name; CRLF and pipelined requests; no catalog needed, nothing changed, state survives a restart. |
| `test_costs.test_parsing_reads_and_writes_no_pages` | P.6: every `.stats` counter and the page count are unchanged, for large inputs and errors. |
| `test_costs.test_nesting_of_1000_levels_in_every_form` | 1,000 levels of parentheses, `NOT`, `-` and nested calls; 10,000-term chains of `-`, `OR`, `AND`. |
| `test_costs.test_absurd_nesting_is_answered_not_fatal` | 100,000 levels of each form: a tree or `ERR syntax`, and the process lives. |
| `test_costs.test_wide_statements` | 50,000 select items, `IN` elements, `VALUES` rows and `ORDER BY` keys; a chain of 10,000 joins; an error at the end of a long statement. |
| `test_costs.test_time_grows_linearly_with_the_input` | Performance 6: eight shapes, 8x the input costs under 25x the time. |

### Debugging tips

- **Start with `.ast` and small input.** A failing golden test prints the request and the expected and actual rows. Run the same request by hand and compare the trees.
- **`a - b - c` gives `(- a (- b c))`.** Your loop is a recursion on the right. The new node's *left* child must be the tree so far.
- **`NOT a = b` gives `(= (not a) b)`.** `NOT` binds too tightly. Its operand must be a whole predicate (a comparison), so call the comparison level from `not`.
- **`a = b = c` is accepted.** The predicate level must take at most one tail. Write it as an `if`, not a `while`.
- **`BETWEEN 1 AND 5 AND b` fails or groups wrongly.** Parse the two bounds at the additive level, so that the first `AND` is consumed by `BETWEEN` and the second is left for the `AND` level.
- **`-x * y` gives `(neg (* x y))`.** The prefix minus binds too loosely. Parse it in `unary`, called from `multiplicative`, so that it takes only `x`.
- **The error is one token late.** You consumed the token before checking it. Check, then consume.
- **The error at the end of the text is on the wrong column.** The end position is *after* the last character, comments and white space included, not after the last token. Give the `EOF` token the offset equal to the length of the text.
- **A deep statement crashes the process.** Count depth and refuse at your limit, or run the parser where the stack is big enough. Prefix operators and call arguments recurse too, and so does a printer on a left-deep chain: print with an explicit stack.
- **A bad string is not reported first.** Tokenize the whole text before parsing, and do not convert numeric literals: keep their text.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **A Pratt parser.** Replace the ladder of section 4 with a binding-power table. Check that every golden test still passes and count the lines you saved.
- **Better messages.** Track the set of tokens each function would have accepted, and print `expected one of: ...` when several fit. Compare with what PostgreSQL says for `SELECT FROM`.
- **Error recovery.** Skip to the next `;` after an error and keep going, reporting several errors for a script. Decide what a multi-statement `.ast` would look like.
- **Source locations in the tree.** Give every node the offsets of the source it came from, and underline the offending part on a later error. Chapter 14's binder will want them for "unknown column" messages.
- **Round-trip.** Write an unparser from tree back to SQL, and check, with random statements, that `parse(unparse(parse(s)))` equals `parse(s)`. The tree is the contract; the text is not.
- **Reading.** Aho, Lam, Sethi and Ullman, *Compilers: Principles, Techniques, and Tools*, chapter 4 (syntax analysis: top-down and bottom-up parsing, LL(1), ambiguity and precedence); Vaughan Pratt, "Top Down Operator Precedence" (1973), and Eli Bendersky's and Matklad's essays on Pratt parsing; the PostgreSQL source `src/backend/parser/gram.y` and the SQLite documentation on its parser; Nystrom, *Crafting Interpreters*, the chapter on parsing expressions.
