# Chapter 14. Binding and Semantic Analysis

## Where we are

![The ByoDB architecture with the SQL front end layer highlighted](figures/ch14-architecture.svg)

*Figure 14.1. The ByoDB architecture. The SQL front end is still the layer under construction; this chapter builds its last stage.*

Chapter 13 gave every statement a shape. `select nme from users where id + 'a'` is a perfectly good tree: it has the right clauses in the right places, and the parser is satisfied. But the statement is nonsense. There may be no column called `nme`, and a number cannot be added to a string. The parser cannot know, because it never looked at the catalog and never asked what an operator means for a type. The **binder** does both. It walks the tree with the catalog from chapter 7 in hand, **resolves** every name to the column or table it denotes, **infers** the type of every expression, **checks** the rules that make a statement meaningful (types fit, aggregates are placed legally, a grouped query selects only what it may), and reports the result: the **output schema** of a query, or a categorized error.

After this chapter the front end is done. Text becomes tokens (chapter 12), tokens become a tree (13), and the tree becomes a **bound** statement that the planner of Part V can trust: every name points at a real column, every expression has a type, and nothing in it can fail for a reason that the catalog could have told us in advance. Nothing executes yet. The project is `.bind`, a meta-command that prints the output schema of a query so that the harness (and you) can see what the binder decided.

## Goals

By the end of this chapter you will be able to:

- explain what **name resolution** is, and implement it with **range variables**, aliases and scopes, including the cases of ambiguity and hiding;
- infer and check **types** for every expression of the SQL subset, with exactly one implicit conversion (INTEGER to REAL) and three-valued logic's `NULL` handled as a type of its own;
- apply the **aggregate and `GROUP BY` rules** with one small algorithm over resolved trees;
- bind `INSERT`, `UPDATE`, `DELETE`, `CREATE` and `DROP` against the catalog, and say which checks must wait until run time;
- derive the **output schema** of a `SELECT`: names, types, `*` expansion, and the order in which errors are found;
- keep binding off the disk entirely, by resolving names against a cached catalog, and keep it linear in the size of the statement.

## Concepts

### 1. What a binder is for

Here is the life of a name. The tokenizer turns the characters `Name` into `IDENT name` (it folds unquoted names to lower case). The parser puts it into the tree as `(col name)` without asking whether such a column exists. At that point `name` is only a *spelling*. The binder turns the spelling into a *reference*: this column, of this table, in this position of this row, of this type. Everything after the binder works with references; none of it ever searches for a name again.

![A parse tree enters the binder, which consults the catalog and produces an output schema or an error](figures/ch14-pipeline.svg)

*Figure 14.2. The binder takes the tree and the catalog and answers with a schema or an error. It reads only the catalog.*

The binder's work falls into four jobs.

1. **Resolve names.** Every table in `FROM` must exist; every column reference must name exactly one column in scope; every `*` is replaced by the columns it stands for.
2. **Infer and check types.** Each expression has a type, computed from its parts bottom-up, and each operator accepts only some types. `'a' + 1` is a type error; `WHERE 5` is a type error.
3. **Check the rules of the language.** Aggregates may not appear in `WHERE`. A query with `GROUP BY` may only select grouped things and aggregates. An `INSERT` must supply as many values as columns.
4. **Produce the answer.** For a query, the list of output columns (name and type) the executor will deliver; for anything else, nothing but the knowledge that the statement is meaningful.

Why is this a separate pass, and not part of the parser? Because it needs the catalog and the parser does not: the same text can be valid today and invalid after `DROP TABLE`, but its *grammar* has not changed. Keeping them apart gives a parser you can test without a database and a binder you can test without text.

The alternative is to bind lazily, at run time, and fail when the executor first meets `a + 'x'`. Failing early is better: the error comes before the first row rather than at the millionth, there is no half-done `UPDATE` to undo, and the plan is built from known types (chapter 18 must know that `x` is an INTEGER column before it can pick an index for it).

### 2. Range variables and scopes

A column does not live in a vacuum; it lives in a row that comes from somewhere in the `FROM` clause. Binding therefore starts with `FROM`, and what it builds is a **scope**: the list of **range variables** that a column reference may use.

A range variable is a name plus the table behind it. In `FROM users u, orders o` there are two: `u` ranges over `users`, `o` over `orders`. In `FROM users` there is one, named `users`. The rule is simple and has two consequences.

- **An alias replaces the table name.** After `users u`, the name `users` no longer exists in that query: `users.id` is an error, `u.id` is right. The alias is not an extra way to say the table; it is *the* name. (Real databases treat the original name the same way, and for the same reason: two uses of one table must be distinguishable.)
- **Names of range variables are unique within a `FROM`.** `FROM users, users` has two range variables with the same name and no way to tell them apart, so it is an error; `FROM users a, users b` is a self-join and is fine. The check is over the whole `FROM` list, commas and joins together.

Joins add a wrinkle: the `ON` condition of a join sees only the tables of its own join chain *so far*. In

```
FROM users u JOIN orders o ON u.id = o.user_id JOIN items i ON i.order_id = o.id, payments p
```

the first `ON` sees `u` and `o`; the second sees `u`, `o` and `i`; none of them sees `p`, which sits in another comma item, and the first cannot see `i`, which has not been joined yet. A reference to a name that is not visible yet is an error, even though the name exists elsewhere in the same `FROM`. It matches what the executor will be able to do: a join condition is evaluated when the join has produced a row from exactly those inputs. `WHERE`, `GROUP BY`, `HAVING`, the select list and `ORDER BY` see **all** range variables.

Aliases of the select list (`SELECT price * qty AS total`) are a different kind of name. They label outputs; they are not columns of any table. SQL lets exactly one place use them: `ORDER BY`. Writing `ORDER BY total` sorts by the output called `total`. Not `WHERE total > 10` (the output does not exist yet when `WHERE` is evaluated), not `GROUP BY total`, and not inside a larger expression: `ORDER BY total + 1` looks for a *column* `total`. ByoDB follows the common rule: a bare, unqualified name in `ORDER BY` is first matched against the aliases of the select list, and only if none matches is it taken as a column. If two outputs carry that alias, the reference is ambiguous. The harness exercises each of these.

### 3. Resolving a column

