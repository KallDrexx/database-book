"""Chapter 18, Project P.2 to P.6: the shape of the plans EXPLAIN prints. The harness reads the operator names, the tree, and the
`<table>` / `<table>.<index>` detail of scans and index joins; the free text of every other operator is never compared.

The tests check the rules of the chapter one at a time: which index a search condition selects (and which wins among several),
which conjuncts the scan absorbs and which stay in a Filter, where filters sit relative to joins, when the plan is Empty, which join
algorithm `.set join` and the `auto` rule choose, the operators above the source, and what `.set opt off` removes."""
from dbtest import planmodel as PM
from dbtest.heapmodel import expect

COMPANY = ["CREATE TABLE dept (id INTEGER PRIMARY KEY, name TEXT, boss INTEGER)",
           "CREATE TABLE emp (id INTEGER PRIMARY KEY, name TEXT, dept INTEGER, sal REAL, mgr INTEGER)",
           "CREATE TABLE proj (id INTEGER PRIMARY KEY, dept INTEGER, title TEXT)",
           "CREATE INDEX emp_dept ON emp (dept)",
           "INSERT INTO dept VALUES (1, 'eng', 3), (2, 'ops', NULL), (3, 'hr', 1)",
           "INSERT INTO emp VALUES (1, 'ann', 1, 120.0, NULL), (2, 'bob', 1, 90.5, 1), (3, 'cy', 2, 70.0, 1), (4, 'di', NULL, 60.0, 2)",
           "INSERT INTO proj VALUES (1, 1, 'alpha'), (2, 2, 'beta')"]

# a table with every kind of index: the order of preference of P.4.4 is exercised on it
P_TABLE = ["CREATE TABLE p (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, c INTEGER, r REAL, s TEXT, f BOOLEAN, k INTEGER, u INTEGER)",
           "CREATE INDEX p_a ON p (a)",
           "CREATE INDEX p_ab ON p (a, b)",
           "CREATE INDEX p_bh ON p (b) USING HASH",
           "CREATE INDEX p_r ON p (r)",
           "CREATE INDEX p_s ON p (s)",
           "CREATE INDEX p_f ON p (f)",
           "CREATE INDEX p_k_btree ON p (k)",
           "CREATE INDEX p_k_hash ON p (k) USING HASH",
           "CREATE UNIQUE INDEX p_u ON p (u)",
           "CREATE INDEX p_cb ON p (c, b)",
           "INSERT INTO p VALUES (1, 1, 1, 1, 1.0, 'x', true, 1, 1), (2, 2, 2, 2, 2.0, 'y', false, 2, 2)"]


def make(ctx, *scripts, flags=()):
    db = ctx.new_db(flags)
    for script in scripts:
        for sql in script:
            r = db.send(sql)
            expect(r.ok, "setup: " + sql, "OK", r.text())
    return db


def scan_detail(db, sql):
    """The detail of the only scan line of the statement's plan."""
    tree = PM.explain(db, sql)
    scans = tree.find(*PM.SCANS)
    expect(len(scans) == 1, "exactly one scan line in the plan of %r" % sql, "1 scan", tree.text())
    return scans[0].name + "(" + scans[0].detail + ")"


# ------------------------------------------------------------------------------------------------ format

def test_explain_reply_format(ctx):
    """P.2: one row line per operator, `Name(detail)`, two spaces of indentation per level, one tree, a plain `OK`; the select list
    is a Project at the root of a statement with no LIMIT, ORDER BY, DISTINCT or aggregate; the operator names are Appendix D's."""
    db = make(ctx, COMPANY)
    for sql in ["SELECT * FROM emp", "SELECT name FROM emp WHERE id = 2", "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id",
                "SELECT dept, count(*) FROM emp GROUP BY dept HAVING count(*) > 1 ORDER BY dept LIMIT 3", "SELECT DISTINCT dept FROM emp"]:
        r = db.send("EXPLAIN " + sql)
        tree = PM.parse(r)
        for n in tree.walk():
            expect(n.name in PM.KNOWN, "operator %r of %r is one of Appendix D's" % (n.name, sql), sorted(PM.KNOWN), n.name)
            expect(len(n.kids) <= 2, "no operator has more than two children", "<= 2", n.text())
    tree = PM.explain(db, "SELECT name FROM emp")
    expect(tree.name == "Project" and len(tree.kids) == 1 and tree.kids[0].name == "SeqScan" and tree.kids[0].detail == "emp",
           "SELECT name FROM emp is a Project over SeqScan(emp)", "Project -> SeqScan(emp)", tree.text())
    expect(tree.kids[0].kids == [], "a scan has no children", [], tree.kids[0].kids)
    # the plan depends on the statement alone: the same EXPLAIN twice prints the same lines
    a, b = db.send("EXPLAIN SELECT * FROM emp WHERE id = 3"), db.send("EXPLAIN SELECT * FROM emp WHERE id = 3")
    expect(a.rows == b.rows, "EXPLAIN is repeatable", a.rows, b.rows)
    # a plan line is one column of the row encoding: a | or \\ in the detail is escaped (PM.parse refuses a bare |)
    tree = PM.explain(db, "SELECT name FROM emp WHERE name = 'a|b\\c' AND id + 0 = 1")
    expect(tree.name == "Project" and tree.find("Filter") and tree.find("SeqScan"), "a condition with | and \\ in a literal", "Project -> Filter -> SeqScan", tree.text())


