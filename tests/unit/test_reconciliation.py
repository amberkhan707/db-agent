"""Untrusted rows, incomplete controls and clock evidence. No model credentials."""
from dataclasses import replace
from datetime import datetime

import pytest

from backend.agent.queries import Read, UnreliableResult
from backend.agent.reconciliation import Totals
from backend.agent.verification import Review, verify_result
from backend.database.catalog import load_knowledge
from backend.tools.historian import TableResult
from tests.unit.test_agent import ASSET, FakeMemory, build, memory_ask, plan, sql
from tests.unit.test_verification import CFG, G, PLAN, READ, ROW, SCHEMA, TABLE, TAG

RULES = load_knowledge(CFG.databases.historian).dictionary.rules
STAMP = ROW[0]
NOW = datetime(2026, 12, 28, 10, 18)


def totals(samples=1, present=1, qualities=1, low=0., high=0., total=0., newest=STAMP):
    return TableResult(columns=tuple(Totals.model_fields),
                       rows=((samples, present, qualities, low, high, total, newest),),
                       truncated=False, payload_bytes=200)


def review(control, *, now=NOW, question="Show latest active power", fixture=False):
    return Review(question, now, RULES, fixture, control, [])


def checked(r, table=TABLE, g=G):
    return verify_result(g, table, None, SCHEMA, 4000000, review=r)


@pytest.mark.parametrize("control,reason", [
    (None, "missing_totals"),
    (totals().model_copy(update={"truncated": True}), "invalid_totals"),
    (totals(3, 2), "sample_count_mismatch"),
    (totals(1, 0), "invalid_totals"),
    (totals(low=1., high=1., total=1.), "sample_value_mismatch"),
    (totals(newest="2026-12-28T11:00:00"), "invalid_totals"),
    (totals().model_copy(update={"rows": ((True, 1, 1, 0., 0., 0., STAMP),)}), "invalid_evidence"),
])
def test_absent_or_untrustworthy_totals_are_rejected(control, reason):
    with pytest.raises(UnreliableResult, match=reason):
        checked(review(control))


def test_observed_nulls_and_zero_have_distinct_meanings():
    r = review(totals(1, 0, 0, None, None, None))
    table = TABLE.model_copy(update={"rows": ((*ROW[:3], None, None),)})
    assert checked(r, table) == table and r.reconciled
    assert "1 of 1" in r.notes[0] and "missing for 1" in r.notes[1]
    r = review(totals())
    assert checked(r).rows == (ROW,)
    assert any("no confirmed" in n for n in r.notes)
    r = review(totals(0, 0, 0, None, None, None, None))
    assert not checked(r, TABLE.model_copy(update={"rows": ()})).rows
    assert r.reconciled and not r.notes


@pytest.mark.parametrize("op,expected", [("avg", 4.), ("sum", 8.), ("min", 1.), ("max", 7.), ("count", 3)])
def test_aggregates_use_record_count_and_non_null_denominator(op, expected):
    control = totals(3, 2, 3, 1., 7., 8.)
    expr = "count(*) AS total" if op == "count" else f"{op}(measurement_value) AS value"
    g = replace(G, plan=PLAN.model_copy(update={"operation": op}), read=Read(READ.table, (expr,)))
    data = TableResult(columns=(expr.split()[-1],), rows=((expected,),), truncated=False, payload_bytes=30)
    assert checked(review(control), data, g) == data
    with pytest.raises(UnreliableResult, match="aggregate_mismatch"):
        checked(review(control), data.model_copy(update={"rows": ((expected + 1,),)}), g)


def test_stale_data_requires_verified_policy_and_historical_windows_are_not_live():
    g = replace(G, signals=(TAG.model_copy(update={"stale_timeout": 900, "interval_seconds": 300}),))
    r = review(totals())
    checked(r, g=g)
    assert any("unconfirmed" in n for n in r.notes) and not any("Stale" in n for n in r.notes)
    for policy in ("verified_periodic_ids", "verified_timeout_seconds_ids"):
        r = review(totals())
        r.rules = RULES.model_copy(update={policy: [10]})
        checked(r, g=g)
        assert any("Stale" in n for n in r.notes)
    r = review(totals(), fixture=True, question="What was the active power yesterday?")
    checked(r, g=g)
    assert not any("Stale" in n for n in r.notes)
    with pytest.raises(UnreliableResult, match="future_sample"):
        checked(review(totals(), now=NOW.replace(hour=9)), g=g)


