"""Stage 2 audit. Offline by default. Never grants privileges or emits business rows."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from pathlib import Path
from time import perf_counter

from psycopg import Error, sql
from psycopg.rows import dict_row

from backend.database.catalog import Knowledge, load_knowledge
from backend.database.connection import DatabaseError, inspect_historian
from backend.database.inspection import Inventory, check_inventory, read_inventory
from backend.settings import Historian, Secrets, load_secrets, load_settings, read_json
from evals.harness.profiling import profile

SAMPLE_LIMIT = 500


async def linked_coverage(conn, schema: str, table: str) -> dict:
    """Join the capped history window against full indexed keys, not unrelated master samples."""
    if table not in {"lntds_analog_data", "lntds_discrete_data"}:
        raise ValueError("expected one of the two historian tables")
    query = sql.SQL("""
        WITH history AS MATERIALIZED (
            SELECT asset_id, measurement_id FROM {}
            ORDER BY id DESC, transmit_timestamp DESC LIMIT %s
        )
        SELECT count(*), count(a.asset_id), count(m.id),
               count(*) FILTER (WHERE a.asset_type_seq = m.asset_type_seq),
               count(*) FILTER (WHERE a.asset_type_seq = m.asset_type_seq
                                 AND nullif(trim(m.uom), '') IS NOT NULL)
        FROM history h
        LEFT JOIN {} a ON a.asset_id = h.asset_id
        LEFT JOIN {} m ON m.id = h.measurement_id
    """).format(*(sql.Identifier(schema, name) for name in (
        table, "lntds_assets", "lntds_asset_types_measurements")))
    cursor = await conn.execute(query, (SAMPLE_LIMIT,))
    total, assets, measurements, aligned, units = await cursor.fetchone()
    return {"rows": total, "asset_matches": assets, "measurement_matches": measurements,
            "type_matches": aligned, "units_present": units,
            "type_match_rate": aligned / total if total else None}


def markdown_columns(path: Path) -> dict[str, tuple[str, bool]]:
    """Only parse the exported column rows. The document never supplies SQL."""
    table, columns = None, {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            table = line[3:].strip()
        elif line.startswith("| `"):
            _, name, data_type, nullable, *_ = map(str.strip, line.split("|"))
            ref = f"{table}.{name.strip('`')}"
            if not table or ref in columns or nullable not in ("Yes", "No"):
                raise ValueError("invalid or duplicate schema export entry")
            columns[ref] = (data_type.replace("varchar(", "character varying(")
                            .replace("char(", "character("), nullable == "Yes")
    if not columns:
        raise ValueError("expected schema export rows")
    return columns


def compare_export(live: Inventory, path: Path, selected: set[str]) -> dict:
    baseline = markdown_columns(path)
    common = live.columns.keys() & baseline.keys()
    details, differences = [], []
    for ref in sorted(common):
        kind, nullable = live.columns[ref]
        old_kind, old_nullable = baseline[ref]
        if old_kind != kind:
            compressed = re.sub(r"timestamp\([0-6]\)", "timestamp", kind)
            if kind == "bit(1)":
                compressed = "bit"
            if kind.endswith("[]"):
                compressed = "ARRAY"
            (details if old_kind == compressed else differences).append(ref)
        if old_nullable != nullable:
            differences.append(ref)
    missing = baseline.keys() ^ live.columns.keys()
    return {
        "file_columns": len(baseline), "common_columns": len(common),
        "only_in_file": len(baseline.keys() - live.columns.keys()),
        "only_in_live": len(live.columns.keys() - baseline.keys()),
        "type_detail_differences": len(details),
        "other_type_or_nullability_differences": sorted(set(differences)),
        "selected_material_differences": sorted((missing | set(differences)) & selected),
    }


async def audit_live(config: Historian, knowledge: Knowledge, secrets: Secrets,
                     export: Path | None = None, sample: dict | None = None) -> dict:
    knowledge = knowledge.checked(config)
    async with inspect_historian(config, secrets) as conn:
        live = await read_inventory(conn, config.schema_name)
        check_inventory(live, knowledge, config)
        report = {
            "snapshot": (await (await conn.execute("SELECT now()")).fetchone())[0].isoformat(),
            "schema": config.schema_name, "inventory_tables": len({n.split(".")[0] for n in live.columns}),
            "inventory_columns": len(live.columns), "readable_columns": len(live.readable),
            "writable_columns": len(live.writable), "table_select_grants": len(live.whole_tables),
            "catalog_check": "pass", "per_table_sample_limit": SAMPLE_LIMIT,
        }
        if export:
            report["markdown_comparison"] = compare_export(live, export, set(knowledge.catalog.fields()))
        if sample:
            report["extra_export_fields_absent_in_live"] = sorted({
                f"{table}.{key}" for table, rows in sample.items() for row in rows for key in row
                if f"{table}.{key}" not in live.columns
            })
        # Only the reviewed catalog can select the relations below.
        required = {
            "lntds_assets": {"asset_id", "asset_type_seq"},
            "lntds_asset_types_measurements": {"id", "asset_type_seq", "uom"},
            **{n: {"id", "transmit_timestamp", "measurement_id", "asset_id"}
               for n in ("lntds_analog_data", "lntds_discrete_data")},
        }
        if any(not cols <= set(config.allowed_columns.get(name, [])) for name, cols in required.items()):
            raise DatabaseError("History coverage requires approved lookup columns")
        report["linked_coverage"] = {
            kind: await linked_coverage(conn, config.schema_name, f"lntds_{kind}_data")
            for kind in ("analog", "discrete")
        }
        rows, truncated = {}, []
        async with conn.cursor(row_factory=dict_row) as cur:
            for name, table in knowledge.catalog.tables.items():
                query = sql.SQL("SELECT {} FROM {} ORDER BY {} LIMIT %s").format(
                    sql.SQL(", ").join(map(sql.Identifier, table.columns)),
                    sql.Identifier(config.schema_name, name),
                    sql.SQL(", ").join(sql.SQL("{} DESC").format(sql.Identifier(k))
                                        for k in table.primary_key),
                )
                await cur.execute(query, (SAMPLE_LIMIT + 1,))
                batch = await cur.fetchall()
                if len(batch) > SAMPLE_LIMIT:
                    truncated.append(name)
                rows[name] = batch[:SAMPLE_LIMIT]
    report["truncated_tables"] = truncated
    report["profile"] = profile(rows, knowledge.catalog)
    report["data_coverage"] = "sampled" if any(rows.values()) else "empty"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Audit only the configured historian")
    parser.add_argument("--schema-file", type=Path, help="Compare live inventory with Markdown export")
    parser.add_argument("--samples", type=Path, help="Profile a separate user-supplied JSON export")
    args = parser.parse_args(argv)
    if args.schema_file and not args.live:
        parser.error("--schema-file needs --live")
    logging.getLogger("psycopg.pool").setLevel(logging.ERROR)
    started = perf_counter()
    try:
        source = load_settings().databases.historian
        knowledge = load_knowledge(source)
        report = {
            "contract_check": "pass", "tables": len(knowledge.catalog.tables),
            "columns": len(knowledge.catalog.fields()),
            "foreign_keys": len(knowledge.catalog.foreign_keys),
            "candidate_links": len(knowledge.dictionary.candidate_links),
            "terms": len(knowledge.dictionary.terms), "real_llm_calls": 0,
            "needs_domain_confirmation": sorted(k for k, v in knowledge.dictionary.terms.items()
                                                if v.status == "unresolved"),
        }
        sample = None
        if args.samples:
            sample = read_json(args.samples)
            report["user_export"] = profile(sample, knowledge.catalog)
        if args.live:
            report["live"] = asyncio.run(audit_live(source, knowledge, load_secrets(),
                                                     args.schema_file, sample))
        report["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, Error, DatabaseError) as exc:
        detail = str(exc) if isinstance(exc, DatabaseError) else type(exc).__name__
        print(json.dumps({"audit": "failed", "reason": detail}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