With the scope built, a column reference is looked up. The tree has two forms: `(col name)` and `(col table name)`.

![An unqualified name is looked up in every range variable; none, one or several hits decide the outcome](figures/ch14-name-lookup.svg)

*Figure 14.3. Resolving `name`, `id`, `o.id` and `nosuch` against `users u, orders o`. Two hits make `id` ambiguous.*

A **qualified** name `t.c` finds the range variable called `t` in scope (none: error) and then the column `c` in its table (none: error). An **unqualified** name `c` is searched for in *every* range variable in scope. Zero hits: no such column. One hit: that is the column. Two or more: **ambiguous**, an error, even if both columns have the same type, because the writer must say which one they meant. Users of `FROM users u JOIN orders o ON u.id = o.user_id` quickly learn to write `u.id`.

Two points about the lookup.

**Case.** The tokenizer has already folded unquoted names to lower case and kept quoted ones exactly (chapter 12). The catalog is case-sensitive and byte-exact (chapter 7). So `select Name from Users` finds a table called `users` and a column called `name`, and a table that was created as `Users` (with `.table create`) can be reached only by quoting: `from "Users"`. This is the standard SQL rule, and it surprises people exactly once. The binder does no folding of its own; it compares what the parser gives it.

**Cost.** A lookup for an unqualified name checks each range variable in scope. If each range variable keeps its columns in a hash map from name to position and type, that is one probe per range variable, so binding a statement is linear in its size and does not depend on how wide the tables are. A scan over the column list of each table would be quadratic for a wide table and a long select list.

What the lookup returns is not the name but a **column reference**: the index of the range variable in the `FROM` list and the position of the column in its table. Later stages (the planner, the executor) never search for names; a row from `users u JOIN orders o` is a concatenation, and `(range 1, column 2)` says where to look. The harness cannot see this, only the output schema, but it is the point of the whole pass.

### 4. Types

Every expression gets one of five types, which are the four column types of chapter 2 plus the type of the literal `NULL`: INTEGER, REAL, TEXT, BOOLEAN, and NULL, which this chapter calls **NULL**. The type is computed bottom-up from the operands, and the operator rules say which operand types are allowed.

![INTEGER widens to REAL; NULL fits every type; TEXT and BOOLEAN do not convert](figures/ch14-type-rules.svg)

*Figure 14.4. The types, the only implicit conversion, and the result types of arithmetic.*

**Implicit coercion: one arrow.** An INTEGER can be used where a REAL is wanted: `score * 2` is REAL, `score = 3` compares a REAL with an INTEGER, `INSERT ... VALUES (3)` into a REAL column stores 3.0. This is called **widening**: no information is lost for values that fit in 53 bits, and it is the one conversion that never surprises. Everything else is an error. A REAL does not fit an INTEGER column (what would `1.5` become?). A number is not text, and a boolean is not a number: `WHERE 1`, `name = 1` and `active = 1` are errors, and the message tells the writer to say what they mean. A language with many implicit conversions is convenient until `'10' < '9'` or `1 = '1'` quietly does something the writer did not intend.

**The NULL type.** The literal `NULL` has no type of its own in the sense of a column type; it is the value that belongs to every type. In the type system that is a type that **fits anywhere**: it can be added to a number, compared with a string, stored in a column of any type. Combined with another type it takes that type: `1 + NULL` is INTEGER, `NULL = 'a'` is BOOLEAN. Combined only with itself it stays NULL: `NULL + NULL` is NULL, and a query `SELECT NULL FROM t` has an output column of type NULL.

**Rules by operator.** A short table is all there is.

| Operator | Operand types | Result |
|---|---|---|
| `+ - * /` | numbers (INTEGER, REAL) or NULL | INTEGER if both INTEGER, else REAL; with a NULL operand, the other operand's type |
| `%` | INTEGER or NULL | INTEGER |
| unary `-` | number or NULL | the operand's type |
| `= <> < <= > >=` | two operands that **unify** | BOOLEAN |
| `AND OR NOT` | BOOLEAN or NULL | BOOLEAN |
| `IS [NOT] NULL` | anything | BOOLEAN |
| `[NOT] BETWEEN` | all three operands unify | BOOLEAN |
| `[NOT] IN (...)` | the left operand and every list element unify | BOOLEAN |
| `[NOT] LIKE` | TEXT or NULL, both sides | BOOLEAN |

Two types **unify** if they are equal, or one is NULL, or they are INTEGER and REAL (the result is REAL). Three or more types unify if they do pairwise, by folding: `id IN (1, 2.5, NULL)` has types INTEGER, INTEGER, REAL, NULL, and unify to REAL. `name IN ('a', 1)` has no common type and is an error. Division of two INTEGERs is INTEGER (integer division, discussed in chapter 15, which defines what it does); `%` accepts INTEGER only because a REAL remainder has semantics that are easy to get wrong and no one here needs. Comparing BOOLEANs with `<` is allowed (`false < true`), because chapter 2's key encoding already orders them.

**Conditions.** `WHERE`, `HAVING` and the `ON` of a join take a **condition**: an expression of type BOOLEAN (or NULL, which is "no row passes", and is useful in generated queries). An INTEGER is not a condition. `WHERE 5` and `WHERE id` are errors. Treating nonzero as true would accept `WHERE id = 1 OR id`, which is almost certainly a typo, and different systems would disagree about what it means.

**Literals.** An INTEGER token is kept as text by the parser (chapter 13), so it falls to the binder to check that it **fits**: 64 bits, signed. `9223372036854775807` is fine, `9223372036854775808` is an error. One literal needs care. The tree for `-9223372036854775808` is `(neg (int 9223372036854775808))`: negation applied to a literal, and the literal alone does not fit. The binder therefore treats the literal directly below a unary minus specially, allowing magnitude up to 2^63, which is exactly what makes `INT64_MIN` writable. This is **constant folding** in its smallest form: the binder looks at a constant subtree, `neg` of a literal, and treats it as the single constant it means. A REAL literal must be finite: `1e999` is an error (it overflows a double). `LIMIT` and `OFFSET` values must fit too.

Nothing is evaluated here. `1 / 0` binds fine and has type INTEGER; what happens at run time is the executor's business (chapter 15). The binder decides what an expression *is*, not what it is *worth*.

