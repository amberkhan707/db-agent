"""Approved tool definitions and per-configuration availability."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable

from backend.database.catalog import Knowledge
from backend.settings import Settings
from backend.tools.historian import _execute_sql, _lookup_values
from backend.tools.memory_contract import MemoryInput, _manage_memory
from backend.tools.resolution import ResolutionPlan, _resolve_asset, _resolve_measurement
from backend.tools.retrieval import SchemaResult, _search_schema
from backend.tools.sql_validation import _Query

Prepared = _Query | ResolutionPlan | SchemaResult | MemoryInput


@dataclass(frozen=True)
class ToolSpec:
    prepare: Callable[[dict, Knowledge, Settings], Prepared] | None


# Names and implementations come exclusively from reviewed host code.
REGISTRY = MappingProxyType({
    "search_schema": ToolSpec(_search_schema),
    "resolve_asset": ToolSpec(_resolve_asset),
    "resolve_measurement": ToolSpec(_resolve_measurement),
    "lookup_values": ToolSpec(_lookup_values),
    "execute_sql": ToolSpec(_execute_sql),
    "manage_memory": ToolSpec(_manage_memory),
})


def active_tools(settings: Settings):
    features = settings.active
    available = {"manage_memory": features.memory, "search_schema": features.retrieval}
    return MappingProxyType({
        name: spec for name, spec in REGISTRY.items()
        if getattr(settings.tools, name).enabled and available.get(name, True)
    })
