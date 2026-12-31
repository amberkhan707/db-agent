"""One budget per question. Preflight never grants a reusable execution capability."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
from time import perf_counter

from psycopg import Error, errors
from psycopg_pool import PoolTimeout

from backend.database.catalog import load_knowledge
from backend.database.connection import DatabaseError
from backend.settings import Identifier, Settings, StrictModel, ToolPolicy, parse_json
from backend.tools.historian import HistorianSource, TableResult, _execute_sql, _read_many
from backend.tools.memory_contract import MemoryErrorCode, MemoryInput, MemoryResult, SessionAccess
from backend.tools.registry import REGISTRY, Prepared, active_tools
from backend.tools.resolution import Resolution, ResolutionPlan, resolve
from backend.tools.retrieval import SchemaResult
from backend.tools.sql_validation import SQLRejected, _Query, compile_select


@dataclass(frozen=True, repr=False)
class CheckedRead:
    """Private result of one gated read with a fixed, host-provided control projection."""
    table: TableResult
    control: TableResult | None
    prior: TableResult | None = None


ToolResult = TableResult | CheckedRead | Resolution | SchemaResult | MemoryResult


class ToolCall(StrictModel):
    name: Identifier
    arguments: dict[str, object]


class ToolError(RuntimeError):
    """Short stable reason code. Raw query, input values and driver detail stay out of logs."""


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
    statements: int = 0


class ToolSession:
    def __init__(self, settings: Settings, historian: HistorianSource, *, permissions: frozenset[str],
                 memory: SessionAccess | None = None):
        self._settings = Settings.model_validate(settings)
        self.registry = active_tools(self._settings)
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
        if call.name not in REGISTRY:
            raise ToolError("unknown_tool")
        policy: ToolPolicy = getattr(self._settings.tools, call.name)
        if self._counts[call.name] >= policy.max_attempts:
            raise ToolError("tool_budget")
        if charge:
            self._counts[call.name] += 1
        spec = self.registry.get(call.name)
        if spec is None:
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

    async def _run_memory(self, plan: MemoryInput) -> MemoryResult:
        try:
            return MemoryResult.model_validate(await self._memory.dispatch(plan))
        except MemoryErrorCode as exc:
            raise ToolError(str(exc)) from None
        except Exception:
            raise ToolError("memory_unavailable") from None

    def can_attempt(self, name: str, count: int = 1) -> bool:
        """Scheduling hint only. The runtime gate rechecks under the lock."""
        policy = getattr(self._settings.tools, name)
        return (self._attempts + count <= self._settings.tools.max_attempts
                and self._counts[name] + count <= policy.max_attempts)

    def _admit(self, raw: str | ToolCall, expected: str | None, traces: list[ToolTrace]) -> Prepared:
        self._check_budget()
        self._attempts += 1
        traces.append(ToolTrace(self._attempts, None, "cancelled", 0))
        call = self._decode(raw)
        if call.name in REGISTRY:
            traces[-1] = replace(traces[-1], tool=call.name)
        plan = self._prepare(call, charge=True)
        self._verify_contract(plan, expected)
        return plan

    def _controls(self, plan: _Query, expected_sql: str) -> _Query:
        # One fixed, private aggregate projection inside execute_sql. Tool arguments
        # cannot supply a second statement, change the scope or request new fields.
        try:
            control = compile_select(expected_sql, self._knowledge, self._settings.tools.execute_sql,
                                     controls=True)
        except ValueError:
            raise ToolError("invalid_contract") from None
        if control.tables != plan.tables or control.parameters != plan.parameters[:-1]:
            raise ToolError("invalid_contract")
        return control

    async def dispatch(self, raw: str | ToolCall, *, expected_sql: str | None = None,
                       reconcile: bool = False, prior_sql: str | None = None) -> ToolResult:
        """Admit each call before opening a shared read-only snapshot."""
        async with self._lock:
            traces: list[ToolTrace] = []
            started = perf_counter()
            outcome = "cancelled"
            try:
                prior = None
                if prior_sql is not None:
                    prior = self._admit(ToolCall(name="execute_sql", arguments={"sql": prior_sql}),
                                        prior_sql, traces)
                plan = self._admit(raw, expected_sql, traces)
                if (reconcile or prior is not None) and (traces[-1].tool != "execute_sql" or expected_sql is None):
                    raise ToolError("invalid_contract")
                if isinstance(plan, MemoryInput):
                    result = await self._run_memory(plan)
                    traces[-1] = replace(traces[-1], row_count=len(result.turns), result_status=plan.action)
                elif isinstance(plan, SchemaResult):
                    result = plan
                    traces[-1] = replace(traces[-1], tables=tuple(hit.table for hit in result.tables),
                                         columns=tuple(f"{hit.table}.{c}" for hit in result.tables for c in hit.columns),
                                         result_status=result.status)
                else:
                    queries = plan.queries if isinstance(plan, ResolutionPlan) else (plan,)
                    if reconcile:
                        queries += (self._controls(plan, expected_sql),)
                    traces[-1] = replace(traces[-1], tables=tuple(dict.fromkeys(t for q in queries for t in q.tables)),
                                         columns=tuple(sorted({c for q in queries for c in q.columns})))
                    if prior is not None:
                        traces[0] = replace(traces[0], tables=prior.tables, columns=prior.columns)
                        queries = (prior, *queries)
                    batches = await _read_many(queries, self._source, self._settings)
                    previous = None
                    if prior is not None:
                        previous, batches = batches[0], batches[1:]
                        traces[0] = replace(traces[0], row_count=len(previous.rows),
                                            truncated=previous.truncated, statements=1)
                        if previous.truncated or not batches:
                            raise ToolError("incomplete_history")
                    if isinstance(plan, ResolutionPlan):
                        result = resolve(plan, batches, self._knowledge)
                        status, count = result.status, len(result.candidates)
                    else:
                        result = batches[0]
                        status, count = None, len(result.rows)
                    traces[-1] = replace(traces[-1], row_count=count, result_status=status,
                                         truncated=result.truncated, statements=len(batches))
                    if reconcile or prior is not None:
                        result = CheckedRead(result, batches[1] if len(batches) > 1 else None, previous)
                outcome = "ok"
                return result
            except ToolError as exc:
                outcome = str(exc)
                raise
            except (TimeoutError, PoolTimeout, errors.LockNotAvailable):
                outcome = "timeout"
                raise ToolError(outcome) from None
            except errors.QueryCanceled:
                # The server may have cancelled the statement explicitly. Don't replay it.
                outcome = "read_cancelled"
                raise ToolError(outcome) from None
            except (errors.InsufficientPrivilege, errors.InvalidAuthorizationSpecification, errors.InvalidPassword):
                outcome = "permission_denied"
                raise ToolError(outcome) from None
            except (ConnectionError, errors.ConnectionFailure, errors.ConnectionDoesNotExist,
                    errors.SerializationFailure, errors.DeadlockDetected, errors.CannotConnectNow):
                outcome = "read_transient"
                raise ToolError(outcome) from None
            except (DatabaseError, Error, OSError, ValueError, OverflowError):
                outcome = "read_failed"
                raise ToolError(outcome) from None
            finally:
                # A pair succeeds or fails together. Count elapsed time once per batch.
                elapsed = round((perf_counter() - started) * 1000, 3)
                for t in traces:
                    self._trace.append(replace(t, outcome=outcome, elapsed_ms=elapsed if t is traces[-1] else 0))
