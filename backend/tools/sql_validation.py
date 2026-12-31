"""Compile a deliberately small PostgreSQL SELECT grammar. Never run submitted SQL text."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from pglast import ast, enums, parse_sql, scan
from pglast.parser import ParseError

from backend.database.catalog import Knowledge
from backend.settings import SQLRule


class SQLRejected(ValueError):
    """Reason codes are safe to log. Parser messages and literals are not."""


@dataclass(frozen=True)
class _Query:
    statement: str
    parameters: tuple = field(repr=False)
    tables: tuple[str, ...]
    columns: tuple[str, ...]
    row_cap: int


def _require(ok, reason="unsupported_sql"):
    if not ok:
        raise SQLRejected(reason)


def _identifier(name: str) -> str:
    _require(isinstance(name, str) and re.fullmatch("[a-z_][a-z0-9_]{0,62}", name), "invalid_identifier")
    return f'"{name}"'


def _parse(text: str, limit: int) -> ast.SelectStmt:
    _require(type(text) is str and 0 < len(text) <= limit and "\x00" not in text, "invalid_sql")
    tokens = scan(text)
    _require(len(tokens) <= 1024, "query_complexity")
    depth = 0
    for token in tokens:
        _require(token.name not in {"C_COMMENT", "SQL_COMMENT", "UIDENT"})
        if token.name == "IDENT":
            _require(token.end - token.start < 63, "invalid_identifier")
        if token.name == "ASCII_40":
            depth += 1
            _require(depth <= 24, "query_complexity")
        elif token.name == "ASCII_41":
            depth -= 1
    statements = parse_sql(text)
    _require(len(statements) == 1 and isinstance(statements[0].stmt, ast.SelectStmt), "select_only")
    s = statements[0].stmt
    _require(not any((s.intoClause, s.lockingClause, s.withClause, s.valuesLists, s.op,
                      s.larg, s.rarg, s.havingClause, s.windowClause, s.limitOffset, s.groupDistinct)))
    _require(s.limitOption != enums.LimitOption.LIMIT_OPTION_WITH_TIES)
    _require(s.distinctClause in (None, (None,)))
    _require(s.fromClause and len(s.fromClause) == 1 and s.targetList and len(s.targetList) <= 32)
    return s


class _Compiler:
    """One instance per request. Only catalog names, fixed operators and bound values leave here."""

    def __init__(self, knowledge: Knowledge, policy: SQLRule):
        self.schema = knowledge.catalog
        self.policy = policy
        self.aliases: dict[str, str] = {}
        self.fields: set[str] = set()
        self.params = []
        self.links = {frozenset((link.source, link.target))
                      for link in self.schema.foreign_keys + knowledge.dictionary.candidate_links}

    def column(self, node) -> tuple[str, str, str]:
        _require(isinstance(node, ast.ColumnRef) and len(node.fields) in (1, 2)
                 and all(isinstance(f, ast.String) for f in node.fields), "explicit_column_required")
        name = node.fields[-1].sval
        matches = [a for a, table in self.aliases.items() if name in self.schema.tables[table].columns
                   and (len(node.fields) == 1 or a == node.fields[0].sval)]
        _require(len(matches) == 1, "unknown_or_ambiguous_column")
        alias = matches[0]
        ref = f"{self.aliases[alias]}.{name}"
        self.fields.add(ref)
        return f"{_identifier(alias)}.{_identifier(name)}", ref, alias

    def source(self, node) -> str:
        if isinstance(node, ast.RangeVar):
            _require(not node.catalogname and node.schemaname in (None, self.schema.schema_name)
                     and node.inh and node.relname in self.schema.tables, "table_denied")
            _require(not node.alias or not node.alias.colnames)
            alias = node.alias.aliasname if node.alias else node.relname
            _require(alias not in self.aliases and len(self.aliases) < self.policy.max_tables, "table_limit_or_alias")
            self.aliases[alias] = node.relname
            return f"{_identifier(self.schema.schema_name)}.{_identifier(node.relname)} AS {_identifier(alias)}"
        joins = {enums.JoinType.JOIN_INNER: "INNER", enums.JoinType.JOIN_LEFT: "LEFT"}
        _require(isinstance(node, ast.JoinExpr) and node.jointype in joins and not node.alias
                 and not node.isNatural and not node.usingClause and isinstance(node.rarg, ast.RangeVar))
        left, right = self.source(node.larg), self.source(node.rarg)
        q = node.quals
        _require(isinstance(q, ast.A_Expr) and q.kind == enums.A_Expr_Kind.AEXPR_OP
                 and len(q.name) == 1 and q.name[0].sval == "=", "join_denied")
        a, ref_a, alias_a = self.column(q.lexpr)
        b, ref_b, alias_b = self.column(q.rexpr)
        _require(alias_a != alias_b and next(reversed(self.aliases)) in (alias_a, alias_b)
                 and frozenset((ref_a, ref_b)) in self.links, "join_denied")
        return f"{left} {joins[node.jointype]} JOIN {right} ON {a} = {b}"

    def operand(self, node) -> str:
        if isinstance(node, ast.ColumnRef):
            return self.column(node)[0]
        _require(isinstance(node, ast.A_Const) and not node.isnull)
        value = node.val
        if isinstance(value, ast.Integer):
            param = value.ival
        elif isinstance(value, ast.Float):
            _require(len(value.fval) < 64 and re.fullmatch(r"-?[0-9.]+([eE][+-]?[0-9]{1,3})?", value.fval))
            param = Decimal(value.fval)
        elif isinstance(value, ast.Boolean):
            param = value.boolval
        elif isinstance(value, ast.String):
            _require(len(value.sval) <= 512)
            param = value.sval
        else:
            raise SQLRejected("unsupported_literal")
        self.params.append(param)
        return "%s"

    def predicate(self, node, depth=0) -> str:
        _require(depth < 12, "query_complexity")
        if isinstance(node, ast.BoolExpr):
            children = [self.predicate(arg, depth+1) for arg in node.args]
            if node.boolop == enums.BoolExprType.NOT_EXPR:
                return "(NOT " + children[0] + ")"
            separator = " AND " if node.boolop == enums.BoolExprType.AND_EXPR else " OR "
            return "(" + separator.join(children) + ")"
        if isinstance(node, ast.NullTest):
            op = "IS NULL" if node.nulltesttype == enums.NullTestType.IS_NULL else "IS NOT NULL"
            return f"({self.column(node.arg)[0]} {op})"
        _require(isinstance(node, ast.A_Expr) and node.kind == enums.A_Expr_Kind.AEXPR_OP
                 and len(node.name) == 1 and isinstance(node.lexpr, ast.ColumnRef))
        op = node.name[0].sval
        _require(op in {"=", "<>", "<", ">", "<=", ">="})
        return f"({self.column(node.lexpr)[0]} {op} {self.operand(node.rexpr)})"

    def projection(self, target) -> tuple[str, str]:
        node = target.val
        _require(not target.indirection)
        if isinstance(node, ast.ColumnRef):
            expr = self.column(node)[0]
            name = node.fields[-1].sval
        else:
            _require(isinstance(node, ast.FuncCall) and len(node.funcname) == 1
                     and not any((node.over, node.agg_order, node.agg_within_group, node.func_variadic)))
            name = node.funcname[0].sval
            _require(name in {"count", "sum", "avg", "min", "max"}, "function_denied")
            if node.agg_star:
                _require(name == "count" and not node.agg_distinct)
                arg = "*"
            else:
                _require(node.args and len(node.args) == 1)
                arg = ("DISTINCT " if node.agg_distinct else "") + self.column(node.args[0])[0]
            expr = f"pg_catalog.{name}({arg})"
            if node.agg_filter:
                expr += f" FILTER (WHERE {self.predicate(node.agg_filter)})"
        return expr, target.name or name

    def control_items(self) -> list[tuple[str, str]]:
        alias, table = next(iter(self.aliases.items()))
        _require(table in {"lntds_analog_data", "lntds_discrete_data"}, "invalid_contract")

        def field(name: str) -> str:
            _require(name in self.schema.tables[table].columns, "invalid_contract")
            self.fields.add(f"{table}.{name}")
            return f"{_identifier(alias)}.{_identifier(name)}"

        value, quality, clock = field("measurement_value"), field("quality"), field("record_timestamp")
        return [
            ("pg_catalog.count(*)", "samples"),
            (f"pg_catalog.count({value})", "present"),
            (f"pg_catalog.count({quality})", "qualities"),
            (f"pg_catalog.min({value})", "low"),
            (f"pg_catalog.max({value})", "high"),
            (f"pg_catalog.sum({value})", "total"),
            (f"pg_catalog.max({clock})", "newest"),
        ]

    def compile(self, text: str, cap: int, *, controls: bool = False) -> _Query:
        s = _parse(text, self.policy.max_chars)
        source = self.source(s.fromClause[0])
        items = [self.projection(t) for t in s.targetList]
        _require(len({name for _, name in items}) == len(items), "duplicate_result_column")
        if controls:
            # The same validated FROM, joins and predicates, with a fixed host projection.
            _require(not (s.distinctClause or s.groupClause or s.limitCount or self.params), "invalid_contract")
            items = self.control_items()
        query = "SELECT " + ("DISTINCT " if s.distinctClause else "")
        query += ", ".join(f"{expr} AS {_identifier(name)}" for expr, name in items) + " FROM " + source
        if s.whereClause:
            query += " WHERE " + self.predicate(s.whereClause)
        if controls:
            return _Query(query, tuple(self.params), tuple(self.aliases.values()), tuple(sorted(self.fields)), 1)
        if s.groupClause:
            query += " GROUP BY " + ", ".join(self.column(g)[0] for g in s.groupClause)
        if s.sortClause:
            ordering = []
            for sort in s.sortClause:
                _require(not sort.useOp and sort.sortby_nulls == enums.SortByNulls.SORTBY_NULLS_DEFAULT)
                direction = "DESC" if sort.sortby_dir == enums.SortByDir.SORTBY_DESC else "ASC"
                ordering.append(f"{self.column(sort.node)[0]} {direction}")
            query += " ORDER BY " + ", ".join(ordering)
        limit = cap + 1  # one sentinel row to detect truncation
        if s.limitCount:
            _require(isinstance(s.limitCount, ast.A_Const) and isinstance(s.limitCount.val, ast.Integer)
                     and 0 < s.limitCount.val.ival <= cap, "invalid_limit")
            limit = s.limitCount.val.ival
        self.params.append(limit)
        return _Query(query + " LIMIT %s", tuple(self.params), tuple(self.aliases.values()),
                      tuple(sorted(self.fields)), cap)


def compile_select(text: str, knowledge: Knowledge, policy: SQLRule, *, cap: int | None = None,
                   controls: bool = False) -> _Query:
    policy = SQLRule.model_validate(policy)
    knowledge = Knowledge.model_validate(knowledge)
    if cap is None:
        cap = policy.max_rows
    _require(type(cap) is int and 1 <= cap <= policy.max_rows, "invalid_limit")
    try:
        return _Compiler(knowledge, policy).compile(text, cap, controls=controls)
    except (ParseError, RecursionError, UnicodeError, ArithmeticError, OverflowError):
        raise SQLRejected("invalid_sql") from None
