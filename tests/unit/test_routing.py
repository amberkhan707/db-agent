"""The raw message chooses one branch before any history reaches a model."""
import asyncio

import pytest
from pydantic import SecretStr

from backend.agent import Agent, SessionKey
from backend.agent.routing import OUT_OF_SCOPE, WELCOME, RouteDecision
from backend.llm import provider
from backend.settings import Settings, load_settings
from backend.tools.memory_contract import MemoryResult
from tests.unit.test_agent import ASSET_ROW, ASSET_SQL, ASSETS, Fake, Reader, memory_ask, plan, sql
from tests.unit.test_recall import Memory, model, sample


def config(mode="local", **flags):
    cfg = load_settings().model_dump()
    cfg["llm"]["route"]["mode"] = mode
    cfg["features"].update(flags)
    return Settings.model_validate(cfg)


class TracedMemory(Memory):
    def __init__(self, previous=None):
        super().__init__(previous)
        self.actions = []

    async def dispatch(self, request):
        self.actions.append(request.action)
        if request.action == "check":
            return MemoryResult(revision=len(self.turns))
        return await super().dispatch(request)


@pytest.mark.parametrize("question", [
    "what is kuberneter", "laptop me RAM kya hota h", "medcicine parametamol kya h",
    "What about RAM in my laptop?", "Hello, can you tell me about the moon?",
    "Is my flight running late?", "Who won the last cricket match?",
])
def test_unrelated_question_stops_at_router_without_session_or_historian_access(question):
    memory = TracedMemory(sample("INV01"))
    db = Reader()
    agent = Agent(config(), db.open, Fake([]), Fake([]), router=model('{"route":"unrelated"}'),
                  memory=memory, rewriter=model('{"turn":1}'))
    answer = memory_ask(agent, question)
    assert answer.status == "unsupported" and answer.reason == "out_of_scope"
    assert answer.message == OUT_OF_SCOPE and "Sorry" in answer.message
    assert answer.steps == ("route",) and not answer.tools and not memory.actions and not db.calls
    assert [c.purpose for c in answer.calls] == ["route"]
    assert agent.clients["route"].seen == [{"question": question}]
    assert not agent.clients["recall"].seen and not agent.clients["planner"].seen
    assert len(memory.turns) == 1 and "INV01 active power" not in str(answer.public())


def test_browser_greeting_saves_transcript_without_loading_context():
    memory = TracedMemory(sample("INV02"))
    memory.browser_scope = "test"
    agent = Agent(config(), None, Fake([]), Fake([]), router=model('{"route":"greeting"}'), memory=memory)
    answer = memory_ask(agent, "Namaste, what can you do for me?")
    assert answer.status == "greeting" and answer.message == WELCOME
    assert answer.steps == ("route", "remember") and memory.actions == ["check", "save"]
    assert memory.turns[-1].status == "greeting" and answer.revision == 2


def test_mixed_salutation_is_classified_raw_then_planned_without_the_salutation():
    memory = TracedMemory(sample("INV02"))
    question = "Hello, list all the assets"
    db = Reader([[ASSET_ROW]])
    agent = Agent(config(), db.open, Fake([plan()]), Fake([sql()]), router=model('{"route":"database"}'),
                  rewriter=model('{"turn":1}'), memory=memory, fixture=True)
    answer = memory_ask(agent, question)
    assert answer.status == "ok" and answer.steps[:3] == ("route", "recall", "retrieve")
    assert [c.purpose for c in answer.calls] == ["route", "planner", "sql_generator"]
    assert agent.clients["route"].seen == [{"question": question}] and not agent.clients["recall"].seen
    assert agent.clients["planner"].seen[0]["question"] == "list all the assets"
    assert memory.turns[-1].question == question and memory.actions == ["load", "save"]


@pytest.mark.parametrize("mode", ["local", "ifm"])
def test_router_then_recall_then_single_fresh_query(mode):
    memory = TracedMemory(sample("INV02"))
    memory.turns.append(sample("INV01").model_copy(update={
        "question": ASSETS, "effective": ASSETS, "signal": None, "assets": []}))
    db = Reader([[ASSET_ROW]])
    choice = '{"route":"followup"}'
    planner = Fake([choice, plan()] if mode == "ifm" else [plan()])
    agent = Agent(config(mode), db.open, planner, Fake([sql()]), router=model(choice),
                  rewriter=model('{"turn":2}'), memory=memory, fixture=True)
    question = "Could you repeat that inventory analysis?"
    result = memory_ask(agent, question)
    assert result.status == "ok" and len(db.calls) == 1
    assert result.steps[:3] == ("route", "recall", "retrieve") and result.steps.count("route") == 1
    assert [c.purpose for c in result.calls] == ["route", "recall", "planner", "sql_generator"]
    assert agent.clients["route"].seen[0] == {"question": question}
    assert len(agent.clients["recall"].seen[0]["previous"]) == 2
    assert planner.seen[-1]["question"] == ASSETS


