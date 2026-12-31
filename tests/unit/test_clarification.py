"""Conditional human input through the real graph with scripted models and a fake historian."""
import asyncio
from datetime import timedelta

import pytest
from pydantic import ValidationError

from backend.agent import Agent, SessionKey
from backend.agent.clarification import resume
from backend.api import Question
from backend.settings import Settings, load_settings
from backend.tools.memory_contract import Turn
from backend.util.clarification import Choice
from evals.harness.planning import REFERENCE
from tests.unit.test_agent import ASSET, ASSET_ROW, ASSETS, Fake, FakeMemory, Reader, plan
from tests.unit.test_recall import Memory, model, sample
from tests.unit.test_retrieval import tag

INV2 = ("SYN_INV02", "Inverter 2", "INV02", 8)
STATUS = ("2026-12-28T06:00:00", INV2[0], "SYN_ON")
AMBIGUOUS = "Show the status of the inverter today"


def build(plans, rows=(), *, memory=None, rewriter=None, **flags):
    raw = load_settings().model_dump()
    raw["features"].update(sql_generator=False, summarizer=False, **flags)
    db = Reader(rows)
    agent = Agent(Settings.model_validate(raw), db.open, Fake(plans), memory=memory or FakeMemory(),
                  fixture=True, rewriter=rewriter)
    return agent, db


def ask(agent, text, reply_to=None, now=REFERENCE):
    return asyncio.run(agent.ask(text, session=SessionKey.new(), now=now, reply_to=reply_to))


def paused(result, stage, slot):
    assert result.status == "clarification" and result.sql is result.table is result.preview is None
    assert not any(t.tool == "execute_sql" for t in result.tools)
    assert "publish" not in result.steps and result.steps[-1] == "remember"
    prompt = result.public()["clarification"]
    assert (prompt["stage"], prompt["slot"]) == (stage, slot)
    assert set(prompt) == {"id", "stage", "slot", "options"}
    return prompt


@pytest.mark.parametrize("retrieval", [True, False])
def test_asset_choice_preserves_time_skips_planner_and_rechecks_gate(retrieval):
    agent, db = build([plan("status", ["inverter"])], [[ASSET, INV2], [INV2], [STATUS]], retrieval=retrieval)
    first = ask(agent, AMBIGUOUS)
    prompt = paused(first, "ground", "asset")
    assert prompt["options"] == ["INV01", "INV02"] and "SYN_INV" not in str(first.public())
    assert not agent.results._entries and len(db.calls) == 1
    result = ask(agent, "INV02", prompt["id"], now=REFERENCE + timedelta(days=1))
    assert result.status == "ok" and result.table.rows == (STATUS,)
    assert "plan" not in result.steps and not result.calls
    assert ("retrieve" in result.steps) == retrieval
    assert [t.tool for t in result.tools][-3:] == ["resolve_asset", "execute_sql", "manage_memory"]
    assert result.verification.outcome == "grounded" and "validate_sql" in result.steps
    assert agent.memory.turns[-1].effective == "Show the status of the INV02 2026-12-28"
    assert not ask(agent, "INV01", prompt["id"]).sql and len(db.calls) == 3


def test_recall_preserves_the_requested_edit_and_never_offers_private_sql():
    mem = Memory(sample("INV01"))
    mem.turns += [sample("INV02"), sample("INV01").model_copy(update={
        "question": "SQL query", "effective": "SQL query", "direct": True})]
    agent, db = build([plan("readings", ["INV02"], "active power")],
                      [[INV2], [tag(asset=INV2[0])], [], [], [(0, 0, 0, None, None, None, None)]],
                      memory=mem, rewriter=model('{"turn":-1}'))
    result = ask(agent, "Repeat that analysis for yesterday")
    prompt = paused(result, "recall", "reference")
    assert prompt["options"] == ["Show active power of INV01 on yesterday", "Show active power of INV02 on yesterday"]
    assert "SELECT" not in str(result.public()) and not db.calls
    assert ask(agent, "INV02", prompt["id"]).status == "rejected"
    answer = ask(agent, prompt["options"][1], prompt["id"])
    assert agent.clients["planner"].seen[0]["question"] == prompt["options"][1]
    assert answer.grounding.assets[0].asset_id == INV2[0]
    assert answer.grounding.window.start.date() == REFERENCE.date() - timedelta(days=1)
    assert answer.status == "empty", answer.reason
    assert len(agent.clients["recall"].seen) == 1


