"""Strict, non-secret project settings. Only the selected project's .env is read."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

ROOT = Path(__file__).resolve().parents[1]
DatabaseRole = Literal["historian", "memory"]
Purpose = Literal["planner", "sql_generator", "summarizer", "route", "recall"]
Positive = Annotated[int, Field(gt=0)]
Identifier = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]{0,62}$")]
Text = Annotated[str, Field(min_length=1, pattern=r"^\S(.*\S)?$")]


class ConfigurationError(ValueError):
    """Safe to display without including supplied values."""


class StrictModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, revalidate_instances="always",
        allow_inf_nan=False, hide_input_in_errors=True,
    )


class Endpoint(StrictModel):
    engine: Literal["postgresql"]
    server_major: Annotated[int, Field(ge=17, le=17)]
    host: Annotated[str, Field(pattern=r"^[^\s,=\x00]+$")]
    port: Annotated[int, Field(ge=1, le=65535)]
    database: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,63}$")]
    schema_name: Identifier
    timezone: Text
    sslmode: Literal["disable", "prefer", "require", "verify-ca", "verify-full"]
    connect_timeout_seconds: Annotated[int, Field(ge=2, le=120)]
    statement_timeout_ms: Annotated[int, Field(gt=0, le=2147483647)]
    pool_min: Positive
    pool_max: Positive

    @model_validator(mode="after")
    def validate_endpoint(self) -> Self:
        if self.pool_min > self.pool_max:
            raise ValueError("pool_min exceeds pool_max")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("invalid timezone") from exc
        return self


class Historian(Endpoint):
    access: Literal["read_only"]
    # Only the reviewed projection may enter agent context.
    allowed_columns: dict[Identifier, Annotated[list[Identifier], Field(min_length=1)]]

    @model_validator(mode="after")
    def unique_columns(self) -> Self:
        if any(len(names) != len(set(names)) for names in self.allowed_columns.values()):
            raise ValueError("duplicate allowed column")
        return self


class Memory(Endpoint):
    access: Literal["read_write"]


class Databases(StrictModel):
    historian: Historian
    memory: Memory | None = None

    @model_validator(mode="after")
    def distinct_servers(self) -> Self:
        def endpoint(db: Endpoint) -> tuple[str, int]:
            host = db.host.casefold().rstrip(".")
            if host in {"127.0.0.1", "localhost", "::1"}:
                host = "localhost"
            return host, db.port

        if self.memory and endpoint(self.historian) == endpoint(self.memory):
            raise ValueError("historian and memory require different servers")
        return self


class LLMProfile(StrictModel):
    description: Text
    provider: Literal["openai", "local"]
    model: Text
    base_url: Text
    temperature: Annotated[float, Field(ge=0, le=2)]
    context_window: Positive
    max_input_tokens: Positive
    max_output_tokens: Positive
    timeout_seconds: Positive
    input_usd_per_million: Annotated[float, Field(ge=0)]
    output_usd_per_million: Annotated[float, Field(ge=0)]

    @model_validator(mode="after")
    def validate_profile(self) -> Self:
        try:
            url = urlsplit(self.base_url)
            port = url.port
        except ValueError:
            raise ValueError("invalid provider URL") from None
        if self.provider == "local":
            if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"}
                    or not port or url.path.rstrip("/") != "/v1"):
                raise ValueError("Local model requires an explicit loopback HTTP port and /v1")
        elif url.scheme != "https":
            raise ValueError("Expected HTTPS base URL")
        if (not url.hostname or url.username is not None
                or url.query or url.fragment or port == 0
                or any(c.isspace() for c in self.base_url)):
            raise ValueError("expected HTTPS base URL without credentials or query")
        if self.max_input_tokens + self.max_output_tokens > self.context_window:
            raise ValueError("token budgets exceed context window")
        return self


class ModelChoice(StrictModel):
    mode: Literal["local", "ifm", "rules"]
    local: LLMProfile | None = None

    @model_validator(mode="after")
    def validate_local(self) -> Self:
        if self.mode == "local" and self.local is None:
            raise ValueError("Missing local model profile")
        if self.local and self.local.provider != "local":
            raise ValueError("Expected a local model profile")
        return self


class Providers(StrictModel):
    planner: LLMProfile
    sql_generator: LLMProfile | None = None
    summarizer: LLMProfile | None = None
    route: ModelChoice = ModelChoice(mode="rules")
    recall: ModelChoice = ModelChoice(mode="rules")

    @model_validator(mode="after")
    def validate_roles(self) -> Self:
        if any(p and p.provider != "openai" for p in (self.planner, self.sql_generator, self.summarizer)):
            raise ValueError("Only route and recall support local inference")
        return self

    def select(self, purpose: Purpose) -> LLMProfile:
        profiles = Providers.model_validate(self)
        if purpose not in Providers.model_fields:
            raise ConfigurationError("Unknown model purpose")
        profile = getattr(profiles, purpose)
        if isinstance(profile, ModelChoice):
            if profile.mode == "rules":
                raise ConfigurationError(f"{purpose} model is disabled")
            profile = profiles.planner if profile.mode == "ifm" else profile.local
        if profile is None:
            raise ConfigurationError(f"Missing model profile for {purpose}")
        return profile


class ToolPolicy(StrictModel):
    enabled: bool
    max_attempts: Positive


class CatalogRule(ToolPolicy):
    permission: Literal["catalog_read"]
    top_k: Annotated[int, Field(ge=1, le=8)]


class HistorianRule(ToolPolicy):
    permission: Literal["historian_read"]


class ResolutionRule(HistorianRule):
    max_rows: Annotated[int, Field(ge=1, le=10000)]
    max_candidates: Annotated[int, Field(ge=2, le=20)]


class SQLRule(HistorianRule):
    max_chars: Annotated[int, Field(ge=256, le=16384)]
    max_tables: Annotated[int, Field(ge=1, le=8)]
    max_rows: Annotated[int, Field(ge=1, le=100000)]
    max_read_bytes: Annotated[int, Field(gt=0, le=8_000_000)]


class LookupRule(HistorianRule):
    max_values: Annotated[int, Field(ge=1, le=100)]


class MemoryRule(ToolPolicy):
    permission: Literal["memory_only"]


class ToolSettings(StrictModel):
    max_attempts: Positive
    search_schema: CatalogRule
    resolve_asset: ResolutionRule
    resolve_measurement: ResolutionRule
    lookup_values: LookupRule
    execute_sql: SQLRule
    manage_memory: MemoryRule

    @model_validator(mode="after")
    def verify_limits(self) -> Self:
        for name in type(self).model_fields:
            rule = getattr(self, name)
            if isinstance(rule, ToolPolicy) and rule.max_attempts > self.max_attempts:
                raise ValueError("tool limit exceeds total attempts")
        if self.lookup_values.max_values > self.execute_sql.max_rows:
            raise ValueError("lookup limit exceeds SQL row cap")
        return self


class AgentSettings(StrictModel):
    language: Literal["en"]
    max_llm_calls: Positive
    max_sql_repairs: Annotated[int, Field(ge=0)]
    max_replans: Annotated[int, Field(ge=0)]
    max_transient_retries: Annotated[int, Field(ge=0, le=3)] = 2
    retry_backoff_ms: Annotated[int, Field(ge=1, le=1000)] = 200
    csv_max_bytes: Annotated[int, Field(gt=0, le=2_000_000)]
    page_size: Annotated[int, Field(ge=1, le=10)]
    result_ttl_minutes: Annotated[int, Field(ge=1, le=30)]
    result_cache_entries: Annotated[int, Field(ge=1, le=128)]
    history_retention_days: Annotated[int, Field(ge=1, le=7)]
    session_idle_minutes: Annotated[int, Field(ge=1, le=15)]
    historian_retention_months: Positive


class Features(StrictModel):
    """Startup switches. Validation, verification and execution budgets are mandatory."""
    memory: bool
    followups: bool
    retrieval: bool
    sql_generator: bool
    recovery: bool
    summarizer: bool
    result_cache: bool
    csv_export: bool
    usage_logging: bool


class Settings(StrictModel):
    databases: Databases
    llm: Providers
    tools: ToolSettings
    agent: AgentSettings
    features: Features

    @property
    def active(self) -> Features:
        """A disabled dependency always turns its dependent features off."""
        f = self.features
        memory = f.memory and self.tools.manage_memory.enabled
        return f.model_copy(update={
            "memory": memory,
            "followups": memory and f.followups,
            "retrieval": f.retrieval and self.tools.search_schema.enabled,
            "csv_export": f.result_cache and f.csv_export,
        })

    def check_runtime(self) -> None:
        features = self.active
        if not self.tools.execute_sql.enabled:
            raise ConfigurationError("The historian agent requires execute_sql")
        if features.memory and self.databases.memory is None:
            raise ConfigurationError("Memory requires database_config.json.memory")
        if features.sql_generator and self.llm.sql_generator is None:
            raise ConfigurationError("SQL generation requires llm_provider.json.sql_generator")
        if features.summarizer and self.llm.summarizer is None:
            raise ConfigurationError("Summaries require llm_provider.json.summarizer")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError("duplicate JSON key")
        result[key] = value
    return result


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ConfigurationError("non-finite JSON number")
    return number


def parse_json(text: str) -> object:
    return json.loads(text, object_pairs_hook=_unique_object,
                      parse_constant=_finite_number, parse_float=_finite_number)


def read_json(path: Path) -> dict:
    try:
        return parse_json(path.read_text(encoding="utf-8"))
    except ConfigurationError as exc:
        raise ConfigurationError(f"{path.name} contains a {exc}") from None
    except (OSError, ValueError, RecursionError):
        raise ConfigurationError(f"Missing, unreadable or malformed JSON in {path.name}") from None


def load_settings(directory: Path = ROOT / "config") -> Settings:
    files = {"databases": "database_config.json", "llm": "llm_provider.json",
             "tools": "tools_config.json", "agent": "agent_config.json", "features": "features.json"}
    try:
        settings = Settings.model_validate({k: read_json(directory / v) for k, v in files.items()})
        settings.check_runtime()
        return settings
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        group, *fields = error["loc"]
        location = ".".join([files[group], *map(str, fields)])
        raise ConfigurationError(f"Invalid configuration at {location} ({error['msg']})") from None


class Secrets(StrictModel):
    HISTORIAN_DB_USER: SecretStr | None = None
    HISTORIAN_DB_PASSWORD: SecretStr | None = None
    MEMORY_DB_USER: SecretStr | None = None
    MEMORY_DB_PASSWORD: SecretStr | None = None
    LLM_API_KEY: SecretStr | None = None
    PLANNER_API_KEY: SecretStr | None = None
    SQL_GENERATOR_API_KEY: SecretStr | None = None
    SUMMARIZER_API_KEY: SecretStr | None = None

    def require(self, name: str) -> SecretStr:
        secret = getattr(Secrets.model_validate(self), name, None)
        if not isinstance(secret, SecretStr) or not secret.get_secret_value().strip():
            raise ConfigurationError(f"Missing {name}")
        return secret

    def api_key(self, purpose: Purpose) -> SecretStr:
        if purpose not in Providers.model_fields or purpose in {"recall", "route"}:
            raise ConfigurationError("Unknown model purpose")
        override = f"{purpose.upper()}_API_KEY"
        return self.require(override if getattr(self, override) else "LLM_API_KEY")


def load_secrets(path: Path = ROOT / ".env") -> Secrets:
    values = dotenv_values(path, interpolate=False) if path.is_file() else {}
    return Secrets.model_validate({
        name: os.environ.get(name, values.get(name)) or None for name in Secrets.model_fields
    })