### 5. Aggregates and GROUP BY

Aggregation changes what a query is. `SELECT name, score FROM users` returns one row per input row. `SELECT name, count(*) FROM users GROUP BY name` returns one row per *group*, and in each output row `count(*)` means the number of rows of that group. Now the select list may contain only things that have one value per group. The rule:

> In a query with aggregation, every column reference outside an aggregate call must be part of a **grouped expression**.

A query **has aggregation** if it has a `GROUP BY`, or if an aggregate call appears in its select list or `ORDER BY` (`HAVING` cannot occur without `GROUP BY`, chapter 13). (A query with `count(*)` and no `GROUP BY` has exactly one group, the whole table, which is why `SELECT name, count(*) FROM users` is an error: which `name`, of the thousand rows in the single group?)

**Aggregate calls.** The functions are `count`, `sum`, `min`, `max` and `avg`. Their typing is a small table.

| Call | Argument | Result |
|---|---|---|
| `count(*)` | none | INTEGER |
| `count(e)` | any type except NULL | INTEGER |
| `sum(e)` | INTEGER or REAL | the argument's type |
| `avg(e)` | INTEGER or REAL | REAL |
| `min(e)`, `max(e)` | any type except NULL | the argument's type |

Wrong argument counts (`count()`, `sum(a, b)`) and `*` for anything but `count` are type errors; an unknown function name is a *name* error. The argument of an aggregate may not be a bare `NULL` (it has no type to aggregate), and it may not contain another aggregate: `sum(count(*))` is an error, because "the sum over each group of the count of the group" is a question this SQL does not ask. Aggregates are legal in the select list, `HAVING` and `ORDER BY`, and nowhere else. In `WHERE` they would make no sense (the groups do not exist yet when `WHERE` filters rows), and in `GROUP BY`, `ON`, `INSERT`, `UPDATE` and `DELETE` there is no group to aggregate.

**The check.** After everything is resolved and typed, each expression of the select list, `HAVING` and `ORDER BY` of an aggregating query goes through a small walk. The walk needs one thing: a way to say that two *resolved* expressions are the same. Compare after resolution, not before: `u.name` and `name` are the same column reference, so `SELECT name ... GROUP BY u.name` is fine. Compare structurally: `id + 1` equals `id + 1`, a literal equals a literal with the same token text, and operand order matters (`1 + id` is not `id + 1`; real systems do not rearrange either).

```
function check_grouped(e, group_set):
    stack = [e]
    while stack not empty:
        x = pop(stack)
        if x is in group_set:           continue   # a grouped expression: accepted whole
        if x is an aggregate call:      continue   # its argument is per-row, not checked
        if x is a column reference:     error type   # outside every aggregate, not grouped
        push every child of x
```

![Three small trees checked against GROUP BY id](figures/ch14-grouping-check.svg)

*Figure 14.5. With `GROUP BY id`: `id * 2 + 1` passes, `id + score` fails at `score`, and `id + count(score)` passes because an aggregate's argument is not examined.*

The walk is a classic one-pass check: linear in the size of the expression, no backtracking. Its results are the ones people expect. `SELECT id + 1 FROM t GROUP BY id` passes (the only column is grouped). `SELECT id FROM t GROUP BY id + 1` fails (the expression `id` is not grouped; only `id + 1` is). `SELECT 1, count(*) FROM t` passes, since constants name no column. `SELECT *` over a grouped query passes only if every column is grouped, which is rarely what the writer wants, so the error is useful.

`HAVING` is a condition over groups, so it is subject to the same walk, and it may contain aggregates (`HAVING count(*) > 1`) that the select list never mentions. `ORDER BY` of an aggregating query is also walked: `ORDER BY id` is an error unless `id` is grouped, while `ORDER BY count(*) DESC` is fine. Aliases are resolved first, so `ORDER BY c` where `c` is `count(*) AS c` is the aggregate and passes.

**DISTINCT and ORDER BY.** `SELECT DISTINCT name FROM users ORDER BY id` asks for one row per distinct name, sorted by an id that no longer exists (which of the ids?). The binder enforces the standard rule: with `DISTINCT`, every `ORDER BY` expression must be one of the selected expressions (compared after resolution, aliases included), else it is an error. `SELECT DISTINCT id + 1 ... ORDER BY id + 1` passes.

### 6. Order of binding and which error is reported

A statement can contain both a name error and a type error. The harness matches only the category, so every implementation must report the same one, which means every binder must look for errors in the same order. The order follows the *logical* order of the clauses (what each clause needs to exist before it can be understood), not the order in which they are written.

![Binding proceeds FROM, WHERE, GROUP BY, HAVING, select items, ORDER BY, LIMIT, then the grouping check](figures/ch14-binding-order.svg)

*Figure 14.6. Binding order of a `SELECT`, and what each part can see.*