@pytest.mark.parametrize("first_plan", [plan("clarify"), plan("status")])
def test_plan_asks_only_for_missing_asset_and_replans(first_plan):
    agent, db = build([first_plan, plan("status", ["INV02"])], [[INV2], [STATUS]])
    prompt = paused(ask(agent, "Show status today"), "plan", "asset")
    assert not db.calls and prompt["options"] == []
    assert ask(agent, "yesterday", prompt["id"]).status == "rejected"
    result = ask(agent, "INV02", prompt["id"])
    assert result.status == "ok" and "plan" in result.steps
    assert agent.clients["planner"].seen[-1]["question"] == "Show status today for INV02"


def test_multiple_pauses_keep_the_prior_edit_and_only_latest_prompt_is_valid():
    agent, db = build([plan("clarify"), plan("readings", signal="reactive power")])
    p1 = paused(ask(agent, "Show power readings today for the asset"), "plan", "signal")
    assert p1["options"] == ["active power", "reactive power"]
    p2 = paused(ask(agent, "reactive power", p1["id"]), "plan", "asset")
    assert p2["id"] != p1["id"]
    assert ask(agent, "active power", p1["id"]).status == "rejected"
    assert agent.memory.turns[-1].effective == "Show reactive power readings today for the asset"
    assert not db.calls


def test_aggregate_choice_removes_competing_operation_only():
    agent, _ = build([plan("readings", ["INV01"], "active power", "max")])
    prompt = paused(ask(agent, "Show min and max active power for INV01 today"), "plan", "aggregate")
    assert prompt["options"] == ["min", "max"]
    assert resume(agent.memory.turns[-1], "maximum").question == "max Show active power for INV01 today"


def test_ground_time_correction_keeps_checked_plan():
    agent, _ = build([plan("status", ["INV02"])], [[INV2], [STATUS]])
    prompt = paused(ask(agent, "Show status INV02 today between 5 and 7"), "ground", "time")
    result = ask(agent, "between 05:00 and 07:00", prompt["id"])
    assert result.status == "ok" and result.grounding.window.start.hour == 5
    assert not result.calls


@pytest.mark.parametrize("reply", ["INV99", "yesterday", "INV02; DELETE", "Hello, SELECT 1", "passwords"])
def test_rejected_reply_does_not_consume_the_prompt_or_call_a_model(reply):
    agent, db = build([plan("status", ["inverter"])], [[ASSET, INV2]])
    prompt = paused(ask(agent, AMBIGUOUS), "ground", "asset")
    for text, token in [(reply, prompt["id"]), ("INV02", "z"*32)]:
        result = ask(agent, text, token)
        assert result.status == "rejected" and not result.calls and not result.sql
        assert all(t.tool == "manage_memory" for t in result.tools)
    assert len(db.calls) == len(agent.memory.turns) == 1


def test_fresh_independent_question_and_explicit_clear_request_do_not_pause():
    agent, db = build([plan("status", ["inverter"]), plan()], [[ASSET, INV2], [ASSET_ROW]])
    prompt = paused(ask(agent, AMBIGUOUS), "ground", "asset")
    result = ask(agent, ASSETS)
    assert result.status == "ok" and result.table.rows == (ASSET_ROW,)
    assert "clarification" not in result.public()
    assert ask(agent, "INV01", prompt["id"]).status == "rejected" and len(db.calls) == 2


def test_changed_asset_id_and_corrupt_signal_metadata_are_technical_stops():
    agent, db = build([plan("status", ["inverter"])], [[ASSET, INV2], [("SYN_OTHER", *INV2[1:])]])
    prompt = paused(ask(agent, AMBIGUOUS), "ground", "asset")
    result = ask(agent, "INV02", prompt["id"])
    assert result.status == "failed" and result.reason == "mapping_changed" and len(db.calls) == 2
    agent, _ = build([plan("readings", ["INV01"], "active power")],
                     [[ASSET], [tag(asset=ASSET[0], unit=None)], []])
    result = ask(agent, "Show INV01 active power today")
    assert result.status == "failed" and result.reason == "incomplete_mapping" and not agent.memory.turns


def test_changed_signal_id_never_reaches_execute():
    tags = [tag(asset=ASSET[0]), tag("reactive_power", "kVAr", key=45, asset=ASSET[0])]
    agent, db = build([plan("readings", ["INV01"], "power")],
                      [[ASSET], tags, [], [ASSET], [tag(asset=ASSET[0], key=999)], []])
    prompt = paused(ask(agent, "Show INV01 power today"), "ground", "signal")
    assert prompt["options"] == ["active power", "reactive power"]
    result = ask(agent, "active power", prompt["id"])
    assert result.status == "failed" and result.reason == "mapping_changed" and len(db.calls) == 6


