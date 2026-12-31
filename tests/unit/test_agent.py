"""Offline model and cursor fixtures. No environment keys, provider or real server."""
import asyncio
from contextlib import asynccontextmanager
import json
import re
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.agent import Agent
from backend.agent.plan import Clarify, Plan, check_plan, time_window
from backend.agent.queries import Read
from backend.database.catalog import load_knowledge
from backend.llm.client import LLMReply
from backend.settings import Settings, load_settings
from backend.tools import ToolCall, ToolError, ToolSession
from evals.harness.planning import REFERENCE, QUESTIONS

ASSETS = "List down all the assets?"
ASSET_SQL = "SELECT asset_id,asset_name,asset_alias,location,is_virtual FROM lntds_assets ORDER BY asset_id"
ASSET = ("SYN_INV01", "Inverter 1", "INV01", 8)
ASSET_ROW = (*ASSET[:3], "local", "N")


def plan(intent="assets", assets=(), signal=None, operation="raw"):
    return json.dumps(dict(intent=intent, assets=assets, signal=signal, operation=operation))


def sql(text=ASSET_SQL):
    return json.dumps({"sql": text})


class Fake:
    model_name = "openai:IFM/K2-Horizon-375B-A23B"

    def __init__(self, replies):
        self.replies = iter(replies)
        self.seen = []

    def complete(self, system, user):
        self.seen.append(json.loads(user))
        value = next(self.replies)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, LLMReply):
            return value
        return LLMReply(value, 10, 5, "stop")


class Reader:
    def __init__(self, batches=()):
        self.data = iter(batches)
        self.calls = []
        self.description = [SimpleNamespace(name=k) for k in ("asset_id", "asset_name", "asset_alias", "location", "is_virtual")]

    @asynccontextmanager
    async def open(self):
        yield self

    @asynccontextmanager
    async def cursor(self, **kwargs):
        yield self

    async def execute(self, statement, params=None):
        if params:
            self.calls.append((statement, params))
            self.rows = next(self.data)
            # Like psycopg, report the compiled projection even on an empty read.
            self.description = [SimpleNamespace(name=name) for name in
                                re.findall(r' AS "([^"]+)"', statement.partition(" FROM ")[0])]

    async def __aiter__(self):
        for row in self.rows:
            yield row


def build(plans=(), drafts=(), batches=(), *, fixture=True, **limits):
    settings = load_settings().model_dump()
    settings["agent"].update(limits)
    db = Reader(batches)
    return Agent(Settings.model_validate(settings), db.open, Fake(plans), Fake(drafts), fixture=fixture), db


def ask(agent, question=ASSETS):
    return asyncio.run(agent.ask(question, now=REFERENCE))


def test_real_graph_steps_and_accounting():
    agent, db = build([plan()], [sql()], [[ASSET_ROW]])
    stages = []
    answer = asyncio.run(agent.ask(ASSETS, now=REFERENCE, progress=stages.append))
    assert answer.status == "ok" and answer.table.rows == (ASSET_ROW,)
    assert tuple(stages) == answer.steps == ("route", "retrieve", "plan", "ground", "generate",
                                             "validate_sql", "execute", "publish", "summarize")
    assert [c.purpose for c in answer.calls] == ["planner", "sql_generator"]
    assert answer.verification.outcome == "grounded" and not answer.recoveries
    assert sum(c.metrics.input_tokens for c in answer.calls) == 20
    assert len(db.calls) == 1 and answer.repairs == answer.replans == 0
    assert "SYN_INV01" not in str(agent.clients["sql_generator"].seen)


@pytest.mark.parametrize(("q", "expected"), [
    ("Hello!", "greeting"), ("Weather forecast tomorrow", "unsupported"),
    ("List database passwords", "unsupported"), ("DELETE FROM lntds_assets", "rejected"),
    ("SELECT * FROM lntds_assets", "rejected"), ("SELECT asset_password FROM lntds_assets", "rejected"),
])
def test_early_routes_without_inference_or_query(q, expected):
    agent, db = build()
    answer = ask(agent, q)
    assert answer.status == expected and not answer.calls and not db.calls


