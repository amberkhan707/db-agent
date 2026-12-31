"""M12 feature combinations using local scripted clients and an in-process HTTP API."""
import asyncio
from contextlib import asynccontextmanager
import json
import shutil
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langgraph.graph import END, START
from pydantic import ValidationError
import pytest

from backend import main
from backend.agent import Agent, ResultUnavailable, SessionKey, bootstrap
from backend.agent import __main__ as cli
from backend.agent.graph import GRAPH_NODES
from backend.api import BROWSER, COOKIE, OWNER, create_app
from backend.database import connection
from backend.settings import ROOT, ConfigurationError, Features, Secrets, Settings, load_settings
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.memory import PostgresMemory
from tests.unit.test_agent import ASSETS, ASSET_ROW, ASSET_SQL, Fake, FakeMemory, Reader, ask, plan, sql
from tests.unit.test_api import finish


def config(**switches):
    raw = load_settings().model_dump()
    raw["features"].update(switches)
    return Settings.model_validate(raw)


def build(*, rows=(ASSET_ROW,), **switches):
    return Agent(config(**switches), Reader([rows]).open, Fake([plan()]), Fake([sql()]),
                 memory=FakeMemory(), summarizer=Fake(['{"facts":["answer"]}']))


def client_for(agent):
    return TestClient(create_app(agent), base_url="http://127.0.0.1", headers={"X-DB-Agent": "1"})


@pytest.mark.parametrize("invalid", [{"memory": "false"}, {"followups": 0}, {"summarizer": None},
                                     {"verification": False}, {"validate_sql": False}])
def test_strict_switches_and_mandatory_safety(invalid):
    with pytest.raises(ValidationError):
        config(**invalid)


def test_config_rejects_ambiguous_or_incomplete_startup(tmp_path):
    directory = shutil.copytree(ROOT / "config", tmp_path / "config")
    path = directory / "features.json"
    original = path.read_text()
    path.write_text('{"memory":true,"memory":false}')
    with pytest.raises(ConfigurationError, match="duplicate"):
        load_settings(directory)
    path.write_text(original)
    db = directory / "database_config.json"
    db.write_text(json.dumps({"historian": load_settings().databases.historian.model_dump()}))
    with pytest.raises(ConfigurationError, match="database_config.json.memory"):
        load_settings(directory)
    path.write_text(config(memory=False).features.model_dump_json())
    assert load_settings(directory).databases.memory is None
    rules = load_settings().tools.model_dump()
    rules["execute_sql"]["enabled"] = False
    (directory / "tools_config.json").write_text(json.dumps(rules))
    with pytest.raises(ConfigurationError, match="execute_sql"):
        load_settings(directory)


def test_injected_settings_revalidated():
    cfg = config()
    for invalid in (cfg.features.model_copy(update={"memory": 0}), Features.model_construct()):
        with pytest.raises(ValidationError):
            Agent(cfg.model_copy(update={"features": invalid}), None, None)


