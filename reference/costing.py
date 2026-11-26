"""Chapter 19: cardinality estimation, the page-I/O cost model, and the search for a join order.

Everything here is pure arithmetic over statistics (stats.py); the executor supplies the facts about the statement through small
callbacks (which conjunct names which column, which literal fits which column, what an index probe costs).

Estimates (all as fractions of a table's rows unless said otherwise):
  col = lit, range, BETWEEN        from the most-common-value list and the histogram (stats.ColStats)
  col <> lit, IS NULL, IN, OR, NOT, AND   built from those (OR: a + b - a*b; AND: a*b, the independence assumption)
  anything else                    1/3
  two or more range conditions on one column are one range
  a key condition x = y of a join  (1 - nulls_x)(1 - nulls_y) / max(distinct_x, distinct_y), each distinct count capped by the
                                   rows its side has left after its own conditions; any other join condition 1/3
Costs (page reads on a cold cache; writes of a spill count as reads too):
  SeqScan                          P
  B+tree range of m rows           h + (leaves after the first) + m           (one heap read per row)
  hash index equality of m rows    2 + m
  hash join                        outer + inner read once, + 2 (build + outer) pages if the build side exceeds work-mem / 2
  block nested loop                outer + (number of blocks) * inner read
  nested loop                      outer + (outer rows) * inner read
  index nested loop                outer + (outer rows) * probe
"""
import math

DEFAULT = 1.0 / 3.0
DP_MAX = 8
PREFER = ("hash", "index", "block", "nested")
KEY_BYTES = {"INTEGER": 9, "REAL": 9, "BOOLEAN": 2, "TEXT": 18}


# ------------------------------------------------------------------------------------ selectivity of conditions

class CondCtx:
    """What the estimator needs to know about the conjuncts of ONE table: `terms_of(c)` is planner.search_terms for c,
    `colstats(pos)` the ColStats of the column at that position, `pos_of(node)` the position of a column node, and `fit(pos, node)`
    the python value of a literal node that fits the column (planner.literal_for) or None."""

    def __init__(self, terms_of, colstats, pos_of, fit):
        self.terms_of, self.colstats, self.pos_of, self.fit = terms_of, colstats, pos_of, fit


def _range_of(tm):
    lo = hi = None
    for _pos, op, v in tm:
        if op in (">", ">="):
            lo = (v, op == ">=")
        else:
            hi = (v, op == "<=")
    return lo, hi


def cond_sel(c, cx):
    h = c[0]
    tm = cx.terms_of(c)
    if tm:
        cs = cx.colstats(tm[0][0])
        if len(tm) == 1 and tm[0][1] == "=":
            return cs.eq(tm[0][2])
        lo, hi = _range_of(tm)
        return cs.range(lo, hi)
    if h in ("true",):
        return 1.0
    if h in ("false", "null"):
        return 0.0
    if h in ("is-null", "is-not-null") and c[1][0] == "col":
        cs = cx.colstats(cx.pos_of(c[1]))
        f = cs.nulls / cs.rows if cs.rows else 0.0
        return f if h == "is-null" else 1.0 - f
    if h in ("<>", "in", "not-between", "not-in") and c[1][0] == "col":
        pos = cx.pos_of(c[1])
        cs = cx.colstats(pos)
        nn = cs.nonnull_frac()
        if h == "<>":
            v = cx.fit(pos, c[2])
            return DEFAULT if v is None else max(0.0, nn - cs.eq(v))
        if h in ("in", "not-in"):
            vals = [cx.fit(pos, x) for x in c[2:]]
            if all(v is not None for v in vals):
                s = min(nn, sum(cs.eq(v) for v in set(vals)))
                return s if h == "in" else max(0.0, nn - s)
            return DEFAULT
        lo, hi = cx.fit(pos, c[2]), cx.fit(pos, c[3])
        if lo is None or hi is None:
            return DEFAULT
        return max(0.0, nn - cs.range((lo, True), (hi, True)))
    if h == "or":
        a, b = cond_sel(c[1], cx), cond_sel(c[2], cx)
        return a + b - a * b
    if h == "and":
        return cond_sel(c[1], cx) * cond_sel(c[2], cx)
    if h == "not":
        return max(0.0, 1.0 - cond_sel(c[1], cx))
    return DEFAULT


def table_sel(conds, cx):
    """Selectivity of a list of conjuncts over one table: independent factors, except that the range conditions on one column
    are merged into one range."""
    sel, ranges = 1.0, {}
    for c in conds:
        tm = cx.terms_of(c)
        if tm and all(op != "=" for _p, op, _v in tm):
            for pos, op, v in tm:
                r = ranges.setdefault(pos, [None, None])
                if op in (">", ">="):
                    if r[0] is None or v > r[0][0] or (v == r[0][0] and op == ">"):
                        r[0] = (v, op == ">=")
                elif r[1] is None or v < r[1][0] or (v == r[1][0] and op == "<"):
                    r[1] = (v, op == "<=")
        else:
            sel *= cond_sel(c, cx)
    for pos, (lo, hi) in ranges.items():
        sel *= cx.colstats(pos).range(lo, hi)
    return sel


# ------------------------------------------------------------------------------------ index costs