def test_explain_runs_nothing(ctx):
    """P.2: EXPLAIN plans and prints. It reads and writes no page (the catalog being loaded), changes nothing, and does not evaluate
    the statement: a division by zero in the select list is not an error. It never needs the table to have rows."""
    db = make(ctx, COMPANY)
    expect(db.send("SELECT * FROM emp LIMIT 0").ok, "warm the catalog")
    expect(db.send(".pool clear").ok, "pool clear")
    expect(db.send(".stats reset").ok, "stats reset")
    for sql in ["SELECT * FROM emp WHERE id = 3", "SELECT 1 / 0 FROM emp", "SELECT * FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 1 / 0",
                "SELECT * FROM emp ORDER BY sal LIMIT 2"]:
        r = db.send("EXPLAIN " + sql)
        expect(r.ok, "EXPLAIN %r succeeds" % sql, "OK", r.text())
    st = db.stats()
    expect(st["disk_reads"] == 0 and st["disk_writes"] == 0 and st["pool_misses"] == 0 and st["pool_hits"] == 0,
           "EXPLAIN reads and writes no page", "all 0", {k: st[k] for k in ("disk_reads", "disk_writes", "pool_hits", "pool_misses")})
    r = db.send("SELECT count(*) FROM emp")
    expect(r.cells() == [["4"]], "EXPLAIN changed no row", [["4"]], r.cells())
    r = db.send("SELECT 1 / 0 FROM emp")
    expect(r.kind == "ERR" and r.category == "type", "while the statement itself fails", "ERR type", r.status)
    db2 = make(ctx, ["CREATE TABLE e (id INTEGER PRIMARY KEY, x INTEGER)", "CREATE INDEX e_x ON e (x)"])
    expect(scan_detail(db2, "SELECT * FROM e WHERE x = 1") == "IndexScan(e.e_x)", "an empty table is planned like any other")


# ------------------------------------------------------------------------------------------------ access paths

def test_search_conditions_choose_indexes(ctx):
    """P.4.1 to P.4.3: a conjunct that compares a column with a literal (`=`, `<`, `<=`, `>`, `>=`, either side, or BETWEEN) is a search
    condition if the literal fits the column; a table with an index whose leading column has one is read by an IndexScan. Everything
    else is a SeqScan: expressions over the column, `<>`, OR, IN, LIKE, IS NULL, NOT, columns against columns, a REAL literal against
    an INTEGER column, a table with no index on the column."""
    db = make(ctx, COMPANY)
    pk = "IndexScan(emp.emp_pk)"
    seq = "SeqScan(emp)"
    cases = [("id = 3", pk), ("3 = id", pk), ("id > 3", pk), ("id >= 3", pk), ("id < 3", pk), ("id <= 3", pk), ("3 < id", pk), ("3 >= id", pk),
             ("id BETWEEN 2 AND 5", pk), ("id = -3", pk), ("id = 2 + 1", pk), ("id = -(-3)", pk), ("id = 10 / 5 + 1", pk), ("id = 7 % 4", pk),
             ("id > 1 AND id < 4", pk), ("id = 3 AND sal > 4", pk), ("sal > 4 AND id = 3", pk), ("name = 'x' AND id = 3", pk),
             ("dept = 1", "IndexScan(emp.emp_dept)"), ("dept >= 1 AND dept < 3", "IndexScan(emp.emp_dept)"),
             ("dept = 1 AND id = 3", pk), ("dept = 1 AND id > 3", "IndexScan(emp.emp_dept)"),
             # not search conditions
             ("id + 1 = 4", seq), ("1 + id = 4", seq), ("id * 1 = 3", seq), ("-id = -3", seq), ("id <> 3", seq), ("id = 3 OR id = 4", seq),
             ("id IN (1, 2)", seq), ("NOT id = 3", seq), ("NOT id < 3", seq), ("id = mgr", seq), ("id = dept + 0", seq), ("id IS NULL", seq),
             ("id IS NOT NULL", seq), ("id = 3.5", seq), ("id < 3.5", seq), ("id NOT BETWEEN 2 AND 5", seq), ("id BETWEEN 2 AND sal", seq),
             ("id = NULL", seq), ("name = 'ann'", seq), ("name LIKE 'a%'", seq), ("sal > 4", seq), ("mgr = 1", seq), ("id = id", seq)]
    for where, want in cases:
        got = scan_detail(db, "SELECT * FROM emp WHERE " + where)
        expect(got == want, "WHERE %s" % where, want, got)
    # an alias does not change the table named in the scan
    expect(scan_detail(db, "SELECT * FROM emp x WHERE x.id = 3") == pk, "qualified column, aliased table", pk, scan_detail(db, "SELECT * FROM emp x WHERE x.id = 3"))
    expect(scan_detail(db, "SELECT * FROM emp WHERE emp.id = 3") == pk, "column qualified by the table name")
    expect(scan_detail(db, "SELECT * FROM emp") == seq, "no WHERE, no index")


