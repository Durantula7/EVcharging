"""Six-gate sqlglot AST security guard for P2 Agent/NL2SQL (Owned by Role C, aligned with v1.2 §7.1 & §8.2).

Enforces:
1. Single SQL statement & zero SQL comments (--, /* */, #)
2. SELECT-only root, CTEs, and subqueries (blocks all DML/DDL/Command/INTO/locks/SetOperations/QUALIFY/DISTINCT ON)
3. Exact 18 whitelisted logical tables/views (empty or `cpw_app` schema only; CTE aliases allowed only when physical tables are queried)
4. Per-scope column whitelist (qualified & unqualified), projection alias resolution in GROUP BY/HAVING/ORDER BY, no `SELECT *` except `COUNT(*)`
5. Forbidden constructs blocked (`SLEEP`, `BENCHMARK`, `LOAD_FILE`, etc., user/sys vars, `INTO`, `FOR UPDATE`, `LOCK IN SHARE MODE`, `CROSS JOIN` / comma joins / JOIN without `ON`/`USING`)
6. Automatic `LIMIT 500` injection/clamping on non-aggregate or `GROUP BY` queries
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType

from app.agents.semantic.catalog import TABLE_COLUMNS, WHITELIST_TABLES

FORBIDDEN_FUNCTIONS: frozenset[str] = frozenset(
    {
        "SLEEP",
        "BENCHMARK",
        "LOAD_FILE",
        "GET_LOCK",
        "RELEASE_LOCK",
        "IS_FREE_LOCK",
        "IS_USED_LOCK",
        "SYSDATE",
        "USER",
        "CURRENT_USER",
        "SYSTEM_USER",
        "SESSION_USER",
        "DATABASE",
        "SCHEMA",
        "VERSION",
        "UUID_SHORT",
        "CONNECTION_ID",
        "MASTER_POS_WAIT",
        "NAME_CONST",
    }
)

# sqlglot represents SQL boolean operators and CASE branches as Func as well.
_ALLOWED_FUNCTIONS = frozenset({
    "AND", "OR", "IF", "CASE", "IFNULL", "NULLIF", "COALESCE", "CAST", "EXISTS", "ANY", "ALL",
    "SUM", "COUNT", "AVG", "MAX", "MIN", "ROUND", "FLOOR", "CEIL", "ABS", "GREATEST", "LEAST",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "VAR_POP", "VAR_SAMP", "POWER", "SQRT",
    "ROW_NUMBER", "DENSE_RANK", "RANK", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTILE",
    "DATE", "TS_OR_DS_TO_DATE", "DATE_FORMAT", "TIME_TO_STR", "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "TIMESTAMPDIFF",
    "TIMESTAMP_DIFF", "DATE_DIFF", "DATE_ADD", "DATE_SUB", "CONCAT", "CONCAT_WS", "UPPER", "LOWER",
    "TRIM", "LENGTH", "SUBSTRING", "REPLACE", "LEFT", "RIGHT",
})

_FORBIDDEN_AST_TYPES: tuple[type[exp.Expression], ...] = tuple(
    t
    for t in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Drop", None),
        getattr(exp, "Create", None),
        getattr(exp, "Alter", None),
        getattr(exp, "Command", None),
        getattr(exp, "Into", None),
        getattr(exp, "Lock", None),
        getattr(exp, "Merge", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Grant", None),
        getattr(exp, "Set", None),
        getattr(exp, "Use", None),
        getattr(exp, "LoadData", None),
        getattr(exp, "Transaction", None),
        getattr(exp, "Commit", None),
        getattr(exp, "Rollback", None),
        getattr(exp, "Pragma", None),
        getattr(exp, "SetOperation", None),
        getattr(exp, "Union", None),
        getattr(exp, "Intersect", None),
        getattr(exp, "Except", None),
        getattr(exp, "Qualify", None),
    )
    if t is not None
)


@dataclass(frozen=True)
class SqlGuardResult:
    allowed: bool
    rewritten_sql: str | None = None
    reason: str = ""
    tables: frozenset[str] = frozenset()


def _iter_own_nodes(node: exp.Expression, owner_select: exp.Select):
    """Yield AST nodes belonging directly to `owner_select` without crossing into nested selects/subqueries."""
    yield node
    for child in node.iter_expressions():
        if isinstance(child, (exp.Select, exp.Subquery)) and child is not owner_select:
            continue
        yield from _iter_own_nodes(child, owner_select)


def _iter_direct_nested_selects(node: exp.Expression, owner_select: exp.Select):
    """Yield direct child `Subquery` or `Select` nodes owned by `owner_select` without descending inside them."""
    if isinstance(node, (exp.Subquery, exp.Select)) and node is not owner_select:
        yield node
        return
    for child in node.iter_expressions():
        yield from _iter_direct_nested_selects(child, owner_select)


def _unwrap_select(node: exp.Expression | None) -> exp.Select | None:
    cur = node
    while isinstance(cur, exp.Subquery):
        cur = cur.this
    if isinstance(cur, exp.Select):
        return cur
    return None


def _collect_projected_columns(select: exp.Select) -> frozenset[str]:
    cols: set[str] = set()
    for expr in select.expressions:
        if isinstance(expr, exp.Alias):
            if expr.alias:
                cols.add(expr.alias.lower())
        elif isinstance(expr, exp.Column):
            if expr.name:
                cols.add(expr.name.lower())
        elif getattr(expr, "alias", None):
            cols.add(str(expr.alias).lower())
    return frozenset(cols)


def _is_in_clause(
    node: exp.Expression,
    clause_types: tuple[type[exp.Expression], ...],
    stop_select: exp.Select,
) -> bool:
    cur = node.parent
    while cur is not None and cur is not stop_select:
        if isinstance(cur, clause_types):
            return True
        cur = cur.parent
    return False


def _validate_select_scope(
    select: exp.Select,
    inherited_ctes: dict[str, frozenset[str]],
    outer_aliases: dict[str, frozenset[str]],
    outer_tables: list[frozenset[str]],
    seen_all_cte_names: set[str],
    physical_tables_referenced: set[str],
) -> tuple[frozenset[str], str | None]:
    """Validate Check 3 & Check 4 recursively for one `exp.Select` scope."""
    distinct_node = select.args.get("distinct")
    if isinstance(distinct_node, exp.Distinct) and distinct_node.args.get("on") is not None:
        return frozenset(), "安全限制：MySQL 不支持 DISTINCT ON 语法"

    local_ctes = dict(inherited_ctes)

    with_clause = select.args.get("with")
    if with_clause is not None:
        for cte in with_clause.expressions:
            if not isinstance(cte, exp.CTE):
                return frozenset(), "非法 CTE 结构"
            cte_select = _unwrap_select(cte.this)
            if cte_select is None:
                return frozenset(), "安全限制：CTE 内部仅允许 SELECT 查询"
            cte_cols, err = _validate_select_scope(
                cte_select,
                local_ctes,
                outer_aliases,
                outer_tables,
                seen_all_cte_names,
                physical_tables_referenced,
            )
            if err:
                return frozenset(), err
            cte_alias_node = cte.args.get("alias")
            if cte_alias_node is not None and getattr(cte_alias_node, "columns", None):
                explicit_cols = frozenset(
                    c.name.lower() for c in cte_alias_node.columns if getattr(c, "name", None)
                )
                if explicit_cols:
                    cte_cols = explicit_cols
            cte_name = (cte.alias_or_name or "").lower()
            if not cte_name:
                return frozenset(), "CTE 缺少有效别名"
            local_ctes[cte_name] = cte_cols
            seen_all_cte_names.add(cte_name)

    alias_to_cols: dict[str, frozenset[str]] = {}
    scope_tables: list[frozenset[str]] = []

    def _register_source(source: exp.Expression | None) -> tuple[frozenset[str], str | None]:
        if source is None:
            return frozenset(), None
        if isinstance(source, exp.Table):
            if source.catalog:
                return frozenset(), f"安全限制：不允许跨库目录访问 {source.sql(dialect='mysql')}"
            db_name = (source.db or "").lower()
            if db_name and db_name != "cpw_app":
                return frozenset(), f"表 {source.sql(dialect='mysql')} 不在 18 张白名单范围内"
            table_name = source.name.lower()
            if not table_name:
                return frozenset(), "未检测到有效表名"
            if not db_name and table_name in local_ctes:
                cols = local_ctes[table_name]
            elif table_name in TABLE_COLUMNS:
                cols = TABLE_COLUMNS[table_name]
                physical_tables_referenced.add(table_name)
            else:
                return frozenset(), f"表 {source.sql(dialect='mysql')} 不在 18 张白名单范围内"
            alias = (source.alias_or_name or table_name).lower()
            alias_to_cols[alias] = cols
            scope_tables.append(cols)
            return cols, None

        if isinstance(source, exp.Subquery):
            inner_select = _unwrap_select(source.this)
            if inner_select is None:
                return frozenset(), "安全限制：子查询仅允许 SELECT 语句"
            sub_cols, sub_err = _validate_select_scope(
                inner_select,
                local_ctes,
                outer_aliases,
                outer_tables,
                seen_all_cte_names,
                physical_tables_referenced,
            )
            if sub_err:
                return frozenset(), sub_err
            alias = (source.alias_or_name or "").lower()
            if alias:
                alias_to_cols[alias] = sub_cols
            scope_tables.append(sub_cols)
            return sub_cols, None

        return frozenset(), f"不支持的数据源表达式：{source.sql(dialect='mysql')}"

    from_clause = select.args.get("from")
    if from_clause is not None:
        _, err = _register_source(from_clause.this)
        if err:
            return frozenset(), err

    for join in select.args.get("joins") or ():
        if not isinstance(join, exp.Join):
            return frozenset(), "非法 JOIN 结构"
        on_expr = join.args.get("on")
        using_cols = join.args.get("using")
        if on_expr is None and not using_cols:
            return frozenset(), "安全限制：禁止无 ON/USING 条件的 JOIN 或逗号笛卡尔积连接"
        prev_scope_tables = list(scope_tables)
        joined_cols, err = _register_source(join.this)
        if err:
            return frozenset(), err
        if using_cols is not None:
            if not isinstance(using_cols, list) or not using_cols:
                return frozenset(), "非法 JOIN USING 子句"
            for ident in using_cols:
                if not isinstance(ident, (exp.Identifier, exp.Column)) or not ident.name:
                    return frozenset(), "非法 JOIN USING 列引用"
                col_name = ident.name.lower()
                in_left = any(col_name in cols for cols in prev_scope_tables)
                in_right = col_name in joined_cols
                if not (in_left and in_right):
                    return frozenset(), f"JOIN USING 列 {ident.name} 不在关联表白名单中"

    combined_aliases = {**outer_aliases, **alias_to_cols}
    combined_tables = [*scope_tables, *outer_tables]

    # Collect projection aliases defined in this SELECT for GROUP BY / HAVING / ORDER BY
    projection_aliases: set[str] = set()
    for expr in select.expressions:
        if isinstance(expr, exp.Alias) and expr.alias:
            projection_aliases.add(expr.alias.lower())

    # Validate nested subqueries & direct child Selects across ALL clauses of this Select
    clause_keys = (
        "expressions",
        "where",
        "group",
        "having",
        "order",
        "windows",
        "qualify",
        "distinct",
        "laterals",
        "limit",
        "offset",
        "joins",
    )
    for key in clause_keys:
        val = select.args.get(key)
        if val is None:
            continue
        roots = val if isinstance(val, list) else [val]
        for r in roots:
            if isinstance(r, exp.Join):
                inspect_targets = [r.args.get("on")] if r.args.get("on") is not None else []
            elif isinstance(r, exp.Expression):
                inspect_targets = [r]
            else:
                inspect_targets = []
            for target in inspect_targets:
                for nested_node in _iter_direct_nested_selects(target, select):
                    inner_select = _unwrap_select(nested_node)
                    if inner_select is None:
                        return frozenset(), "安全限制：子查询仅允许 SELECT 语句"
                    _, sub_err = _validate_select_scope(
                        inner_select,
                        local_ctes,
                        combined_aliases,
                        combined_tables,
                        seen_all_cte_names,
                        physical_tables_referenced,
                    )
                    if sub_err:
                        return frozenset(), sub_err

    # Check 4: validate every Star and Column owned directly by this Select across all clauses
    clause_args: list[exp.Expression] = []
    for key in (
        "expressions",
        "where",
        "group",
        "having",
        "order",
        "windows",
        "qualify",
        "distinct",
        "laterals",
        "limit",
        "offset",
    ):
        val = select.args.get(key)
        if val is None:
            continue
        if isinstance(val, list):
            clause_args.extend(item for item in val if isinstance(item, exp.Expression))
        elif isinstance(val, exp.Expression):
            clause_args.append(val)
    for join in select.args.get("joins") or ():
        if isinstance(join, exp.Join) and isinstance(join.args.get("on"), exp.Expression):
            clause_args.append(join.args["on"])

    for item in clause_args:
        for node in _iter_own_nodes(item, select):
            if isinstance(node, exp.Star):
                if not isinstance(node.parent, exp.Count):
                    return frozenset(), "安全限制：禁止使用 SELECT *，请显式指定白名单列（COUNT(*) 除外）"
            elif isinstance(node, exp.Column):
                col_name = (node.name or "").lower()
                if not col_name:
                    return frozenset(), f"非法列引用：{node.sql(dialect='mysql')}"
                if node.db and node.db.lower() != "cpw_app":
                    return frozenset(), f"列引用 {node.sql(dialect='mysql')} 含非授权库名"
                tbl_qual = (node.table or "").lower()
                if tbl_qual:
                    if tbl_qual not in combined_aliases:
                        return frozenset(), f"列引用 {node.sql(dialect='mysql')} 所属表别名未定义"
                    if col_name not in combined_aliases[tbl_qual]:
                        return frozenset(), f"列 {node.sql(dialect='mysql')} 不在表白名单中"
                else:
                    in_agg_clause = _is_in_clause(
                        node, (exp.Group, exp.Having, exp.Order), select
                    )
                    if in_agg_clause and col_name in projection_aliases:
                        continue
                    if not any(col_name in cols for cols in combined_tables):
                        return frozenset(), f"列 {node.sql(dialect='mysql')} 不在授权表白名单中"

    return _collect_projected_columns(select), None


def _has_outer_aggregate(select: exp.Select) -> bool:
    targets: list[exp.Expression] = list(select.expressions or ())
    if select.args.get("having") is not None:
        targets.append(select.args["having"])
    for target in targets:
        for node in _iter_own_nodes(target, select):
            if isinstance(node, exp.AggFunc):
                return True
    return False


def validate_sql_ast(sql: str, max_limit: int = 500) -> SqlGuardResult:
    """Validate read-only SQL using 6-gate `sqlglot` AST inspection (MySQL dialect)."""
    if not isinstance(sql, str) or not sql.strip():
        return SqlGuardResult(allowed=False, reason="SQL 不能为空")
    if len(sql) > 32768:
        return SqlGuardResult(allowed=False, reason="查询过长，无法验证")
    max_limit = min(max_limit, 500) if max_limit > 0 else 500

    # Gate 1: Tokenize & check comments / single statement
    try:
        tokens = sqlglot.tokenize(sql, read="mysql")
    except TokenError:
        return SqlGuardResult(allowed=False, reason="SQL 词法解析失败")

    if any(tok.comments for tok in tokens):
        return SqlGuardResult(allowed=False, reason="安全限制：不允许在查询中包含 SQL 注释")

    semi_indices = [idx for idx, tok in enumerate(tokens) if tok.token_type == TokenType.SEMICOLON]
    if len(semi_indices) > 1 or (len(semi_indices) == 1 and semi_indices[0] != len(tokens) - 1):
        return SqlGuardResult(allowed=False, reason="仅允许执行单条 SELECT 查询语句")

    try:
        statements = sqlglot.parse(sql, read="mysql")
    except (ParseError, RecursionError):
        return SqlGuardResult(allowed=False, reason="SQL 语法解析失败")

    if len(statements) != 1 or statements[0] is None:
        return SqlGuardResult(allowed=False, reason="仅允许执行单条 SELECT 查询语句")

    root = statements[0]
    if any(node.comments for node in root.walk()):
        return SqlGuardResult(allowed=False, reason="安全限制：不允许在查询中包含 SQL 注释")

    # Gate 2: SELECT-only root, CTEs, subqueries, EXISTS/ALL/ANY; block DML/DDL/SetOperation/QUALIFY
    if not isinstance(root, exp.Select):
        return SqlGuardResult(allowed=False, reason="安全限制：仅允许 SELECT 只读查询")

    subselect_wrappers = tuple(
        t
        for t in (
            exp.Subquery,
            exp.CTE,
            getattr(exp, "Exists", None),
            getattr(exp, "All", None),
            getattr(exp, "Any", None),
        )
        if t is not None
    )

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_AST_TYPES):
            return SqlGuardResult(
                allowed=False,
                reason=f"安全限制：检测到禁止的 SQL 操作或子句 ({type(node).__name__})",
            )
        if isinstance(node, subselect_wrappers) and _unwrap_select(node.this) is None:
            return SqlGuardResult(allowed=False, reason="安全限制：子查询与 CTE 仅允许 SELECT 查询")

    # Gate 5 (global walk): dangerous functions, user/sys variables, join checks
    for node in root.walk():
        if isinstance(node, (exp.CurrentUser, exp.CurrentSchema)):
            return SqlGuardResult(allowed=False, reason="检测到禁止的系统函数调用")
        if isinstance(node, exp.Anonymous):
            fname = (node.name or "").upper()
            if fname in FORBIDDEN_FUNCTIONS:
                return SqlGuardResult(allowed=False, reason=f"检测到禁止的危险函数：{fname}")
        elif isinstance(node, exp.Func):
            fname = (node.sql_name() or node.name or "").upper()
            if fname in FORBIDDEN_FUNCTIONS:
                return SqlGuardResult(allowed=False, reason=f"检测到禁止的危险函数：{fname}")
        if isinstance(node, exp.Func) and (fname not in _ALLOWED_FUNCTIONS or isinstance(node.parent, exp.Dot)):
            return SqlGuardResult(allowed=False, reason="安全限制：查询包含未授权的函数")
        if isinstance(node, (exp.Parameter, exp.SessionParameter)):
            return SqlGuardResult(allowed=False, reason="安全限制：禁止使用用户变量或系统变量")
        if isinstance(node, exp.Join) and node.args.get("on") is None and not node.args.get("using"):
            return SqlGuardResult(
                allowed=False,
                reason="安全限制：禁止无 ON/USING 条件的 JOIN 或逗号笛卡尔积连接",
            )

    # Gate 3 & Gate 4: 18-table whitelist & per-scope column whitelist + no SELECT *
    seen_cte_names: set[str] = set()
    physical_tables_referenced: set[str] = set()
    _, scope_err = _validate_select_scope(
        root, {}, {}, [], seen_cte_names, physical_tables_referenced
    )
    if scope_err:
        return SqlGuardResult(allowed=False, reason=scope_err)

    if not physical_tables_referenced:
        return SqlGuardResult(allowed=False, reason="未检测到有效的白名单物理表查询")

    all_tables = list(root.find_all(exp.Table))
    for tbl in all_tables:
        if tbl.catalog:
            return SqlGuardResult(allowed=False, reason=f"表 {tbl.sql(dialect='mysql')} 不在白名单范围内")
        db_name = (tbl.db or "").lower()
        tname = (tbl.name or "").lower()
        if db_name and db_name != "cpw_app":
            return SqlGuardResult(allowed=False, reason=f"表 {tbl.sql(dialect='mysql')} 不在 18 张白名单范围内")
        if tname not in WHITELIST_TABLES and (db_name or tname not in seen_cte_names):
            return SqlGuardResult(allowed=False, reason=f"表 {tbl.sql(dialect='mysql')} 不在 18 张白名单范围内")

    # Gate 6: Automatic LIMIT injection / clamp on non-aggregate or GROUP BY outer queries
    has_agg = _has_outer_aggregate(root)
    has_group = root.args.get("group") is not None
    limit_node = root.args.get("limit")
    if limit_node is not None:
        expr = limit_node.expression
        if isinstance(expr, exp.Literal) and expr.is_int:
            val = int(expr.this)
            if val <= 0:
                return SqlGuardResult(allowed=False, reason="LIMIT 必须为正整数")
            if val > max_limit:
                limit_node.set("expression", exp.Literal.number(max_limit))
        else:
            limit_node.set("expression", exp.Literal.number(max_limit))
    elif not has_agg or has_group:
        root.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))

    rewritten = root.sql(dialect="mysql")
    return SqlGuardResult(allowed=True, rewritten_sql=rewritten, tables=frozenset(physical_tables_referenced))


__all__ = [
    "FORBIDDEN_FUNCTIONS",
    "WHITELIST_TABLES",
    "SqlGuardResult",
    "validate_sql_ast",
]