`FROM` goes first, because it creates the scope; each `ON` is bound as its join is added. `WHERE` follows (it filters the rows the others see), then `GROUP BY` and `HAVING`, then the select list, then `ORDER BY` (which may refer to the select list's aliases), then `LIMIT` and `OFFSET`. (The order is fixed so that every implementation reports the same first error.) The grouping check comes **last**, over the finished items, `HAVING` and `ORDER BY`, followed only by the `DISTINCT` check. This has a consequence worth saying aloud: a statement that has both an unknown column in `ORDER BY` and a non-grouped column in its select list reports the *unknown column*, because the grouping rule is only meaningful for a statement whose names all resolve.

Inside an expression, operands are bound left to right, and *both* operands before the operator's own check. In `'a' + nosuch` both operands are bound before `+` is checked; the right one finds no such column, so the error is a name error, not the type error of adding text. In `('a' + 1) + nosuch`, the left subtree is complete (and wrong) before the right is looked at, and the error is the type error.

Statements other than `SELECT` have their own, shorter orders, given in the Project section: the table, then the column list, then each value or assignment in order.

Syntax errors come before all of it, of course: nothing is bound until the whole text has parsed.

### 7. Binding the other statements

`INSERT`, `UPDATE` and `DELETE` bind like a `SELECT` with a very small `FROM`, and the added rules are about what may be *stored*.

**Assignability.** A value of type S can be stored in a column of type C when S equals C, or S is INTEGER and C is REAL, or S is NULL. Everything else is a type error. This is the same widening as in expressions and the same as `.insert` of chapter 7 already does. The rules for `INSERT ... VALUES` also include **arity**: with a column list, every row must have exactly that many values; without one, exactly as many as the table has columns. The values of an `INSERT` are bound with an **empty scope**: there is no row for a column reference to come from, so `INSERT INTO t VALUES (id)` is a name error, not a surprise at run time. `UPDATE` and `DELETE` bind their `WHERE` (and `SET` expressions) against the one table, by its own name.

**DDL.** `CREATE TABLE` must name a table that does not yet exist, with a table name and column names that are valid for the catalog (chapter 7: letters, digits and underscores, up to 64 characters, not starting with a digit; a table name may not begin with `sys_`) and column names that do not repeat. If any column is `PRIMARY KEY`, the index name `<table>_pk` must be free (chapter 10). `CREATE INDEX` needs an existing table, existing columns without repeats, and an unused index name. `DROP TABLE` and `DROP INDEX` need the thing to exist; `ANALYZE t` and `VACUUM t` need the table. `EXPLAIN` and `DECLARE ... FOR` bind their `SELECT`, with the statement around it adding nothing. `BEGIN`, `COMMIT`, `ROLLBACK`, `FETCH` and `CLOSE` bind trivially: whether a cursor is open or a transaction is active is state of a *session*, not of the catalog, and only the session knows.

That last remark generalizes into a rule of thumb for what to check where. The binder checks what the **catalog and the statement alone** determine: existence of tables, columns and indexes; types; arity; legal placement of aggregates. It does **not** check what depends on the *data* or on *runtime state*, which belongs to the executor: a `NOT NULL` or `PRIMARY KEY` violation, a duplicate key in a unique index, a cursor that was never declared. The line is the usual one: the binder gives answers that stay true until the catalog changes. One catalog-only check is deliberately left to the executor as well, so that it keeps chapter 10's category: `DROP INDEX users_pk` (the primary key's index) is `ERR constraint` at run time, and `.bind` answers `OK`.

### 8. The output schema

A query's output is a list of columns, each with a **name** and a **type**. The type is the type of the item's expression. The name follows a rule every user knows from experience:

| Item | Name |
|---|---|
| `expr AS alias` or `expr alias` | the alias |
| a column reference, `c` or `t.c` | the column's name `c` (as stored: case kept) |
| an aggregate call, `count(*)`, `sum(x)` | the function name: `count`, `sum` |
| anything else | `?column?` |

`*` expands to every column of every range variable, in `FROM` order and, within each table, in definition order; `t.*` expands to the columns of one range variable. Output names need not be unique: `SELECT * FROM users u, orders o` has two columns called `id`, and the schema says so. (The executor delivers columns by position; names only matter to a human reading a header.) `DISTINCT`, `ORDER BY`, `LIMIT` and `OFFSET` do not change the schema.

This is exactly what `.bind` prints, one `name:TYPE` per line, and it is what makes the binder testable from outside: types and names are the only part of the bound tree that the contract can see. Inside, the binder keeps more: for every node the resolved references, the types, the grouped-or-not marks, and (what a later chapter will want) which tables a predicate mentions. Chapter 18's predicate pushdown is a question about the set of range variables an expression touches, and that set is easy to compute while resolving. It is cheaper to collect it here, in one pass, than to rediscover it later.

## Performance

Binding is cheap and should stay so, but it has one real cost and two traps.

### 1. The catalog is the cost

Binding touches the catalog and nothing else. It never opens a table, never reads a row, never looks at an index entry. A binder that asked the buffer pool for a page on every column lookup would turn each statement into several page accesses (a hit, ideally, but still lock-step work and counters moving). So the catalog is **cached in memory**, as chapter 7 already requires: it is loaded from its heap pages once, the first time something needs it, and after that every lookup is a hash probe. With a warm catalog a `.bind`, accepted or refused, performs **no** disk read, no disk write, and moves no pool counter at all. The harness checks this with `--pool-size 8` after `.pool clear` and `.stats reset`: 500 binds, every counter 0.

The first bind after a restart reads the catalog's pages, which for a handful of tables is a handful of pages: the harness allows at most 12 reads for a database of two tables, in a file of dozens of pages. A bind never scales with the size of the *tables*, only with the size of the *schema*, and the catalog for even a thousand tables is a few hundred pages, read once.

