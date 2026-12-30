"""Local diagnostics. No arguments means offline configuration and knowledge checks."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from pathlib import Path

from psycopg import Error as PostgresError

from backend.database.catalog import load_knowledge
from backend.database.connection import DatabaseError, inspect_historian, open_databases
from backend.database.inspection import check_inventory, read_inventory
from backend.settings import ROOT, ConfigurationError, Features, Purpose, Secrets, Settings, load_secrets, load_settings


async def check_databases(settings: Settings, secrets: Secrets) -> None:
    source = settings.databases.historian
    if not settings.active.memory:
        async with inspect_historian(source, secrets) as conn:
            check_inventory(await read_inventory(conn, source.schema_name), load_knowledge(source), source)
        return
    async with open_databases(settings.databases, secrets) as db, db.historian() as conn:
        live = await read_inventory(conn, source.schema_name)
        check_inventory(live, load_knowledge(source), source)


def check_llm(settings: Settings, secrets: Secrets, purpose: Purpose) -> dict:
    from backend.llm.client import measured_call
    from backend.llm.provider import build_llm_client

    if purpose in ("sql_generator", "summarizer") and not getattr(settings.active, purpose):
        raise ConfigurationError(f"{purpose} is disabled")
    profile = settings.llm.select(purpose)
    client = build_llm_client(profile, secrets.api_key(purpose))
    reply, metrics = measured_call(client, profile, "Reply with exactly OK.", "Connectivity check.")
    passed = reply.text.strip() == "OK" and reply.finish_reason in (None, "stop")
    return {"status": "pass" if passed else "unexpected_reply", "purpose": purpose, **asdict(metrics)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=ROOT / "config")
    parser.add_argument("--features", action="store_true", help="List effective switches, workflow nodes and tools")
    parser.add_argument("--feature-enabled", choices=Features.model_fields, help="Exit successfully if enabled")
    parser.add_argument("--check-db", action="store_true", help="Connect to enabled database servers")
    parser.add_argument("--check-llm", choices=["planner", "sql_generator", "summarizer"],
                        help="Make one real model call with a fixed, non-business prompt")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config_dir)
        load_knowledge(settings.databases.historian)
    except ConfigurationError as exc:
        print(json.dumps({"config": "fail", "error": str(exc)}))
        return 1
    except ValueError:
        print(json.dumps({"config": "fail", "error": "Invalid knowledge files or allowlist mismatch"}))
        return 1
    report = {"config": "pass", "databases": {"status": "not_run"}, "llm": {"status": "not_run"}}
    if args.feature_enabled:
        return int(not getattr(settings.active, args.feature_enabled))
    if args.features:
        from backend.agent.graph import active_nodes
        from backend.tools.registry import active_tools

        report.update(features=settings.active.model_dump(), nodes=active_nodes(settings.active),
                      tools=list(active_tools(settings)))
    # Never print connection strings, user identifiers, secrets, raw SDK errors or model text.
    logging.getLogger("psycopg.pool").setLevel(logging.ERROR)
    failed = False
    if args.check_db or args.check_llm:
        try:
            secrets = load_secrets()
        except (OSError, ValueError):
            print(json.dumps({"config": "fail", "error": "Cannot read project secrets"}))
            return 1
        if args.check_db:
            try:
                asyncio.run(check_databases(settings, secrets))
                report["databases"] = {"status": "pass", "historian": "read_only",
                                       "memory": "read_write" if settings.active.memory else "disabled"}
            except (ConfigurationError, DatabaseError) as exc:
                report["databases"] = {"status": "fail", "error": str(exc)}
                failed = True
            except (PostgresError, ValueError):
                report["databases"] = {"status": "fail", "error": "Historian catalog check failed"}
                failed = True
        if args.check_llm:
            try:
                report["llm"] = check_llm(settings, secrets, args.check_llm)
            except ConfigurationError as exc:
                report["llm"] = {"status": "fail", "error": str(exc)}
            except Exception as exc:
                report["llm"] = {"status": "fail", "error": type(exc).__name__}
            failed |= report["llm"]["status"] != "pass"
    print(json.dumps(report, indent=2, default=str))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