def test_user_select_uses_gate_without_models():
    agent, db = build(batches=[[ASSET_ROW]])
    answer = ask(agent, ASSET_SQL)
    assert answer.status == "ok" and not answer.calls and len(db.calls) == 1
    assert [t.tool for t in answer.tools] == ["execute_sql"]
    assert answer.verification.outcome == "structure_only" and not answer.recoveries


@pytest.mark.parametrize("bad", [
    "{}", "not JSON", '{"intent":"assets","intent":"assets"}', plan()[:-1] + ',"extra":true}',
    '{"intent":"assets","assets":[],"signal":null,"operation":NaN}', plan("assets", [7]),
    plan("assets", ["invented"]), plan("assets", operation="count"),
])
def test_replan_on_invalid_or_ungrounded_plan(bad):
    agent, db = build([bad, plan()], [sql()], [[ASSET_ROW]])
    answer = ask(agent)
    assert answer.status == "ok" and answer.replans == 1 and len(db.calls) == 1
    assert len(answer.calls) == 3 and len(answer.tools) == 2


def test_model_copy_and_construct_are_revalidated():
    p = Plan.model_validate(json.loads(plan()))
    for invalid in (p.model_copy(update={"assets": [True]}), Plan.model_construct(intent="readings")):
        with pytest.raises(ValidationError):
            Plan.model_validate(invalid)


def test_invalid_replans_stop_before_database():
    agent, db = build(["{}"]*10)
    r = ask(agent)
    assert r.status == "failed" and r.reason == "replan_limit"
    assert r.replans == 2 and len(r.calls) == 3 and not db.calls
    assert [r.action for r in r.recoveries] == ["replan", "replan", "stop"]
    assert r.recoveries[-1].reason == "invalid_plan_json" and r.verification is None
    assert r.steps == ("route", "retrieve", "plan", "plan", "plan")


def test_global_budget_stops_before_scheduling_a_replan():
    agent, db = build([plan("events"), plan()], max_llm_calls=1)
    answer = ask(agent)
    assert answer.reason == "model_budget" and answer.replans == 0 and not db.calls
    assert answer.steps == ("route", "retrieve", "plan")
    assert [(r.action, r.reason) for r in answer.recoveries] == [("stop", "assets_scope_mismatch")]


@pytest.mark.parametrize("draft", [
    sql("SELECT asset_id FROM lntds_assets"), sql(ASSET_SQL+" DESC"),
    sql("SELECT asset_password FROM lntds_assets"),
    '{"sql":"SELECT x","sql":"SELECT y"}', '{"sql":123}',
    LLMReply(sql(), 10, 5, "length"),
])
def test_repair_before_execution(draft):
    agent, db = build([plan()], [draft, sql()], [[ASSET_ROW]])
    r = ask(agent)
    assert r.status == "ok" and r.repairs == 1 and len(r.calls) == 3 and len(db.calls) == 1
    assert agent.clients["sql_generator"].seen[-1]["previous_error"]
    assert "asset_password" not in str(agent.clients["sql_generator"].seen)
    assert [t.tool for t in r.tools] == ["search_schema", "execute_sql"]
    assert [x.action for x in r.recoveries] == ["repair_sql"] and r.steps.count("generate") == 2


def test_repeated_sql_failure_and_global_budget():
    agent, db = build([plan()], ["{}"]*9)
    answer = ask(agent)
    assert answer.reason == "repair_limit" and answer.repairs == 3 and len(answer.calls) == 5
    assert not db.calls
    agent, db = build([plan()], ["{}"]*9, max_llm_calls=2)
    answer = ask(agent)
    assert answer.reason == "model_budget" and len(answer.calls) == 2 and not db.calls
    assert answer.recoveries[-1].action == "stop" and answer.repairs == 0


def test_provider_error_is_sanitized_and_usage_unknown():
    agent, db = build([RuntimeError("provider secret detail")])
    answer = ask(agent)
    assert answer.reason == "provider_error" and answer.calls[0].metrics is None
    assert not answer.recoveries and answer.verification is None
    assert "secret detail" not in repr(answer) and not db.calls


