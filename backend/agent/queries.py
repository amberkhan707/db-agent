"""Ground the requested read and independently check its result semantics."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from psycopg import sql

from backend.agent.plan import Clarify, Plan, Window
from backend.tools import Asset, Measurement
from backend.tools.historian import TableResult, _size


@dataclass(frozen=True)
class Read:
    table: str
    columns: tuple[str, ...]
    filters: tuple[tuple[str, str, str | int | tuple], ...] = ()
    order: str | None = None
    limit: int | None = None
    join: str | None = None

    def prompt(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    def reference(self) -> str:
        """Compile trusted structure for equality checks. Generated SQL still goes through ToolSession."""
        conditions = []
        for column, operator, value in self.filters:
            values = value if isinstance(value, tuple) else (value,)
            parts = [f"{column} {operator} {sql.Literal(v).as_string()}" for v in values]
            conditions.append("(" + " OR ".join(parts) + ")")
        result = f"SELECT {', '.join(self.columns)} FROM {self.table}"
        if self.join:
            result += " JOIN " + self.join
        if conditions:
            result += " WHERE " + " AND ".join(conditions)
        if self.order:
            result += " ORDER BY " + self.order
        if self.limit:
            result += f" LIMIT {self.limit}"
        return result


@dataclass(frozen=True)
class Grounding:
    plan: Plan
    read: Read
    window: Window | None
    assets: tuple[Asset, ...]
    signals: tuple[Measurement, ...]
    prior: Read | None = None


def _stamp(value: datetime) -> str:
    return value.isoformat(sep=" ")


def contract(plan: Plan, sources: tuple[str, ...], window: Window | None, assets: tuple[Asset, ...],
             signals: tuple[Measurement, ...], question: str, fixture: bool) -> Grounding:
    intent = plan.intent
    where = []
    order = limit = join = prior = clock = None
    if assets:
        ids = tuple(a.asset_id for a in assets)
        if len(set(ids)) != len(ids):
            raise Clarify("Please specify two different assets for comparison.")
        where.append(("asset_id", "=", ids if len(ids) > 1 else ids[0]))
    if fixture and any(not a.asset_id.startswith("SYN_") for a in assets):
        raise Clarify("Please select a synthetic asset for this example.")
    if intent == "assets":
        table = "lntds_assets"
        columns = ("asset_id", "asset_name", "asset_alias", "location", "is_virtual")
        order = "asset_id ASC"
    elif intent == "status":
        if not fixture:
            raise Clarify("Which status do you mean: operating, fault or communication status?")
        table, clock = "lntds_asset_status", "status_timestamp"
        columns = ("status_timestamp", "asset_id", "status_code")
        order, limit = "status_timestamp DESC", 1
    elif intent == "alarms":
        if assets:
            raise Clarify("The mapping of alarms to this asset is unconfirmed. Do you want plant-wide occurrences?")
        table, clock = "lntds_alarm_events", "occurrence_timestamp_datetime"
        columns = (clock, "alarm_source", "measurement_name", "measurement_value")
        order = clock + " DESC"
    elif intent == "events":
        table, clock = "lntds_event_source", "event_timestamp"
        columns = (clock, "asset_id", "description", "event_type", "value")
        order = clock + " DESC"
    elif intent == "snapshot":
        table = "lntds_latest_data"
        columns = ("asset_id", "record_timestamp", "measurement_name", "measurement_value",
                   "unit_of_measurement", "quality")
        order = "record_timestamp DESC"
    else:
        kinds = {m.measurement_type.casefold() for m in signals}
        if (len(kinds) > 1 or len({m.uom for m in signals}) > 1
                or any(m.asset_id not in {a.asset_id for a in assets} for m in signals)):
            raise Clarify("The measurements have different types or units. Which compatible signals should I use?")
        discrete = "discrete" in kinds if kinds else "discrete" in question.casefold()
        table = "lntds_discrete_data" if discrete else "lntds_analog_data"
        clock, order = "record_timestamp", "record_timestamp DESC"
        columns = ("record_timestamp", "asset_id", "measurement_id", "measurement_value", "quality")
        if signals:
            keys = tuple(dict.fromkeys(m.measurement_id for m in signals))
            if intent == "compare" and len(keys) != 1:
                raise Clarify("These assets use different signal IDs. Which common mapped signal should I compare?")
            if intent == "setpoint" and (len(keys) != 2 or discrete):
                raise Clarify("Please specify separate measured and target analog signals.")
            where.append(("measurement_id", "=", keys if len(keys) > 1 else keys[0]))
        elif plan.operation == "raw":
            # The timestamp pivot needs labels and units. IDs remain in the input to detect collisions.
            table += " d"
            join = "lntds_asset_types_measurements m ON d.measurement_id = m.id"
            columns = ("d.record_timestamp", "d.asset_id", "d.measurement_id", "m.measurement_name",
                       "m.uom", "d.measurement_value", "d.quality")
            where[0] = ("d.asset_id", "=", assets[0].asset_id)
            clock, order = "d.record_timestamp", "d.record_timestamp DESC"
        if intent == "transitions":
            if not discrete or not window:
                raise Clarify("Which discrete signal tracks the equipment state?")
            directions(signals[0])
            prior = Read(table, columns, (*where, (clock, "<", _stamp(window.start))), order, 2)
    required = {table.split()[0]}
    if join:
        required.add(join.split()[0])
    if not required.issubset(sources):
        raise Clarify("I could not match the requested source. Which measurement or table should I use?")
    if clock and window:
        where.extend([(clock, ">=", _stamp(window.start)), (clock, "<", _stamp(window.end))])
        if window.last_n and (plan.operation != "raw" or intent in {"status", "transitions", "setpoint"}):
            raise Clarify("Should I use recent timestamps or aggregate the full time range?")
        if intent in {"events", "alarms"}:
            limit = window.last_n
    if intent not in {"transitions", "setpoint"} and plan.operation != "raw":
        op = plan.operation
        columns = ("count(*) AS total",) if op == "count" else (f"{op}(measurement_value) AS value",)
        order = limit = None
    return Grounding(plan, Read(table, columns, tuple(where), order, limit, join), window, assets, signals, prior)


def directions(signal: Measurement) -> tuple[float, float]:
    pairs = [[s.value for s in signal.states if s.label.upper() == name] for name in ("OFF", "ON")]
    if any(len(v) != 1 for v in pairs) or pairs[0] == pairs[1]:
        raise Clarify("I need an unambiguous OFF and ON mapping for the selected measurement.")
    return pairs[0][0], pairs[1][0]


class UnreliableResult(ValueError):
    """A partial read or conflicting rows would change the answer."""


def _table(columns: tuple, rows: list, budget: int) -> TableResult:
    size = 2 + _size(columns) + sum(1 + _size(row) for row in rows)
    if size > budget:
        raise UnreliableResult("result_limit")
    return TableResult(columns=columns, rows=tuple(rows), truncated=False, payload_bytes=size)


def _transitions(g: Grounding, data: TableResult, prior: TableResult | None, budget: int) -> TableResult:
    """Count OFF → ON changes using the state before the requested window."""
    plan = g.plan
    if data.truncated or (prior and prior.truncated):
        raise UnreliableResult("incomplete_history")
    if not data.rows:
        return _table(("transitions",) if plan.operation == "count" else ("record_timestamp", "quality"), [], budget)
    off, on = directions(g.signals[0])
    previous = prior.rows[0][3] if prior and prior.rows else None
    if prior and len(prior.rows) > 1 and prior.rows[0][0] == prior.rows[1][0]:
        raise UnreliableResult("duplicate_state")
    changes, seen = [], set()
    for stamp, _, _, value, quality in reversed(data.rows):
        if stamp in seen:
            raise UnreliableResult("duplicate_state")
        seen.add(stamp)
        if value not in {off, on} or (value == on and previous not in {off, on}):
            raise UnreliableResult("unknown_previous_state")
        if previous == off and value == on:
            changes.append((stamp, quality))
        previous = value
    if plan.operation == "count":
        return _table(("transitions",), [(len(changes),)], budget)
    return _table(("record_timestamp", "quality"), list(reversed(changes)), budget)


def finish(g: Grounding, data: TableResult, prior: TableResult | None, budget: int) -> TableResult:
    """Comparisons use exact timestamps. Never infer a zero count from missing state history."""
    plan = g.plan
    n = g.window.last_n if g.window else None
    if plan.intent == "transitions":
        return _transitions(g, data, prior, budget)
    raw_series = plan.intent == "readings" and plan.operation == "raw"
    if plan.intent in {"setpoint", "compare"} or (raw_series and (not g.signals or n is not None)):
        return _pivot(g, data, n, budget)
    return data


def _pivot(g: Grounding, data: TableResult, n: int | None, budget: int) -> TableResult:
    """Group readings at exact timestamps, preserving gaps and incomplete history."""
    plan = g.plan
    if data.truncated and not data.rows:
        raise UnreliableResult("incomplete_history")
    if not data.rows and not g.signals:
        return _table(tuple(c for c in data.columns if c != "asset_id"), [], budget)
    # Reads are timestamp DESC. A cutoff may split the oldest timestamp's signals.
    # A different, older timestamp proves the previous group was complete.
    source_rows = data.rows
    if data.truncated:
        cutoff = source_rows[-1][0]
        source_rows = tuple(r for r in source_rows if r[0] != cutoff)
        if not source_rows:
            raise UnreliableResult("incomplete_history")
    groups, labels = {}, {}
    if plan.intent == "compare":
        labels = {a.asset_id: a.asset_id for a in g.assets}
    elif g.signals:
        labels = {m.measurement_id: m.measurement_name for m in g.signals}
    for row in source_rows:
        stamp = row[0]
        if n and len(groups) >= n and stamp not in groups:
            break
        cells = groups.setdefault(stamp, {})
        if not g.signals:
            _, _, key, name, unit, value, quality = row
            if not name:
                raise UnreliableResult("missing_signal_label")
            labels[key] = f"{name} ({unit})" if unit else name
        else:
            _, asset_id, mid, value, quality = row
            key = asset_id if plan.intent == "compare" else mid
        if key in cells or key not in labels:
            raise UnreliableResult("duplicate_or_unmapped_sample")
        cells[key] = (value, quality)
    keys = list(labels) if g.signals else sorted(labels)
    columns = ("record_timestamp", *(c for key in keys for c in (labels[key], labels[key] + "_quality")))
    if len(set(columns)) != len(columns):
        raise UnreliableResult("ambiguous_columns")
    limited = data.truncated and not (n and len(groups) == n)
    reason = (data.limit_reason or "read_limit") if limited else None
    size = 2 + _size(columns)
    rows = []
    for stamp, cells in groups.items():
        row = (stamp, *(v for key in keys for v in cells.get(key, (None, None))))
        if plan.intent == "setpoint":
            if row[1] is None or row[3] is None:
                raise UnreliableResult("missing_comparison_value")
            if not row[1] < row[3]:
                continue
        extra = 1 + _size(row)
        if size + extra > budget:
            reason = "read_limit"
            break
        size += extra
        rows.append(row)
    if reason and not rows:
        raise UnreliableResult("incomplete_history")
    return TableResult(columns=columns, rows=tuple(rows), payload_bytes=size,
                       truncated=reason is not None, limit_reason=reason)