def test_literal_must_fit_the_column(ctx):
    """P.4.2: INTEGER against INTEGER, REAL against REAL, an INTEGER literal against a REAL column (widened, as the comparison does),
    TEXT against TEXT and BOOLEAN against BOOLEAN make search conditions; a REAL literal against an INTEGER column does not, because
    the comparison widens the column's values and an index of INTEGERs is not ordered by that."""
    db = make(ctx, P_TABLE)
    cases = [("r = 1", "IndexScan(p.p_r)"), ("r = 1.0", "IndexScan(p.p_r)"), ("r > -2", "IndexScan(p.p_r)"), ("r <= 2.5", "IndexScan(p.p_r)"),
             ("r BETWEEN 1 AND 2.5", "IndexScan(p.p_r)"),
             ("s = 'x'", "IndexScan(p.p_s)"), ("s >= 'a'", "IndexScan(p.p_s)"), ("s = ''", "IndexScan(p.p_s)"),
             ("s BETWEEN 'a' AND 'b'", "IndexScan(p.p_s)"),
             ("f = true", "IndexScan(p.p_f)"), ("f = false", "IndexScan(p.p_f)"), ("f > false", "IndexScan(p.p_f)"),
             ("a = 1", "IndexScan(p.p_a)"), ("a = 1.0", "SeqScan(p)"), ("a < 1.5", "SeqScan(p)"), ("a BETWEEN 1 AND 2.5", "SeqScan(p)"), ("a BETWEEN 1.5 AND 3", "SeqScan(p)")]
    for where, want in cases:
        got = scan_detail(db, "SELECT * FROM p WHERE " + where)
        expect(got == want, "WHERE %s" % where, want, got)


def test_the_best_index_wins(ctx):
    """P.4.4: among usable indexes the planner prefers (1) a unique index with every column equated, (2) more equated leading columns,
    (3) a range after the equated columns, (4) a hash index over a B+tree, (5) the smaller index name. A hash index needs equality on
    every column and never serves a range."""
    db = make(ctx, P_TABLE)
    cases = [("a = 5", "p_a"),                                    # p_a and p_ab both start with a: the name decides
             ("a = 5 AND b = 2", "p_ab"),                         # two equated columns beat one
             ("a = 5 AND b > 1", "p_ab"),                         # a range after the prefix beats a bare prefix
             ("a = 5 AND b BETWEEN 1 AND 3", "p_ab"),
             ("a > 5", "p_a"),                                    # equal on everything but the name
             ("a > 5 AND a < 9", "p_a"),
             ("b = 2", "p_bh"),                                   # only the hash index starts with b
             ("b > 1", None),                                     # a hash index serves no range, and b leads no other index
             ("b = 2 AND a = 5", "p_ab"),                         # (a, b) with two columns equated beats the hash index with one
             ("c = 1 AND b = 2", "p_cb"),                         # the order of the conjuncts and the order of the columns need not match
             ("c = 1", "p_cb"),
             ("k = 3", "p_k_hash"),                               # hash over B+tree, though p_k_btree has the smaller name
             ("k > 3", "p_k_btree"),                              # the hash index cannot do a range
             ("u = 1", "p_u"),
             ("u = 1 AND a = 5 AND b = 2", "p_u"),                # a unique index fully equated beats two equated columns
             ("id = 1 AND u = 1", "p_pk"),                        # two unique indexes: the smaller name
             ("u > 1 AND a = 5", "p_a"),                          # one equated column beats a bare range
             ("a = 5 AND a = 7", "p_a")]
    for where, want in cases:
        got = scan_detail(db, "SELECT * FROM p WHERE " + where)
        want = "SeqScan(p)" if want is None else "IndexScan(p.%s)" % want
        expect(got == want, "WHERE %s" % where, want, got)
    # a hash index over two columns answers an equality on both, and nothing less
    db2 = make(ctx, ["CREATE TABLE h2 (x INTEGER, y INTEGER, z INTEGER)", "CREATE INDEX h2_xy ON h2 (x, y) USING HASH"])
    for where, want in [("x = 1 AND y = 2", "IndexScan(h2.h2_xy)"), ("y = 2 AND x = 1 AND z > 0", "IndexScan(h2.h2_xy)"), ("x = 1", "SeqScan(h2)"),
                        ("y = 2", "SeqScan(h2)"), ("x = 1 AND y > 2", "SeqScan(h2)"), ("x > 1 AND y = 2", "SeqScan(h2)"), ("x = 1 AND z = 3", "SeqScan(h2)")]:
        got = scan_detail(db2, "SELECT * FROM h2 WHERE " + where)
        expect(got == want, "hash index on (x, y): WHERE %s" % where, want, got)