def test_valid_but_wrong_time_window_and_wrong_asset_cannot_execute():
    reader = Reader()
    session = ToolSession(load_settings(), reader.open, permissions=frozenset({"historian_read"}))
    expected = "SELECT asset_id FROM lntds_analog_data WHERE asset_id='INV01' AND record_timestamp >= '2026-12-28'"
    session.preflight(ToolCall(name="execute_sql", arguments={"sql": expected}), expected_sql=expected)
    for changed in (expected.replace("INV01", "INV02"), expected.replace("28", "27"), expected.replace(">=", "<")):
        with pytest.raises(ToolError, match="plan_mismatch"):
            asyncio.run(session.dispatch(ToolCall(name="execute_sql", arguments={"sql": changed}), expected_sql=expected))
    assert len(session.evidence) == 3 and not reader.calls


def test_ambiguous_asset_abstains_before_sql():
    agent, db = build([plan("status", ["inverter"])], batches=[[ASSET, ("SYN_INV02", "Inverter 2", "INV02", 8)]])
    r = ask(agent, "What is the status of the inverter?")
    assert r.status == "clarification" and len(r.calls) == 1 and len(db.calls) == 1
    assert r.tools[-1].result_status == "ambiguous"


def test_no_implicit_fixture_status_in_normal_mode():
    agent, db = build([plan("status", ["INV01"])], batches=[[ASSET]], fixture=False)
    r = ask(agent, "Show the status of INV01")
    assert r.status == "clarification" and "communication" in r.message and len(db.calls) == 1


def test_ungrounded_signal_abstains_before_query():
    agent, db = build([plan("readings", ["INV01"], "frequency")], batches=[[ASSET], [], []])
    r = ask(agent, "Analog frequency of INV01")
    assert r.status == "clarification" and len(r.calls) == 1
    assert all(t.tool != "execute_sql" for t in r.tools) and len(db.calls) == 3


def test_empty_is_not_fabricated_zero():
    agent, _ = build([plan()], [sql()], [[]])
    r = ask(agent)
    assert r.status == "empty" and r.table.rows == () and not r.repairs


def test_query_scope_and_isolated_parallel_sessions():
    async def scenario():
        agent, db = build([plan(), plan()], [sql(), sql()], [[ASSET_ROW], [ASSET_ROW]])
        results = await asyncio.gather(agent.ask(ASSETS), agent.ask(ASSETS))
        assert len(db.calls) == 2
        for answer in results:
            assert len(answer.calls) == 2 and [t.attempt for t in answer.tools] == [1, 2]
    asyncio.run(scenario())


@pytest.mark.parametrize(("q", "start", "end"), [
    (QUESTIONS["Q02"], "2026-12-28 16:00", "2026-12-28 17:00"),
    (QUESTIONS["Q05"], "2026-12-27 22:00", "2026-12-27 23:00"),
    (QUESTIONS["Q06"], "2026-12-28 06:00", "2026-12-28 12:00"),
    ("Yesterday from 23:30 to 00:15", "2026-12-27 23:30", "2026-12-28 00:15"),
    ("in the last 30 minutes", "2026-12-28 16:30", "2026-12-28 17:00"),
    ("since 3:15 pm", "2026-12-28 15:15", "2026-12-28 17:00"),
])
def test_time_ranges(q, start, end):
    rules = load_knowledge(load_settings().databases.historian).dictionary.rules
    window = time_window(q, REFERENCE, rules)
    assert window.start.isoformat(" ", timespec="minutes") == start
    assert window.end.isoformat(" ", timespec="minutes") == end


@pytest.mark.parametrize("q", ["from 29:00 to 30:00", "on 2026-02-30", "last week", "today and yesterday",
                               "last 0 readings", "between 4 and 5", "4pm to 5pm and 6pm to 7pm", "on 27 December"])
def test_unclear_dates_do_not_default_to_today(q):
    rules = load_knowledge(load_settings().databases.historian).dictionary.rules
    with pytest.raises(Clarify):
        time_window(q, REFERENCE, rules)


