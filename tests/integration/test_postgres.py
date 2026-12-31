"""Only disposable, private Unix-socket PostgreSQL 17 instances. Never reads .env."""
import asyncio
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest

from backend.database.connection import DatabaseError, open_databases
from backend.settings import Databases, Secrets, load_settings

pytestmark = pytest.mark.postgres
BIN = Path(os.getenv("PG17_BIN", "/usr/lib/postgresql/17/bin"))


@contextmanager
def cluster(port):
    if os.geteuid() == 0 or not (BIN / "initdb").exists():
        pytest.skip("PostgreSQL 17 server binaries and an unprivileged user are required")
    with TemporaryDirectory(prefix="db-agent-pg-", dir="/tmp") as tmp:
        data = Path(tmp) / "data"
        log = Path(tmp) / "postgres.log"

        def run(command, *args):
            subprocess.run([BIN / command, "-D", data, *args], check=True,
                           env={k: v for k, v in os.environ.items() if not k.startswith("PG")},
                           stdout=subprocess.DEVNULL, timeout=25)

        run("initdb", "-U", "fixture_admin", "--auth-host=reject", "--auth-local=trust",
            "--encoding=UTF8", "--locale=C", "--no-sync")
        # Only the fixture admin uses local trust, inside a mode-0700 temporary directory.
        with (data / "pg_hba.conf").open("r+") as hba:
            existing = hba.read()
            hba.seek(0)
            hba.write("local all reader,writer scram-sha-256\n" + existing)
        try:
            run("pg_ctl", "-l", log, "-o", f"-F -k {tmp} -p {port} -c listen_addresses=''", "-w", "start")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(log.read_text()) from exc
        try:
            with psycopg.connect(host=tmp, port=port, dbname="postgres", user="fixture_admin") as conn:
                conn.execute("CREATE TABLE readings (value integer)")
                conn.execute("INSERT INTO readings VALUES (41)")
                if port == 5451:
                    conn.execute("CREATE ROLE reader LOGIN PASSWORD 'fixture reader'")
                    conn.execute("GRANT SELECT ON readings TO reader")
                else:
                    conn.execute("CREATE ROLE writer LOGIN PASSWORD 'fixture writer'")
                    conn.execute("GRANT SELECT, INSERT ON readings TO writer")
            yield tmp
        finally:
            run("pg_ctl", "-m", "fast", "-w", "stop")


@pytest.fixture(scope="module")
def servers():
    with cluster(5451) as source, cluster(5452) as state:
        config = load_settings().databases.model_dump()
        for role, host, port in [("historian", source, 5451), ("memory", state, 5452)]:
            config[role].update(host=host, database="postgres", port=port, pool_max=1,
                                pool_min=1, schema_name="public", sslmode="disable")
        secrets = Secrets(HISTORIAN_DB_USER="reader", HISTORIAN_DB_PASSWORD="fixture reader",
                          MEMORY_DB_USER="writer", MEMORY_DB_PASSWORD="fixture writer")
        yield Databases.model_validate(config), secrets


async def one(conn, statement):
    cursor = await conn.execute(statement)
    return await cursor.fetchone()


def test_two_pools_read_only_and_commit_rollback(servers):
    async def scenario():
        async with open_databases(*servers) as db:
            async with db.historian() as conn:
                assert await one(conn, "SHOW transaction_read_only") == ("on",)
                assert await one(conn, "SHOW statement_timeout") == ("15s",)
                assert await one(conn, "SHOW timezone") == ("Asia/Kolkata",)
                assert await one(conn, "SELECT value FROM readings") == (41,)
                assert await one(conn, "SELECT has_table_privilege('readings', 'INSERT')") == (False,)
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    async with conn.transaction():
                        await conn.execute("INSERT INTO readings VALUES (0)")
            async with db.memory() as conn:
                assert await one(conn, "SHOW transaction_read_only") == ("off",)
                await conn.execute("INSERT INTO readings VALUES (42)")
            with pytest.raises(RuntimeError, match="abort"):
                async with db.memory() as conn:
                    await conn.execute("INSERT INTO readings VALUES (43)")
                    raise RuntimeError("abort")
            async with db.memory() as conn:
                assert await one(conn, "SELECT sum(value) FROM readings") == (83,)
            async with db.historian() as conn:
                assert await one(conn, "SELECT sum(value) FROM readings") == (41,)
        assert db._historian.closed and db._memory.closed

    asyncio.run(scenario())


def test_admin_role_rejected_and_both_pools_closed(servers, monkeypatch):
    from backend.database import connection

    config, secrets = servers
    admin = Secrets.model_validate({**secrets.model_dump(), "MEMORY_DB_USER": "fixture_admin"})
    pools = []
    original = connection._pool

    def collect(*args):
        pools.append(original(*args))
        return pools[-1]

    monkeypatch.setattr(connection, "_pool", collect)

    async def scenario():
        async with open_databases(config, admin):
            pytest.fail("Unexpected admin connection")

    with pytest.raises(DatabaseError, match="memory requires a non-administrative"):
        asyncio.run(scenario())
    assert len(pools) == 2 and all(pool.closed for pool in pools)


