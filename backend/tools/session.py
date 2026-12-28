"""One budget per question. Preflight never grants a reusable execution capability."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from time import perf_counter
from types import MappingProxyType
from typing import Callable

from psycopg import Error, errors

from backend.database.catalog import Knowledge, load_knowledge
from backend.database.connection import DatabaseError
from backend.settings import Identifier, Settings, StrictModel, ToolPolicy, parse_json
from backend.tools.historian import HistorianSource, TableResult, _execute_sql, _lookup_values, _read_many
from backend.tools.memory import MemoryAccess, MemoryErrorCode, MemoryInput, MemoryResult, _manage_memory
from backend.tools.resolution import Resolution, ResolutionPlan, _resolve_asset, _resolve_measurement, resolve
from backend.tools.retrieval import SchemaResult, _search_schema
from backend.tools.sql_validation import SQLRejected, _Query

Prepared = _Query | ResolutionPlan | SchemaResult | MemoryInput
ToolResult = TableResult | Resolution | SchemaResult | MemoryResult


class ToolCall(StrictModel):
    name: Identifier
    arguments: dict[str, object]


class ToolError(RuntimeError):
    """Short stable reason code. Raw query, input values and driver detail stay out of logs."""


@dataclass(frozen=True)
class ToolSpec:
    prepare: Callable[[dict, Knowledge, Settings], Prepared] | None


# No model-controlled imports or callables. Unimplemented entries fail closed even if enabled.
REGISTRY = MappingProxyType({
    "search_schema": ToolSpec(_search_schema),
    "resolve_asset": ToolSpec(_resolve_asset),
    "resolve_measurement": ToolSpec(_resolve_measurement),
    "lookup_values": ToolSpec(_lookup_values),
    "execute_sql": ToolSpec(_execute_sql),
    "manage_memory": ToolSpec(_manage_memory),
})


@dataclass(frozen=True)
class ToolTrace:
    attempt: int
    tool: str | None
    outcome: str
    elapsed_ms: float
    tables: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    row_count: int | None = None
    truncated: bool | None = None
    result_status: str | None = None


class ToolSession:
    def __init__(self, settings: Settings, historian: HistorianSource, *, permissions: frozenset[str],
                 memory: MemoryAccess | None = None):
        self._settings = Settings.model_validate(settings)
        self._knowledge = load_knowledge(self._settings.databases.historian)
        self._source = historian
        self._memory = memory
        if type(permissions) is not frozenset or not permissions <= {"catalog_read", "historian_read", "memory_only"}:
            raise ValueError("Invalid tool permissions")
        self._permissions = permissions
        self._counts = Counter()
        self._attempts = 0
        self._lock = asyncio.Lock()
        self._trace: list[ToolTrace] = []

    @property
    def evidence(self) -> tuple[ToolTrace, ...]:
        return tuple(self._trace)

    @staticmethod
    def _decode(raw: str | ToolCall) -> ToolCall:
        try:
            if isinstance(raw, str):
                if len(raw) > 65536:
                    raise ToolError("invalid_request")
                raw = parse_json(raw)
            return ToolCall.model_validate(raw)
        except (ValueError, RecursionError):
            raise ToolError("invalid_request") from None

    def _prepare(self, call: ToolCall, *, charge: bool) -> Prepared:
        spec = REGISTRY.get(call.name)
        if spec is None:
            raise ToolError("unknown_tool")
        policy: ToolPolicy = getattr(self._settings.tools, call.name)
        if self._counts[call.name] >= policy.max_attempts:
            raise ToolError("tool_budget")
        if charge:
            self._counts[call.name] += 1
        if not policy.enabled:
            raise ToolError("disabled")
        if policy.permission not in self._permissions:
            raise ToolError("permission_denied")
        if spec.prepare is None or (call.name == "manage_memory" and self._memory is None):
            raise ToolError("unavailable")
        try:
            return spec.prepare(call.arguments, self._knowledge, self._settings)
        except SQLRejected as exc:
            raise ToolError(str(exc)) from None
        except (ValueError, RecursionError):
            raise ToolError("invalid_arguments") from None

    def _check_budget(self):
        if self._attempts >= self._settings.tools.max_attempts:
            raise ToolError("session_budget")

    def _verify_contract(self, plan: Prepared, expected_sql: str | None) -> None:
        """Trusted caller constraint, never accepted from tool arguments or model output."""
        if expected_sql is None:
            return
        try:
            expected = _execute_sql({"sql": expected_sql}, self._knowledge, self._settings)
        except ValueError:
            raise ToolError("invalid_contract") from None
        if (not isinstance(plan, _Query) or plan != expected
                or tuple(map(type, plan.parameters)) != tuple(map(type, expected.parameters))):
            raise ToolError("plan_mismatch")

    def preflight(self, raw: str | ToolCall, *, expected_sql: str | None = None) -> None:
        self._check_budget()
        self._verify_contract(self._prepare(self._decode(raw), charge=False), expected_sql)

    async def dispatch(self, raw: str | ToolCall, *, expected_sql: str | None = None) -> ToolResult:
        async with self._lock:
            self._check_budget()
            self._attempts += 1
            start = perf_counter()
            name = result = count = status = None
            tables = columns = ()
            outcome = "cancelled"
            try:
                call = self._decode(raw)
                name = call.name if call.name in REGISTRY else None
                plan = self._prepare(call, charge=True)
                self._verify_contract(plan, expected_sql)
                try:
                    if isinstance(plan, MemoryInput):
                        try:
                            result = MemoryResult.model_validate(await self._memory.dispatch(plan))
                        except MemoryErrorCode as exc:
                            raise ToolError(str(exc)) from None
                        except Exception:
                            raise ToolError("memory_unavailable") from None
                        count, status = len(result.turns), plan.action
                    elif isinstance(plan, SchemaResult):
                        result = plan
                        tables = tuple(hit.table for hit in result.tables)
                        columns = tuple(f"{hit.table}.{c}" for hit in result.tables for c in hit.columns)
                        count, status = len(tables), result.status
                    else:
                        queries = plan.queries if isinstance(plan, ResolutionPlan) else (plan,)
                        tables = tuple(dict.fromkeys(t for q in queries for t in q.tables))
                        columns = tuple(sorted({c for q in queries for c in q.columns}))
                        batches = await _read_many(queries, self._source, self._settings)
                        if isinstance(plan, ResolutionPlan):
                            result = resolve(plan, batches, self._knowledge)
                            count, status = len(result.candidates), result.status
                        else:
                            result = batches[0]
                            count = len(result.rows)
                except (TimeoutError, errors.QueryCanceled, errors.LockNotAvailable):
                    raise ToolError("timeout") from None
                except (DatabaseError, Error, OSError, ValueError, OverflowError):
                    raise ToolError("read_failed") from None
                outcome = "ok"
                return result
            except ToolError as exc:
                outcome = str(exc)
                raise
            finally:
                self._trace.append(ToolTrace(
                    self._attempts, name, outcome, round((perf_counter()-start)*1000, 3),
                    tables, columns, count, getattr(result, "truncated", None), status,
                ))
