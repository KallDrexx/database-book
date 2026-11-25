# Appendix B: AST Grammar

Output format of `.ast <sql>` (chapter 13) and the grammar behind it. Chapter 13's **Project**
section is the normative text; this appendix is the reference card.

## B.1 S-expression conventions

- A node is `(` *head* *child*... `)`: the head is a bare word or an operator symbol, the children are
  atoms or nodes. The whole statement is **one line**.
- Output: one row line `| <s-expression>` (row escapes applied: `\` to `\\`, `|` to `\|`, line feed
  to `\n`), then `OK`. On error: one line `ERR syntax: <message> at <line>:<col>` and no rows.
- White space between tokens is not significant to the harness (it normalizes it); an atom, a name,
  a string, and the order of children are. The reference output uses one space between items.
- Parts that were not written are absent, except where this appendix says a part is printed empty
  or with its default.

**Atoms.**

| Atom | Printed form | Examples |
|---|---|---|
| name | bare if it matches `[a-z_][a-z0-9_]*`, else double-quoted | `users`, `"Users"`, `"my table"`, `"1a"` |
| string value | double-quoted | `"it's"`, `""` |
| number | source text of the token, unconverted | `007`, `1.`, `.5`, `1e-3`, `99999999999999999999` |
| flag | a bare lower-case word | `distinct`, `not-null`, `primary-key`, `btree`, `hash`, `asc`, `desc` |

Inside double quotes: `\\` for a backslash, `\"` for a double quote, `\n` for a line feed; every
other character is printed as is. A quoted name that matches the bare pattern (`"from"`) is printed bare.
Names are as the tokenizer produced them (Appendix A): unquoted names folded to lower case.

## B.2 Statement nodes

| Statement | Node |
|---|---|
| `SELECT` | `(select [distinct] (items ITEM...) (from SOURCE...) [(where E)] [(group-by E...)] [(having E)] [(order-by KEY...)] [(limit N)] [(offset N)])` |
| `INSERT` | `(insert T (columns C...) (row E...)...)`; `(columns)` when no column list was written |
| `UPDATE` | `(update T (set (C E)...) [(where E)])` |
| `DELETE` | `(delete T [(where E)])` |
| `CREATE TABLE` | `(create-table T (column-def C TYPE [not-null] [primary-key])...)`; TYPE is `integer`, `real`, `text` or `boolean` |
| `CREATE INDEX` | `(create-index IX T (columns C...) METHOD)` or `(create-unique-index ...)`; METHOD is `btree` (default) or `hash` |
| `DROP` | `(drop-table T)`, `(drop-index IX)` |
| `EXPLAIN` | `(explain SELECT)` |
| `ANALYZE`, `VACUUM` | `(analyze)`, `(analyze T)`, `(vacuum)`, `(vacuum T)` |
| transactions | `(begin)`, `(commit)`, `(rollback)` |
| cursors | `(declare C SELECT)`, `(fetch C [N])`, `(close C)` |

Sub-nodes:

| Part | Forms |
|---|---|
| ITEM | `(star)`, `(star T)`, an expression, `(as E ALIAS)` |
| SOURCE | `(table T [ALIAS])`, `(join SOURCE (table T [ALIAS]) E)`, left-deep; `INNER` leaves no trace |
| KEY | `(asc E)`, `(desc E)`; no direction written means `asc` |
| N | the source text of an `INTEGER` token: `(limit 5)`, `(offset 010)`, `(fetch c 10)` |

## B.3 Expression nodes

| Source | Node |
|---|---|
| `42`, `1.5` | `(int 42)`, `(real 1.5)` |
| `'text'` | `(str "text")` |
| `NULL`, `TRUE`, `FALSE` | `(null)`, `(true)`, `(false)` |
| `c`, `t.c` | `(col c)`, `(col t c)` |
| `f(a, b)`, `f()`, `count(*)` | `(call f A B)`, `(call f)`, `(call count *)` |
| `-a` | `(neg A)` (a number is never signed: `-3.5` is `(neg (real 3.5))`) |
| `a + b`, `-`, `*`, `/`, `%` | `(+ A B)`, `(- A B)`, `(* A B)`, `(/ A B)`, `(% A B)` |
| `a = b`, `<>`, `!=`, `<`, `<=`, `>`, `>=` | `(= A B)`, `(<> A B)` (also for `!=`), `(< A B)`, `(<= A B)`, `(> A B)`, `(>= A B)` |
| `a AND b`, `a OR b`, `NOT a` | `(and A B)`, `(or A B)`, `(not A)` |
| `a IS [NOT] NULL` | `(is-null A)`, `(is-not-null A)` |
| `a [NOT] BETWEEN b AND c` | `(between A B C)`, `(not-between A B C)` |
| `a [NOT] IN (b, ...)` | `(in A B...)`, `(not-in A B...)` |
| `a [NOT] LIKE b` | `(like A B)`, `(not-like A B)` |
| `(a)` | the tree of `a`; parentheses leave no trace |

## B.4 Precedence and associativity table

Loosest first. `OR`, `AND` and the arithmetic levels group to the left; prefix operators nest to
the right; the predicate level takes at most one tail per operand, so chains such as `a = b = c`,
`a = b IS NULL`, `a < b LIKE c` are syntax errors.

| Level | Operators | Grouping |
|---|---|---|
| 1 | `OR` | left |
| 2 | `AND` | left |
| 3 | `NOT` (prefix) | right |
| 4 | `=` `<>` `!=` `<` `<=` `>` `>=`, `IS [NOT] NULL`, `[NOT] BETWEEN`, `[NOT] IN`, `[NOT] LIKE` | none (one per operand); operands are level 5 |
| 5 | `+` `-` | left |
| 6 | `*` `/` `%` | left |
| 7 | `-` (prefix) | right |
| 8 | literal, `name`, `t.name`, `f(...)`, `( expr )` | |

## B.5 Grammar

```
statement    = ( select | insert | update | delete | create-table | create-index | drop
               | explain | maintenance | txn | declare | fetch | close ) [ ";" ] EOF
select       = SELECT [ DISTINCT ] item { "," item } FROM source { "," source }
               [ WHERE expr ] [ GROUP BY expr { "," expr } [ HAVING expr ] ]
               [ ORDER BY expr [ ASC | DESC ] { "," expr [ ASC | DESC ] } ]
               [ LIMIT INTEGER [ OFFSET INTEGER ] ]
item         = "*" | IDENT "." "*" | expr [ [ AS ] IDENT ]
source       = table-ref { [ INNER ] JOIN table-ref ON expr }
table-ref    = IDENT [ [ AS ] IDENT ]
insert       = INSERT INTO IDENT [ "(" IDENT { "," IDENT } ")" ] VALUES row { "," row }
row          = "(" expr { "," expr } ")"
update       = UPDATE IDENT SET IDENT "=" expr { "," IDENT "=" expr } [ WHERE expr ]
delete       = DELETE FROM IDENT [ WHERE expr ]
create-table = CREATE TABLE IDENT "(" column-def { "," column-def } ")"
column-def   = IDENT type [ NOT NULL ] [ PRIMARY KEY ]        (the two constraints in either order)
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

```
expr           = and-expr { OR and-expr }
and-expr       = not-expr { AND not-expr }
not-expr       = NOT not-expr | predicate
predicate      = additive [ predicate-tail ]
predicate-tail = ( "=" | "<>" | "!=" | "<" | "<=" | ">" | ">=" ) additive
               | IS [ NOT ] NULL
               | [ NOT ] BETWEEN additive AND additive
               | [ NOT ] IN "(" expr { "," expr } ")"
               | [ NOT ] LIKE additive
additive       = multiplicative { ( "+" | "-" ) multiplicative }
multiplicative = unary { ( "*" | "/" | "%" ) unary }
unary          = "-" unary | primary
primary        = INTEGER | REAL | STRING | NULL | TRUE | FALSE
               | IDENT | IDENT "." IDENT
               | IDENT "(" [ "*" | expr { "," expr } ] ")"
               | "(" expr ")"
```

Not in the grammar (each is a syntax error): subqueries, outer joins, `CASE`, `CAST`, `DISTINCT` inside
a call, unary `+`, `SELECT` without `FROM`, `JOIN` without `ON`, `HAVING` without `GROUP BY`, `OFFSET` without
`LIMIT`, more than one statement per request.

## B.6 Errors

`ERR syntax: <message> at <line>:<col>`. The whole text is tokenized first, so the first lexical
error (Appendix A) wins. Otherwise the position is the first character of the first token that cannot
continue any valid statement, or the end of the text (just after its last character) if the statement is
incomplete. A statement may be followed by one `;` and the end of the text, nothing else.

## B.7 Examples

| SQL | Tree |
|---|---|
| `create table t (id integer primary key, n text not null)` | `(create-table t (column-def id integer primary-key) (column-def n text not-null))` |
| `create unique index ix on t (a, b) using hash` | `(create-unique-index ix t (columns a b) hash)` |
| `drop table "Users"` | `(drop-table "Users")` |
| `insert into t (a, b) values (1, null), (2, -3.5)` | `(insert t (columns a b) (row (int 1) (null)) (row (int 2) (neg (real 3.5))))` |
| `update t set a = a + 1 where id = 3` | `(update t (set (a (+ (col a) (int 1)))) (where (= (col id) (int 3))))` |
| `delete from t` | `(delete t)` |
| `select distinct a as x, t.*, count(*) from t u group by a having count(*) > 1 order by a desc limit 5 offset 2` | `(select distinct (items (as (col a) x) (star t) (call count *)) (from (table t u)) (group-by (col a)) (having (> (call count *) (int 1))) (order-by (desc (col a))) (limit 5) (offset 2))` |
| `select * from t join u on t.id = u.id, w` | `(select (items (star)) (from (join (table t) (table u) (= (col t id) (col u id))) (table w)))` |
| `select a - b - c, not a = b and c, -x * y from t` | `(select (items (- (- (col a) (col b)) (col c)) (and (not (= (col a) (col b))) (col c)) (* (neg (col x)) (col y))) (from (table t)))` |
| `select a from t where b not between 1 and 5 and c in (1, 2) and d is not null` | `(select (items (col a)) (from (table t)) (where (and (and (not-between (col b) (int 1) (int 5)) (in (col c) (int 1) (int 2))) (is-not-null (col d)))))` |
| `explain select 1 from t` | `(explain (select (items (int 1)) (from (table t))))` |
| `analyze t`, `vacuum`, `begin` | `(analyze t)`, `(vacuum)`, `(begin)` |
| `declare c cursor for select a from t` | `(declare c (select (items (col a)) (from (table t))))` |
| `fetch 10 from c`, `fetch from c`, `close c` | `(fetch c 10)`, `(fetch c)`, `(close c)` |