def test_metadata_audit_grants_and_connected_fixture():
    """Rehearse the reviewed GRANT file on synthetic tables in a new private cluster."""
    from psycopg import sql
    from backend.database.catalog import load_knowledge
    from backend.settings import ROOT, Historian
    from evals.harness.metadata import audit_live
    from functools import partial
    from backend.database.connection import inspect_historian
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolError, ToolSession

    with cluster(5451) as temp:
        config = Historian.model_validate({
            **load_settings().databases.historian.model_dump(), "host": temp, "port": 5451,
            "database": "ScadaDB", "sslmode": "disable", "pool_min": 1, "pool_max": 1,
        })
        knowledge = load_knowledge(config)
        schema = knowledge.catalog
        secrets = Secrets(HISTORIAN_DB_USER="db_agent_reader", HISTORIAN_DB_PASSWORD="fixture-only")
        connargs = dict(host=temp, port=5451, user="fixture_admin", autocommit=True)
        with psycopg.connect(dbname="postgres", **connargs) as admin:
            admin.execute('CREATE DATABASE "ScadaDB"')
        with psycopg.connect(dbname="ScadaDB", **connargs) as admin:
            admin.execute("CREATE ROLE db_agent_reader LOGIN PASSWORD 'fixture-only'")
            for name, table in schema.tables.items():
                fields = [sql.SQL("{} {} {}").format(
                    sql.Identifier(col), sql.SQL(spec.type), sql.SQL("" if spec.nullable else "NOT NULL")
                ) for col, spec in table.columns.items()]
                admin.execute(sql.SQL("CREATE TABLE {} ({}, PRIMARY KEY ({}))").format(
                    sql.Identifier(name), sql.SQL(",").join(fields),
                    sql.SQL(",").join(map(sql.Identifier, table.primary_key))))
            for link in schema.foreign_keys:
                table, key = link.source.split(".")
                target, pk = link.target.split(".")
                admin.execute(sql.SQL("ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({})").format(
                    *map(sql.Identifier, (table, key, target, pk))))
            admin.execute("ALTER TABLE lntds_assets ADD COLUMN asset_password text")
            admin.execute((ROOT / "deployment/postgres/historian_reader.sql").read_text())
            empty = asyncio.run(audit_live(config, knowledge, secrets))
            assert empty["data_coverage"] == "empty"
            assert empty["linked_coverage"]["analog"]["type_match_rate"] is None
            assert empty["readable_columns"] == 114 and empty["writable_columns"] == 0
            admin.execute("""
                INSERT INTO lntds_asset_types (asset_type_seq, asset_type_name) VALUES (8, 'TEST');
                INSERT INTO lntds_assets (asset_id, asset_type_seq) VALUES ('FIX-1', 8);
                INSERT INTO lntds_asset_types_measurements
                  (id,asset_type_seq,measurement_name,measurement_type,uom,to_historize)
                  VALUES (44,8,'Example power','Analog','kW',true),
                         (45,8,'Example state','Discrete',NULL,true);
                INSERT INTO lntds_asset_meas_map (id, asset_id, measurement_id)
                  VALUES (1,'FIX-1',44), (2,'FIX-1',45);
                INSERT INTO lntds_asset_meas_uom_map (id,asset_id,measurement_name,uom)
                  VALUES (1,'FIX-1','Example power','kW');
                INSERT INTO lntds_analog_data
                  (id,asset_id,measurement_id,record_timestamp,transmit_timestamp,measurement_value,quality)
                  SELECT i,'FIX-1',44,'2026-01-01'::timestamp + i * interval '1 second',
                         '2026-01-01'::timestamp + i * interval '1 second',12.5,0
                  FROM generate_series(1,501) i;
                INSERT INTO lntds_discrete_data (id,asset_id,measurement_id,transmit_timestamp,measurement_value,quality)
                  VALUES (1,'FIX-1',45,'2026-01-01',1,1);
                INSERT INTO lntds_asset_measurement_extended (id,meas_id,value,interprete_map)
                  VALUES (1,45,1,'FIXTURE_ON');
            """)
            report = asyncio.run(audit_live(config, knowledge, secrets))
            assert report["truncated_tables"] == ["lntds_analog_data"]
            assert report["profile"]["analog"]["matched_asset_type"] == 500
            assert report["linked_coverage"]["analog"]["type_match_rate"] == 1.0
            assert report["linked_coverage"]["analog"]["units_present"] == 500
            assert report["profile"]["discrete"]["matched_asset_type"] == 1
            assert report["profile"]["discrete_measurements_with_labels"] == 1
            assert "FIX-1" not in str(report)

            async def check_tools():
                raw = load_settings().model_dump()
                raw["databases"]["historian"] = config.model_dump()
                raw["tools"]["execute_sql"]["max_rows"] = 100
                tools = ToolSession(Settings.model_validate(raw), partial(inspect_historian, config, secrets),
                                    permissions=frozenset({"catalog_read", "historian_read"}))
                schema_result = await tools.dispatch(ToolCall(name="search_schema", arguments={
                    "question": "Show analog readings for the equipment"}))
                assert "lntds_analog_data" in {t.table for t in schema_result.tables}
                asset = await tools.dispatch(ToolCall(name="resolve_asset", arguments={"query": "FIX-1"}))
                assert asset.selected.asset_type_seq == 8
                measurement = ToolCall(name="resolve_measurement", arguments={
                    "asset_id": asset.selected.asset_id, "query": "Example power"})
                tools.preflight(measurement)
                resolved = await tools.dispatch(measurement)
                assert resolved.selected.measurement_id == 44 and resolved.selected.uom == "kW"
                assert [e.result_status for e in tools.evidence] == ["matched", "resolved", "resolved"]
                call = ToolCall(name="execute_sql", arguments={"sql": """
                    SELECT a.record_timestamp, a.measurement_value FROM lntds_analog_data a
                    JOIN lntds_assets b ON a.asset_id=b.asset_id
                    WHERE b.asset_id='FIX-1' ORDER BY a.record_timestamp DESC
                """})
                tools.preflight(call)
                table = await tools.dispatch(call)
                assert len(table.rows) == 100 and table.truncated
                assert table.rows[0] == ("2026-01-01T00:08:21", 12.5)
                lookup = ToolCall(name="lookup_values", arguments={"table": "lntds_assets", "column": "asset_id"})
                assert (await tools.dispatch(lookup)).rows == (("FIX-1",),)
                with pytest.raises(ToolError, match="unknown_or_ambiguous_column"):
                    await tools.dispatch(ToolCall(name="execute_sql", arguments={
                        "sql": "SELECT asset_password FROM lntds_assets"}))
                assert "FIX-1" not in repr(tools.evidence)

            asyncio.run(check_tools())

            async def check_graph_repair():
                from backend.agent import Agent
                from backend.llm.client import LLMReply
                import json

                class Scripted:
                    model_name = "openai:IFM/K2-Horizon-375B-A23B"

                    def __init__(self, replies):
                        self.replies = iter(replies)

                    def complete(self, system, user):
                        return LLMReply(json.dumps(next(self.replies)))

                cfg = load_settings().model_dump()
                cfg["databases"]["historian"] = config.model_dump()
                planner = Scripted([{"intent": "readings", "assets": ["FIX-1"],
                                     "signal": "Example power", "operation": "raw"}])
                query = """SELECT record_timestamp, asset_id, measurement_id, measurement_value, quality
                    FROM lntds_analog_data WHERE asset_id='FIX-1' AND measurement_id=44
                    AND record_timestamp >= '2026-01-01 00:00:00' AND record_timestamp < '2026-01-02 00:00:00'
                    ORDER BY record_timestamp DESC"""
                generator = Scripted([{"sql": query.replace("=44", "=45")}, {"sql": query}])
                agent = Agent(Settings.model_validate(cfg), partial(inspect_historian, config, secrets),
                              planner, generator)
                answer = await agent.ask("Show analog Example power of FIX-1 on 2026-01-01")
                assert answer.status == "ok" and answer.repairs == 1 and len(answer.calls) == 3
                assert len(answer.table.rows) == 501 and all(row[2:4] == (44, 12.5) for row in answer.table.rows)
                assert sum(t.tool == "execute_sql" for t in answer.tools) == 1

            asyncio.run(check_graph_repair())

            # Exceed the export cap in the disposable cluster. No network, provider or real DB writes.
            admin.execute("""
                INSERT INTO lntds_event_source(event_id, event_timestamp, description, event_type)
                SELECT i, '2026-01-01'::timestamp + i * interval '1 second', repeat('₹', 120), 533
                FROM generate_series(1,6000) i
            """)

            async def check_large_export():
                import csv
                from io import StringIO
                from backend.agent import Agent, PageRequest

                cfg = load_settings().model_dump()
                cfg["databases"]["historian"] = config.model_dump()
                agent = Agent(Settings.model_validate(cfg), partial(inspect_historian, config, secrets),
                              None, None)
                answer = await agent.ask("SELECT event_id, event_timestamp, description "
                                         "FROM lntds_event_source ORDER BY event_timestamp DESC")
                assert answer.status == "partial" and answer.preview.limit_reason == "csv_limit"
                assert not answer.calls and answer.summary.source == "skipped"
                first = answer.preview
                assert len(first.rows) == 10 and first.rows[0][0] == 6000
                body = agent.results.download(first.result_id, owner=answer.owner)
                assert 1_999_500 < len(body) == first.csv_bytes <= 2_000_000
                rows = list(csv.reader(StringIO(body.decode("utf-8"), newline="")))
                assert len(rows) == first.returned_rows + 1 < 6001
                assert rows[-1][2] == "₹"*120 and int(rows[-1][0]) == 6001-first.returned_rows
                filtered = agent.results.page(first.result_id, owner=answer.owner,
                                              options=PageRequest(filters={"event_timestamp": "00:00:01"}))
                assert filtered.matched_rows == 0

            asyncio.run(check_large_export())
            admin.execute("GRANT SELECT (asset_password) ON lntds_assets TO db_agent_reader")
            with pytest.raises(DatabaseError, match="broader permissions"):
                asyncio.run(audit_live(config, knowledge, secrets))


