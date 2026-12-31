"""Compare returned readings to a separate aggregate from the same historian snapshot."""
from __future__ import annotations

from datetime import datetime
from math import fsum, isclose

from backend.agent.queries import Grounding, UnreliableResult
from backend.settings import StrictModel
from backend.tools.historian import TableResult


def needs_totals(g: Grounding | None) -> bool:
    return g is not None and g.plan.intent in {"readings", "compare", "setpoint", "transitions"}


class Totals(StrictModel):
    samples: int
    present: int
    qualities: int
    low: float | None
    high: float | None
    total: float | None
    newest: str | None

    @classmethod
    def from_table(cls, data: TableResult) -> Totals:
        data = TableResult.model_validate(data)
        if data.truncated or len(data.rows) != 1 or data.columns != tuple(cls.model_fields):
            raise UnreliableResult("invalid_totals")
        fields = dict(zip(data.columns, data.rows[0]))
        totals = cls.model_validate(fields)
        if not (0 <= totals.present <= totals.samples and 0 <= totals.qualities <= totals.samples):
            raise UnreliableResult("invalid_totals")
        if any((v is None) != (totals.present == 0) for v in (totals.low, totals.high, totals.total)):
            raise UnreliableResult("invalid_totals")
        if totals.present and totals.low > totals.high:
            raise UnreliableResult("invalid_totals")
        if (totals.samples == 0) != (totals.newest is None) or totals.newest == "":
            raise UnreliableResult("invalid_totals")
        return totals


def reconcile(g: Grounding, data: TableResult, control: TableResult) -> Totals:
    totals = Totals.from_table(control)
    if totals.newest:
        newest = datetime.fromisoformat(totals.newest)
        if (not g.window or newest.tzinfo or newest.isoformat() != totals.newest
                or not g.window.start <= newest < g.window.end):
            raise UnreliableResult("invalid_totals")
    # Transition counts are calculated by Python only after checking the source rows.
    op = "raw" if g.plan.intent == "transitions" else g.plan.operation
    if op == "raw":
        if data.truncated:
            raise UnreliableResult("incomplete_history")
        if len(data.rows) != totals.samples:
            raise UnreliableResult("sample_count_mismatch")
        vi, qi = data.columns.index("measurement_value"), data.columns.index("quality")
        values = [r[vi] for r in data.rows if r[vi] is not None]
        if (len(values) != totals.present or sum(r[qi] is not None for r in data.rows) != totals.qualities
                or (data.rows and data.rows[0][0] != totals.newest)
                or min(values, default=None) != totals.low or max(values, default=None) != totals.high
                or (values and not isclose(fsum(values), totals.total, rel_tol=1e-9, abs_tol=1e-8))):
            raise UnreliableResult("sample_value_mismatch")
    else:
        expected = {"count": totals.samples, "min": totals.low, "max": totals.high, "sum": totals.total,
                    "avg": totals.total / totals.present if totals.present else None}[op]
        actual = data.rows[0][0]
        if op in {"avg", "sum"} and expected is not None and actual is not None:
            if not isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-8):
                raise UnreliableResult("aggregate_mismatch")
        elif actual != expected:
            raise UnreliableResult("aggregate_mismatch")
    return totals


def check_measurements(g: Grounding, data: TableResult, control: TableResult | None) -> Totals | None:
    """Incomplete raw pages stay partial. A missing control on a complete read is a failure."""
    if data.truncated and g.plan.intent == "transitions":
        raise UnreliableResult("incomplete_history")
    if data.truncated and g.plan.operation == "raw":
        return None
    if control is None:
        raise UnreliableResult("missing_totals")
    return reconcile(g, data, control)
