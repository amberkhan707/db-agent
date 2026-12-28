"""Local, insert-only ScadaDB fixture. Run manually, never through the agent."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import getpass
import json
import math

import psycopg
from psycopg import sql

from backend.settings import load_settings

BASE = -920000
INV1, INV2, STAT = "SYN_INV01", "SYN_INV02", "SYN_STATCOM01"
SUPPORT = {"lntds_users", "lntds_vendors", "lntds_alarm_conditions"}


@dataclass
class Batch:
    fields: list[str]
    rows: list[tuple]


def fixture(day: date) -> dict[str, Batch]:
    """Naive IST timestamps. Use explicit negative keys, leaving sequences untouched."""
    batches: dict[str, Batch] = {}

    def add(name: str, fields: str, *row) -> None:
        batch = batches.setdefault("lntds_" + name, Batch(fields.split(), []))
        if batch.fields != fields.split() or len(row) != len(batch.fields):
            raise ValueError(f"Inconsistent fixture for {name}")
        batch.rows.append(row)

    add("users", "user_id login_id first_name created_by isactive isenabled requires_password is_deleted",
        BASE, "SYNTHETIC_EVENT_SOURCE", "Synthetic", BASE, "N", "N", "Y", True)
    add("vendors", "vendor_seq vendor_name description", BASE, "SYNTHETIC", "Local db-agent fixture")
    for kind, label in enumerate(("Inverter", "STATCOM")):
        add("asset_types", "asset_type_seq vendor_seq asset_type_name", BASE + kind, BASE, "SYN " + label)
    assets = [(INV1, "Inverter 1", "INV01", 0), (INV2, "Inverter 2", "INV02", 0),
              (STAT, "STATCOM 1", "STATCOM01", 1)]
    for asset, label, alias, kind in assets:
        add("assets", "asset_id asset_name asset_alias asset_class location asset_type_seq vendor_seq group_seq",
            asset, label, alias, "SYNTHETIC", "Synthetic plant", BASE + kind, BASE, None)

    tags = [
        (0, "active_power", "kW"), (0, "reactive_power", "kVAr"),
        (0, "active_power_setpoint", "kW"), (0, "running", "state"), (1, "running", "state"),
    ]
    for i, (kind, name, unit) in enumerate(tags):
        label = name.replace("_", " ").title()
        discrete = unit == "state"
        add("asset_types_measurements",
            "id asset_type_seq measurement_name display_measurement_name asset_tag_name measurement_class "
            "measurement_type uom historize_time_interval_seconds discrete_time_interval_seconds stale_data_timeout",
            BASE+i, BASE+kind, name, label, "SYN_" + name, "SYNTHETIC",
            "Discrete" if discrete else "Analog", unit, 300, 300 if discrete else None, 900)
        if discrete:
            for value, meaning in enumerate(("OFF", "ON")):
                add("asset_measurement_extended", "id meas_id value interprete_map",
                    BASE+2*i+value, BASE+i, value, meaning)
        for n, (asset, _, _, asset_kind) in enumerate(assets):
            if kind == asset_kind:
                key = BASE + 10*n + i
                add("asset_meas_map", "id asset_id measurement_id meas_description protocol slave_tag_name read_write_tag",
                    key, asset, BASE+i, label, "SYNTH", asset + "_" + name, "R")
                add("asset_meas_uom_map", "id asset_id measurement_name uom", key, asset, name, unit)
    for state in ("SYN_ON", "SYN_OFF"):
        add("asset_status_codes", "status_code status_code_group", state, "SYNTHETIC")

    start = datetime.combine(day - timedelta(days=1), time.min)
    end = datetime.combine(day, time(17))
    previous = {}
    history_fields = "id asset_id measurement_id record_timestamp transmit_timestamp measurement_value quality"
    for step in range(493):  # 41 hours inclusive at 5-minute intervals
        t = start + timedelta(minutes=5*step)
        sent = t + timedelta(seconds=2)
        hour = t.hour + t.minute / 60
        power = round(500 * max(0, math.sin(math.pi * (hour-6) / 12)), 2)
        plant = 0.0
        for n, (asset, _, _, kind) in enumerate(assets):
            on = int((6 <= hour < 9 or 11 <= hour < 18) if kind else 6 <= hour < 18)
            key = BASE + 20*step + n*5
            if previous.get(asset) != on:
                state = "SYN_ON" if on else "SYN_OFF"
                add("asset_status", "id asset_id status_code status_timestamp", key, asset, state, t)
                if asset in previous:
                    add("event_source", "event_id asset_id description event_timestamp value event_type user_id",
                        key, asset, "Synthetic state change", t, state, 533, BASE)
                previous[asset] = on
            setpoint = round(power * (1 - 0.08*n), 2)
            measured = round(max(0, setpoint + (2 if t.minute < 15 else -1)), 2) if power else 0.0
            if not kind:
                plant += measured
            samples = {4: on} if kind else {0: measured, 1: round(-3 + 0.04*measured + t.minute/60, 2),
                                           2: setpoint, 3: on}
            for i, value in samples.items():
                _, name, unit = tags[i]
                discrete = unit == "state"
                quality = 1
                # Known cases: gap, missing value, raw quality 0, conflicting duplicate on day one.
                if asset == INV2 and i == 0 and t == end - timedelta(hours=8):
                    continue
                if asset == INV2 and i == 1 and t == end - timedelta(minutes=15):
                    value = None
                if asset == INV1 and i == 0 and t == end - timedelta(minutes=5):
                    quality = 0
                table = "discrete_data" if discrete else "analog_data"
                add(table, history_fields, key+i, asset, BASE+i, t, sent, value, quality)
                if asset == INV2 and i == 1 and t == start + timedelta(hours=12):
                    add(table, history_fields, key+10, asset, BASE+i, t, sent+timedelta(seconds=1), value+1, quality)
                if t == end:
                    add("latest_data", "id asset_id transmit_timestamp record_timestamp measurement_name "
                        "measurement_value unit_of_measurement quality measurement_type",
                        key+i, asset, sent, t, name, value, unit, str(quality), "Discrete" if discrete else "Analog")
        add("compliance_data", "id active_power_set poi_active_power frequency_set poi_frequency setpoint_timestamp",
            BASE+step, round(power*1.92, 2), round(plant, 2), 50, 50+(step%5-2)*0.01, t)

    add("alarm_configuration", "id name alarm_category_id measurement_name is_enabled is_audible",
        BASE, "SYNTHETIC threshold", 471, "active_power", False, False)
    add("alarm_conditions", "condition_id alarm_id alarm_severity_id alarm_message is_enabled",
        BASE, BASE, BASE, "Synthetic inactive fixture", False)
    for n in range(2):
        first = start + timedelta(days=n, hours=16)
        fields = ("alarm_id condition_id alarm_source is_acknowledged is_cleared cleared_timestamp "
                  "first_occurance_timestamp last_occurance_timestamp notification_count alarm_severity "
                  "is_audible is_displayed")
        values = (BASE, BASE, INV1, True, True, first+timedelta(minutes=15),
                  first, first+timedelta(minutes=10), 3, "SYNTHETIC", False, False)
        add("alarm_notifications", "id " + fields, BASE+n, *values)
        add("alarm_notifications_history", "id alarm_notification_id " + fields, BASE+n, BASE+n, *values)
        for j in range(3):
            t = first + timedelta(minutes=5*j)
            value = next(r[5] for r in batches["lntds_analog_data"].rows
                         if r[1:4] == (INV1, BASE, t))
            add("alarm_events", "id alarm_id condition_id alarm_notification_id alarm_source "
                "occurrence_timestamp_datetime measurement_name measurement_value",
                BASE+3*n+j, BASE, BASE, BASE+n, INV1, t, "active_power", str(value))
    return batches


def seed(conn: psycopg.Connection, batches: dict[str, Batch]) -> dict:
    """Caller owns the transaction. All checks precede COMMIT, including deferred constraints."""
    if conn.autocommit or conn.info.server_version // 10000 != 17:
        raise RuntimeError("Requires transactional PostgreSQL 17")
    conn.execute("SET LOCAL search_path = pg_catalog")
    conn.execute("SET LOCAL lock_timeout = '2s'")
    conn.execute("SET LOCAL statement_timeout = '15s'")
    conn.execute("SET LOCAL TIME ZONE 'Asia/Kolkata'")
    if conn.execute("SELECT current_database(), host(inet_server_addr()), inet_server_port()").fetchone() != (
            "ScadaDB", "127.0.0.1", 5432):
        raise RuntimeError("Unexpected server")
    approved = set(load_settings().databases.historian.allowed_columns)
    if set(batches) != approved | SUPPORT or not SUPPORT.isdisjoint(approved):
        raise RuntimeError("Unexpected seed scope")
    tables = {name: sql.Identifier("public", name) for name in sorted(batches)}
    conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.SQL(", ").join(tables.values())))
    for name in sorted(approved):
        if conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(tables[name])).fetchone():
            raise RuntimeError(f"{name} is populated. Refusing to mix or replace data.")
    if conn.execute("""
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=ANY(%s)
          AND (EXISTS (SELECT FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal)
               OR EXISTS (SELECT FROM pg_rewrite WHERE ev_class=c.oid)) LIMIT 1
    """, (list(batches),)).fetchone():
        raise RuntimeError("Unexpected triggers or rules")
    if conn.execute("""
        SELECT count(*) FROM public.lntds_codes
        WHERE (id=471 AND code_display_txt='Threshold Event') OR (id=533 AND code_display_txt='State Change')
    """).fetchone() != (2,):
        raise RuntimeError("Code mappings differ")
    if conn.execute("SELECT 1 FROM public.lntds_users WHERE lower(login_id)='synthetic_event_source'").fetchone():
        raise RuntimeError("Event identity already exists")
    with conn.cursor() as cursor:
        for name, batch in batches.items():
            statement = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                tables[name], sql.SQL(",").join(map(sql.Identifier, batch.fields)),
                sql.SQL(",").join(sql.Placeholder() for _ in batch.fields))
            cursor.executemany(statement, batch.rows)
            if cursor.rowcount != len(batch.rows):
                raise RuntimeError(f"Incomplete batch: {name}")
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
    if not conn.execute("""
        SELECT 1 FROM public.lntds_users
        WHERE user_id=%s AND isactive='N' AND isenabled='N' AND is_deleted
          AND password IS NULL AND token IS NULL AND api_key IS NULL AND user_type IS NULL
    """, (BASE,)).fetchone():
        raise RuntimeError("Unexpected event identity state")
    counts = {}
    for name in sorted(approved):
        counts[name] = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(tables[name])).fetchone()[0]
        if counts[name] != len(batches[name].rows):
            raise RuntimeError(f"Count mismatch: {name}")
    day = batches["lntds_compliance_data"].rows[-1][-1].date()
    values = conn.execute("""
        WITH changes AS (
            SELECT record_timestamp AS t, measurement_value AS v,
                   lag(measurement_value) OVER (ORDER BY record_timestamp) AS prev
            FROM public.lntds_discrete_data WHERE asset_id='SYN_STATCOM01'
        )
        SELECT (SELECT count(*) FROM changes WHERE t >= %s::date + time '06:00' AND prev=0 AND v=1),
               (SELECT count(*) FROM public.lntds_alarm_events
                WHERE occurrence_timestamp_datetime >= %s::date + time '16:00'
                  AND occurrence_timestamp_datetime < %s::date + time '17:00'),
               (SELECT count(*) FROM public.lntds_event_source WHERE user_id=%s)
    """, (day, day, day, BASE)).fetchone()
    if values != (2, 3, 13):
        raise RuntimeError("Transition, alarm or synthetic user linkage mismatch")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, required=True, help="Fixture end date, 17:00 IST")
    parser.add_argument("--apply", action="store_true", help="Commit after verification. Default is rollback.")
    args = parser.parse_args()
    data = fixture(args.day)
    with psycopg.connect(host="127.0.0.1", port=5432, dbname="ScadaDB", user="postgres",
                         password=getpass.getpass("Local seed password: "), connect_timeout=4,
                         application_name="db_agent_local_fixture") as db:
        with db.transaction(force_rollback=not args.apply):
            counts = seed(db, data)
    print(json.dumps({"committed": args.apply, "counts": counts, "business_rows": sum(counts.values()),
                      "support_rows": sum(len(data[n].rows) for n in SUPPORT)}, indent=2))