The price of a cache is **invalidation**. If DDL changes the catalog, the cached copy must change with it, in the same step, or a later `.bind` answers from a world that no longer exists. The test for this is blunt: `.table create`, then `.bind` sees the table; `.table drop`, then `.bind` no longer does; `.index create`, then the name is taken. A database with several sessions or with replicas must do more (a broadcast of invalidations; PostgreSQL's `relcache` and `syscache` are exactly this), but within one process there is a single copy and the rule is: update the cache where you update the page.

### 2. Time and space

The binder visits each node once, does constant work (a hash probe for a name, a table lookup for an operator's rule), and the grouping check visits each node of the select list, `HAVING` and `ORDER BY` at most once more. A statement of *n* nodes is bound in O(*n*) time; space is O(*d*) for the recursion plus the resolved tree. The harness checks that a statement eight times larger takes at most 25 times as long (a quadratic binder would take 64 times as long), for shapes that include 20,000 aggregate columns, 20,000 `ORDER BY` keys and thousands of `OR`s.

How to lose it:

- **Scanning a column list** per reference instead of a map per range variable: quadratic for wide tables and long lists.
- **Rebuilding the alias set** per `ORDER BY` key, or scanning the select list for each key. Build the map once.
- **Comparing expressions by printing them** for the grouping check. Printing is O(size) and makes the check quadratic on a long select list; compare nodes, or intern each resolved expression and compare identities.
- **Recursion on a left-leaning chain.** `a + b + c + ... ` of 10,000 terms is a tree 10,000 levels deep on its left spine. A recursive binder uses a stack frame per level. Either run with enough stack or iterate along the spine. `ERR capacity` is allowed only for true nesting (parentheses, prefix operators) beyond a limit of at least 1,000, never for a chain of up to 10,000 operators (Project P.9).

### 3. Constant folding

The binder is a convenient place to fold constants, and it is the cheapest one: it is already looking at literals. `-9223372036854775808` needs folding to bind at all (section 4). Why stop there? `WHERE 1 = 1`, `WHERE price > 2 * 10` and `SELECT 1 + 2` could all be evaluated once, at bind time, instead of once per row. A real system folds aggressively: PostgreSQL does it in the planner (`eval_const_expressions`), SQLite in its expression optimizer.

Two cautions explain why this chapter folds so little. First, **folding changes errors**. `1 / 0` folded at bind time is a statement that fails before running, while unfolded it fails only if a row reaches it (and `WHERE false AND 1/0 = 1` should not fail at all). A fold must either evaluate with the same semantics as run time or leave the expression alone when it would error. Second, folding is a rewrite, and chapter 18 is where rewrites live, next to predicate pushdown and projection pushdown, working on a tree that is already bound and typed. Here you do the minimum that the language needs, and you leave the optimization for the pass that is built for it.

### 4. What real systems do

- **PostgreSQL** calls this stage *parse analysis*. `transformStmt` walks the raw parse tree with a `ParseState` that holds the **range table** (the range variables) and **namespace** (what names are visible; a `JOIN ... ON` pushes a restricted one). Names resolve against the system catalogs through the `syscache` and `relcache`, with invalidation messages for DDL. Types go through a large table of implicit and explicit **casts** and a function-resolution step that chooses an overload by argument types; ByoDB has no overloads and one cast, so its rules fit in a table.
- **SQLite** does name resolution in `sqlite3ResolveExprNames`, after parsing and before code generation, and resolves by walking a `NameContext` chain. Unlike ByoDB it is lenient with types (it has "type affinity", not strict types, and converts at run time), so its type checking is much lighter.
- **MySQL** has the check of section 5 as `ONLY_FULL_GROUP_BY`, optional for years because users depended on the lenient behavior, which returned an arbitrary row of each group.
- **Prepared statements** are bound once, and the bound statement depends on the catalog it was bound against. When DDL changes a table that a prepared statement mentions, the statement must be **re-bound** (PostgreSQL invalidates cached plans and re-analyzes; the cost shows up as a one-time delay). This is why a plan cache needs the invalidation machinery of section 1.

### 5. What the harness measures

As before: counters, not clocks, except for linearity.

- With a warm catalog, any mix of 500 `.bind` requests, accepted and refused, leaves every `.stats` counter at 0 and the page count unchanged.
- The first `.bind` after a restart reads at most 12 pages for a two-table schema, in a file much larger than that.
- Catalog changes made with `.table create`, `.table drop` and `.index create|drop` are visible to the next `.bind`, including across restarts.
- 1,000 nested levels of every form bind, as do 10,000-operator chains; 100,000 nested levels are answered, not fatal; lists of 50,000 items bind.
- Eight times the input costs at most 25 times the time, for eight shapes of statement.

## Project

This section is normative. The harness tests exactly what is written here and nothing else.

### P.1 What to build

1. A **binder**: a function from the syntax tree of one statement (chapter 13) and the catalog (chapter 7, with the index catalog of chapter 10) to either the output schema of a `SELECT` or a bind error with a category.
2. The meta-command **`.bind <sql>`**, which tokenizes, parses and binds the statement and prints the result.

No new flags and no new `.stats` keys. The binder reads and writes no table, index or heap page. Everything from chapters 1 to 13 keeps working. SQL statements are still not executable (chapter 15): the tables the harness binds against are made with `.table create` and `.index create`, which build exactly the catalog entries that `CREATE TABLE` and `CREATE INDEX` will later build.

### P.2 The `.bind` command

**Request.** `.bind` followed by one space and the SQL text, or `.bind` alone (the text is then empty). The command name is case-sensitive. The argument is decoded exactly as for `.tokens` and `.ast` (chapter 12, P.2): `\\` becomes one backslash, `\n` one line feed, and a backslash followed by anything else stays.

**Processing.** Tokenize and parse the whole text; if that fails, the response is the error of chapter 12 or 13, **unchanged**: the same message and position `.ast` would give (`ERR syntax: ... at <line>:<col>`). Otherwise bind the tree, in the order of P.8, against the catalog as it is *now*.

**Response, a `SELECT`.** One row line per output column, in output order, `| <name>:<TYPE>`, then the status line `OK` (no count). `<TYPE>` is one of `INTEGER`, `REAL`, `TEXT`, `BOOLEAN`, `NULL`. The row is subject to the row escapes of the contract (`\` to `\\`, `|` to `\|`, line feed to `\n`), applied to the whole text `name:TYPE`. A name may itself contain a colon (`"x:y"`); the type is what follows the **last** colon.

**Response, any other statement.** The status line `OK` alone, no row lines: `INSERT`, `UPDATE`, `DELETE`, `CREATE TABLE`, `CREATE INDEX`, `DROP`, `EXPLAIN` and `DECLARE` (their `SELECT` is bound, and any error in it is reported), `ANALYZE`, `VACUUM`, `BEGIN`, `COMMIT`, `ROLLBACK`, `FETCH`, `CLOSE`.

**Response, a bind error.** A single status line `ERR <category>: <message>` and no row lines, with category `name`, `type` or (P.9) `capacity`. The message is free text on one line. It carries no position: the tree of chapter 13 does not record one. The process keeps running, and the catalog and the data are unchanged: `.bind` never changes anything.

### P.3 Names and scopes

1. **Range variables.** Each entry of `FROM` makes one range variable: its alias if it has one, else the table's name. A table that does not exist is `ERR name`. Two range variables with the same name anywhere in one `FROM`, commas and joins included, are `ERR name`.
2. **Hiding.** A table with an alias is known only by the alias in that query.
3. **Columns.** A qualified column `t.c` needs a range variable `t` in scope and a column `c` in its table (else `ERR name`). An unqualified `c` needs exactly one range variable in scope with a column `c`: none is `ERR name`, two or more is `ERR name` (ambiguous).
4. **Scopes.** The `ON` condition of a join sees the range variables of its own join chain up to and including the table being joined. Everything else (`WHERE`, `GROUP BY`, `HAVING`, select items, `ORDER BY`) sees all range variables of the `FROM`. `INSERT ... VALUES` sees none. `UPDATE` and `DELETE` see the one table, by its own name.
5. **Output aliases.** A key of `ORDER BY` that is a bare unqualified name is first matched against the explicit aliases of the select items (`AS` or bare); one match means the key is that item, two or more matches is `ERR name`; none means the name is a column as in 3. Aliases are visible nowhere else, and a key that is anything but a bare name does not use them. Names produced by `*` or by column references are not aliases.
6. **Names are exact.** Names are compared byte for byte as the parser delivers them (chapter 12 folded the unquoted ones). A table made with `.table create Items` is `"Items"` in SQL. There are no catalog tables to address: `sys_tables` is `ERR name`.

### P.4 Types

1. **Types of nodes.** An INTEGER literal is INTEGER, a REAL literal is REAL, a string is TEXT, `TRUE` and `FALSE` are BOOLEAN, `NULL` is NULL, a column is its declared type.
2. **Unify.** Types `a`, `b` unify if equal, or one is NULL (the result is the other), or they are INTEGER and REAL (the result is REAL). Several types unify by folding, left to right. Failure is `ERR type`.
3. **Operators.** As the table in Concepts 4: `+ - * /` over INTEGER, REAL, NULL; result INTEGER if both INTEGER, REAL if either is REAL, else the other's type, NULL only for NULL with NULL; `%` over INTEGER or NULL, result INTEGER; unary `-` over INTEGER, REAL or NULL, result the operand's type; comparisons over two unifying operands, result BOOLEAN; `AND`, `OR`, `NOT` over BOOLEAN or NULL, result BOOLEAN; `IS [NOT] NULL` over anything, BOOLEAN; `[NOT] BETWEEN` and `[NOT] IN` over operands that all unify, BOOLEAN; `[NOT] LIKE` over TEXT or NULL operands, BOOLEAN. A violation is `ERR type`.
4. **Conditions.** `WHERE`, `HAVING` and `ON` must be BOOLEAN or NULL; otherwise `ERR type`.
5. **Literals.** An INTEGER literal's value must be at most 9223372036854775807, except a literal that is the direct operand of unary minus, which may be 9223372036854775808. A REAL literal must be finite. `LIMIT` and `OFFSET` must be at most 9223372036854775807. A violation is `ERR type`. Nothing else is evaluated: `1 / 0` binds.
6. **Assignability.** A value of type S may be stored in a column of type C if S = C, S is NULL, or S is INTEGER and C is REAL; otherwise `ERR type`.

### P.5 Aggregates and grouping

1. **Functions.** `count`, `sum`, `min`, `max`, `avg`, exact lower-case names. Any other name is `ERR name`.
2. **Arguments.** `count(*)`: no other function takes `*`. Every other call takes exactly one expression, not of type NULL, containing no aggregate. `sum` and `avg` take INTEGER or REAL. Violations are `ERR type`.
3. **Result types.** `count`: INTEGER; `sum`: the argument's type; `avg`: REAL; `min`, `max`: the argument's type.
4. **Placement.** Aggregates are allowed in the select items, `HAVING` and `ORDER BY` of a `SELECT`; anywhere else (`WHERE`, `GROUP BY`, `ON`, `VALUES`, `SET`, the `WHERE` of `UPDATE` and `DELETE`) they are `ERR type`.
5. **Aggregating queries.** A `SELECT` aggregates if it has `GROUP BY` or contains an aggregate call in its items, `HAVING` or `ORDER BY`. In one, every expression of the items, `HAVING` and the `ORDER BY` keys (after alias substitution) must pass `check_grouped` over the resolved `GROUP BY` expressions, else `ERR type`. Resolved expressions are equal if they have the same shape, the same operators, the same literals (by token text) and the same column references (so `t.a` equals `a` when `a` resolves to the same column of `t`).
6. **DISTINCT.** If the `SELECT` has `DISTINCT`, every `ORDER BY` key (after alias substitution) must equal, after resolution, one of the select items' expressions, else `ERR type`. `*` stands for its expansion.

### P.6 Statements other than `SELECT`

Check in the order given; the first failure is the answer.

| Statement | Checks, in order |
|---|---|
| `INSERT` | the table exists (`name`); each listed column exists (`name`) and is listed once (`name`); then for each row, in order: its value count equals the number of listed columns, or of table columns when none were listed (`type`); then each value, left to right, bound with an empty scope (`name`, `type`) and assignable to its column (`type`) |
| `UPDATE` | the table exists; for each assignment in order: its column exists (`name`) and is not assigned twice (`name`), its expression binds (`name`, `type`) and is assignable (`type`); then `WHERE`, a condition |
| `DELETE` | the table exists; `WHERE`, a condition |
| `CREATE TABLE` | the name is a valid catalog name (letters, digits and underscores, not starting with a digit, at most 64 characters) and does not start with `sys_` in any letter case; no table of that name exists; each column name is valid and not repeated; if any column is `PRIMARY KEY`, no index named `<table>_pk` exists. All `ERR name` |
| `CREATE INDEX` | the index name is valid; the table exists; each column exists and is listed once; no index of that name exists. All `ERR name` |
| `DROP TABLE`, `DROP INDEX`, `ANALYZE t`, `VACUUM t` | the table or index exists (`name`) |
| `EXPLAIN`, `DECLARE c CURSOR FOR` | the `SELECT` binds |
| `ANALYZE`, `VACUUM`, `BEGIN`, `COMMIT`, `ROLLBACK`, `FETCH`, `CLOSE` | nothing to check |

Not checked: `NOT NULL`, `PRIMARY KEY` and `UNIQUE` violations, `DROP INDEX <table>_pk`, whether a cursor exists or a transaction is active. `.bind` answers `OK` for these.

### P.7 The output schema

1. **Items.** One output column per select item, except that `*` yields one per column of every range variable in `FROM` order (each table's columns in definition order) and `t.*` one per column of the range variable `t` (`ERR name` if there is none).
2. **Types.** The type of the item's expression (P.4, P.5); for `*`, the declared types.
3. **Names.** An alias if the item has one; else the column's name for a column reference; else the function name for an aggregate call (`count`, `sum`, `min`, `max`, `avg`); else the name `?column?`. Names are printed as stored (quoted names keep their case). Duplicate names are kept.
4. `DISTINCT`, `ORDER BY`, `LIMIT` and `OFFSET` do not change the schema.

### P.8 Order of errors

1. A lexical or syntax error (no binding happens).
2. `SELECT`: the `FROM` list in order (each table, then its `ON`, which may fail by `name` or `type`), `WHERE`, `GROUP BY` expressions in order, `HAVING`, the items in order (with `*` expanded), the `ORDER BY` keys in order, `LIMIT`, `OFFSET`, then the grouping check of P.5.5 (items, then `HAVING`, then `ORDER BY` keys), then the `DISTINCT` check of P.5.6.
3. Within an expression: operands from left to right, each completely bound and checked, and then the operator's own checks. For a call: the function name (`name`), then nesting and placement of an aggregate and the argument count and `*` rule (`type`), then the argument is bound (`name`, `type`) and its type checked (`type`).
4. Other statements: as listed in P.6.

### P.9 Limits and costs

- **Nesting.** Parentheses, prefix `NOT`, prefix `-` and nested operator expressions bind to a depth of at least 1,000 levels; chains of at least 10,000 binary operators bind; lists (select items, `IN` elements, `VALUES` rows, `ORDER BY` and `GROUP BY` keys) of at least 50,000 items bind, as do `FROM` lists of at least 100 tables. A statement nested deeper than your limit may be answered with `ERR capacity` (or the parser's `ERR syntax`), but the process must answer and must not crash.
- **Cost.** With the catalog loaded, `.bind` reads and writes no page and changes no `.stats` counter. Loading the catalog on the first `.bind` after a start may read its pages (at most 12 in the harness's two-table database). Time is linear in the size of the statement.
- **The catalog is current.** A table or index created or dropped by an earlier command is seen by the next `.bind`, including after a restart.

### P.10 Interaction with earlier chapters

- **Lines that do not start with a dot** are still `ERR syntax` (chapter 1). `.tokens`, `.ast` and `.bind` are the only commands that read SQL until chapter 15.
- **`.bind` changes nothing.** No table, index, row, counter or page changes. It answers the same on a table of one row and of a million.
- **Table names.** Tables made with `.table create` have exactly the names given there, case-sensitive. A column list is as in `.table describe`. `.table create ... :pk` is a primary key whose index is named `<table>_pk`.
- **`.ast` is unchanged.** It does not consult the catalog.

### P.11 Example session

The tables are made as in chapters 7 and 10. Lines starting with `#` are annotations.

```
> .table create users id:INTEGER:pk name:TEXT score:REAL active:BOOLEAN
OK
> .table create orders id:INTEGER user_id:INTEGER total:REAL
OK

# a plain query: names and types
> .bind select name, score * 2 from users where active
| name:TEXT
| ?column?:REAL
OK

# stars expand in FROM order; duplicate names are kept
> .bind select * from users u join orders o on u.id = o.user_id
| id:INTEGER
| name:TEXT
| score:REAL
| active:BOOLEAN
| id:INTEGER
| user_id:INTEGER
| total:REAL
OK

# aggregates: names, types, and an alias that ORDER BY can use
> .bind select u.name, count(*), sum(o.total) as spent from users u join orders o on o.user_id = u.id group by u.name order by spent desc
| name:TEXT
| count:INTEGER
| spent:REAL
OK

# name errors
> .bind select nme from users
ERR name: no such column: nme
> .bind select id from users, orders
ERR name: column id is ambiguous
> .bind select users.id from users u
ERR name: no table or alias named users here

# type errors
> .bind select 'a' + 1 from users
ERR type: operator + needs numbers, not TEXT
> .bind select id from users where id
ERR type: WHERE must be BOOLEAN, not INTEGER
> .bind select name, count(*) from users
ERR type: column name must appear in GROUP BY or inside an aggregate

# the same column grouped by another spelling is fine
> .bind select users.name, count(*) from users group by name
| name:TEXT
| count:INTEGER
OK

# the smallest INTEGER is writable; one more is not
> .bind select -9223372036854775808 from users
| ?column?:INTEGER
OK
> .bind select 9223372036854775808 from users
ERR type: integer literal 9223372036854775808 out of range

# DML and DDL: OK, or an error
> .bind insert into users (id, score) values (1, 2)
OK
> .bind insert into users (id) values (1.5)
ERR type: cannot store REAL in an INTEGER column
> .bind update users set name = 'x' where id = 1
OK
> .bind create table users (a integer)
ERR name: table users already exists

# a syntax error is the parser's, with its position
> .bind select from users
ERR syntax: unexpected keyword FROM, expected an expression at 1:8
```

### P.12 What you must keep working

Everything chapters 1 to 13 specify: run `python3 harness/run.py --cmd "<your launch command>" --through 14` before you call the chapter done.

## Validation

Run the harness against your program:

```
python3 harness/run.py --cmd "<your launch command>" --chapter 14
```

Use `--through 14` to include chapters 1 to 13. The tests are in `harness/chapters/ch14/`: five `.dbt` scripts with 382 golden requests, and three Python files with 23 tests. The randomized tests are seeded (`--seed N` replays a run) and build the expected answer by construction, not with a second binder: a generator writes an expression of a requested type over a random schema, so it knows the type it wrote; planted errors are exactly one mistake of a known category. The whole chapter runs in about ten seconds against a Python implementation.

The `.dbt` scripts begin by making their tables with `.table create` and `.index create`, then use only `.bind`, with two directives from earlier chapters: `@error <category>` and `@at <line>:<col>`.

| Test | What it checks |
|---|---|
| `names` | 82 requests: unknown and ambiguous columns, aliases hiding table names, duplicate range variables, `ON` scopes, select-list aliases in `ORDER BY` (and nowhere else), case and quoted names, stars, unknown functions, name errors in DML. |
| `types` | 96 requests: arithmetic, `%`, division by zero (it binds), comparisons, boolean operators, conditions, `BETWEEN`/`IN`/`LIKE`/`IS NULL`, literal ranges (`INT64_MIN`), the NULL type, every aggregate's typing and placement. |
| `grouping` | 50 requests: grouped and ungrouped columns, expressions of grouped columns, qualified and unqualified spellings, `*` under grouping, `HAVING`, `ORDER BY` under grouping, `DISTINCT` with `ORDER BY`. |
| `statements` | 115 requests: `INSERT` arity and assignability, `UPDATE`, `DELETE`, `CREATE TABLE` and `INDEX` rules (names, lengths, duplicates, `<table>_pk`), `DROP`, `EXPLAIN`, `DECLARE`, the statements with nothing to check, and syntax errors with their positions. |
| `order` | 39 requests: which error wins when a statement has several (P.8). |
| `test_model.test_random_queries_have_the_schema_they_were_built_with` | 250 seeded queries over random schemas, random `FROM` lists with aliases and joins, generated expressions of known types in every position: the answer is the schema the generator knew. |
| `test_model.test_one_planted_error_is_reported_in_its_category` | 360 seeded queries with exactly one planted `name` or `type` error. |
| `test_model.test_grouped_queries` | 250 seeded grouped queries: valid ones answer with the known schema; adding an ungrouped column anywhere is `ERR type`; the same column inside an aggregate is fine. |
| `test_model.test_insert_update_delete` | 300 seeded DML statements, valid and with one wrong value, wrong arity, or unknown name. |
| `test_model.test_the_binder_sees_every_catalog_change_at_once` | Random table creation, drop and restart, with `.bind` after each. |
| `test_protocol.*` (11 tests) | The argument rule and escapes; one row per column and bare `OK`; row escapes (`a\|b`); bare `OK` for non-queries; syntax errors identical to `.ast`'s; exact command name; CRLF and pipelining; nothing changes; an empty database allocates nothing. |
| `test_costs.test_binding_reads_and_writes_no_pages_with_a_warm_catalog` | Performance 1: 500 mixed binds leave every counter at 0. |
| `test_costs.test_the_first_bind_after_a_restart_reads_the_catalog_not_the_tables` | A cold first bind costs at most 12 reads in a database of dozens of pages. |
| `test_costs.test_the_catalog_cache_follows_every_change` | Create, drop and index changes are visible immediately. |
| `test_costs.test_nesting_of_1000_levels_in_every_form` | P.9: 1,000 levels of parentheses, `NOT` and `-`, 10,000-term chains. |
| `test_costs.test_absurd_nesting_is_answered_not_fatal` | 100,000 levels: an answer, and the process lives. |
| `test_costs.test_wide_statements` | 50,000 items in every list; 100 joined tables. |
| `test_costs.test_time_grows_linearly_with_the_input` | Performance 2: eight shapes, 8x the input costs under 25x the time. |

### Debugging tips

- **Start small.** A failing golden test prints the request and the expected and actual rows. Run `.bind` by hand on the same statement, and `.ast` on it to see the tree you are binding.
- **`id` is reported ambiguous in a self-join.** That is correct. `FROM users a, users b` makes `id` ambiguous: qualify it.
- **`users.id` is rejected with an alias.** After `users u`, only `u` names it. The alias replaces the table name.
- **An `ON` condition sees a table it should not.** Add each range variable to the `ON` scope after you bind the *previous* `ON`, and bind the table's own `ON` with it included.
- **`ORDER BY` an alias fails in `WHERE`.** It should: the alias is only for `ORDER BY`. If `ORDER BY alias + 1` binds, you matched aliases inside expressions; only a whole bare name is an alias.
- **`SELECT id FROM t GROUP BY id + 1` passes.** Your walk accepted `id` because it appears inside a grouped expression. Compare the *whole* node to the group set first; descend only when it does not match, and check a column on arrival.
- **`GROUP BY u.name` does not match `name`.** Compare after resolution (range variable index, column), not by spelling.
- **`SELECT name, count(*) FROM t` is accepted.** An aggregate call anywhere makes the query an aggregating one, even without `GROUP BY`.
- **`-9223372036854775808` is refused.** The literal under the minus may be one larger than `INT64_MAX`.
- **The wrong category when a statement has two errors.** Check P.8: `FROM` first, the grouping check and then the `DISTINCT` check last, operands before operators.
- **Binding is slow on 50,000 items.** Look for a scan of the column list or the select list per reference, or a printed expression compared as a string.
- **A deep statement crashes the process.** Run the binder where the stack is big enough, or iterate along the left spine. A depth limit (at least 1,000) may count true nesting only: a left-leaning chain of 10,000 operators is 10,000 levels deep as a tree, but P.9 requires it to bind.
- **A stale answer after `.table drop`.** The cache was not updated with the pages.
- **Use `--seed N`** to replay a random run, `--verbose` for the whole transcript.

## Going further

These are optional and untested.

- **Source locations.** Carry the position of each token into the tree and print `at <line>:<col>` on name and type errors. Compare the message for `SELECT nme FROM users` with what PostgreSQL prints (it even points a caret at the name).
- **"Did you mean".** For an unknown column, suggest the closest column in scope by edit distance. The binder already has the candidates.
- **More folding.** Fold arithmetic on literals and drop `WHERE true`, but only where the folded expression cannot fail. Then decide whether this belongs here or in chapter 18's rewrite pass, and move it there.
- **More types.** Add `DATE` or `BLOB`. Count the places where the binder has to change: the type table, the literals, the unify rule, the output names. That count is why real systems store their operator and cast rules in a *catalog* (PostgreSQL's `pg_operator`, `pg_cast`), not in code.
- **Overloading.** Let `abs`, `length` or `coalesce` exist. A function call is then a lookup by name and argument types, with the implicit conversion deciding ties. This is where type systems stop being short.
- **Binding as a separate tree.** Design the *bound* tree as its own data type (references, not names; types on every node; no `AS`). Write a printer for it and diff against the parse tree. This is the representation chapter 15's planner will start from.
- **Reading.** PostgreSQL's `src/backend/parser/` (`analyze.c`, `parse_expr.c`, `parse_target.c`, `parse_relation.c`) and its documentation "Type Conversion" chapter; the SQLite source `resolve.c`; the SQL standard's rules on grouped queries ("functional dependency" is why PostgreSQL accepts `SELECT t.name, t.id FROM t GROUP BY t.id` when `id` is the primary key, an extension ByoDB does not implement).
