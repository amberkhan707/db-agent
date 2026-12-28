"""The market-agent complete(system, user) contract and per-attempt accounting."""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from backend.settings import LLMProfile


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