def test_first_on_without_previous_state_does_not_invent_transition():
    def draft():
        filters = [("asset_id", "=", "SYN_INV01"), ("measurement_id", "=", 42),
                   ("record_timestamp", ">=", "2026-12-28 00:00:00"),
                   ("record_timestamp", "<", "2026-12-29 00:00:00")]
        return sql(Read("lntds_discrete_data", ("record_timestamp", "asset_id", "measurement_id",
                   "measurement_value", "quality"), tuple(filters), "record_timestamp DESC").reference())
    tags = [("SYN_INV01", 8, 8, 42, "running", None, None, "Discrete", "state", v, s, None, None, None)
            for v, s in [(0, "OFF"), (1, "ON")]]
    agent, _ = build([plan("transitions", ["INV01"], operation="count")], [draft()],
                     [[ASSET], tags, [], [], [("2026-12-28T00:00:00", "SYN_INV01", 42, 1, 1)],
                      [(1, 1, 1, 1, 1, 1, "2026-12-28T00:00:00")]])
    r = ask(agent, "How many times was INV01 switched on today?")
    assert r.reason == "unknown_previous_state" and r.table is None


@pytest.mark.parametrize(("question","proposal"), [
    ("When was INV01 switched off?", plan("transitions", ["INV01"])),
    ("Measured value less than setpoint for INV01?", plan("setpoint", ["INV01"])),
    ("When was reactive power setpoint below measured power of INV01?", plan("setpoint", ["INV01"])),
    ("Show alarm notifications", plan("alarms")),
    ("Give me last month's latest snapshot for INV01 since yesterday", plan("snapshot", ["INV01"])),
    ("Which readings of INV01 are above 10?", plan("readings", ["INV01"])),
])
def test_unsupported_scope_does_not_silently_broaden(question, proposal):
    with pytest.raises(Clarify):
        check_plan(Plan.model_validate(json.loads(proposal)), question)


@pytest.mark.parametrize(("key","proposal"), [
    ("Q01", plan("status", ["invertor1"])), ("Q02", plan("alarms", operation="count")),
    ("Q03", plan()), ("Q04", plan("readings", ["invertor2"])),
    ("Q05", plan("readings", ["INV01"], "Reactive Power")),
    ("Q06", plan("compare", ["Inverter1", "inverter 2"], "Active power")),
    ("Q07", plan("transitions", ["statcom"], operation="count")),
    ("Q08", plan("setpoint", ["inverter1"])),
    ("Q09", plan("readings", ["INV01"], "reactive power","avg")),
    ("Q10", plan("events", operation="count")),
])
def test_reference_intents_remain_in_scope(key, proposal):
    check_plan(Plan.model_validate(json.loads(proposal)), QUESTIONS[key])
    rules = load_knowledge(load_settings().databases.historian).dictionary.rules
    time_window(QUESTIONS[key], REFERENCE, rules)


def test_partial_result_is_explicit():
    agent, _ = build([plan()], [sql()], [[ASSET_ROW, ASSET_ROW]], csv_max_bytes=125)
    r = ask(agent)
    assert r.status == "partial" and r.table.truncated


@pytest.mark.parametrize(("reply", "reason"), [
    ('{"facts":["answer"],"summary":"9001 assets"}', "invalid_selection"),
    ('{"facts":["answer","unsupported"]}', "invalid_selection"),
    ('{"facts":["answer","answer"]}', "invalid_selection"),
    ('{"facts":["answer"],"facts":["answer"]}', "invalid_selection"),
    ('{"facts":[NaN]}', "invalid_selection"),
    (RuntimeError("private detail"), "provider_error"),
    (TimeoutError("timeout details"), "model_timeout"),
    (LLMReply('{"facts":["answer"]}', 2, 1, "length"), "invalid_selection"),
])
def test_unverified_or_failed_summary_retains_table(reply, reason):
    agent, _ = build([plan()], [sql()], [[ASSET_ROW]])
    model = Fake([reply])
    agent.clients["summarizer"] = model
    result = ask(agent)
    assert result.status == "ok" and result.table.rows == (ASSET_ROW,)
    assert result.summary.source == "deterministic" and result.summary.reason == reason
    assert [(r.stage, r.action, r.reason) for r in result.recoveries] == [("summary", "fallback", reason)]
    assert result.summary.text == "Found 1 asset."
    assert "SYN_INV01" not in str(model.seen) and len(result.calls) == 3
    assert agent.results.download(result.preview.result_id, owner=result.owner)
    public = json.dumps(result.public())
    assert result.owner not in public and result.sql not in public and "private detail" not in public
    assert "recoveries" not in public and "verification" not in public