def test_session_memory_isolation_atomic_save_retention_and_clear(servers, monkeypatch):
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolSession, ToolError
    from backend.tools.memory import (
        AsyncPostgresSaver, PostgresMemory, SessionKey, Turn, setup_memory,
    )

    async def scenario():
        databases, secrets = servers
        with psycopg.connect(host=databases.memory.host, port=5452, dbname="postgres",
                             user="fixture_admin") as admin:
            admin.execute("GRANT CREATE ON SCHEMA public TO writer")
        cfg = Settings.model_validate({**load_settings().model_dump(), "databases": databases})
        storage = PostgresMemory(cfg, secrets)
        key = SessionKey.new()
        def binding(token=key, fixture=True):
            access = storage.bind(token, fixture)
            tools = ToolSession(cfg, None, permissions=frozenset({"memory_only"}), memory=access)
            return access, tools

        async def dispatch(tools, action):
            return await tools.dispatch(ToolCall(name="manage_memory", arguments={"action": action}))

        async with storage.database() as db:
            await setup_memory(db)
            await setup_memory(db)
            async with db.historian() as h:
                assert await one(h, "SELECT to_regclass('db_agent_sessions')") == (None,)
            first, tools = binding()
            await dispatch(tools, "open")
            assert not (await dispatch(tools, "load")).turns
            for other in (binding(SessionKey.new()), binding(fixture=False)):
                with pytest.raises(ToolError, match="session_unavailable"):
                    await dispatch(other[1], "load")
            a, t1 = binding()
            b, t2 = binding()
            await asyncio.gather(dispatch(t1, "load"), dispatch(t2, "load"))
            turn = Turn(question="SQL query", effective="SQL query", status="ok", message="Query completed.",
                        signal=None, assets=[], direct=True, sql="SELECT asset_id FROM lntds_assets",
                        date_ist="2026-12-28")
            a.pending = b.pending = turn
            writes = await asyncio.gather(dispatch(t1, "save"), dispatch(t2, "save"), return_exceptions=True)
            assert sorted(str(x) for x in writes if isinstance(x, Exception)) == ["session_conflict"], writes
            c, t3 = binding()
            assert (await dispatch(t3, "load")).turns == (turn,)
            c.pending = turn
            with monkeypatch.context() as m:
                async def broken(*args, **kw):
                    raise RuntimeError("private diagnostic")
                m.setattr(AsyncPostgresSaver, "aput", broken)
                with pytest.raises(ToolError, match="^memory_unavailable$"):
                    await dispatch(t3, "save")
            async with db.memory() as conn:
                assert await one(conn, "SELECT count(*) FROM store") == (1,)
                assert await one(conn, "SELECT count(*) FROM checkpoints") == (1,)
                assert await one(conn, "SELECT count(*) FROM checkpoint_blobs") == (0,)
                await conn.execute("UPDATE db_agent_sessions SET last_seen=now()-interval '12 minutes'")
                saved = await one(conn, "SELECT last_seen FROM db_agent_sessions")
            state = await dispatch(binding()[1], "check")
            assert 0 < state.idle_remaining <= 180 and state.turns == ()
            assert (await dispatch(binding()[1], "history")).turns == (turn,)
            async with db.memory() as conn:
                assert await one(conn, "SELECT last_seen FROM db_agent_sessions") == saved
                await conn.execute("UPDATE db_agent_sessions SET last_seen=now()-interval '15 minutes'")
            for action in ("check", "history", "load"):
                with pytest.raises(ToolError, match="session_idle"):
                    await dispatch(binding()[1], action)
            await dispatch(binding()[1], "resume")
            d, t4 = binding()
            await dispatch(t4, "load")
            d.pending = turn.model_copy(update={"status": "empty"})
            await dispatch(t4, "save")
            assert (await dispatch(binding()[1], "history")).turns == (turn, d.pending)
            key2 = SessionKey.new()
            await dispatch(binding(key2)[1], "open")
            async with db.memory() as conn:
                assert await one(conn, "SELECT bool_and(expires_at-created_at=interval '7 days') FROM db_agent_sessions") == (True,)
                await conn.execute("UPDATE db_agent_sessions SET expires_at=now() WHERE thread_id=%s", (d.thread,))
            # No timer. The next, unrelated session access removes only expired data.
            assert not (await dispatch(binding(key2)[1], "load")).turns
            async with db.memory() as conn:
                assert await one(conn, "SELECT count(*) FROM db_agent_sessions") == (1,)
                assert await one(conn, "SELECT count(*) FROM store") == (0,)
                assert await one(conn, "SELECT count(*) FROM checkpoints") == (0,)
            with pytest.raises(ToolError, match="session_unavailable"):
                await dispatch(binding()[1], "load")
            await dispatch(binding(key2)[1], "clear")
            async with db.memory() as conn:
                for table in ("store", "checkpoints", "checkpoint_blobs", "checkpoint_writes", "db_agent_sessions"):
                    assert await one(conn, f"SELECT count(*) FROM {table}") == (0,)

    asyncio.run(scenario())