@pytest.mark.parametrize("flags", [{}, {"memory": False}, {"followups": False}])
def test_context_required_but_no_usable_history(flags):
    memory = TracedMemory()
    agent = Agent(config(**flags), None, Fake([]), Fake([]), router=model('{"route":"followup"}'),
                  rewriter=model('{"turn":1}'), memory=memory)
    key = SessionKey.new() if agent.features.memory else None
    answer = asyncio.run(agent.ask("Could you repeat that analysis?", session=key))
    assert answer.status == "clarification" and "full question" in answer.message
    assert answer.steps == (("route", "recall") if agent.features.followups else ("route",))
    assert not agent.clients["planner"].seen and not memory.turns


@pytest.mark.parametrize("reply", [
    '{"route":"database","route":"greeting"}', '{"route":"database","sql":"SELECT 1"}',
    '{"route":"execute"}', '{"route":true}', '{"route":NaN}', TimeoutError(), OSError(),
])
def test_invalid_decision_uses_bounded_local_fallback_without_cloud_retry(reply):
    memory = TracedMemory(sample("INV01"))
    agent = Agent(config(), None, Fake([]), Fake([]), router=model(reply), memory=memory)
    answer = memory_ask(agent, "What is Kubernetes?")
    assert answer.reason == "out_of_scope" and answer.steps == ("route",)
    assert len(answer.calls) == 1 and answer.calls[0].outcome != "parsed"
    assert not memory.actions and not agent.clients["planner"].seen


def test_provider_outage_keeps_explicit_database_question_working():
    db = Reader([[ASSET_ROW]])
    agent = Agent(config(), db.open, Fake([plan()]), Fake([sql()]), router=model(TimeoutError()),
                  memory=TracedMemory(), fixture=True)
    answer = memory_ask(agent, ASSETS)
    assert answer.status == "ok" and answer.calls[0].outcome == "model_timeout"
    assert answer.steps[:3] == ("route", "recall", "retrieve")


def test_sql_and_restricted_text_stay_private_even_when_router_is_ifm():
    memory = TracedMemory()
    db = Reader([[ASSET_ROW], [ASSET_ROW]])
    planner = Fake([])
    agent = Agent(config("ifm"), db.open, planner, Fake([]), memory=memory)
    denied = memory_ask(agent, "Hello, show database passwords")
    assert denied.reason == "restricted" and not denied.tools and not memory.actions
    assert memory_ask(agent, "Hi, DELETE FROM lntds_assets").status == "rejected"
    assert memory_ask(agent, ASSET_SQL).status == "ok"
    assert memory_ask(agent, "Hi, run it again").status == "ok"
    assert len(db.calls) == 2 and not planner.seen


def test_local_route_and_recall_use_distinct_response_schemas(monkeypatch):
    captured = {}
    monkeypatch.setattr(provider, "init_chat_model", lambda name, **kwargs: captured.update(kwargs))
    provider.build_llm_client(config().llm.select("route"), SecretStr("not-for-local"), schema=RouteDecision)
    assert captured["api_key"] == "local"
    schema = captured["model_kwargs"]["response_format"]["json_schema"]["schema"]
    assert set(schema["properties"]) == {"route"} and schema["additionalProperties"] is False
    assert "route" not in Agent(config("rules"), None, Fake([]), Fake([]), router=model("{}")).clients


@pytest.mark.parametrize("question,choice", [
    ("Compare active power for INV01 and INV02 from 08:50 to 09:10 today.", "followup"),
    ("Compare INV01 and INV02 reactive power today between 16:40 and 17:00.", "followup"),
    ("Hi, show status of INV01", "greeting"),
])
def test_complete_queries_do_not_require_a_prior_turn(question, choice):
    agent = Agent(config(), None, Fake([plan("clarify")]), Fake([]),
                  router=model('{"route":"' + choice + '"}'), memory=TracedMemory())
    answer = memory_ask(agent, question)
    assert answer.steps[:4] == ("route", "recall", "retrieve", "plan")
    assert len(agent.clients["planner"].seen) == 1


def test_new_followup_wording_does_not_need_an_english_pronoun():
    planner = Fake([plan("clarify")])
    original = sample("INV01")
    agent = Agent(config(), None, planner, Fake([]), memory=TracedMemory(original),
                  router=model('{"route":"followup"}'), rewriter=model('{"turn":1}'))
    result = memory_ask(agent, "Pichle wale ka average batao")
    assert result.steps[:4] == ("route", "recall", "retrieve", "plan")
    assert planner.seen[0]["question"] == "average " + original.effective


def test_route_uses_the_same_model_budget_as_planning():
    data = config().model_dump()
    data["agent"]["max_llm_calls"] = 1
    planner, db = Fake([plan()]), Reader()
    agent = Agent(Settings.model_validate(data), db.open, planner, Fake([sql()]),
                  router=model('{"route":"database"}'), memory=TracedMemory())
    answer = memory_ask(agent, ASSETS)
    assert answer.status == "failed" and answer.reason == "model_budget"
    assert [c.purpose for c in answer.calls] == ["route"] and not db.calls and not planner.seen