def test_summary_budget_counts_against_existing_question_budget():
    agent, _ = build([plan()], [sql()], [[ASSET_ROW]], max_llm_calls=2)
    model = Fake([])
    agent.clients["summarizer"] = model
    result = ask(agent)
    assert result.summary.reason == "model_budget" and not model.seen
    assert len(result.calls) == 2 and result.status == "ok"


@pytest.mark.parametrize("mode", ["empty", "partial", "context", "oversized_record"])
def test_skip_unusable_summary_inputs(mode):
    batches = {"empty": [[]], "partial": [[ASSET_ROW]*20], "context": [[ASSET_ROW]*600],
               "oversized_record": [[("x"*200, *ASSET_ROW[1:])]]}
    limit = 2_000_000 if mode == "context" else 150
    agent, _ = build([plan()], [sql()], batches[mode], csv_max_bytes=limit)
    model = Fake([])
    agent.clients["summarizer"] = model
    r = ask(agent)
    assert not model.seen and len(r.calls) == 2
    if mode == "empty":
        assert r.table.rows == () and r.status == "empty" and not r.summary
    elif mode == "oversized_record":
        assert r.status == "failed" and not r.preview and not r.table and r.reason == "record_limit"
    else:
        assert r.summary.source == "skipped"
        assert r.summary.reason == ("partial" if mode == "partial" else "context_limit")
        assert r.preview.csv_bytes <= limit


def test_public_answer_contains_only_first_page_and_no_access_key():
    rows = [(str(i), *ASSET_ROW[1:]) for i in range(13)]
    agent, _ = build([plan()], [sql()], [rows])
    agent.clients["summarizer"] = Fake(['{"facts":["answer"]}'])
    answer = asyncio.run(agent.ask(ASSETS, owner="private-scope"))
    output = answer.public()
    assert output["summary"] == "Found 13 assets." and answer.summary.source == "model_selected"
    assert len(output["rows"]) == 10 and output["returned_rows"] == 13
    assert "private-scope" not in json.dumps(output)
    assert len(agent.results.download(output["result_id"], owner="private-scope").splitlines()) == 14
    assert not {"sql", "owner", "tools", "grounding", "calls", "table"} & output.keys()


class FakeMemory:
    def __init__(self, previous=None, *, fail=""):
        self.turns = [previous] if previous else []
        self.fail = fail
        self.thread = "private-host-context"
        self.pending = None

    def bind(self, key, fixture):
        return self

    async def dispatch(self, request):
        from backend.tools.memory import MemoryErrorCode, MemoryResult
        if request.action == "load":
            if self.fail == "load":
                raise RuntimeError("private context")
            return MemoryResult(revision=len(self.turns), turns=tuple(self.turns[-1:]))
        assert request.action == "save"
        if self.fail:
            raise MemoryErrorCode(self.fail)
        self.turns.append(self.pending)
        return MemoryResult(revision=len(self.turns))


def memory_ask(agent, text):
    from backend.agent import SessionKey
    return asyncio.run(agent.ask(text, session=SessionKey.new(), now=REFERENCE))


