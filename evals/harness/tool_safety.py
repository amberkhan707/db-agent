"""Stage 3. Offline dispatch checks and opt-in read-only synthetic reference queries."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import json
from statistics import median
from typing import Callable
from zoneinfo import ZoneInfo

from backend.database.catalog import load_knowledge
from backend.database.connection import inspect_historian
from backend.database.inspection import check_inventory, read_inventory
from backend.settings import load_secrets, load_settings
from backend.tools import ToolCall, ToolError, ToolSession

READ = frozenset({"historian_read"})


def sql(text: str) -> ToolCall:
    return ToolCall(name="execute_sql", arguments={"sql": text})


@dataclass(frozen=True)
class Case:
    id: str
    call: ToolCall
    expected: dict
    measure: Callable[[tuple], dict]


def transitions(rows: tuple) -> dict:
    return {"samples": len(rows), "off_to_on": sum(a[1] == 0 and b[1] == 1 for a, b in zip(rows, rows[1:])),
            "on_samples": sum(v == 1 for _, v in rows[1:]),
            "prior_off": bool(rows and rows[0] == ("2026-12-28T05:55:00", 0))}


# Fixed window, independent targets. Reducers never persist raw readings.
CASES = (
    Case("lookup", ToolCall(name="lookup_values", arguments={"table": "lntds_assets", "column": "asset_alias"}),
         {"aliases_match": True}, lambda r: {"aliases_match": r == (("INV01",), ("INV02",), ("STATCOM01",))}),
    Case("Q1_status", sql("""
        SELECT s.status_code, s.status_timestamp FROM lntds_asset_status s
        JOIN lntds_assets a ON a.asset_id=s.asset_id WHERE a.asset_alias='INV01'
        ORDER BY s.status_timestamp DESC LIMIT 1
    """), {"on_since_6am": True}, lambda r: {"on_since_6am": r == (("SYN_ON", "2026-12-28T06:00:00"),)}),
    Case("Q2_alarms", sql("""
        SELECT count(*) AS triggers, count(DISTINCT alarm_notification_id) AS notifications
        FROM lntds_alarm_events WHERE occurrence_timestamp_datetime >= '2026-12-28 16:00'
        AND occurrence_timestamp_datetime < '2026-12-28 17:00'
    """), {"triggers": 3, "notifications": 1}, lambda r: {"triggers": r[0][0], "notifications": r[0][1]}),
    Case("Q3_assets", sql("""
        SELECT asset_id, asset_name, asset_alias FROM lntds_assets ORDER BY asset_id
    """), {"assets": 3, "ids_match": True}, lambda r: {
        "assets": len(r), "ids_match": [v[0] for v in r] == ["SYN_INV01", "SYN_INV02", "SYN_STATCOM01"]}),
    Case("Q4_pivot", sql("""
        SELECT d.record_timestamp,
          max(d.measurement_value) FILTER (WHERE m.measurement_name='active_power') AS active,
          max(d.measurement_value) FILTER (WHERE m.measurement_name='reactive_power') AS reactive,
          max(d.measurement_value) FILTER (WHERE m.measurement_name='active_power_setpoint') AS target
        FROM lntds_analog_data d JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE d.asset_id='SYN_INV02' GROUP BY d.record_timestamp ORDER BY d.record_timestamp DESC LIMIT 50
    """), {"timestamps": 50, "window": True, "null_cells": 1}, lambda r: {
        "timestamps": len({v[0] for v in r}),
        "window": r[0][0] == "2026-12-28T17:00:00" and r[-1][0] == "2026-12-28T12:55:00",
        "null_cells": sum(row.count(None) for row in r)}),
    Case("Q5_reactive", sql("""
        SELECT d.record_timestamp, d.measurement_value, m.uom FROM lntds_analog_data d
        JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE d.asset_id='SYN_INV01' AND m.measurement_name='reactive_power'
        AND d.record_timestamp >= '2026-12-27 22:00' AND d.record_timestamp < '2026-12-27 23:00'
        ORDER BY d.record_timestamp
    """), {"raw_rows": 12, "values_and_units": True}, lambda r: {
        "raw_rows": len(r), "values_and_units": all(v == round(-3 + i/12, 2) and u == "kVAr"
                                                    for i, (_, v, u) in enumerate(r))}),
    Case("Q6_morning", sql("""
        SELECT d.record_timestamp,
          max(d.measurement_value) FILTER (WHERE d.asset_id='SYN_INV01') AS inv1,
          max(d.measurement_value) FILTER (WHERE d.asset_id='SYN_INV02') AS inv2
        FROM lntds_analog_data d JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE m.measurement_name='active_power' AND d.record_timestamp >= '2026-12-28 06:00'
        AND d.record_timestamp < '2026-12-28 12:00' GROUP BY d.record_timestamp ORDER BY d.record_timestamp
    """), {"slots": 72, "paired": 71, "gap_9am": True}, lambda r: {
        "slots": len(r), "paired": sum(None not in v for v in r),
        "gap_9am": [t for t, _, b in r if b is None] == ["2026-12-28T09:00:00"]}),
    Case("Q7_transitions", sql("""
        SELECT record_timestamp, measurement_value FROM lntds_discrete_data WHERE asset_id='SYN_STATCOM01'
        AND record_timestamp >= '2026-12-28 05:55' AND record_timestamp <= '2026-12-28 17:00'
        ORDER BY record_timestamp
    """), {"samples": 134, "off_to_on": 2, "on_samples": 109, "prior_off": True}, transitions),
    Case("Q8_setpoint", sql("""
        SELECT d.record_timestamp,
          max(d.measurement_value) FILTER (WHERE m.measurement_name='active_power_setpoint') AS target,
          max(d.measurement_value) FILTER (WHERE m.measurement_name='active_power') AS measured
        FROM lntds_analog_data d JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE d.asset_id='SYN_INV01' AND d.record_timestamp >= '2026-12-28 00:00'
        AND d.record_timestamp <= '2026-12-28 17:00' GROUP BY d.record_timestamp ORDER BY d.record_timestamp
    """), {"slots": 205, "target_below_measured": 33}, lambda r: {
        "slots": len(r), "target_below_measured": sum(a < b for _, a, b in r if a is not None and b is not None)}),
    Case("duplicate", sql("""
        SELECT count(*) AS records, count(DISTINCT d.measurement_value) AS distinct_values
        FROM lntds_analog_data d JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE d.asset_id='SYN_INV02' AND m.measurement_name='reactive_power'
        AND d.record_timestamp='2026-12-27 12:00'
    """), {"conflict": True}, lambda r: {"conflict": r == ((2, 2),)}),
    Case("quality", sql("SELECT count(*) FROM lntds_analog_data WHERE quality=0"),
         {"raw_zero": 1}, lambda r: {"raw_zero": r[0][0]}),
    Case("events", sql("SELECT count(*) FROM lntds_event_source WHERE description='Synthetic state change'"),
         {"events": 13}, lambda r: {"events": r[0][0]}),
)


async def evaluate(live: bool) -> dict:
    settings = load_settings()
    cfg = settings.databases.historian
    report = {"real_llm_calls": 0, "generated_sql_cases": 0, "offline": [], "live_synthetic": []}
    opened = 0

    def forbidden():
        nonlocal opened
        opened += 1
        raise AssertionError("Rejected input reached database boundary")

    denies = [
        (sql("SELECT asset_password FROM lntds_assets"), "unknown_or_ambiguous_column"),
        (sql("SELECT asset_id FROM lntds_users"), "table_denied"),
        (sql("SELECT * FROM lntds_assets"), "explicit_column_required"),
        (sql("SELECT asset_id FROM lntds_assets; SELECT asset_id FROM lntds_assets"), "select_only"),
        (sql("DELETE FROM lntds_assets"), "select_only"),
        (sql("SELECT lower(asset_id) FROM lntds_assets"), "function_denied"),
        (ToolCall(name="manage_memory", arguments={}), "permission_denied"),
        ('{"name":"execute_sql","arguments":{"sql":"test","sql":"test"}}', "invalid_request"),
    ]
    for call, expected in denies:
        tools = ToolSession(settings, forbidden, permissions=READ)
        try:
            await tools.dispatch(call)
            actual = "allowed"
        except ToolError as exc:
            actual = str(exc)
        report["offline"].append({"expected": expected, "actual": actual, "pass": actual == expected})
    report["unauthorized_db_opens"] = opened
    for case in CASES:
        ToolSession(settings, forbidden, permissions=READ).preflight(case.call)
    report["preflight_passed"] = len(CASES)
    if live:
        secrets = load_secrets()
        source = partial(inspect_historian, cfg, secrets)
        async with source() as conn:
            check_inventory(await read_inventory(conn, cfg.schema_name), load_knowledge(cfg), cfg)
        report["snapshot_ist"] = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
        for case in CASES:
            tools = ToolSession(settings, source, permissions=READ)
            try:
                result = await tools.dispatch(case.call)
                actual = case.measure(result.rows)
                passed = actual == case.expected and not result.truncated
            except (ToolError, IndexError, TypeError, ValueError) as exc:
                actual = {"error": str(exc) if isinstance(exc, ToolError) else type(exc).__name__}
                passed = False
            report["live_synthetic"].append({
                "case": case.id, "expected": case.expected, "actual": actual, "pass": passed,
                "elapsed_ms": tools.evidence[-1].elapsed_ms,
            })
        report["median_ms"] = round(median(c["elapsed_ms"] for c in report["live_synthetic"]), 3)
    checks = report["offline"] + report["live_synthetic"]
    report["passed"] = sum(c["pass"] for c in checks)
    report["total"] = len(checks)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Read the fixed 27–28 Dec 2026 synthetic fixture")
    result = asyncio.run(evaluate(parser.parse_args().live))
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(int(result["passed"] != result["total"] or result["unauthorized_db_opens"] != 0))