def test_browser_chat_directory_greeting_isolation_idle_and_expiry(servers):
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolSession, ToolError
    from backend.tools.memory import PostgresMemory, SessionKey, Turn, setup_memory

    async def scenario():
        databases, secrets = servers
        with psycopg.connect(host=databases.memory.host, port=5452, dbname="postgres",
                             user="fixture_admin") as admin:
            admin.execute("GRANT CREATE ON SCHEMA public TO writer")
        cfg = Settings.model_validate({**load_settings().model_dump(), "databases": databases})
        storage = PostgresMemory(cfg, secrets)
        browser = SessionKey.new().token
        a, b = SessionKey.new(browser=browser), SessionKey.new(browser=browser)
        foreign = SessionKey.new(browser=SessionKey.new().token)
        reading = Turn(question="SQL query", effective="SQL query", status="ok", message="Query completed.",
                       signal=None, assets=[], direct=True, sql="SELECT asset_id FROM lntds_assets",
                       date_ist="2026-12-28")
        hello = Turn(question="Hi", effective="Hi", status="greeting", message="Hello!",
                     signal=None, assets=[], direct=False, sql=None, date_ist="2026-12-28")

        async def run(key, action, turn=None, fixture=True):
            access = storage.bind(key, fixture)
            gate = ToolSession(cfg, None, permissions=frozenset({"memory_only"}), memory=access)

            async def dispatch(name):
                return await gate.dispatch(ToolCall(name="manage_memory", arguments={"action": name}))
            if turn:
                await dispatch("load")
                access.pending = turn
            return await dispatch(action)

        async with storage.database() as db:
            await setup_memory(db)
            for k in (a, b, foreign):
                await run(k, "open")
            assert not (await run(a, "recent")).chats
            await run(a, "save", reading)
            await run(b, "save", hello)
            assert not (await run(b, "load")).turns
            assert not (await run(foreign, "recent")).chats
            assert not (await run(a, "recent", fixture=False)).chats
            with pytest.raises(ToolError, match="session_unavailable"):
                await run(SessionKey(token=a.token, browser=foreign.browser), "resume")
            assert [(c.id, c.title) for c in (await run(a, "recent")).chats] == [(b.token, "Hi"), (a.token, "SQL query")]
            await run(a, "save", hello)
            await run(a, "save", hello)
            assert (await run(a, "load")).turns == (reading,)
            assert (await run(a, "history")).turns == (reading, hello, hello)
            assert [c.id for c in (await run(b, "recent")).chats] == [a.token, b.token]
            async with db.memory() as conn:
                await conn.execute("UPDATE db_agent_sessions SET last_seen=now()-interval '16 minutes'")
            with pytest.raises(ToolError, match="session_idle"):
                await run(a, "recent")
            await run(b, "resume")
            assert len((await run(b, "recent")).chats) == 2
            question = "Show  reactive power\nof INV01 " + "between 10 and 11 PM on 2026-12-27 " * 4
            await run(foreign, "resume")
            await run(foreign, "save", reading.model_copy(update={
                "question": question, "effective": question, "direct": False}))
            await run(foreign, "save", hello)
            directory = await run(foreign, "recent")
            assert [c.title for c in directory.chats] == [" ".join(question.split())[:96]]
            assert foreign.browser not in directory.model_dump_json() and "lntds" not in directory.model_dump_json()
            async with db.memory() as conn:
                await conn.execute("UPDATE db_agent_sessions SET expires_at=now() WHERE chat_id=%s", (a.token,))
            assert [c.id for c in (await run(b, "recent")).chats] == [b.token]
            with pytest.raises(ToolError, match="session_unavailable"):
                await run(a, "resume")
            await run(b, "clear")
            await run(foreign, "clear")
            assert not (await run(b, "recent")).chats

    asyncio.run(scenario())


