"""The market-agent complete(system, user) contract and per-attempt accounting."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from backend.settings import LLMProfile, Providers, Purpose, StrictModel, parse_json


class InvalidUsage(ValueError):
    """Token counts were provided but do not meet the accounting contract."""


@dataclass(frozen=True)
class LLMReply:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Empty or invalid model text")
        for count in (self.input_tokens, self.output_tokens):
            if count is not None and (type(count) is not int or count < 0):
                raise InvalidUsage("Invalid provider token count")
        if self.finish_reason is not None and not isinstance(self.finish_reason, str):
            raise ValueError("Invalid finish reason")


class LLMClient(Protocol):
    model_name: str

    def complete(self, system: str, user: str) -> LLMReply: ...


@dataclass(frozen=True)
class CallMetrics:
    model: str
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    projected_usd: Decimal | None
    finish_reason: str | None


def measured_call(client: LLMClient, profile: LLMProfile, system: str, user: str) -> tuple[LLMReply, CallMetrics]:
    """Measure one call. Missing usage stays unknown. Rates are simulated, not billing."""
    profile = LLMProfile.model_validate(profile)
    if client.model_name != f"{profile.provider}:{profile.model}":
        raise ValueError("Client does not match the configured model")
    started = time.perf_counter()
    raw = client.complete(system, user)
    elapsed = round((time.perf_counter() - started) * 1000, 3)
    reply = LLMReply(raw.text, raw.input_tokens, raw.output_tokens, raw.finish_reason)
    cost = None
    if reply.input_tokens is not None and reply.output_tokens is not None:
        cost = (reply.input_tokens * Decimal(str(profile.input_usd_per_million))
                + reply.output_tokens * Decimal(str(profile.output_usd_per_million))) / 1_000_000
    return reply, CallMetrics(client.model_name, elapsed, reply.input_tokens,
                              reply.output_tokens, cost, reply.finish_reason)


@dataclass(frozen=True)
class Attempt:
    purpose: str
    metrics: CallMetrics | None
    outcome: str
    elapsed_ms: float


class InferenceStopped(Exception):
    """A provider or budget failure that ends this generation attempt."""

    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.retryable = retryable


def _provider_failure(exc: Exception) -> InferenceStopped:
    """Retry only known temporary failures. Never copy provider text or response data."""
    code = getattr(exc, "status_code", None)
    if isinstance(exc, ConnectionError) or type(exc).__name__ in {"APIConnectionError", "APITimeoutError"}:
        return InferenceStopped("provider_transient", retryable=True)
    if type(code) is int and code in (408, 429, 500, 502, 503, 504):
        # If the provider specifies a delay, don't undercut it with our short backoff.
        raw_headers = getattr(getattr(exc, "response", None), "headers", None)
        headers = {str(key).lower() for key in raw_headers or ()}
        blocked = ("retry-after" in headers or "retry-after-ms" in headers
                   or getattr(exc, "code", None) == "insufficient_quota")
        return InferenceStopped("provider_busy", retryable=not blocked)
    return InferenceStopped("provider_error")


class ModelSession:
    """One question shares a model budget across routing, recall, planning, SQL and summary."""

    def __init__(self, clients: dict[str, LLMClient], profiles: Providers, max_calls: int):
        self.clients = clients
        self.profiles = profiles
        self.max_calls = max_calls
        self.calls: list[Attempt] = []

    @property
    def exhausted(self) -> bool:
        return len(self.calls) >= self.max_calls

    async def request[T: StrictModel](self, purpose: Purpose, instruction: str, payload: dict, shape: type[T]) -> T:
        profile = self.profiles.select(purpose)
        if self.exhausted:
            raise InferenceStopped("model_budget")
        content = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        # Conservative UTF-8 input bound. Usage accounting uses reported provider tokens.
        if len((instruction + content).encode()) + 64 > profile.max_input_tokens:
            raise InferenceStopped("input_budget")
        started, metrics, status = time.perf_counter(), None, "provider_error"
        try:
            try:
                deadline = asyncio.timeout(profile.timeout_seconds + 1)
                async with deadline:
                    reply, metrics = await asyncio.to_thread(measured_call, self.clients[purpose],
                                                             profile, instruction, content)
            except TimeoutError:
                status = "model_timeout"
                # The outer timeout can leave the synchronous worker running.
                raise InferenceStopped(status, retryable=not deadline.expired()) from None
            except Exception as exc:
                failure = _provider_failure(exc)
                status = str(failure)
                raise failure from None
            status = "invalid_json"
            if reply.finish_reason not in (None, "stop") or len(reply.text) > 65536:
                status = "incomplete_reply"
                raise ValueError(status)
            output = shape.model_validate(parse_json(reply.text))
            status = "parsed"
            return output
        finally:
            elapsed = round((time.perf_counter() - started) * 1000, 3)
            self.calls.append(Attempt(purpose, metrics, status, elapsed))