def test_filters_above_an_index_scan(ctx):
    """P.4.5: a conjunct the scan answers exactly is not repeated; any other conjunct of the table stays in one Filter directly above
    the scan (the scan is the Filter's only child)."""
    db = make(ctx, COMPANY)

    def shape(where):
        tree = PM.explain(db, "SELECT * FROM emp WHERE " + where)
        scan = tree.find(*PM.SCANS)[0]
        return scan, scan.parent

    for where in ["id = 3", "id > 3", "id >= 3 AND id < 8", "id BETWEEN 2 AND 8", "3 = id", "id = 1 + 2"]:
        scan, parent = shape(where)
        expect(scan.name == "IndexScan" and parent.name == "Project", "WHERE %s is answered completely by the index scan" % where, "IndexScan under Project", parent.text())
    for where in ["id = 3 AND sal > 4", "id > 3 AND name = 'x'", "id = 3 AND mgr = 1 AND name <> 'y'", "id <> 3 AND id = 4", "id = 3 AND id = 4",
                  "dept = 1 AND sal > 4", "dept = 1 AND id <> 7", "id = 3 AND dept + 1 = 3"]:
        scan, parent = shape(where)
        expect(scan.name == "IndexScan", "WHERE %s still uses an index" % where, "IndexScan", scan.name)
        expect(parent.name == "Filter" and len(parent.kids) == 1 and parent.parent.name == "Project",
               "WHERE %s: the remaining conjuncts are one Filter directly above the IndexScan" % where, "Project -> Filter -> IndexScan", parent.parent.text())
    # a SeqScan keeps the whole condition in one Filter, and no WHERE means no Filter
    for where in ["sal > 4", "id + 1 = 4 AND sal > 4", "id = 3 OR sal > 4"]:
        scan, parent = shape(where)
        expect(scan.name == "SeqScan" and parent.name == "Filter" and len(parent.parent.find("Filter")) == 1,
               "WHERE %s: one Filter over the SeqScan" % where, "Project -> Filter -> SeqScan", parent.parent.text())
    tree = PM.explain(db, "SELECT * FROM emp")
    expect(not tree.find("Filter"), "no WHERE, no Filter", "no Filter", tree.text())


# ------------------------------------------------------------------------------------------------ constants

def test_constants_are_folded(ctx):
    """P.3: literal-only subexpressions are folded, `true` conjuncts disappear, and a conjunct that is false or NULL for every row makes
    the whole source Empty (no scan line at all). An expression that would fail when evaluated is left alone."""
    db = make(ctx, COMPANY)
    tree = PM.explain(db, "SELECT * FROM emp WHERE 1 = 1")
    expect(not tree.find("Filter") and tree.find("SeqScan"), "WHERE 1 = 1 leaves no Filter", "Project -> SeqScan", tree.text())
    for where in ["true", "NOT false", "1 < 2 AND 'a' = 'a'", "NULL IS NULL", "2 + 2 = 4"]:
        tree = PM.explain(db, "SELECT * FROM emp WHERE " + where)
        expect(not tree.find("Filter") and tree.find("SeqScan"), "WHERE %s leaves no Filter" % where, "no Filter", tree.text())
    tree = PM.explain(db, "SELECT * FROM emp WHERE id = 1 AND 1 = 1")
    expect(not tree.find("Filter") and tree.find("IndexScan"), "a true conjunct next to a search condition vanishes", "IndexScan only", tree.text())
    for where in ["1 = 2", "false", "NULL = NULL", "NULL", "id = 3 AND false", "false AND id = 3", "1 = 2 OR false", "NOT true",
                  "id = 3 AND 1 > 2", "'a' = 'b'", "3 BETWEEN 5 AND 6"]:
        tree = PM.explain(db, "SELECT * FROM emp WHERE " + where)
        expect(tree.find("Empty") and not tree.find(*PM.SCANS) and not tree.find("Filter") and not tree.find(*PM.JOINS),
               "WHERE %s makes the source Empty" % where, "Project -> Empty", tree.text())
    expect(len(PM.explain(db, "SELECT * FROM emp WHERE 1 = 2").find("Empty")) == 1 and PM.explain(db, "SELECT * FROM emp WHERE 1 = 2").find("Empty")[0].kids == [],
           "Empty has no children")
    # an Empty source under every kind of join and above the operators
    tree = PM.explain(db, "SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id AND 1 = 2")
    expect(tree.find("Empty") and not tree.find(*PM.SCANS) and not tree.find(*PM.JOINS), "a false ON makes the whole join Empty", "Empty", tree.text())
    tree = PM.explain(db, "SELECT count(*) FROM emp WHERE 1 = 2")
    expect(tree.find("Empty") and (tree.find("HashAggregate") or tree.find("SortAggregate")), "an aggregate stays above an Empty source", "aggregate over Empty", tree.text())
    # folding makes sargable what is only arithmetic, and leaves what fails
    expect(scan_detail(db, "SELECT * FROM emp WHERE id = 2 * 2 - 1") == "IndexScan(emp.emp_pk)", "id = 2 * 2 - 1 folds to id = 3")
    for where in ["id = 1 / 0", "id = 9223372036854775807 + 1", "id + 1 / 0 = 4"]:
        tree = PM.explain(db, "SELECT * FROM emp WHERE " + where)
        expect(tree.find("SeqScan") and tree.find("Filter") and not tree.find("Empty"), "WHERE %s is not folded: it fails only when a row is read" % where, "Filter over SeqScan", tree.text())
    # HAVING and the select list are not conditions of the source: constants there change nothing about the scan
    expect(PM.explain(db, "SELECT dept, count(*) FROM emp GROUP BY dept HAVING 1 = 1").find("SeqScan"), "HAVING does not empty the source")