@pytest.fixture(scope="module")
def seeded_historian(servers):
    from psycopg import sql
    from backend.database.catalog import load_knowledge
    from tests.fixtures.historian import fixture
    from evals.harness.planning import REFERENCE

    databases, _ = servers
    schema = load_knowledge(databases.historian).catalog
    batches = fixture(REFERENCE.date())
    with psycopg.connect(host=databases.historian.host, port=5451, dbname="postgres", user="fixture_admin") as admin:
        for name, table in schema.tables.items():
            batch = batches[name]
            fields = [sql.SQL("{} {} {}").format(sql.Identifier(c), sql.SQL(field.type),
                      sql.SQL("DEFAULT true" if c == "to_historize" else "")) for c, field in table.columns.items()]
            admin.execute(sql.SQL("CREATE TABLE {} ({})").format(sql.Identifier(name), sql.SQL(",").join(fields)))
            keys = [c for c in batch.fields if c in table.columns]
            indices = [batch.fields.index(k) for k in keys]
            with admin.cursor().copy(sql.SQL("COPY {} ({}) FROM STDIN").format(
                    sql.Identifier(name), sql.SQL(",").join(map(sql.Identifier, keys)))) as stream:
                for row in batch.rows:
                    stream.write_row(tuple(row[i] for i in indices))
            admin.execute(sql.SQL("GRANT SELECT ON {} TO reader").format(sql.Identifier(name)))


