# Appendix A: Token Format

Output format of `.tokens <sql>` (chapter 12). One token per line, ending with `EOF`.

> Skeleton. Chapter 12 fills in: the full token-kind list, the exact line format
> (`KEYWORD SELECT`, `IDENT users`, `INTEGER 42`, `REAL 1e-3`, `STRING it's`, `OP <=`,
> `PUNCT (`, `EOF`), keyword list, case-folding rules, how strings with special characters
> are escaped in the output, and the `ERR syntax: ... at <line>:<col>` position format.

## Token kinds
## Keyword list
## Identifier and quoting rules
## Literal forms
## Operators and punctuation
## Error positions