def test_feature_diagnostics_use_effective_config_and_no_secrets(monkeypatch, capsys):
    cfg = config(memory=False, result_cache=False, retrieval=False)
    monkeypatch.setattr(main, "load_settings", lambda path: cfg)
    monkeypatch.setattr(main, "load_secrets", lambda: pytest.fail("unexpected credential access"))
    assert main.main(["--feature-enabled", "memory"]) == 1
    assert main.main(["--feature-enabled", "sql_generator"]) == 0
    assert main.main(["--features"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["features"]["followups"] and not report["features"]["csv_export"]
    assert set(report["nodes"]) == set(GRAPH_NODES) - {"recall", "retrieve"}
    assert set(report["tools"]) == {"execute_sql", "resolve_asset", "resolve_measurement", "lookup_values"}


def test_disabled_features_remove_nodes_clients_tools_and_storage():
    flags = {key: False for key in Features.model_fields}
    agent = build(**flags)
    assert agent.results is agent.memory is None
    assert list(agent.clients) == ["planner"]
    assert set(agent.tools) == {"resolve_asset", "resolve_measurement", "lookup_values", "execute_sql"}
    actual = ask(agent)
    assert actual.steps == ("route", "plan", "ground", "validate_sql", "execute", "publish")
    assert set(agent.workflow.get_graph().nodes) == {START, END, *actual.steps}
    assert actual.status == "ok" and actual.verification.outcome == "grounded"
    assert [t.tool for t in actual.tools] == ["execute_sql"]
    assert actual.sql == actual.grounding.read.reference()
    assert actual.preview.rows == (ASSET_ROW,) and actual.summary is None
    assert "result_id" not in actual.public() and "csv_bytes" not in actual.public()
    payload, = agent.clients["planner"].seen
    assert set(payload["sources"]) == set(agent.knowledge.catalog.tables) and not payload["terms"]
    assert ask(agent, "DELETE FROM lntds_assets").status == "rejected"
    assert ask(agent, "Run it again").status == "clarification"
    with pytest.raises(ToolError, match="disabled"):
        asyncio.run(agent.ask(ASSETS, session=SessionKey.new()))


@pytest.mark.parametrize(("flag", "node", "tool"), [
    ("memory", "recall", "manage_memory"), ("retrieval", "retrieve", "search_schema"),
    ("sql_generator", "generate", None), ("summarizer", "summarize", None),
])
def test_switches_independently_remove_one_node(flag, node, tool):
    agent = build(**{flag: False})
    assert set(agent.workflow.get_graph().nodes) == {START, END, *GRAPH_NODES} - {node}
    answer = ask(agent)
    assert answer.status == "ok" and node not in answer.steps
    assert bool(answer.summary) == (flag != "summarizer")
    if tool:
        gate = ToolSession(agent.settings, None, permissions=frozenset({"memory_only", "catalog_read"}),
                           memory=FakeMemory())
        assert tool not in gate.registry
        call = ToolCall(name=tool, arguments={})
        with pytest.raises(ToolError, match="disabled"):
            gate.preflight(call)
        with pytest.raises(ToolError, match="disabled"):
            asyncio.run(gate.dispatch(call))
        assert gate.evidence[0].outcome == "disabled"


def test_tool_policy_can_only_reduce_features():
    raw = config().model_dump()
    for name in ("manage_memory", "search_schema", "lookup_values"):
        raw["tools"][name]["enabled"] = False
    agent = Agent(Settings.model_validate(raw), None, None)
    assert not agent.features.memory and not agent.features.followups and not agent.features.retrieval
    assert set(agent.tools) == {"execute_sql", "resolve_asset", "resolve_measurement"}


def test_no_followups_keeps_transcript_without_replaying_last_read():
    agent = build(followups=False)
    key = SessionKey.new()
    first = asyncio.run(agent.ask(ASSET_SQL, session=key))
    second = asyncio.run(agent.ask("Run it again", session=key))
    assert first.status == "ok" and first.revision == 1
    assert second.status == "clarification" and not second.calls and not second.sql
    assert len(agent.memory.turns) == 1


@pytest.mark.parametrize("stage", ["plan", "sql"])
def test_recovery_disabled_prevents_extra_calls(stage):
    planner = Fake(["{}" if stage == "plan" else plan(), plan()])
    agent = Agent(config(recovery=False), None, planner, Fake([sql("DELETE FROM lntds_assets"), sql()]))
    answer = ask(agent)
    assert answer.status == "failed" and answer.reason == "recovery_disabled"
    assert not answer.replans and not answer.repairs and not answer.table
    assert len(answer.calls) == (1 if stage == "plan" else 2)
    assert answer.recoveries[0].action == "stop" and answer.recoveries[0].stage == stage
    assert all(t.tool != "execute_sql" for t in answer.tools)


def test_summary_failure_without_recovery_keeps_verified_rows():
    agent = build(recovery=False)
    agent.clients["summarizer"] = Fake(['{"facts":["unverified"]}'])
    answer = ask(agent)
    assert answer.reason == "summary_unavailable" and not answer.summary and not answer.recoveries
    assert answer.preview.rows == (ASSET_ROW,) and answer.verification.outcome == "grounded"


def test_invalid_evidence_still_stops_with_all_features_disabled():
    agent = build(**{key: False for key in Features.model_fields}, rows=[(1, *ASSET_ROW[1:])])
    answer = ask(agent)
    assert answer.status == "failed" and answer.verification.outcome == "rejected"
    assert answer.steps[-1] == "execute" and not answer.table and not answer.preview


def test_bootstrap_skips_optional_profiles_and_credentials(monkeypatch):
    raw = config(memory=False, sql_generator=False, summarizer=False).model_dump()
    del raw["databases"]["memory"], raw["llm"]["sql_generator"], raw["llm"]["summarizer"]
    cfg = Settings.model_validate(raw)
    secrets = Secrets(PLANNER_API_KEY="fake-key")
    seen = []

    @asynccontextmanager
    async def source(db, credentials):
        assert db == cfg.databases.historian and credentials is secrets
        yield object()

    async def inventory(conn, name):
        return {}

    for module in (bootstrap, main):
        monkeypatch.setattr(module, "inspect_historian", source)
        monkeypatch.setattr(module, "read_inventory", inventory)
        monkeypatch.setattr(module, "check_inventory", lambda *args: None)
    monkeypatch.setattr(bootstrap, "load_secrets", lambda: secrets)
    monkeypatch.setattr(bootstrap, "build_llm_client", lambda profile, key=None, **opts: seen.append(profile) or Fake([]))
    agent = asyncio.run(bootstrap.local_agent(settings=cfg))
    assert seen == [cfg.llm.planner, cfg.llm.select("route")] and agent.memory is None
    assert set(agent.clients) == {"route", "planner"}
    asyncio.run(main.check_databases(cfg, secrets))
    with pytest.raises(ConfigurationError, match="disabled"):
        main.check_llm(cfg, secrets, "sql_generator")


def test_memory_pool_does_not_reopen_historian_and_still_rejects_alias(monkeypatch):
    opened = []

    def pool(role, config, credentials):
        opened.append(role)
        return object()

    @asynccontextmanager
    async def verified(pool, config):
        yield ("5432", 1)

    monkeypatch.setattr(connection, "_pool", pool)
    monkeypatch.setattr(connection, "_verified_pool", verified)

    async def connect(identity):
        backend = PostgresMemory(config(), Secrets(), historian_identity=identity)
        async with backend.database() as db:
            assert not hasattr(db, "historian")

    asyncio.run(connect(("5433", 2)))
    with pytest.raises(connection.DatabaseError, match="same PostgreSQL"):
        asyncio.run(connect(("5432", 1)))
    assert opened == ["memory", "memory"]


@pytest.mark.parametrize("option", [{"setup_memory": True}, {"session_file": "session"},
                                    {"csv": "file.csv"}, {"page": 2}])
def test_invalid_cli_options_stop_before_credentials(option, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: config(memory=False, result_cache=False))
    monkeypatch.setattr(cli, "load_secrets", lambda: pytest.fail("read credentials"))
    args = dict(setup_memory=False, session_file=None, csv=None, page=1)
    assert asyncio.run(cli.run(SimpleNamespace(**(args | option)))) == 1


def test_stateless_api_removes_history_and_isolates_browser_results():
    agent = build(memory=False)
    with client_for(agent) as client:
        flags = client.get("/api/health").json()["features"]
        assert not flags["memory"] and not flags["followups"]
        for path in ("sessions", "conversation"):
            assert client.get("/api/" + path).status_code == 404
        assert client.post("/api/session").status_code == 404
        result = finish(client, ASSETS)
        assert result["status"] == "ok" and BROWSER not in client.cookies and COOKIE not in client.cookies
        owner = client.cookies[OWNER]
        assert owner not in json.dumps(result) and all(c.expires is None for c in client.cookies.jar)
        job = "/api/queries/" + result["id"]
        path = "/api/results/" + result["result_id"]
        assert client.get(path + "/csv").is_success
        assert client.post(path + "/page", json={}).is_success
        client.cookies.clear()
        assert client.get(job).status_code == 401
        assert finish(client, "hello")["status"] == "greeting" and client.cookies[OWNER] != owner
        assert client.get(job).status_code == client.post(job + "/cancel").status_code == 404
        assert client.get(path + "/csv").status_code == client.post(path + "/page", json={}).status_code == 404


def test_export_off_preserves_cache_without_building_csv(monkeypatch):
    monkeypatch.setattr("backend.agent.results.export_table", lambda *a: pytest.fail("CSV built"))
    agent = build(memory=False, csv_export=False, rows=[ASSET_ROW]*12)
    with client_for(agent) as client:
        result = finish(client, ASSET_SQL)
        handle = result["result_id"]
        url = "/api/results/" + handle
        assert result["csv_bytes"] is None and result["total_pages"] == 2
        assert len(client.post(url + "/page", json={"page": 2}).json()["rows"]) == 2
        assert client.get(url + "/csv").status_code == 404
        with pytest.raises(ResultUnavailable):
            agent.results.download(handle, owner=client.cookies[OWNER])


def test_cache_off_has_one_bounded_preview_and_no_usage_logging(monkeypatch):
    logged = []
    monkeypatch.setattr("backend.jobs.log_usage", lambda *args: logged.append(args))
    agent = build(memory=False, result_cache=False, usage_logging=False, rows=[ASSET_ROW]*12)
    with client_for(agent) as client:
        assert not client.get("/api/health").json()["features"]["csv_export"]
        result = finish(client, ASSETS)
        assert result["status"] == "partial" and result["limit_reason"] == "preview_limit"
        assert len(result["rows"]) == 10 and result["returned_rows"] == 12
        assert not {"result_id", "csv_bytes", "summary"} & result.keys()
        assert not logged and agent.results is None
        assert client.get("/api/queries/" + result["id"]).json()["status"] == "expired"
        assert client.post("/api/results/fake/page", json={}).status_code == 404
        assert client.get("/api/results/fake/csv").status_code == 404