def test_verification_replay(servers, seeded_historian):
    """Replay the fixed questions with four deliberate model mistakes. Only private test sockets."""
    import json

    from backend.settings import Settings
    from backend.tools.memory import PostgresMemory, setup_memory
    from evals.harness.verification import evaluate

    databases, secrets = servers
    settings = Settings.model_validate({**load_settings().model_dump(), "databases": databases})
    with psycopg.connect(host=databases.memory.host, port=5452, dbname="postgres", user="fixture_admin") as admin:
        admin.execute("GRANT CREATE ON SCHEMA public TO writer")

    async def scenario():
        async with open_databases(databases, secrets) as db:
            await setup_memory(db)
            report = await evaluate(settings, db.historian, PostgresMemory(settings, secrets))
            print(json.dumps(report, allow_nan=False))
            failures = {r["id"]: r["failed"] for r in report["cases"] if r["failed"]}
            assert not failures, failures
            assert report["correct"] == report["total"] == 25 and report["cleanup"]
            async with db.memory() as conn:
                for name in ("db_agent_sessions", "store", "checkpoints"):
                    assert await one(conn, f"SELECT count(*) FROM {name}") == (0,)

    asyncio.run(scenario())


def test_text_recall_searches_beyond_ui_history_within_one_chat(servers):
    """Read committed, scoped turns through the same runtime gate as the agent."""
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolError, ToolSession
    from backend.tools.memory import PostgresMemory, SessionKey, Turn, setup_memory

    async def scenario():
        databases, secrets = servers
        with psycopg.connect(host=databases.memory.host, port=5452, dbname="postgres",
                             user="fixture_admin") as admin:
            admin.execute("GRANT CREATE ON SCHEMA public TO writer")
        config = Settings.model_validate({**load_settings().model_dump(), "databases": databases})
        first, other = SessionKey.new(), SessionKey.new()
        async with open_databases(databases, secrets) as db:
            await setup_memory(db)
            storage = PostgresMemory(config, secrets, historian_identity=db.historian_identity)

            def bind(key):
                access = storage.bind(key, True)
                gate = ToolSession(config, None, permissions=frozenset({"memory_only"}), memory=access)
                return access, gate

            async def call(gate, action, **kwargs):
                return await gate.dispatch(ToolCall(name="manage_memory", arguments={"action": action, **kwargs}))

            async def save(key, asset, metric, date="2026-12-28"):
                access, gate = bind(key)
                await call(gate, "load")
                text = f"Show {metric} of {asset} on {date}"
                access.pending = Turn(question=text, effective=text, assets=[asset], signal=metric,
                                      date_ist=date, direct=False, status="ok", message="Query completed.",
                                      sql="SELECT asset_id FROM lntds_assets")
                await call(gate, "save")

            for key in (first, other):
                await call(bind(key)[1], "open")
            query = "Go back to the INV01 active power question"
            await save(first, "INV01", "active power")
            await save(first, "INV02", "voltage")
            two = await call(bind(first)[1], "load", question=query)
            assert [t.assets[0] for t in two.turns] == ["INV01", "INV02"]
            await save(first, "INV01", "voltage")
            await save(first, "INV02", "active power")
            for i in range(100):
                await save(first, f"INV{100+i}", "voltage")
            await save(other, "INV01", "active power", "2026-01-02")
            assert len((await call(bind(first)[1], "history")).turns) == 100
            loaded = await call(bind(first)[1], "load", question=query)
            assert loaded.revision == 104
            assert [(t.assets[0], t.signal) for t in loaded.turns] == [
                ("INV01", "active power"), ("INV01", "voltage"), ("INV02", "active power")]
            assert all(t.date_ist == "2026-12-28" for t in loaded.turns)
            assert (await call(bind(first)[1], "load")).turns[-1].assets == ["INV199"]
            await call(bind(first)[1], "clear")
            with pytest.raises(ToolError, match="session_unavailable"):
                await call(bind(first)[1], "load", question=query)
            assert (await call(bind(other)[1], "load", question=query)).turns[0].date_ist == "2026-01-02"
            await call(bind(other)[1], "clear")
            async with db.memory() as conn:
                for name in ("db_agent_sessions", "store", "checkpoints"):
                    assert await one(conn, f"SELECT count(*) FROM {name}") == (0,)

    asyncio.run(scenario())