# ------------------------------------------------------------------------------------------------ joins

def test_filters_move_below_joins(ctx):
    """P.5: a conjunct that names one table becomes a Filter directly above that table's scan, below every join, wherever it was
    written (WHERE or ON); a conjunct that names several tables is a condition of the join that brings in the last of them and is
    never a Filter above a join. With `.set opt off` they are all one Filter above the top join (chapter 17's plans)."""
    db = make(ctx, COMPANY)
    db.send(".set join hash")
    sql = "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80 AND d.name <> 'hr'"
    tree = PM.explain(db, sql)
    joins = tree.find(*PM.JOINS)
    expect(len(joins) == 1 and joins[0].name == "HashJoin", "one join", "HashJoin", tree.text())
    for table in ("emp", "dept"):
        scan = PM.scan_of(tree, table)
        expect(scan is not None and scan.parent.name == "Filter" and scan.parent.has_ancestor("HashJoin"),
               "the condition on %s is a Filter above its scan and below the join" % table, "HashJoin -> Filter -> scan", tree.text())
    expect(not any(j.has_ancestor("Filter") for j in joins), "no Filter above the join", "no Filter ancestor of a join", tree.text())
    # the same conditions written in ON, in WHERE with a comma list, in either order of the tables
    for sql in ["SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id AND e.sal > 80 AND d.name <> 'hr'",
                "SELECT e.name FROM emp e, dept d WHERE e.dept = d.id AND d.name <> 'hr' AND e.sal > 80",
                "SELECT e.name FROM dept d JOIN emp e ON e.dept = d.id WHERE d.name <> 'hr' AND e.sal > 80"]:
        tree = PM.explain(db, sql)
        j = tree.find(*PM.JOINS)
        expect(len(j) == 1, "one join for %r" % sql, 1, len(j))
        for table in ("emp", "dept"):
            scan = PM.scan_of(tree, table)
            expect(scan.parent.name == "Filter" and scan.parent.has_ancestor(j[0].name), "%s: filter on %s sits above its scan, below the join" % (sql, table), "Filter above scan", tree.text())
    # a condition on tables 1 and 2 only, in a three-way join: inside the lower join, with no Filter between the joins
    sql = ("SELECT * FROM emp e JOIN dept d ON e.dept = d.id JOIN proj p ON p.dept = d.id "
           "WHERE d.boss < p.id AND e.sal > 50 AND p.title <> 'x'")
    tree = PM.explain(db, sql)
    joins = tree.find(*PM.JOINS)
    expect(len(joins) == 2, "two joins", 2, tree.text())
    expect(joins[1].has_ancestor(joins[0].name) and joins[1].parent is joins[0], "left-deep: the lower join is the outer child of the upper", "chain", tree.text())
    expect(joins[0].kids[0] is joins[1], "the outer input of the upper join comes first", "first child", tree.text())
    expect(not any(j.has_ancestor("Filter") for j in joins), "multi-table conjuncts are join conditions, not Filters", "no Filter above a join", tree.text())
    for table in ("emp", "proj"):
        scan = PM.scan_of(tree, table)
        expect(scan.parent.name == "Filter", "the single-table condition on %s is a Filter on its scan" % table, "Filter", tree.text())
    expect(PM.scan_of(tree, "dept").parent.name != "Filter", "dept has no condition of its own", "no Filter", tree.text())
    # a conjunct with no column that cannot be folded goes with the first range variable (P.5.1)
    tree = PM.explain(db, "SELECT * FROM emp e JOIN dept d ON e.dept = d.id WHERE 1 / 0 = 1")
    scan = PM.scan_of(tree, "emp")
    expect(scan.parent.name == "Filter" and not any(j.has_ancestor("Filter") for j in tree.find(*PM.JOINS)) and PM.scan_of(tree, "dept").parent.name != "Filter",
           "an unfolded constant conjunct is a Filter on the first table", "Filter above SeqScan(emp)", tree.text())
    # opt off
    db.send(".set opt off")
    tree = PM.explain(db, "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.sal > 80 AND d.name <> 'hr'")
    join = tree.find(*PM.JOINS)[0]
    fs = tree.find("Filter")
    expect(len(fs) == 1 and join.has_ancestor("Filter"), "optimizer off: one Filter above the join", "Filter -> HashJoin", tree.text())
    for scan in tree.find(*PM.SCANS):
        expect(scan.name == "SeqScan" and scan.parent is join, "optimizer off: scans are bare SeqScans under the join", "SeqScan", tree.text())