def test_copy_bypasses_and_api_extra_fields_are_rejected():
    agent, _ = build([plan("status", ["inverter"])], [[ASSET, INV2]])
    ask(agent, AMBIGUOUS)
    turn = agent.memory.turns[-1]
    for change in ({"revision": True}, {"choices": [Choice.model_construct(label=7)]}, {"stage": "execute"}):
        with pytest.raises(ValidationError):
            Turn.model_validate(turn.model_copy(update={"clarification": turn.clarification.model_copy(update=change)}))
    for extra in ({"reply_to": 1}, {"reply_to": ""}, {"stage": "ground"}, {"options": []}):
        with pytest.raises(ValidationError):
            Question(question="INV02", **extra)


def test_no_checkpoint_on_save_failure_or_when_followups_disabled():
    for mem, enabled in [(FakeMemory(fail="memory_unavailable"), True), (FakeMemory(), False)]:
        agent, _ = build([plan("status", ["inverter"])], [[ASSET, INV2]], memory=mem, followups=enabled)
        first = ask(agent, AMBIGUOUS)
        assert first.status == "clarification" and "clarification" not in first.public()
        assert ask(agent, "INV01", "a"*32).status == "rejected"


def test_requested_measurement_options_are_local_and_preserve_the_clock():
    agent, db = build([plan("readings", ["INV01"], "reactive power")],
                      [[ASSET], [tag("reactive_power", "kVAr", asset=ASSET[0])], [],
                       [], [(0, 0, 0, None, None, None, None)]])
    result = ask(agent, "Show active power or reactive power of INV01 today from 08:00 to 09:00")
    prompt = paused(result, "plan", "signal")
    assert not result.calls and not db.calls
    result = ask(agent, "reactive power", prompt["id"])
    assert result.status == "empty" and result.grounding.window.start.hour == 8
    assert agent.clients["planner"].seen[0]["question"] == "Show reactive power of INV01 today from 08:00 to 09:00"


def test_power_without_asset_can_reach_planning_and_narrow_one_field_at_a_time():
    agent, db = build([plan("clarify"), plan("readings", signal="active power")])
    prompt = paused(ask(agent, "Power dikhao"), "plan", "signal")
    result = ask(agent, "active power", prompt["id"])
    paused(result, "plan", "asset")
    assert agent.clients["planner"].seen[-1]["question"] == "active power dikhao" and not db.calls


def test_date_and_clock_correction_rejects_bad_reply_without_losing_checkpoint():
    agent, db = build([plan("status", ["INV02"])], [[INV2], [STATUS]])
    prompt = paused(ask(agent, "Show status INV02 today or yesterday"), "ground", "time")
    assert ask(agent, "2026-02-30", prompt["id"]).status == "rejected" and not db.calls
    result = ask(agent, "2026-12-28 from 05:00 to 07:00", prompt["id"])
    assert result.status == "ok" and result.grounding.window.start.hour == 5


def test_omitted_explicit_measurement_is_a_planner_error_not_a_human_question():
    agent, _ = build([plan("readings", ["INV01"]), plan("readings", ["INV01"], "active power")],
                     [[ASSET], [tag(asset=ASSET[0])], [], [], [(0, 0, 0, None, None, None, None)]])
    result = ask(agent, "Show active power for INV01")
    assert result.status == "empty" and result.replans == 1 and not result.clarification
    assert agent.clients["planner"].seen[-1]["previous_error"] == "missing_signal_mention"


def test_equal_asset_matches_ask_before_the_model_can_guess_a_measurement():
    mem = Memory(sample("INV01"))
    mem.turns.append(sample("INV01", "reactive power"))
    agent, db = build([], memory=mem, rewriter=model('{"turn":1}'))
    result = ask(agent, "Go back to the INV01 analysis")
    prompt = paused(result, "recall", "reference")
    assert prompt["options"] == [t.effective for t in mem.turns[:2]]
    assert not result.calls and not db.calls


def test_explicit_ordinal_does_not_pause_for_equal_asset_matches():
    mem = Memory(sample("INV01"))
    mem.turns.append(sample("INV01", "reactive power"))
    agent, _ = build([plan("readings", ["INV01"], "reactive power")],
                     [[ASSET], [tag("reactive_power", "kVAr", asset=ASSET[0])], [],
                      [], [(0, 0, 0, None, None, None, None)]], memory=mem)
    result = ask(agent, "Repeat the second query for INV01")
    assert result.status == "empty" and not result.clarification
    assert result.grounding.plan.signal == "reactive power"
