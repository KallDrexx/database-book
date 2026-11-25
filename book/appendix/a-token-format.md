# Appendix A: Token Format

Output format of `.tokens <sql>` (chapter 12) and the lexical rules behind it. Chapter 12's
**Project** section is the normative text; this appendix is the reference card.

## Token kinds

| Kind | Token text | Source examples |
|---|---|---|
| `KEYWORD` | the reserved word in capitals | `select`, `FROM` |
| `IDENT` | the name; unquoted names folded to lower case, quoted names exact | `Users` gives `users`; `"Users"` gives `Users` |
| `INTEGER` | the digits, as written | `42`, `007` |
| `REAL` | the number, as written | `1.5`, `.5`, `1.`, `1e-3`, `1.E+2` |
| `STRING` | the value: quotes removed, `''` replaced by `'` | `'it''s'` gives `it's` |
| `OP` | the operator, as written | `<=`, `<>`, `!=`, `+` |
| `PUNCT` | the character | `(`, `)`, `,`, `;`, `.` |
| `EOF` | none | always the last token |

Output: one row line per token, `| <KIND> <text>` (kind, one space, text, row escapes applied),
then `| EOF`, then `OK`. A token with empty text (`''`) prints `| STRING ` with a trailing space.
On error: one line `ERR syntax: <message> at <line>:<col>` and no rows.

`.tokens` decodes its argument first: `\\` becomes one backslash, `\n` one line feed; any other
backslash is kept. This is the only way a line feed reaches the tokenizer.

## Keyword list

57 words, case-insensitive:

```
ANALYZE  AND      AS       ASC      BEGIN    BETWEEN  BOOLEAN  BTREE    BY
CLOSE    COMMIT   CREATE   CURSOR   DECLARE  DELETE   DESC     DISTINCT DROP
EXPLAIN  FALSE    FETCH    FOR      FROM     GROUP    HASH     HAVING   IN
INDEX    INNER    INSERT   INTEGER  INTO     IS       JOIN     KEY      LIKE
LIMIT    NOT      NULL     OFFSET   ON       OR       ORDER    PRIMARY  REAL
ROLLBACK SELECT   SET      TABLE    TEXT     TRUE     UNIQUE   UPDATE   USING
VACUUM   VALUES   WHERE
```

The aggregate names `COUNT`, `SUM`, `MIN`, `MAX`, `AVG` are not keywords; they are identifiers.

## Identifier and quoting rules

- A word is `[A-Za-z_][A-Za-z0-9_]*`. If its upper-case form is a keyword it is a `KEYWORD`,
  otherwise an `IDENT` whose text is the word in lower case (ASCII folding only).
- A quoted identifier is `"..."` with `""` for one `"`. Its text keeps its case, it is never a
  keyword, it may hold any characters (including line feeds), and it must not be empty.

## Literal forms

- **Numbers**: `digits [ "." [digits] ] [exponent]` or `"." digits [exponent]`, with
  `exponent = (e|E) [+|-] digits`. `INTEGER` if only digits, else `REAL`. Text unchanged; no range
  check. A letter, digit or `_` right after the number makes it malformed. No sign, no hex, no `_`.
- **Strings**: `'...'` with `''` for one `'`. No other escapes; backslash is an ordinary
  character. May contain line feeds.

## Operators and punctuation

| Kind | Tokens |
|---|---|
| `OP` (two characters, tried first) | `<=`  `>=`  `<>`  `!=` |
| `OP` (one character) | `=`  `<`  `>`  `+`  `-`  `*`  `/`  `%` |
| `PUNCT` | `(`  `)`  `,`  `;`  `.` |

Longest match applies everywhere. `--` and `/*` are tested before `-` and `/`. White space is
space, tab, CR and LF. Line comments (`--` to end of line) and block comments (`/* ... */`, not
nested) produce no tokens. Any other character outside strings, quoted identifiers and comments
is an error, including all non-ASCII characters.

## Error positions

`ERR syntax: <message> at <line>:<col>`; line and column count from 1, the column counts
characters (code points), a tab is one column, only LF starts a new line. The first error
(left to right) is reported, at the start of the token that failed:

| Error | Position |
|---|---|
| unterminated string, unterminated quoted identifier, empty quoted identifier | the opening quote |
| unterminated block comment | the `/` of `/*` |
| malformed number | the first character of the literal |
| unexpected character | that character |