def test_index_scans_below_joins(ctx):
    """P.5.3 and P.4: under a join a table is read through an index by its own search conditions, on either side of a join, including as the
    inner table of a hash or block nested loop. The join column's own index is used only by an index nested loop join."""
    db = make(ctx, COMPANY)
    db.send(".set join hash")
    tree = PM.explain(db, "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id WHERE e.id = 3 AND d.id > 1")
    expect(PM.scan_of(tree, "emp").name == "IndexScan" and PM.scan_of(tree, "emp").detail == "emp.emp_pk", "outer table by its primary key", "IndexScan(emp.emp_pk)", tree.text())
    expect(PM.scan_of(tree, "dept").name == "IndexScan" and PM.scan_of(tree, "dept").detail == "dept.dept_pk", "inner table by its own search condition", "IndexScan(dept.dept_pk)", tree.text())
    expect(tree.find("HashJoin"), "the join stays a hash join", "HashJoin", tree.text())
    tree = PM.explain(db, "SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id")
    expect(all(n.name == "SeqScan" for n in tree.find(*PM.SCANS)), "a join condition alone is not a search condition", "SeqScan", tree.text())
    db.send(".set join nested")
    tree = PM.explain(db, "SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id WHERE d.id = 2")
    expect(PM.scan_of(tree, "dept").name == "IndexScan" and tree.find("NestedLoopJoin"), "nested loop with an index scan as the inner input", "NestedLoopJoin over IndexScan", tree.text())


def test_join_algorithm_in_the_plan(ctx):
    """P.6.2 and P.2.5: the join lines name the algorithm `.set join` selects, with the fallbacks of chapter 17 (hash without a key conjunct and index
    without a qualifying index run as block nested loops). An index nested loop join prints `IndexNestedLoopJoin(<table>.<index>)`,
    has one child (the outer input), and its inner table has no scan line of its own. Every other join has two children, the outer
    first."""
    db = make(ctx, COMPANY)
    sql = "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id"
    for mode, name in [("nested", "NestedLoopJoin"), ("block", "BlockNestedLoopJoin"), ("hash", "HashJoin")]:
        db.send(".set join " + mode)
        tree = PM.explain(db, sql)
        j = tree.find(*PM.JOINS)
        expect(len(j) == 1 and j[0].name == name, ".set join %s" % mode, name, tree.text())
        expect(len(j[0].kids) == 2 and j[0].kids[0].name == "SeqScan" and j[0].kids[0].detail == "emp" and j[0].kids[1].detail == "dept",
               "outer input first, inner second", "emp then dept", tree.text())
    db.send(".set join index")
    tree = PM.explain(db, sql)
    j = tree.find(*PM.JOINS)
    expect(len(j) == 1 and j[0].name == "IndexNestedLoopJoin" and j[0].detail == "dept.dept_pk", "index join probes dept's primary key", "IndexNestedLoopJoin(dept.dept_pk)", tree.text())
    expect(len(j[0].kids) == 1 and j[0].kids[0].detail == "emp" and PM.scan_of(tree, "dept") is None, "one child, no scan of the inner table", "emp only", tree.text())
    # the inner table's own conditions are not lost: they are tested by the join
    tree = PM.explain(db, sql + " WHERE d.name <> 'hr' AND d.id > 1")
    expect(tree.find("IndexNestedLoopJoin") and PM.scan_of(tree, "dept") is None, "inner conditions stay in the index join", "IndexNestedLoopJoin", tree.text())
    # no qualifying index: the probe column of the inner table is not indexed
    tree = PM.explain(db, "SELECT * FROM dept d JOIN emp e ON e.mgr = d.boss")
    expect(tree.find("BlockNestedLoopJoin") and not tree.find("IndexNestedLoopJoin"), ".set join index without a qualifying index runs as a block nested loop", "BlockNestedLoopJoin", tree.text())
    db.send(".set join hash")
    tree = PM.explain(db, "SELECT * FROM emp e JOIN dept d ON e.sal > d.boss")
    expect(tree.find("BlockNestedLoopJoin") and not tree.find("HashJoin"), ".set join hash without a key conjunct runs as a block nested loop", "BlockNestedLoopJoin", tree.text())
    db.send(".set join nested")
    tree = PM.explain(db, "SELECT * FROM emp e, dept d")
    expect(tree.find("NestedLoopJoin"), "a cross product by .set join nested", "NestedLoopJoin", tree.text())
    # three tables: left-deep, one join line per step
    db.send(".set join hash")
    tree = PM.explain(db, "SELECT * FROM emp e, dept d, proj p WHERE e.dept = d.id AND p.dept = d.id")
    j = tree.find(*PM.JOINS)
    expect(len(j) == 2 and j[1].parent is j[0] and j[0].kids[0] is j[1] and j[0].kids[1].detail == "proj" and j[1].kids[0].detail == "emp" and j[1].kids[1].detail == "dept",
           "left-deep over FROM order", "((emp, dept), proj)", tree.text())