def test_only_confirmed_cadence_gets_gap_warning_and_partial_data_stays_partial():
    newest = "2026-12-28T10:10:00"
    table = TABLE.model_copy(update={"rows": ((newest, *ROW[1:]), ROW)})
    g = replace(G, signals=(TAG.model_copy(update={"interval_seconds": 300}),))
    for fixture in (True, False):
        r = review(totals(2, 2, 2, newest=newest), fixture=fixture)
        assert checked(r, table, g) == table
        assert any("gaps" in n for n in r.notes) is fixture
    r = review(None)
    assert checked(r, table.model_copy(update={"truncated": True}), g).truncated
    assert not r.reconciled


def test_measurement_mismatch_never_publishes_cache_summary_or_turn():
    filters = (("asset_id", "=", ROW[1]), ("measurement_id", "=", 10),
               ("record_timestamp", ">=", "2026-12-28 00:00:00"), ("record_timestamp", "<", "2026-12-29 00:00:00"))
    tag = (ROW[1], 8, 8, 10, "active_power", None, None, "Analog", "kW", None, None, 300, None, 900)
    agent, _ = build([plan("readings", ["INV01"], "active power")],
                     [sql(replace(READ, filters=filters).reference())],
                     [[ASSET], [tag], [], [ROW], totals(total=1., high=1., low=1.).rows])
    agent.memory = FakeMemory()
    answer = memory_ask(agent, "Show INV01 active power today")
    assert answer.status == "failed" and answer.reason == "sample_value_mismatch"
    assert answer.verification.outcome == "rejected" and answer.steps[-1] == "execute"
    assert answer.table is answer.preview is answer.summary is None
    assert not agent.memory.turns and not agent.results._entries
    assert answer.tools[-1].statements == 2
    assert "measurement_value" not in str(answer.public())


def test_transition_phrases_retrieve_discrete_without_scope_expansion():
    from backend.tools.retrieval import _search_schema
    from backend.agent.plan import Plan, check_plan
    knowledge = load_knowledge(CFG.databases.historian)
    for phrase in ("turn ON", "switch ON", "turned ON"):
        question = f"How many times did INV01 {phrase} today from 06:00 to 06:15?"
        result = _search_schema({"question": question}, knowledge, CFG)
        assert result.tables[0].table == "lntds_discrete_data"
        check_plan(Plan(intent="transitions", assets=["INV01"], signal=None, operation="count"), question)


def test_unsupported_quality_filter_or_ambiguous_alarm_requires_clarification():
    from backend.agent.plan import Clarify, check_plan

    for question in ("Show good quality active power readings of INV01",
                     "Show INV01 active power where quality = 1",
                     "Show INV01 active power where quality=0",
                     "Show INV01 alarm notifications",
                     "How many times did INV01 turn ON during alarms?"):
        with pytest.raises(Clarify):
            check_plan(PLAN.model_copy(update={"operation": "count" if "How many" in question else "raw",
                                               "signal": None if "alarm" in question else "active power"}), question)


@pytest.mark.parametrize("prior_clock,now_minute,expected", [("09:40", 4, False), ("09:55", 18, False),
                                                           ("09:55", 4, True)])
def test_transition_needs_continuous_confirmed_history(prior_clock, now_minute, expected):
    from backend.tools.resolution import StateLabel

    tag = TAG.model_copy(update={"measurement_type": "Discrete", "measurement_name": "running", "uom": "state",
                                 "states": (StateLabel(value=0, label="OFF"), StateLabel(value=1, label="ON")),
                                 "interval_seconds": 300})
    read = replace(READ, table="lntds_discrete_data")
    g = replace(G, signals=(tag,), read=read, prior=replace(read, limit=2),
                plan=PLAN.model_copy(update={"intent": "transitions", "signal": None, "operation": "count"}))
    previous = TABLE.model_copy(update={"rows": ((f"2026-12-28T{prior_clock}:00", ROW[1], 10, 0, 1),)})
    data = TABLE.model_copy(update={"rows": ((*ROW[:3], 0, 1),)})
    evidence = review(totals(), fixture=True, now=NOW.replace(minute=now_minute))
    if expected:
        assert verify_result(g, data, previous, SCHEMA, 4000000, review=evidence).rows == ((0,),)
    else:
        with pytest.raises(UnreliableResult, match="incomplete_history"):
            verify_result(g, data, previous, SCHEMA, 4000000, review=evidence)