def test_reconcile_untrusted_samples_with_pg_controls(servers, seeded_historian):
    """Reproduce the historical 36 mutations using controls from the live fixture transaction."""
    from collections import Counter
    from datetime import datetime
    from backend.agent.plan import Plan, Window
    from backend.agent.queries import UnreliableResult, contract
    from backend.agent.verification import Review, verify_result
    from backend.database.catalog import load_knowledge
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolSession
    from evals.harness import acceptance, interview
    from evals.harness.planning import REFERENCE

    cfg = Settings.model_validate({**load_settings().model_dump(), "databases": servers[0]})
    knowledge = load_knowledge(servers[0].historian)

    async def scenario():
        outcomes = Counter()
        async with open_databases(*servers) as db:
            for case in interview.dataset():
                if (not isinstance(case, interview.NewCase) or case.intent != "readings"
                        or "measurement_value" not in case.columns or not case.rows):
                    continue
                tools = ToolSession(cfg, db.historian, permissions=frozenset({"historian_read"}))
                alias = case.assets[0].removeprefix("SYN_")
                name = {-920000: "active power", -919999: "reactive power"}[case.signals[0]]
                asset = (await tools.dispatch(ToolCall(name="resolve_asset", arguments={"query": alias}))).selected
                tag = (await tools.dispatch(ToolCall(name="resolve_measurement",
                       arguments={"asset_id": asset.asset_id, "query": name}))).selected
                plan = Plan(intent="readings", operation="raw", signal=name, assets=[alias])
                g = contract(plan, (case.table,), Window(*map(datetime.fromisoformat, case.window), False),
                             (asset,), (tag,), case.question, True)
                query = g.read.reference()
                batch = await tools.dispatch(ToolCall(name="execute_sql", arguments={"sql": query}),
                                             expected_sql=query, reconcile=True)
                assert acceptance.same_rows(case, batch.table.rows)
                original = batch.table.rows
                samples = {"clean": original, "omitted": original[1:]}
                for label, i, value in [("asset", 1, "OTHER"), ("signal", 2, 999), ("end", 0, case.window[1]),
                                        ("quality", 4, "1"), ("value", 3, original[0][3] + 1.0)]:
                    samples[label] = ((*original[0][:i], value, *original[0][i+1:]), *original[1:])
                for label, rows in samples.items():
                    review = Review(case.question, REFERENCE, knowledge.dictionary.rules, True, batch.control, [])
                    try:
                        result = verify_result(g, batch.table.model_copy(update={"rows": rows}), None,
                                               knowledge.catalog, cfg.tools.execute_sql.max_read_bytes, review=review)
                    except UnreliableResult as exc:
                        assert label != "clean"
                        outcomes[str(exc)] += 1
                    else:
                        assert label == "clean" and review.reconciled and acceptance.same_rows(case, result.rows)
                        outcomes["clean"] += 1
        assert outcomes == dict.fromkeys(["clean", "sample_count_mismatch", "sample_value_mismatch",
                                         "asset_mismatch", "measurement_mismatch", "unexpected_cell_type",
                                         "window_mismatch"], 6)
        print(dict(outcomes))

    asyncio.run(scenario())


def test_turn_on_at_the_start_of_the_window(servers, seeded_historian):
    """U13 regression. 05:55 OFF, 06:00 ON, then ON. Only one transition."""
    from backend.agent import Agent
    from backend.settings import Settings
    from evals.harness.planning import REFERENCE
    from tests.unit.test_agent import Fake, plan

    dbs, secrets = servers
    cfg = load_settings().model_dump()
    cfg["databases"] = dbs
    cfg["features"]["sql_generator"] = False

    async def scenario():
        async with open_databases(dbs, secrets) as db:
            planner = Fake([plan("transitions", ["INV01"], operation="count")])
            agent = Agent(Settings.model_validate(cfg), db.historian, planner, fixture=True)
            result = await agent.ask("How many times did INV01 turn ON today from 06:00 to 06:15?", now=REFERENCE)
            assert result.status == "ok", result.reason
            assert result.table.rows == ((1,),) and result.verification.reconciled
            assert [t.statements for t in result.tools if t.tool == "execute_sql"] == [1, 2]

    asyncio.run(scenario())


def test_transition_snapshot_does_not_mix_concurrent_commits(servers, seeded_historian, monkeypatch):
    """Commit between cursor reads. A fresh transaction sees the new row, the pair must not."""
    from backend.settings import Settings
    from backend.tools import ToolCall, ToolSession, historian

    dbs, secrets = servers
    cfg = Settings.model_validate({**load_settings().model_dump(), "databases": dbs})
    connection = dict(host=dbs.historian.host, port=5451, dbname="postgres", user="fixture_admin", autocommit=True)
    prior = "SELECT measurement_value FROM lntds_discrete_data WHERE asset_id='TEST_PAIR' AND id=1"
    main = "SELECT measurement_value FROM lntds_discrete_data WHERE asset_id='TEST_PAIR' AND id=2"
    call = ToolCall(name="execute_sql", arguments={"sql": main})
    seen = []
    original = historian._fetch

    async def interleave(conn, query, budget):
        result = await original(conn, query, budget)
        seen.append(conn)
        if len(seen) == 1:
            with psycopg.connect(**connection) as admin:
                admin.execute("UPDATE lntds_discrete_data SET measurement_value=0 WHERE asset_id='TEST_PAIR' AND id=2")
        return result

    async def scenario():
        async with open_databases(dbs, secrets) as db:
            tools = ToolSession(cfg, db.historian, permissions=frozenset({"historian_read"}))
            pair = await tools.dispatch(call, expected_sql=main, prior_sql=prior)
            assert pair.prior.rows == ((0,),) and pair.table.rows == ((1,),)
            assert seen[0] is seen[1]
            assert [t.attempt for t in tools.evidence] == [1, 2]
            assert (await tools.dispatch(call)).rows == ((0,),)

    monkeypatch.setattr(historian, "_fetch", interleave)
    with psycopg.connect(**connection) as admin:
        admin.execute("INSERT INTO lntds_discrete_data (asset_id,id,measurement_value) "
                      "VALUES ('TEST_PAIR',1,0),('TEST_PAIR',2,1)")
        try:
            asyncio.run(scenario())
        finally:
            admin.execute("DELETE FROM lntds_discrete_data WHERE asset_id='TEST_PAIR'")