def test_auto_rule_for_joins(ctx):
    """P.6.3: with `.set join auto` and the optimizer on, a step is an index nested loop join when its outer input is at most one row (a
    unique index with every column equated) and an index qualifies; otherwise a hash join if there is a key conjunct, otherwise a block
    nested loop. `.set join auto` undoes an explicit choice. With the optimizer off, auto is chapter 17's: hash with a key, else block."""
    db = make(ctx, COMPANY)
    db.send(".set join nested")
    db.send(".set join auto")
    sql = "SELECT e.name, d.name FROM emp e JOIN dept d ON e.dept = d.id"
    expect(PM.explain(db, sql).find("HashJoin"), "auto: a key conjunct and a big outer input: hash join", "HashJoin", PM.explain(db, sql).text())
    tree = PM.explain(db, sql + " WHERE e.id = 3")
    expect(tree.find("IndexNestedLoopJoin") and tree.find("IndexNestedLoopJoin")[0].detail == "dept.dept_pk" and PM.scan_of(tree, "emp").detail == "emp.emp_pk",
           "auto: one outer row (emp by its primary key) and an index on dept.id: index nested loop", "IndexNestedLoopJoin(dept.dept_pk)", tree.text())
    tree = PM.explain(db, "SELECT d.name, e.name FROM dept d JOIN emp e ON e.dept = d.id WHERE d.id = 1")
    expect(tree.find("IndexNestedLoopJoin") and tree.find("IndexNestedLoopJoin")[0].detail == "emp.emp_dept",
           "auto: the probe index may be a secondary index", "IndexNestedLoopJoin(emp.emp_dept)", tree.text())
    tree = PM.explain(db, sql + " WHERE e.dept = 1")
    expect(tree.find("HashJoin"), "auto: an outer input that may be many rows (a non-unique index) is not 'one row'", "HashJoin", tree.text())
    tree = PM.explain(db, sql + " WHERE e.id > 2")
    expect(tree.find("HashJoin"), "auto: a range is not 'one row' either", "HashJoin", tree.text())
    tree = PM.explain(db, "SELECT * FROM emp e JOIN dept d ON e.sal > d.boss")
    expect(tree.find("BlockNestedLoopJoin"), "auto: no key conjunct: block nested loop", "BlockNestedLoopJoin", tree.text())
    tree = PM.explain(db, "SELECT * FROM emp e JOIN dept d ON e.mgr = d.boss WHERE e.id = 3")
    expect(tree.find("HashJoin"), "auto: one outer row but no qualifying index: hash join", "HashJoin", tree.text())
    # a chain: the first step is an index join (one outer row, unique probe key), so the second may be too
    tree = PM.explain(db, "SELECT * FROM proj p JOIN dept d ON p.dept = d.id JOIN emp e ON e.dept = d.id WHERE p.id = 1")
    names = [n.name for n in tree.find(*PM.JOINS)]
    expect(names == ["IndexNestedLoopJoin", "IndexNestedLoopJoin"],
           "auto: the first step (a unique probe of dept) is an index join, so its output is one row and the second step probes too", names, tree.text())
    # an explicit setting wins, auto restores the rule
    db.send(".set join hash")
    expect(PM.explain(db, sql + " WHERE e.id = 3").find("HashJoin"), ".set join hash overrides the rule", "HashJoin")
    db.send(".set join auto")
    expect(PM.explain(db, sql + " WHERE e.id = 3").find("IndexNestedLoopJoin"), ".set join auto restores it", "IndexNestedLoopJoin")
    # optimizer off: chapter 17's auto
    db.send(".set opt off")
    tree = PM.explain(db, sql + " WHERE e.id = 3")
    expect(tree.find("HashJoin") and not tree.find("IndexNestedLoopJoin"), "optimizer off: auto never picks an index join", "HashJoin", tree.text())
    tree = PM.explain(db, "SELECT * FROM emp e JOIN dept d ON e.sal > d.boss")
    expect(tree.find("BlockNestedLoopJoin"), "optimizer off: no key, block nested loop", "BlockNestedLoopJoin", tree.text())
    db.send(".set join index")
    expect(PM.explain(db, sql).find("IndexNestedLoopJoin"), "optimizer off: an explicit .set join index still works", "IndexNestedLoopJoin")


# ------------------------------------------------------------------------------------------------ above the source