def test_shared_workflow_keeps_memory_trace_and_budget_local_to_each_request(monkeypatch):
    from langgraph.graph import END, START, StateGraph
    from backend.agent import SessionKey
    from backend.agent.graph import GRAPH_NODES
    from backend.api import PROGRESS

    agent, db = build(batches=[[ASSET_ROW]])
    agent.memory = FakeMemory()
    assert set(agent.workflow.get_graph().nodes) == {START, END, *GRAPH_NODES}
    assert set(PROGRESS) == {*GRAPH_NODES, "remember"}

    def unexpected_compile(*args, **kwargs):
        pytest.fail("The shared graph should already be compiled")

    monkeypatch.setattr(StateGraph, "compile", unexpected_compile)

    async def scenario():
        trace = []
        saved, stateless = await asyncio.gather(
            agent.ask(ASSET_SQL, session=SessionKey.new(), progress=trace.append),
            agent.ask("Hello", owner="separate"),
        )
        assert saved.status == "ok" and saved.steps == tuple(trace)
        assert saved.steps[:2] == ("route", "recall") and saved.steps[-1] == "remember"
        assert [t.tool for t in saved.tools] == ["manage_memory", "execute_sql", "manage_memory"]
        assert stateless.status == "greeting" and stateless.steps == ("route",)
        assert stateless.owner == "separate" and stateless.owner != saved.owner
        assert not stateless.tools and not stateless.preview and stateless.revision is None
        rejected = await agent.ask(" DELETE FROM lntds_assets ")
        assert rejected.status == "rejected" and rejected.steps == ("route", "validate_sql")
        assert not rejected.calls and not rejected.tools and rejected.sql is None
        assert len(agent.memory.turns) == len(db.calls) == 1

    asyncio.run(scenario())


def test_replayed_sql_executes_fresh_query_and_never_stores_rows():
    agent, db = build(batches=[[ASSET_ROW], [("new-id", "New result", "alias", "location", "N")]])
    agent.memory = FakeMemory()
    result = memory_ask(agent, ASSET_SQL)
    again = memory_ask(agent, "Run it again")
    assert result.table.rows != again.table.rows and len(db.calls) == 2
    assert [t.tool for t in again.tools] == ["manage_memory", "execute_sql", "manage_memory"]
    assert again.steps[:2] == ("route", "recall") and again.steps[-1] == "remember"
    for turn in agent.memory.turns:
        assert turn.direct and turn.sql == ASSET_SQL
        assert "New result" not in turn.model_dump_json() and ASSET_SQL not in str(turn.public())
    assert result.owner not in str(result.public())


def test_pending_clarification_can_fill_asset_and_resolve_again():
    agent, db = build([plan("status", ["inverter"]), plan("status", ["INV02"])],
                      [sql("SELECT status_timestamp,asset_id,status_code FROM lntds_asset_status "
                           "WHERE asset_id='SYN_INV02' AND status_timestamp>='2026-12-28 00:00:00' "
                           "AND status_timestamp<'2026-12-29 00:00:00' ORDER BY status_timestamp DESC LIMIT 1")],
                      [[ASSET, ("SYN_INV02", "Inverter 2", "INV02", 8)],
                       [("SYN_INV02", "Inverter 2", "INV02", 8)],
                       [("2026-12-28T06:00:00", "SYN_INV02", "SYN_ON")]])
    agent.memory = FakeMemory()
    first = memory_ask(agent, "What is the status of the inverter?")
    assert first.status == "clarification" and not first.sql
    answer = memory_ask(agent, "INV02")
    assert answer.status == "ok" and answer.table.rows[0][1] == "SYN_INV02"
    assert len(db.calls) == 3 and agent.memory.turns[-1].effective.endswith("on 2026-12-28")


def test_previous_generated_sql_does_not_override_current_grounding():
    agent, db = build([plan(), plan()], [sql(), sql()], [[ASSET_ROW], [ASSET_ROW]])
    agent.memory = FakeMemory()
    assert memory_ask(agent, ASSETS).status == "ok"
    agent.memory.turns[-1] = agent.memory.turns[-1].model_copy(update={"sql": "SELECT asset_id FROM lntds_assets"})
    answer = memory_ask(agent, "Repeat")
    assert answer.status == "ok" and answer.repairs == 1 and answer.sql == ASSET_SQL and len(db.calls) == 2


def test_no_history_write_for_failed_restricted_and_greeting():
    agent, db = build()
    agent.memory = FakeMemory()
    for text in ("Hello", "Show passwords", "DELETE FROM lntds_assets", "What about INV02?", ASSETS):
        answer = memory_ask(agent, text)
        assert answer.status in {"greeting", "unsupported", "rejected", "clarification", "failed"}
    assert not agent.memory.turns and not db.calls


