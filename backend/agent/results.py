"""Temporary, owner-bound tabular results. The export and every view share the same rows."""
from __future__ import annotations

import asyncio
from contextvars import Context
import csv
from dataclasses import dataclass
from io import StringIO
import math
import secrets
from threading import RLock
import time
from typing import Annotated, Callable

from pydantic import Field

from backend.settings import AgentSettings, StrictModel
from backend.tools.historian import Cell, TableResult, _size


class ResultUnavailable(LookupError):
    """Identical response for an unknown, expired, revoked or cross-owner handle."""


class ResultTooWide(ValueError):
    """The header or first complete record cannot fit."""


class PageRequest(StrictModel):
    page: int = Field(default=1, ge=1)
    sort_by: str | None = None
    descending: bool = False
    filters: dict[str, Annotated[str, Field(max_length=256)]] = Field(default_factory=dict, max_length=32)


class ResultPage(StrictModel):
    columns: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]
    page: int
    page_size: int
    total_pages: int
    matched_rows: int
    returned_rows: int
    truncated: bool
    limit_reason: str | None
    csv_bytes: int
    result_id: str
    expires_in_seconds: int


@dataclass(frozen=True, repr=False)
class Export:
    table: TableResult
    content: bytes


def _spreadsheet_cell(cell: Cell) -> Cell:
    # Treat spreadsheet formulas as text. Real negative numeric values stay numeric.
    if isinstance(cell, str) and (cell.startswith(("\t", "\r", "\n"))
            or cell.lstrip().lstrip("\ufeff").lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + cell
    return cell


def export_table(data: TableResult, max_bytes: int) -> Export:
    data = TableResult.model_validate(data)
    if type(max_bytes) is not int or not 1 <= max_bytes <= 2_000_000:
        raise ValueError("Invalid CSV byte limit")
    buf = StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_NOTNULL, lineterminator="\r\n")

    def encode(row):
        buf.seek(0)
        buf.truncate()
        writer.writerow(_spreadsheet_cell(cell) for cell in row)
        return buf.getvalue().encode("utf-8")

    output = bytearray(encode(data.columns))
    if len(output) > max_bytes:
        raise ResultTooWide("header_limit")
    kept = 0
    for row in data.rows:
        encoded = encode(row)
        if len(output) + len(encoded) > max_bytes:
            break
        output.extend(encoded)
        kept += 1
    if not kept and (data.rows or data.truncated):
        raise ResultTooWide("record_limit")
    rows = data.rows[:kept]
    reason = "csv_limit" if kept < len(data.rows) else data.limit_reason
    size = 2 + _size(data.columns) + sum(1 + _size(row) for row in rows)
    table = TableResult(columns=data.columns, rows=rows, payload_bytes=size,
                        truncated=data.truncated or kept < len(data.rows), limit_reason=reason)
    return Export(table, bytes(output))


@dataclass(repr=False)
class _Entry:
    owner: str
    export: Export
    deadline: float
    timer: asyncio.TimerHandle | None = None


def _sort_key(value: Cell):
    if type(value) in (float, int):
        return (0, value)
    return (1, str(value).casefold())


class ResultStore:
    """Single-process cache. The trusted caller supplies the anonymous owner key, never the model."""
    def __init__(self, settings: AgentSettings, *, clock: Callable[[], float] = time.monotonic):
        self.settings = AgentSettings.model_validate(settings)
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = RLock()

    @staticmethod
    def new_owner() -> str:
        return secrets.token_urlsafe(32)

    def _drop(self, key: str):
        entry = self._entries.pop(key, None)
        if entry and entry.timer:
            entry.timer.cancel()

    def purge(self):
        with self._lock:
            now = self._clock()
            for key, entry in list(self._entries.items()):
                if entry.deadline <= now:
                    self._drop(key)

    def clear_owner(self, owner: str):
        with self._lock:
            for key, entry in list(self._entries.items()):
                if entry.owner == owner:
                    self._drop(key)

    def discard(self, key: str, *, owner: str):
        with self._lock:
            entry = self._entries.get(key)
            if entry and entry.owner == owner:
                self._drop(key)

    def publish(self, table: TableResult, *, owner: str) -> tuple[TableResult, ResultPage]:
        if type(owner) is not str or not owner.strip():
            raise ValueError("Missing result owner")
        export = export_table(table, self.settings.csv_max_bytes)
        key = secrets.token_urlsafe(24)
        ttl = self.settings.result_ttl_minutes * 60
        with self._lock:
            self.purge()
            while len(self._entries) >= self.settings.result_cache_entries:
                self._drop(next(iter(self._entries)))
            entry = _Entry(owner, export, self._clock() + ttl)
            self._entries[key] = entry
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass  # Synchronous callers still check the deadline on every access.
            else:
                entry.timer = loop.call_later(ttl, self.purge, context=Context())
            return export.table, self.page(key, owner=owner)

    def _get(self, key: str, owner: str) -> _Entry:
        with self._lock:
            self.purge()
            entry = self._entries.get(key) if type(key) is str else None
            if entry is None or type(owner) is not str or owner != entry.owner:
                raise ResultUnavailable("Result unavailable or expired. Please run the question again.")
            return entry

    def download(self, key: str, *, owner: str) -> bytes:
        return self._get(key, owner).export.content

    def page(self, key: str, *, owner: str, options: PageRequest | None = None) -> ResultPage:
        entry = self._get(key, owner)
        data = entry.export.table
        request = PageRequest() if options is None else PageRequest.model_validate(options)
        index = {column: i for i, column in enumerate(data.columns)}
        if not request.filters.keys() <= index.keys() or (request.sort_by is not None and request.sort_by not in index):
            raise ValueError("Unknown result column")
        filters = [(index[col], value.casefold()) for col, value in request.filters.items() if value]
        rows = data.rows
        if filters:
            rows = tuple(row for row in rows if all(row[i] is not None and text in str(row[i]).casefold()
                                                     for i, text in filters))
        if request.sort_by is not None:
            col = index[request.sort_by]
            present = [row for row in rows if row[col] is not None]
            present.sort(key=lambda row: _sort_key(row[col]), reverse=request.descending)
            rows = tuple(present) + tuple(row for row in rows if row[col] is None)
        size = self.settings.page_size
        pages = math.ceil(len(rows)/size)
        if request.page > max(1, pages):
            raise ValueError("Page outside retrieved results")
        start = (request.page-1)*size
        return ResultPage(
            columns=data.columns, rows=rows[start:start+size], page=request.page, page_size=size,
            matched_rows=len(rows), total_pages=pages, returned_rows=len(data.rows), truncated=data.truncated,
            limit_reason=data.limit_reason, csv_bytes=len(entry.export.content), result_id=key,
            expires_in_seconds=max(0, math.ceil(entry.deadline-self._clock())))
