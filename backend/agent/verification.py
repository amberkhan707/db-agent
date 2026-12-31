"""Check historian evidence before reducing it or publishing any rows."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import Field

from backend.agent.plan import Plan
from backend.agent.queries import Grounding, Read, UnreliableResult, finish
from backend.agent.reconciliation import check_measurements, needs_totals
from backend.agent.uncertainty import evidence_notes
from backend.database.catalog import Column, Rules, Schema
from backend.settings import Identifier, StrictModel
from backend.tools.historian import Cell, TableResult
from backend.tools.resolution import Asset, Measurement


class Verification(StrictModel):
    outcome: Literal["grounded", "structure_only", "rejected"]
    reason: Identifier
    elapsed_ms: float = Field(ge=0)
    reconciled: bool = False


@dataclass
class Review:
    """Request-local evidence. Neither model output nor public response can supply this."""
    question: str
    now: datetime
    rules: Rules
    fixture: bool
    control: TableResult | None
    notes: list[str]
    reconciled: bool = False


def _matches(value: Cell, field: Column) -> bool:
    if value is None:
        return field.nullable
    if field.type in {"integer", "bigint"}:
        return type(value) is int
    if field.type == "double precision":
        return type(value) in (int, float)
    if field.type == "boolean":
        return type(value) is bool
    return type(value) is str


def _aggregate(table: TableResult, operation: str) -> None:
    if table.truncated or len(table.rows) != 1 or len(table.columns) != 1:
        raise UnreliableResult("aggregate_cardinality")
    value = table.rows[0][0]
    if operation == "count":
        if type(value) is not int or value < 0:
            raise UnreliableResult("invalid_count")
    elif value is not None and type(value) not in (int, float):
        raise UnreliableResult("invalid_aggregate")


def _check_read(g: Grounding, read: Read, table: TableResult, schema: Schema, *, prior: bool) -> None:
    # Only trusted Read projections are interpreted here. No parsing model SQL.
    columns = tuple(c.split(" AS ")[-1].split(".")[-1] for c in read.columns)
    if table.columns != columns:
        raise UnreliableResult("unexpected_columns")
    if read.limit is not None and len(table.rows) > read.limit:
        raise UnreliableResult("row_limit_mismatch")
    assets = {Asset.model_validate(a).asset_id for a in g.assets}
    signals = {(m.asset_id, m.measurement_id) for m in map(Measurement.model_validate, g.signals)}
    if any(asset_id not in assets for asset_id, _ in signals):
        raise UnreliableResult("measurement_mismatch")
    if g.plan.operation != "raw" and g.plan.intent != "transitions":
        _aggregate(table, g.plan.operation)
        return

    source = read.table.split()[0]
    fields = tuple(schema.tables["lntds_asset_types_measurements" if expr.startswith("m.") else source]
                   .columns[name] for name, expr in zip(columns, read.columns))
    clock = next((i for i, field in enumerate(fields) if field.type.startswith("timestamp")), None)
    previous = previous_row = None
    labels = {}
    for row in table.rows:
        if any(not _matches(value, field) for value, field in zip(row, fields)):
            raise UnreliableResult("unexpected_cell_type")
        cells = dict(zip(columns, row))
        if assets and cells.get("asset_id") not in assets:
            raise UnreliableResult("asset_mismatch")
        if signals and (cells.get("asset_id"), cells.get("measurement_id")) not in signals:
            raise UnreliableResult("measurement_mismatch")
        if read.join:
            key = cells["measurement_id"]
            label = (cells["measurement_name"], cells["uom"])
            if key is None or labels.setdefault(key, label) != label:
                raise UnreliableResult("inconsistent_signal_label")
        if clock is None:
            continue
        try:
            stamp = datetime.fromisoformat(row[clock])
        except (ValueError, TypeError):
            raise UnreliableResult("invalid_timestamp") from None
        if stamp.tzinfo is not None or stamp.isoformat() != row[clock]:
            raise UnreliableResult("invalid_timestamp")
        if g.window:
            within = stamp < g.window.start if prior else g.window.start <= stamp < g.window.end
            if not within:
                raise UnreliableResult("prior_window_mismatch" if prior else "window_mismatch")
        if previous is not None and stamp > previous:
            raise UnreliableResult("timestamp_order")
        # Raw single-signal history is not pivoted by finish(). Never silently
        # summarize two conflicting values or qualities for the same sample.
        if g.plan.intent == "readings" and signals and stamp == previous and row != previous_row:
            raise UnreliableResult("conflicting_sample")
        previous, previous_row = stamp, row


def verify_result(g: Grounding | None, data: TableResult, prior: TableResult | None,
                  schema: Schema, budget: int, *, review: Review | None = None) -> TableResult:
    """Direct SQL is structural only. The graph always supplies the request's review."""
    try:
        data = TableResult.model_validate(data)
        if (prior is not None) != bool(g and g.prior):
            raise UnreliableResult("prior_read_mismatch")
        if g is None:
            return data
        Plan.model_validate(g.plan)
        if g.prior:
            prior = TableResult.model_validate(prior)
            _check_read(g, g.prior, prior, schema, prior=True)
        _check_read(g, g.read, data, schema, prior=False)
        if review:
            totals = None
            if needs_totals(g):
                totals = check_measurements(g, data, review.control)
                review.reconciled = totals is not None
                if not review.reconciled:
                    review.notes.append("The source read was limited. Full-window totals could not be checked.")
            review.notes.extend(evidence_notes(g, data, totals, now=review.now, question=review.question,
                                               rules=review.rules, fixture=review.fixture, prior=prior))
        # Pivot, transition and setpoint logic may discard identifiers or rows.
        # Check all source rows first, including history outside a last-N pivot.
        return finish(g, data, prior, budget)
    except UnreliableResult:
        raise
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError):
        raise UnreliableResult("invalid_evidence") from None