@pytest.mark.parametrize("failure", ["session_conflict", "session_unavailable", "session_idle"])
def test_concurrent_change_or_revocation_discards_answer(failure):
    agent, _ = build(batches=[[ASSET_ROW]])
    agent.memory = FakeMemory(fail=failure)
    answer = memory_ask(agent, ASSET_SQL)
    assert answer.status == "failed" and not answer.table and not answer.preview and not answer.summary
    assert not agent.results._entries


def test_memory_outage_does_not_silently_use_stale_context():
    agent, db = build(batches=[[ASSET_ROW]])
    agent.memory = FakeMemory(fail="load")
    result = memory_ask(agent, "Repeat")
    assert result.status == "failed" and result.reason == "memory_unavailable" and not db.calls
    agent.memory.fail = "memory_unavailable"
    result = memory_ask(agent, ASSET_SQL)
    assert result.status == "ok" and "not updated" in result.assumptions[-1]
    assert not agent.memory.turns


def test_one_request_uses_both_retry_budgets_and_fallback_without_extra_db_work(monkeypatch):
    from unittest.mock import Mock
    from backend.agent import summary
    from backend.api import PROGRESS

    facts = Mock(wraps=summary.facts_for)
    monkeypatch.setattr(summary, "facts_for", facts)
    agent, db = build([plan("events"), "{}", plan()],
                      [sql("SELECT asset_id FROM lntds_assets")]*3 + [sql()], [[ASSET_ROW]])
    agent.clients["summarizer"] = Fake(['{"facts":["answer","unverified"]}'])
    agent.memory = FakeMemory()
    result = memory_ask(agent, ASSETS)
    assert result.status == "ok" and result.summary.text == "Found 1 asset."
    assert result.replans == 2 and result.repairs == 3 and len(result.calls) == 8
    assert result.steps == ("route", "recall", "retrieve", "plan", "plan", "plan", "ground",
                            *(("generate", "validate_sql") * 4), "execute", "publish", "summarize", "remember")
    assert [r.action for r in result.recoveries] == ["replan"]*2 + ["repair_sql"]*3 + ["fallback"]
    assert result.recoveries[0].reason == "assets_scope_mismatch"
    assert agent.clients["planner"].seen[1]["previous_error"] == "assets_scope_mismatch"
    assert agent.clients["sql_generator"].seen[0]["previous_error"] == ""
    assert len(db.calls) == len(agent.memory.turns) == 1
    facts.assert_called_once_with(result.table, result.grounding)
    assert [t.tool for t in result.tools] == ["manage_memory", "search_schema", "execute_sql", "manage_memory"]
    assert "recoveries" not in agent.memory.turns[0].model_dump()
    assert set(result.steps) <= PROGRESS.keys()


@pytest.mark.parametrize("bad, reason", [
    (("2026-12-28T06:00:00", "SYN_INV02", "SYN_ON"), "asset_mismatch"),
    (("2026-12-29T00:00:00", "SYN_INV01", "SYN_ON"), "window_mismatch"),
    (("2026-12-28T06:00:00+00:00", "SYN_INV01", "SYN_ON"), "invalid_timestamp"),
    (("2026-12-28T06:00:00", "SYN_INV01", True), "unexpected_cell_type"),
])
def test_successful_read_with_untrusted_rows_fails_before_publication(bad, reason):
    query = ("SELECT status_timestamp,asset_id,status_code FROM lntds_asset_status "
             "WHERE asset_id='SYN_INV01' AND status_timestamp>='2026-12-28 00:00:00' "
             "AND status_timestamp<'2026-12-29 00:00:00' ORDER BY status_timestamp DESC LIMIT 1")
    agent, db = build([plan("status", ["INV01"])], [sql(query)], [[ASSET], [bad]])
    agent.memory = FakeMemory()
    agent.clients["summarizer"] = Fake([])
    result = memory_ask(agent, "Show the status of INV01 today")
    assert result.tools[-1].tool == "execute_sql" and result.tools[-1].outcome == "ok"
    assert result.status == "failed" and result.reason == result.verification.reason == reason
    assert result.verification.outcome == "rejected" and result.steps[-1] == "execute"
    assert "publish" not in result.steps and "remember" not in result.steps
    assert [(r.action, r.reason) for r in result.recoveries] == [("stop", reason)]
    assert result.table is result.summary is result.preview is None
    assert len(db.calls) == 2 and len(result.calls) == 2 and not agent.clients["summarizer"].seen
    assert not agent.results._entries and not agent.memory.turns and not agent.memory.pending
    assert set(result.public()) == {"status", "message", "assumptions"}
    assert reason not in str(result.public())


