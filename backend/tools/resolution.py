"""Ground a mention in approved master data. No inferred asset or measurement IDs."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Literal

from pydantic import Field, TypeAdapter, field_validator

from backend.database.catalog import Knowledge
from backend.settings import Settings, StrictModel, Text
from backend.tools.historian import TableResult
from backend.tools.sql_validation import _Query, compile_select


class AssetInput(StrictModel):
    query: Text = Field(max_length=128)

    @field_validator("*")
    @classmethod
    def no_control_characters(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Unexpected control character")
        return value


class MeasurementInput(AssetInput):
    asset_id: Text = Field(max_length=64)


class Asset(StrictModel):
    asset_id: Text
    asset_name: str | None
    asset_alias: str | None
    asset_type_seq: int | None
    matched_by: Literal["id", "name", "alias", "family"]


class StateLabel(StrictModel):
    value: float
    label: Text


class Measurement(StrictModel):
    asset_id: Text
    asset_type_seq: int
    measurement_id: int
    measurement_name: Text
    measurement_type: str | None
    uom: str | None
    states: tuple[StateLabel, ...]
    matched_by: Literal["name", "display", "tag", "alias", "partial"]
    interval_seconds: int | None = None
    stale_timeout: int | None = None


class Resolution(StrictModel):
    status: Literal["resolved", "ambiguous", "not_found", "incomplete", "clarification_required"]
    reason: str
    candidates: tuple[Asset | Measurement, ...] = ()
    truncated: bool = False

    @property
    def selected(self) -> Asset | Measurement | None:
        if self.status == "resolved" and len(self.candidates) == 1 and not self.truncated:
            return self.candidates[0]
        return None


@dataclass(frozen=True)
class ResolutionPlan:
    request: AssetInput | MeasurementInput
    queries: tuple[_Query, ...]
    max_candidates: int


# Tuple order follows the projections below. Validate rows before normalization.
_ASSET_ROWS = TypeAdapter(tuple[tuple[str, str | None, str | None, int | None], ...])
_TAG_ROWS = TypeAdapter(tuple[tuple[str, int | None, int | None, int | None, str | None,
                                   str | None, str | None, str | None, str | None,
                                   float | None, str | None, int | None, int | None, int | None], ...])
_UNIT_ROWS = TypeAdapter(tuple[tuple[str | None, str | None], ...])


def _resolve_asset(args: dict, knowledge: Knowledge, settings: Settings) -> ResolutionPlan:
    request = AssetInput.model_validate(args)
    rule, sql = settings.tools.resolve_asset, settings.tools.execute_sql
    query = compile_select("""
        SELECT asset_id, asset_name, asset_alias, asset_type_seq
        FROM lntds_assets ORDER BY asset_id
    """, knowledge, sql, cap=min(rule.max_rows, sql.max_rows))
    return ResolutionPlan(request, (query,), rule.max_candidates)


def _resolve_measurement(args: dict, knowledge: Knowledge, settings: Settings) -> ResolutionPlan:
    request = MeasurementInput.model_validate(args)
    rule, sql = settings.tools.resolve_measurement, settings.tools.execute_sql

    def scoped(template: str) -> _Query:
        # Templates have exactly one filter and the compiler's sentinel LIMIT.
        q = compile_select(template, knowledge, sql, cap=min(rule.max_rows, sql.max_rows))
        if len(q.parameters) != 2 or q.parameters[0] != "asset_placeholder":
            raise ValueError("Invalid resolver template")
        return replace(q, parameters=(request.asset_id, q.parameters[1]))

    tags = scoped("""
        SELECT a.asset_id, a.asset_type_seq, m.asset_type_seq AS tag_type, m.id,
               m.measurement_name, m.display_measurement_name, m.asset_tag_name,
               m.measurement_type, m.uom, e.value, e.interprete_map, m.historize_time_interval_seconds,
               m.discrete_time_interval_seconds, m.stale_data_timeout
        FROM lntds_assets a
        LEFT JOIN lntds_asset_meas_map b ON b.asset_id=a.asset_id
        LEFT JOIN lntds_asset_types_measurements m ON m.id=b.measurement_id
        LEFT JOIN lntds_asset_measurement_extended e ON e.meas_id=m.id
        WHERE a.asset_id='asset_placeholder' ORDER BY m.id
    """)
    units = scoped("""
        SELECT measurement_name, uom FROM lntds_asset_meas_uom_map
        WHERE asset_id='asset_placeholder' ORDER BY measurement_name
    """)
    return ResolutionPlan(request, (tags, units), rule.max_candidates)


def _asset_key(text: str) -> tuple[str, str]:
    token = text.casefold().strip()
    match = re.fullmatch(r"(inv|inverter|invertor|statcom)(?:[ _-]?([0-9]+))?", token)
    if not match:
        return token, ""
    family = "statcom" if match[1] == "statcom" else "inverter"
    return family, str(int(match[2])) if match[2] else ""


def _assets(query: str, rows: tuple) -> list[Asset]:
    key = _asset_key(query)
    matches = []
    for asset_id, name, alias, type_id in _ASSET_ROWS.validate_python(rows, strict=True):
        via = None
        for field, value in (("id", asset_id), ("name", name), ("alias", alias)):
            if not value:
                continue
            candidate = _asset_key(value)
            if key == candidate:
                via = field
                break
            if not key[1] and key[0] in {"inverter", "statcom"} and key[0] == candidate[0]:
                via = "family"
        if via:
            matches.append(Asset(asset_id=asset_id, asset_name=name, asset_alias=alias,
                                 asset_type_seq=type_id, matched_by=via))
    return matches


def _label(text: str) -> str:
    return re.sub(r"[\s_-]+", " ", text.strip().casefold()).replace("set point", "setpoint")


def _measurements(request: MeasurementInput, rows: tuple, units: tuple,
                  knowledge: Knowledge) -> tuple[list[Measurement], str | None]:
    rows = _TAG_ROWS.validate_python(rows, strict=True)
    units = _UNIT_ROWS.validate_python(units, strict=True)
    label = _label(request.query)
    aliases = {_label(a): _label(name) for name, term in knowledge.dictionary.terms.items()
               if name in {"active_power", "reactive_power"} for a in term.aliases}
    canonical = aliases.get(label, label)
    tags: dict[int, Measurement] = {}
    labels: dict[int, dict[float, str]] = {}
    issues: dict[int, str] = {}
    invalid_map = False
    for asset, kind, tag_type, key, name, display, tag, signal, unit, code, meaning, interval, discrete, timeout in rows:
        if asset != request.asset_id or kind is None or kind != tag_type or key is None or not name:
            invalid_map = True
            continue
        fields = {"name": name, "display": display, "tag": tag}
        via = next((k for k, v in fields.items() if v and _label(v) == label), None)
        if not via and any(v and aliases.get(_label(v), _label(v)) == canonical for v in (name, display)):
            via = "alias"
        if not via and label in ("power", "setpoint") and label in _label(name).split():
            via = "partial"
        if not via:
            continue
        if signal and signal.casefold() == "discrete":
            interval = discrete
        if key not in tags:
            # A generic display label cannot override a more specific tag or master name.
            if canonical in {"active power", "reactive power"}:
                other = "reactive power" if canonical == "active power" else "active power"
                descriptions = [_label(v) for v in fields.values() if v]
                if any("setpoint" in v.split() or f" {other} " in f" {v} " for v in descriptions):
                    issues[key] = "conflicting_signal_name"
            # Preserve case in engineering units. Conflicting overrides have no automatic precedence.
            values = {u.strip() for n, u in units if n and _label(n) == _label(name) and u and u.strip()}
            if unit and unit.strip():
                values.add(unit.strip())
            if len(values) != 1:
                issues[key] = "unit_conflict" if values else "missing_unit"
            if not signal or signal.casefold() not in {"analog", "discrete"}:
                issues[key] = "unknown_signal_type"
            tags[key] = Measurement(asset_id=asset, asset_type_seq=kind, measurement_id=key,
                                    measurement_name=name, measurement_type=signal,
                                    uom=next(iter(values)) if len(values) == 1 else None, states=(), matched_by=via,
                                    interval_seconds=interval, stale_timeout=timeout)
            labels[key] = {}
        elif (interval, timeout) != (tags[key].interval_seconds, tags[key].stale_timeout):
            issues[key] = "conflicting_timing"
        if code is not None or meaning is not None:
            if code is None or not meaning or not meaning.strip():
                issues[key] = "incomplete_state_map"
            elif labels[key].setdefault(code, meaning.strip()) != meaning.strip():
                issues[key] = "conflicting_state_map"
    candidates = []
    for key, tag in tags.items():
        states = tuple(StateLabel(value=v, label=s) for v, s in sorted(labels[key].items()))
        if tag.measurement_type and tag.measurement_type.casefold() == "discrete" and not states:
            issues[key] = "missing_state_map"
        candidates.append(Measurement.model_validate({**tag.model_dump(), "states": states}))
    if not rows:
        return [], "unknown_asset"
    if invalid_map:
        return candidates, "invalid_asset_mapping"
    if label in {"status", "state", "communication status", "on", "off", "setpoint"}:
        return candidates, "specify_signal"
    return candidates, next(iter(issues.values()), None)


def resolve(plan: ResolutionPlan, results: tuple[TableResult, ...], knowledge: Knowledge) -> Resolution:
    if any(result.truncated for result in results):
        return Resolution(status="incomplete", reason="scan_limit", truncated=True)
    issue = None
    if isinstance(plan.request, MeasurementInput):
        choices, issue = _measurements(plan.request, results[0].rows, results[1].rows, knowledge)
    else:
        choices = _assets(plan.request.query, results[0].rows)
    candidates = tuple(choices[:plan.max_candidates])
    truncated = len(choices) > len(candidates)
    if issue == "specify_signal":
        return Resolution(status="clarification_required", reason=issue, candidates=candidates, truncated=truncated)
    if issue and issue != "unknown_asset":
        return Resolution(status="incomplete", reason=issue, candidates=candidates, truncated=truncated)
    if not choices:
        return Resolution(status="not_found", reason=issue or "no_match")
    if len(choices) > 1:
        return Resolution(status="ambiguous", reason="multiple_matches", candidates=candidates, truncated=truncated)
    if candidates[0].asset_type_seq is None:
        return Resolution(status="incomplete", reason="missing_asset_type", candidates=candidates)
    if candidates[0].matched_by == "partial":
        return Resolution(status="clarification_required", reason="specify_signal", candidates=candidates)
    return Resolution(status="resolved", reason="unique_match", candidates=candidates)