def test_operators_above_the_source(ctx):
    """P.2.4: the operators of chapters 15 and 16 appear in this order, outermost first, each exactly when the statement has the
    feature: Limit, Sort or TopN, HashDistinct, Project, a Filter for HAVING, the aggregate. The aggregate is the one `.set agg`
    chooses."""
    db = make(ctx, COMPANY)

    def chain(sql):
        """Operator names from the root down to (not including) the first scan, join or Empty line, with Filter kept."""
        tree = PM.explain(db, sql)
        out, n = [], tree
        while n is not None and n.name not in PM.SCANS + PM.JOINS + ("Empty",):
            out.append(n.name)
            expect(len(n.kids) == 1, "operators above the source have one child", 1, tree.text())
            n = n.kids[0]
        return out, tree

    cases = [("SELECT name FROM emp", ["Project"]),
             ("SELECT name FROM emp LIMIT 2", ["Limit", "Project"]),
             ("SELECT name FROM emp LIMIT 2 OFFSET 1", ["Limit", "Project"]),
             ("SELECT name FROM emp ORDER BY sal", ["Sort", "Project"]),
             ("SELECT name FROM emp ORDER BY sal DESC, id", ["Sort", "Project"]),
             ("SELECT name FROM emp ORDER BY sal LIMIT 2", ["Limit", "TopN", "Project"]),
             ("SELECT DISTINCT dept FROM emp", ["HashDistinct", "Project"]),
             ("SELECT DISTINCT dept FROM emp ORDER BY dept LIMIT 2", ["Limit", "TopN", "HashDistinct", "Project"]),
             ("SELECT count(*) FROM emp", ["Project", "HashAggregate"]),
             ("SELECT dept, count(*) FROM emp GROUP BY dept", ["Project", "HashAggregate"]),
             ("SELECT dept, count(*) FROM emp GROUP BY dept HAVING count(*) > 1", ["Project", "Filter", "HashAggregate"]),
             ("SELECT dept, sum(sal) FROM emp GROUP BY dept ORDER BY dept LIMIT 1", ["Limit", "TopN", "Project", "HashAggregate"]),
             ("SELECT dept FROM emp WHERE sal > 1 GROUP BY dept", ["Project", "HashAggregate", "Filter"])]
    db.send(".set agg hash")
    for sql, want in cases:
        got, tree = chain(sql)
        expect(got == want, "operators above the source of %r" % sql, want, tree.text())
    db.send(".set agg sort")
    got, tree = chain("SELECT dept, count(*) FROM emp GROUP BY dept HAVING count(*) > 1")
    expect(got == ["Project", "Filter", "SortAggregate"], ".set agg sort prints SortAggregate", "SortAggregate", tree.text())
    db.send(".set agg auto")
    got, tree = chain("SELECT dept, count(*) FROM emp GROUP BY dept")
    expect(got[-1] in ("HashAggregate", "SortAggregate"), ".set agg auto prints one of the two", "an aggregate", tree.text())
    # operators above a join
    tree = PM.explain(db, "SELECT d.name, count(*) FROM dept d JOIN emp e ON e.dept = d.id GROUP BY d.name ORDER BY d.name")
    expect(tree.find("Sort") and tree.find("HashAggregate", "SortAggregate") and tree.find(*PM.JOINS), "operators over a join", "Sort over aggregate over join", tree.text())
    expect(tree.find(*PM.JOINS)[0].has_ancestor("Sort") and tree.find(*PM.JOINS)[0].has_ancestor("HashAggregate", "SortAggregate"), "the join is below them", "join below", tree.text())


def test_optimizer_off_plans(ctx):
    """P.6.1: `.set opt off` gives the plans of chapters 15 to 17: SeqScan everywhere, the whole WHERE in one Filter above the scan (or above
    the top join), nothing folded, no Empty, no index join unless `.set join index` asks. `.set opt on` restores the rules; the
    setting lasts until exit and a new process starts with the optimizer on."""
    db = make(ctx, COMPANY)
    for sql in ["SELECT * FROM emp WHERE id = 3", "SELECT * FROM emp WHERE id > 1 AND id < 4", "SELECT * FROM emp WHERE dept = 1"]:
        expect(PM.explain(db, sql).find("IndexScan"), "optimizer on: index scan for %r" % sql, "IndexScan", PM.explain(db, sql).text())
    db.send(".set opt off")
    for sql in ["SELECT * FROM emp WHERE id = 3", "SELECT * FROM emp WHERE id > 1 AND id < 4", "SELECT * FROM emp WHERE dept = 1 AND id = 2",
                "SELECT * FROM emp WHERE 1 = 1", "SELECT * FROM emp WHERE 1 = 2", "SELECT * FROM emp WHERE id = 1 + 2"]:
        tree = PM.explain(db, sql)
        expect(not tree.find("IndexScan") and not tree.find("Empty") and tree.find("SeqScan"), "optimizer off: %r is a SeqScan" % sql, "SeqScan", tree.text())
        f = tree.find("Filter")
        expect(len(f) == 1 and f[0].kids[0].name == "SeqScan", "optimizer off: the whole WHERE in one Filter over the scan", "Filter -> SeqScan", tree.text())
    expect(not PM.explain(db, "SELECT * FROM emp").find("Filter"), "no WHERE, no Filter", "none")
    db.send(".set opt on")
    expect(PM.explain(db, "SELECT * FROM emp WHERE id = 3").find("IndexScan"), ".set opt on restores the rules", "IndexScan")
    db.send(".set opt off")
    db.restart()
    expect(PM.explain(db, "SELECT * FROM emp WHERE id = 3").find("IndexScan"), "a new process starts with the optimizer on", "IndexScan")
    # the setting is the process's, not the database's: it survives other work
    db.send(".set opt off")
    db.send("INSERT INTO emp VALUES (9, 'z', 1, 1.0, NULL)")
    db.send("CREATE INDEX emp_sal ON emp (sal)")
    expect(not PM.explain(db, "SELECT * FROM emp WHERE sal = 1.0").find("IndexScan"), "off stays off across statements", "SeqScan")
    db.send(".set opt on")
    expect(scan_detail(db, "SELECT * FROM emp WHERE sal = 1.0") == "IndexScan(emp.emp_sal)", "a new index is planned at once", "IndexScan(emp.emp_sal)", scan_detail(db, "SELECT * FROM emp WHERE sal = 1.0"))
    db.send("DROP INDEX emp_sal")
    expect(scan_detail(db, "SELECT * FROM emp WHERE sal = 1.0") == "SeqScan(emp)", "a dropped index is not used", "SeqScan(emp)", scan_detail(db, "SELECT * FROM emp WHERE sal = 1.0"))