@pytest.mark.parametrize("question, wrong, expected", [
    ("How many times did STATCOM01 switch ON today?", plan("events", ["STATCOM01"], operation="count"),
     "transitions_scope_mismatch"),
    ("When was the active power setpoint below measured power for INV01 today?",
     plan("readings", ["INV01"], "active power"), "setpoint_scope_mismatch"),
    ("Show INV01 general events.", plan("status", ["INV01"]), "events_scope_mismatch"),
    ("Show the status of INV01.", plan("events", ["INV01"]), "status_scope_mismatch"),
    ("Show the latest measurement snapshot for INV01.", plan("status", ["INV01"]), "snapshot_scope_mismatch"),
    ("Show active power of INV01 today.", plan("events", ["INV01"]), "readings_scope_mismatch"),
])
def test_scope_mismatch_does_not_reach_historian(question, wrong, expected):
    agent, db = build([wrong], max_replans=0)
    result = ask(agent, question)
    assert result.reason == "replan_limit" and not db.calls and not result.replans
    assert result.recoveries[0].reason == expected and result.recoveries[0].action == "stop"
    assert [c.purpose for c in result.calls] == ["planner"]


@pytest.mark.parametrize("question, proposal", [
    ("Show active power setpoint for INV01.", plan("readings", ["INV01"], "active power setpoint")),
    ("Active power for INV01 and INV02 today.", plan("compare", ["INV01", "INV02"], "active power")),
    ("List OFF-to-ON transitions for STATCOM01.", plan("transitions", ["STATCOM01"])),
    ("Show the current reading for INV01.", plan("snapshot", ["INV01"])),
])
def test_scope_checks_preserve_supported_variants(question, proposal):
    check_plan(Plan.model_validate(json.loads(proposal)), question)


def test_alarm_switching_is_not_automatically_an_equipment_transition():
    agent, db = build([plan("transitions", ["INV01"], operation="count")])
    result = ask(agent, "How many times did the alarm for INV01 switch ON today?")
    assert result.status == "clarification" and "alarm trigger" in result.message
    assert not db.calls and not result.recoveries and not result.verification


def test_runtime_tool_rejection_after_preflight_never_enters_repair_loop(monkeypatch):
    original = ToolSession.dispatch

    async def dispatch(gate, call, **kwargs):
        if call.name == "execute_sql":
            # Simulate a different query reaching the runtime gate after valid preflight.
            call = ToolCall(name="execute_sql", arguments={"sql": "SELECT asset_id FROM lntds_assets"})
        return await original(gate, call, **kwargs)

    monkeypatch.setattr(ToolSession, "dispatch", dispatch)
    agent, db = build([plan()], [sql()])
    result = ask(agent)
    assert result.status == "failed" and result.reason == result.tools[-1].outcome == "plan_mismatch"
    assert result.steps[-1] == "execute" and not db.calls and not result.recoveries and not result.repairs


def test_cancelling_after_publish_discards_temporary_csv_without_memory_save(monkeypatch):
    from backend.agent import SessionKey
    from backend.agent.graph import _Run

    async def scenario():
        agent, _ = build(batches=[[ASSET_ROW]])
        agent.memory = FakeMemory()
        reached = asyncio.Event()

        async def block_summary(run, state):
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(_Run, "summarize", block_summary)
        task = asyncio.create_task(agent.ask(ASSET_SQL, now=REFERENCE, session=SessionKey.new()))
        await asyncio.wait_for(reached.wait(), 5)
        assert len(agent.results._entries) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not agent.results._entries and not agent.memory.turns

    asyncio.run(scenario())