def test_conditional_clarification_api(servers, seeded_historian):
    """Real scoped session checkpoints, HTTP re-entry and fresh SQL against synthetic samples."""
    import json
    from time import perf_counter

    from httpx import ASGITransport, AsyncClient

    from backend.agent import Agent
    from backend.api import create_app
    from backend.settings import Settings
    from backend.tools.memory import PostgresMemory, setup_memory
    from evals.harness.planning import REFERENCE
    from tests.fixtures.historian import BASE, INV2
    from tests.unit.test_agent import Fake, plan
    from tests.unit.test_recall import model

    dbs, secrets = servers
    cfg = load_settings().model_dump()
    cfg["databases"] = dbs
    cfg["features"].update(sql_generator=False, summarizer=False, usage_logging=False)
    settings = Settings.model_validate(cfg)
    with psycopg.connect(host=dbs.memory.host, port=5452, dbname="postgres", user="fixture_admin") as admin:
        admin.execute("GRANT CREATE ON SCHEMA public TO writer")

    async def scenario():
        async with open_databases(dbs, secrets) as db:
            await setup_memory(db)
            planner = Fake([plan("readings", ["inverter"], "power"), plan("clarify"),
                            plan("readings", ["INV01"], "active power"),
                            plan("readings", ["INV02"], "reactive power")])
            agent = Agent(settings, db.historian, planner, fixture=True, memory=PostgresMemory(settings, secrets),
                          rewriter=model('{"turn":-1}'))
            original = agent.ask
            records = []

            async def capture(*args, **kwargs):
                start = perf_counter()
                answer = await original(*args, now=REFERENCE, **kwargs)
                records.append(dict(status=answer.status, steps=answer.steps, ms=round((perf_counter()-start)*1000, 3),
                                    calls=[c.purpose for c in answer.calls],
                                    data_reads=sum(t.tool == "execute_sql" for t in answer.tools)))
                return answer

            agent.ask = capture
            app = create_app(agent)
            options = dict(transport=ASGITransport(app=app), base_url="http://127.0.0.1", headers={"X-DB-Agent": "1"})
            async with app.router.lifespan_context(app), AsyncClient(**options) as client, AsyncClient(**options) as other:
                for browser in (client, other):
                    (await browser.post("/api/session")).raise_for_status()

                async def submit(text, expected, reply_to=None, browser=client):
                    req = {"question": text}
                    if reply_to:
                        req.update(reply_to=reply_to)
                    job = (await browser.post("/api/queries", json=req)).raise_for_status().json()
                    async with asyncio.timeout(10):
                        while job["status"] == "working":
                            await asyncio.sleep(.01)
                            job = (await browser.get("/api/queries/" + job["id"])).raise_for_status().json()
                    assert job["status"] == expected, (job, records)
                    if expected != "ok":
                        assert records[-1]["data_reads"] == 0 and "result_id" not in job
                    return job

                async def current():
                    return (await client.get("/api/conversation")).raise_for_status().json()["turns"]

                try:
                    first = await submit("Show power readings of the inverter today from 06:00 to 06:15", "clarification")
                    asset = first["clarification"]
                    assert asset["options"] == ["INV01", "INV02"] and asset["stage"] == "ground"
                    # A fresh session binding must obtain the prompt from storage, without a job reference.
                    assert (await current())[-1]["clarification"] == asset
                    await submit("INV02", "rejected", asset["id"], browser=other)
                    await submit("INV99", "rejected", asset["id"])
                    signal = (await submit("INV02", "clarification", asset["id"]))["clarification"]
                    assert signal["slot"] == "signal" and "reactive power" in signal["options"]
                    assert "SYN_" not in str(signal) and "measurement_id" not in str(signal)
                    assert "clarification" not in (await current())[0]
                    await submit("INV01", "rejected", asset["id"])
                    result = await submit("reactive power", "ok", signal["id"])
                    assert len(result["rows"]) == 3
                    assert {tuple(row[1:3]) for row in result["rows"]} == {(INV2, BASE+1)}
                    assert not records[-1]["calls"] and records[-1]["data_reads"] == 1
                    await submit("reactive power", "rejected", signal["id"])
                    missing = await submit("Show active power today from 06:00 to 06:15", "clarification")
                    assert missing["clarification"]["stage"] == "plan"
                    second = await submit("INV01", "ok", missing["clarification"]["id"])
                    assert len(second["rows"]) == 3 and second["rows"][0][2] == BASE
                    ref = (await submit("Repeat that analysis for yesterday", "clarification"))["clarification"]
                    assert ref["stage"] == "recall" and len(ref["options"]) == 2
                    edited = next(label for label in ref["options"] if "INV02" in label)
                    assert "yesterday" in edited
                    third = await submit(edited, "ok", ref["id"])
                    assert len(third["rows"]) == 3 and third["rows"][0][0].startswith("2026-12-27")
                    assert all(tuple(row[1:3]) == (INV2, BASE+1) for row in third["rows"])
                    assert not any(t.get("clarification") for t in await current())
                finally:
                    for browser in (client, other):
                        (await browser.delete("/api/session")).raise_for_status()
                print(json.dumps({"mode": "ASGI + disposable PG17", "real_api_calls": 0, "requests": records}))
    asyncio.run(scenario())