def half_leaf(page_size, key_types):
    k = sum(KEY_BYTES[t] for t in key_types) + 8
    return max(1, ((page_size - 32) // (k + 16)) // 2)


def est_height(rows, half):
    if rows <= half or half < 2:
        return 1
    return 1 + math.ceil(math.log(rows / half, half) - 1e-9)


def btree_cost(rows, half, m):
    return est_height(rows, half) + max(0, math.ceil(m / half) - 1) + m


def hash_cost(m):
    return 2.0 + m


# ------------------------------------------------------------------------------------ joins

class Rel:
    """One range variable as the join search sees it."""

    def __init__(self, idx, name, rows, pages, width, rows_f, acc_cost, ndv, nullfrac, probe):
        self.idx, self.name, self.rows, self.pages, self.width = idx, name, rows, pages, width
        self.rows_f, self.acc_cost = rows_f, acc_cost          # rows after its own conditions; cost of reading them
        self.ndv, self.nullfrac, self.probe = ndv, nullfrac, probe    # per column position; probe(keycols) -> cost of one probe or None


class Edge:
    """A conjunct that names several range variables. `key` is (relA, colA, relB, colB, mixed) for `x = y` over plain columns."""

    def __init__(self, rvs, key):
        self.rvs, self.key = frozenset(rvs), key
        self.sel = DEFAULT


class Choice:
    def __init__(self, order, algos, rows_after, cost):
        self.order, self.algos, self.rows_after, self.cost = order, algos, rows_after, cost


def edge_sel(e, rels):
    if e.key is None:
        return DEFAULT
    a, ca, b, cb, _mixed = e.key
    ra, rb = rels[a], rels[b]
    na = max(1.0, min(ra.ndv.get(ca, 1), ra.rows_f))
    nb = max(1.0, min(rb.ndv.get(cb, 1), rb.rows_f))
    return (1.0 - ra.nullfrac.get(ca, 0.0)) * (1.0 - rb.nullfrac.get(cb, 0.0)) / max(na, nb)


def step_cost(rels, edges, mode, ps, B, members, t, cost_o, rows_o):
    """Cost and algorithm of joining base table t to the tables in `members` (a set of rel indexes) whose result has rows_o rows
    and costs cost_o."""
    rel = rels[t]
    keycols = []
    for e in edges:
        if e.key is not None and t in e.rvs and (e.rvs - {t}) <= members:
            a, ca, b, cb, mixed = e.key
            keycols.append((ca if a == t else cb, mixed))
    width_o = sum(rels[i].width for i in members)
    Mo = max(1, math.ceil(rows_o * width_o / ps)) if rows_o > 0 else 1
    nb = math.ceil(rel.rows_f * rel.width / ps)
    A = rel.acc_cost
    opts = {"block": cost_o + max(1, math.ceil(Mo / max(1, B - 2))) * A, "nested": cost_o + rows_o * A}
    if keycols:
        opts["hash"] = cost_o + A + (0 if nb <= B / 2.0 else 2 * (nb + Mo))
        probe = rel.probe(keycols)
        if probe is not None:
            opts["index"] = cost_o + rows_o * probe
    if mode != "auto":
        algo = mode if mode in opts else "block"
    else:
        algo = min((a for a in ("hash", "index", "block") if a in opts), key=lambda a: (round(opts[a], 6), PREFER.index(a)))
    return opts[algo], algo


def order_joins(rels, edges, mode, ps, B):
    """The cheapest left-deep order (dynamic programming over subsets, at most DP_MAX tables; greedy above) and the algorithm of each
    step. A table is added to a set only if some join condition links it to the set, unless none can be."""
    n = len(rels)
    for e in edges:
        e.sel = edge_sel(e, rels)
    adj = [0] * n
    for e in edges:
        for i in e.rvs:
            for j in e.rvs:
                if i != j:
                    adj[i] |= 1 << j
    mask_of = lambda s: sum(1 << i for i in s)
    emasks = [(mask_of(e.rvs), e) for e in edges]

    def rows_after(rows_s, mask, t):
        r = rows_s * rels[t].rows_f
        full = mask | (1 << t)
        for m, e in emasks:
            if m & (1 << t) and m & full == m:
                r *= e.sel
        return max(r, 1e-9)

    def members(mask):
        return {i for i in range(n) if mask >> i & 1}

    def extensions(mask):
        out = [t for t in range(n) if not mask >> t & 1]
        linked = [t for t in out if adj[t] & mask]
        return linked or out

    def rank(p):
        """Cheaper first; equal costs: the plan whose steps use the preferred algorithms (hash, index, block, nested), then the order
        in which the tables were written."""
        return (round(p[0], 6), [PREFER.index(a) for a in p[3][1:]], p[2])

    if n <= DP_MAX:
        best = {}
        for t in range(n):
            best[1 << t] = (rels[t].acc_cost, rels[t].rows_f, (t,), (None,), (rels[t].rows_f,))
        for size in range(1, n):
            for mask in [m for m in list(best) if bin(m).count("1") == size]:
                cost, rows, order, algos, ras = best[mask]
                for t in extensions(mask):
                    c, algo = step_cost(rels, edges, mode, ps, B, members(mask), t, cost, rows)
                    r = rows_after(rows, mask, t)
                    nm = mask | (1 << t)
                    cand = (c, r, order + (t,), algos + (algo,), ras + (r,))
                    old = best.get(nm)
                    if old is None or rank(cand) < rank(old):
                        best[nm] = cand
        cost, _rows, order, algos, ras = best[(1 << n) - 1]
        return Choice(list(order), list(algos), list(ras), cost)
    # greedy: start from the table with the fewest rows left, then always add the linked table with the smallest result
    first = min(range(n), key=lambda t: (rels[t].rows_f, t))
    mask, order, algos, ras = 1 << first, [first], [None], [rels[first].rows_f]
    cost, rows = rels[first].acc_cost, rels[first].rows_f
    while len(order) < n:
        t = min(extensions(mask), key=lambda t: (rows_after(rows, mask, t), t))
        cost, algo = step_cost(rels, edges, mode, ps, B, members(mask), t, cost, rows)
        rows = rows_after(rows, mask, t)
        mask |= 1 << t
        order.append(t)
        algos.append(algo)
        ras.append(rows)
    return Choice(order, algos, ras, cost)
