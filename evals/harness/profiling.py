"""Aggregate evidence from a bounded sample. No raw measurements or asset IDs in reports."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from math import isfinite

from backend.database.catalog import Column, Schema


def _value(raw: object, spec: Column):
    if raw is None:
        if not spec.nullable:
            raise ValueError("missing required value")
        return None
    if spec.type.startswith("timestamp"):
        if isinstance(raw, str) and ("T" in raw or " " in raw):
            raw = datetime.fromisoformat(raw)
        if isinstance(raw, datetime) and raw.tzinfo is None:
            return raw
    elif spec.type.startswith("character"):
        if isinstance(raw, str) and len(raw) <= int(spec.type.split("(")[1][:-1]):
            return raw
    elif spec.type == "double precision":
        if type(raw) in (int, float) and isfinite(raw):
            return raw
    elif spec.type == "boolean":
        if type(raw) is bool:
            return raw
    elif spec.type in {"integer", "bigint"}:
        limit = 2 ** (31 if spec.type == "integer" else 63)
        if type(raw) is int and -limit <= raw < limit:
            return raw
    raise ValueError("invalid scalar type or range")


def project(data: dict, schema: Schema) -> dict:
    """A supplied export is untrusted. Project before analysis, without retaining extra fields."""
    schema = Schema.model_validate(schema)
    if not isinstance(data, dict) or not data or not data.keys() <= schema.tables.keys():
        raise ValueError("expected a nonempty object with only reviewed table names")
    output = {}
    for name, rows in data.items():
        if not isinstance(rows, list):
            raise ValueError("expected an array of records")
        output[name] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("expected a record object")
            item = {}
            for key, spec in schema.tables[name].columns.items():
                if key not in row:
                    raise ValueError(f"Missing sample field {name}.{key}")
                try:
                    item[key] = _value(row[key], spec)
                except (ValueError, OverflowError):
                    raise ValueError(f"Invalid sample field {name}.{key}") from None
            output[name].append(item)
    return output


def _history(rows: list[dict], assets: dict, metrics: dict) -> dict:
    timestamps = [r["record_timestamp"] for r in rows]
    offsets = [round((r["record_timestamp"] - r["transmit_timestamp"]).total_seconds() * 1000)
               for r in rows if r["record_timestamp"] is not None]
    keys = [(r["asset_id"], r["measurement_id"], r["record_timestamp"]) for r in rows
            if r["asset_id"] is not None and r["measurement_id"] is not None
            and r["record_timestamp"] is not None]
    matched = [r for r in rows if r["asset_id"] in assets and r["measurement_id"] in metrics]
    aligned = [r for r in matched if assets[r["asset_id"]] == metrics[r["measurement_id"]]]
    quality = Counter(str(r["quality"]) for r in rows)
    return {
        "rows": len(rows),
        "distinct_measurements": len({r["measurement_id"] for r in rows} - {None}),
        "matched_assets": sum(r["asset_id"] in assets for r in rows),
        "matched_measurements": sum(r["measurement_id"] in metrics for r in rows),
        "matched_both_keys": len(matched),
        "matched_asset_type": len(aligned),
        "distinct_record_times": len(set(timestamps) - {None}),
        "record_minus_transmit_ms": [min(offsets), max(offsets)] if offsets else None,
        "null_values": sum(r["measurement_value"] is None for r in rows),
        "null_record_times": timestamps.count(None),
        "incomplete_sample_keys": len(rows) - len(keys),
        "duplicate_key_extra_rows": len(keys) - len(set(keys)),
        "quality_counts": dict(quality),
    }


def profile(sample: dict, schema: Schema) -> dict:
    data = project(sample, schema)
    assets = {r["asset_id"]: r["asset_type_seq"] for r in data.get("lntds_assets", [])}
    types = {r["asset_type_seq"] for r in data.get("lntds_asset_types", [])}
    measures = data.get("lntds_asset_types_measurements", [])
    metrics = {r["id"]: r["asset_type_seq"] for r in measures}
    analog = data.get("lntds_analog_data", [])
    discrete = data.get("lntds_discrete_data", [])
    notifications = data.get("lntds_alarm_notifications", [])
    history = analog + discrete
    mapping = {r["meas_id"] for r in data.get("lntds_asset_measurement_extended", [])
               if r["value"] is not None and r["interprete_map"] and r["meas_id"] is not None}
    return {
        "row_counts": {name: len(rows) for name, rows in data.items()},
        "asset_types_matched": sum(seq in types for seq in assets.values()),
        "measurement_units_present": sum(bool((r["uom"] or "").strip()) for r in measures),
        "configured_stale_timeouts": sum(r["stale_data_timeout"] is not None for r in measures),
        "distinct_history_measurements": len({r["measurement_id"] for r in history} - {None}),
        "analog": _history(analog, assets, metrics),
        "discrete": _history(discrete, assets, metrics),
        "distinct_discrete_values": len({r["measurement_value"] for r in discrete} - {None}),
        "discrete_measurements_with_labels": len({r["measurement_id"] for r in discrete} & mapping),
        "notifications_spanning_days": sum(
            r["first_occurance_timestamp"].date() != r["last_occurance_timestamp"].date()
            for r in notifications if r["first_occurance_timestamp"] and r["last_occurance_timestamp"]),
        "event_types_observed": len({r["event_type"] for r in data.get("lntds_event_source", [])}),
        "duplicate_primary_keys": sum(
            len(rows) - len({tuple(r[k] for k in schema.tables[name].primary_key) for r in rows})
            for name, rows in data.items()),
    }
