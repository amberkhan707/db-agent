"""Historian tool inputs and shared bounded read path. Internal to ToolSession."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal
import json
from typing import Literal

from psycopg import AsyncConnection
from pydantic import Field, model_validator

from backend.database.catalog import Knowledge
from backend.settings import Identifier, Settings, StrictModel
from backend.tools.sql_validation import _Query, compile_select

HistorianSource = Callable[[], AbstractAsyncContextManager[AsyncConnection]]
Cell = int | float | str | bool | None


class SQLInput(StrictModel):
    sql: str = Field(min_length=1, max_length=16384)


class LookupInput(StrictModel):
    table: Identifier
    column: Identifier


class TableResult(StrictModel):
    columns: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]
    truncated: bool
    payload_bytes: int = Field(ge=0)
    limit_reason: Literal["read_limit", "row_limit", "csv_limit"] | None = None

    @model_validator(mode="after")
    def rectangular(self):
        if not self.columns or len(set(self.columns)) != len(self.columns):
            raise ValueError("Missing or duplicate columns")
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError("Unexpected result width")
        if self.limit_reason and not self.truncated:
            raise ValueError("Limit reason requires truncated data")
        return self


def _execute_sql(args: dict, knowledge: Knowledge, settings: Settings) -> _Query:
    request = SQLInput.model_validate(args)
    return compile_select(request.sql, knowledge, settings.tools.execute_sql)


def _lookup_values(args: dict, knowledge: Knowledge, settings: Settings) -> _Query:
    request = LookupInput.model_validate(args)
    # Both names are strict identifiers and must also pass the same catalog checks as raw SQL.
    column = request.column
    text = f"SELECT DISTINCT {column} FROM {request.table} WHERE {column} IS NOT NULL ORDER BY {column}"
    return compile_select(text, knowledge, settings.tools.execute_sql, cap=settings.tools.lookup_values.max_values)


def _cell(value) -> Cell:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if value is None or type(value) in (int, bool, str, float):
        return value
    raise ValueError("Unexpected database scalar")


def _size(values: tuple) -> int:
    return len(json.dumps(values, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


async def _fetch(conn: AsyncConnection, query: _Query, budget: int) -> TableResult:
    """Bound the intermediate JSON work buffer independently of the final UTF-8 CSV."""
    async with conn.cursor(name="db_agent_rows") as cursor:
        cursor.itersize = 64
        await cursor.execute(query.statement, query.parameters)
        columns = tuple(c.name for c in cursor.description)
        size = _size(columns) + 2
        if size > budget:
            raise ValueError("Header exceeds payload budget")
        rows, reason = [], None
        async for record in cursor:
            if len(rows) >= query.row_cap:
                reason = "row_limit"
                break
            row = tuple(map(_cell, record))
            extra = 1 + _size(row)
            if size + extra > budget:
                reason = "read_limit"
                break
            size += extra
            rows.append(row)
    return TableResult(columns=columns, rows=tuple(rows), truncated=reason is not None,
                       payload_bytes=size, limit_reason=reason)


async def _read_many(queries: tuple[_Query, ...], source: HistorianSource,
                     settings: Settings) -> tuple[TableResult, ...]:
    """All reads in a tool call share one snapshot, deadline and byte budget."""
    budget = settings.tools.execute_sql.max_read_bytes
    timeout = settings.databases.historian.statement_timeout_ms / 1000
    async with asyncio.timeout(timeout), source() as conn:
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        await conn.execute("SET LOCAL search_path = pg_catalog")
        await conn.execute("SET LOCAL lock_timeout = '2s'")
        results = []
        for query in queries:
            batch = await _fetch(conn, query, budget)
            results.append(batch)
            budget -= batch.payload_bytes
            if batch.truncated:
                break
    return tuple(results)
