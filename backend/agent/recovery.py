"""Request-local retry policy for model proposals and read-only historian work."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from backend.llm.client import InferenceStopped
from backend.settings import AgentSettings, Identifier, StrictModel
from backend.tools import ToolError

Stage = Literal["plan", "sql", "ground", "execute", "result", "summary"]


class Recovery(StrictModel):
    """Private decision record. Raw exceptions, SQL and row data stay outside it."""
    stage: Stage
    action: Literal["replan", "repair_sql", "stop", "fallback", "retry"]
    reason: Identifier
    delay_ms: int | None = None


class RetryPolicy:
    def __init__(self, limits: AgentSettings, enabled: bool, history: list[Recovery]):
        self.remaining = limits.max_transient_retries if enabled else 0
        self.delay_ms = limits.retry_backoff_ms
        self.history = history

    async def run[T](self, stage: Stage, work: Callable[[], Awaitable[T]], available: Callable[[], bool]) -> T:
        while True:
            try:
                return await work()
            except (InferenceStopped, ToolError) as exc:
                temporary = (exc.retryable if isinstance(exc, InferenceStopped)
                             else str(exc) in {"timeout", "read_transient"})
                if not temporary:
                    raise
                if not self.remaining or not available():
                    self.history.append(Recovery(stage=stage, action="stop", reason=str(exc)))
                    raise
                self.remaining -= 1
                self.history.append(Recovery(stage=stage, action="retry", reason=str(exc), delay_ms=self.delay_ms))
                await asyncio.sleep(self.delay_ms / 1000)
                self.delay_ms *= 2


def failure_message(reason: str) -> str:
    """Use fixed, actionable messages. Never echo provider or driver exceptions."""
    if reason in {"model_timeout", "provider_error", "provider_transient", "provider_busy"}:
        return "The model could not complete the request. Please try again later."
    if reason in {"read_failed", "read_transient"}:
        return "The historian read failed. Please try again later."
    if reason in {"tool_budget", "session_budget", "model_budget", "input_budget", "repair_limit", "replan_limit"}:
        return "The request reached a processing limit. Try a simpler question or a smaller time range."
    if reason in {"missing_totals", "invalid_totals", "sample_count_mismatch",
                  "sample_value_mismatch", "aggregate_mismatch"}:
        return "The readings could not be reconciled with the historian. No results were published."
    return {
        "timeout": "The historian read timed out. Try a smaller time range.",
        "read_cancelled": "The historian stopped the read. Try a smaller time range.",
        "future_sample": "A reading is dated in the future. Check the source clock and time zone.",
        "unknown_previous_state": "A prior state is missing or unclear. An exact transition count is unavailable.",
        "incomplete_history": "The recorded history is incomplete. Try a shorter time range.",
        "session_idle": "Session locked after inactivity. Resume it explicitly or start a new session.",
        "session_unavailable": "Session unavailable or expired. Start a new session.",
        "mapping_changed": "The selected mapping changed. Please run the original question again.",
        "incomplete_mapping": "The historian mapping is incomplete or inconsistent. No data query was run.",
        "source_unavailable": "I could not verify the required data source. No data query was run.",
        "invalid_reference": "I could not verify the session reference. Please retry the question.",
        "disabled": "A tool needed for this question is disabled.",
        "permission_denied": "This request requires access that is unavailable in this session.",
        "memory_unavailable": "Session memory is unavailable. Please try again later.",
    }.get(reason, "I couldn't verify a reliable result. Try a narrower request.")
