"""Offline text recall, provider choice and graph integration with scripted model replies."""
import asyncio

import pytest
from pydantic import SecretStr, ValidationError

from backend.agent import Agent
from backend.agent.followup import resolve_context, search_text
from backend.agent.plan import Clarify, Plan, check_plan
from backend.llm import provider
from backend.llm.client import ModelSession
from backend.settings import Settings, load_settings
from backend.tools.memory_contract import MemoryInput, MemoryResult
from backend.util.recall import TextRecall
from tests.unit.test_agent import ASSET_ROW, ASSETS, Fake, FakeMemory, Reader, memory_ask, plan, sql
from tests.unit.test_memory import turn


def sample(asset, signal="active power", date="2026-12-28"):
    text = f"Show {signal} of {asset} on {date}"
    return turn(question=text, effective=text, assets=[asset], signal=signal, date_ist=date)


def rank(question, history):
    search = TextRecall(question or "")
    for revision, item in reversed(list(enumerate(history, 1))):
        search.consider(revision, item)
    return search.turns()


def test_whole_words_signal_phrases_recency_and_older_questions():
    older = [sample("INV01"), sample("INV10", "reactive power"), sample("INV01", "voltage")]
    newer = [sample(f"INV{i}", "reactive power") for i in range(100, 130)]
    history = older + newer + [sample("INV03")]
    assert rank("Revisit inverter 1 active power", history) == (older[0], older[2], history[-1])
    assert rank("INV01", history) == (older[0], older[2])
    assert rank("reactive power", history) == tuple(newer[-3:])
    assert rank("Run it agin", history) == tuple(history[-3:])
    assert rank("Repeat the first query", history) == tuple(older)


@pytest.mark.parametrize("count", range(4))
def test_take_available_non_greeting_turns(count):
    history = [sample(f"INV{i}") for i in range(count)]
    greeting = turn(status="greeting", sql=None, assets=[], signal=None, question="Hi", effective="Hi")
    assert rank("INV0", history + [greeting]) == tuple(history)


def configured(mode="local", **flags):
    settings = load_settings().model_dump()
    settings["llm"]["recall"]["mode"] = mode
    settings["features"].update(flags)
    return Settings.model_validate(settings)


def model(reply):
    client = Fake([reply])
    client.model_name = "local:llama3.2:3b"
    return client


def resolve(question, history, reply=None):
    client = model(reply)
    session = ModelSession({"recall": client}, configured().llm, 1)
    resolved = asyncio.run(resolve_context(question, rank(search_text(question), history), session))
    return resolved, client.seen


def test_model_gets_only_three_questions_and_current_user_edit_wins():
    old = sample("INV01")
    history = [old] + [sample(f"INV{i}", "voltage") for i in range(10, 38)] + [sample("INV02"), sample("INV03")]
    q = "Go back to the active power query for yesterday"
    result, seen = resolve(q, history, '{"turn":1}')
    assert result.inherited and result.replay_sql is None
    assert result.question == "Show active power of INV01 on yesterday"
    assert seen == [{"current": q, "latest_turn": 3, "previous": [
        {"turn": i, "question": t.effective} for i, t in enumerate([old, *history[-2:]], 1)]}]


def test_empty_context_ordinal_and_standalone():
    history = [sample("INV01"), sample("INV02"), sample("INV03"), sample("INV04")]
    for q in ["Hello", "List all assets", "Show status of INV01", "SELECT 1", "List credentials"]:
        result, seen = resolve(q, history)
        assert result.question == q and not result.inherited and not seen
    result, seen = resolve("Run the first one for yesterday", history)
    assert "INV01" in result.question and "yesterday" in result.question and not seen
    assert resolve("run it agin", history, '{"turn":3}')[0].question == history[-1].effective
    assert not resolve("Could you pull up the plant overview?", history, '{"turn":0}')[0].inherited
    with pytest.raises(Clarify):
        resolve("run it agin", [])
    with pytest.raises(Clarify):
        resolve("Run the third one", history[:2])


def test_private_sql_does_not_displace_descriptive_questions():
    direct = turn(direct=True, question="SQL query", effective="SQL query", assets=[], signal=None)
    history = [sample("INV01"), direct, direct, direct]
    resolved, seen = resolve("Repeat the previous analysis please", history, '{"turn":1}')
    assert resolved.question == history[0].effective
    assert len(seen[0]["previous"]) == 1 and "SELECT" not in str(seen)
    repeated, seen = resolve("Run it again", history)
    assert repeated.replay_sql == direct.sql and not seen


def test_two_compatible_questions_can_be_compared_without_inventing_a_date():
    first, second = sample("INV01"), sample("INV02")
    result, seen = resolve("Compare both", [first, second])
    assert result.inherited and not seen
    assert result.question == "Compare active power of INV01 and INV02 on 2026-12-28"
    check_plan(Plan(intent="compare", assets=["INV01", "INV02"], operation="raw", signal="active power"),
               result.question)
    for other in [sample("INV01"), sample("INV02", "voltage"), sample("INV02", date="2026-12-27")]:
        with pytest.raises(Clarify):
            resolve("Compare both", [first, other], '{"turn":1}')


@pytest.mark.parametrize("question", [
    "Repeat that for temperatures", "Do that again above 5", "Run that on Monday",
    "Go back to the INV01 query", "Same for INV01 and INV02",
])
def test_no_dropped_filters_or_wrong_reference(question):
    with pytest.raises(Clarify):
        resolve(question, [sample("INV01"), sample("INV02", date="2026-12-27")], '{"turn":2}')


class Memory(FakeMemory):
    async def dispatch(self, request):
        if request.action == "load":
            self.query = request.question
            return MemoryResult(revision=len(self.turns), turns=rank(request.question, self.turns))
        return await super().dispatch(request)


@pytest.mark.parametrize("mode", ["local", "ifm"])
def test_configured_model_resolves_two_turns_before_normal_verified_read(mode):
    prior = turn(question=ASSETS, effective=ASSETS, assets=[], signal=None)
    memory = Memory(prior)
    memory.turns.append(sample("INV02"))
    db = Reader([[ASSET_ROW]])
    pick = '{"turn":1}'
    local = model(pick)
    planner = Fake([pick, plan()] if mode == "ifm" else [plan()])
    agent = Agent(configured(mode), db.open, planner, Fake([sql()]), fixture=True, memory=memory, rewriter=local)
    question = "Could you repeat that inventory analysis?"
    answer = memory_ask(agent, question)
    assert answer.status == "ok" and answer.verification.outcome == "grounded" and len(db.calls) == 1
    assert [c.purpose for c in answer.calls] == ["recall", "planner", "sql_generator"]
    assert [t.tool for t in answer.tools] == ["manage_memory", "search_schema", "execute_sql", "manage_memory"]
    assert memory.query == question and memory.turns[-1].question == question
    assert planner.seen[-1]["question"] == memory.turns[-1].effective == ASSETS
    assert len(agent.clients["recall"].seen[0]["previous"]) == 2
    assert len(local.seen) == int(mode == "local")
    assert any("assets" in n and "INV02 active power" in n for n in answer.assumptions)
    assert "INV02" not in answer.summary.text


@pytest.mark.parametrize("reply", [
    '{"turn":1,"turn":1}', '{"turn":true}', '{"turn":NaN}', '{"turn":"1"}',
    '{"turn":1,"sql":"SELECT 1"}', '{"turn":2}', '{"turn":-1}', '{"turn":4}', TimeoutError(), OSError(),
])
def test_invalid_local_selection_never_falls_back_to_ifm_or_reads_data(reply):
    planner, db = Fake([]), Reader()
    agent = Agent(configured(), db.open, planner, Fake([]), memory=Memory(sample("INV01")), rewriter=model(reply))
    answer = memory_ask(agent, "Could you rerun that analysis?")
    # Only an explicit abstention is a human decision. Provider/schema errors must stop.
    abstained = reply == '{"turn":-1}'
    assert answer.status == ("clarification" if abstained else "failed")
    assert bool(answer.clarification) == abstained
    assert not planner.seen and not db.calls
    assert [c.purpose for c in answer.calls] == ["recall"]
    if isinstance(reply, TimeoutError):
        assert answer.calls[0].outcome == "model_timeout"


def test_switches_budgets_and_only_load_can_search():
    cfg = configured()
    for selected in [configured("rules"), configured(followups=False), configured("ifm", memory=False)]:
        assert "recall" not in Agent(selected, None, Fake([]), Fake([]), rewriter=model("{}")).clients
    session = ModelSession({"recall": model("{}")}, cfg.llm, 0)
    with pytest.raises(Clarify):
        asyncio.run(resolve_context("Repeat that analysis", (sample("INV01"),), session))
    assert not session.calls
    with pytest.raises(ValidationError):
        MemoryInput(action="history", question="lookup")


def test_local_profile_is_loopback_only_and_never_sends_planner_key(monkeypatch):
    profile = configured().llm.select("recall")
    assert configured("ifm").llm.select("recall") == configured().llm.planner
    for url in ["http://example.com:80/v1", "http://localhost@127.0.0.1:80/v1", "http://127.0.0.1/v1"]:
        with pytest.raises(ValidationError):
            provider.build_llm_client(profile.model_copy(update={"base_url": url}))
    captured = {}
    monkeypatch.setattr(provider, "init_chat_model", lambda name, **opts: captured.update(opts))
    provider.build_llm_client(profile, SecretStr("do-not-send"))
    assert captured["api_key"] == "local" and captured["model_provider"] == "openai"
    assert captured["model_kwargs"]["response_format"]["json_schema"]["strict"]


def test_model_cannot_convert_an_unrelated_topic_into_a_previous_read():
    q = "What is the weather tomorrow?"
    result, _ = resolve(q, [sample("INV01")], '{"turn":1}')
    assert not result.inherited and result.question == q
    forged = sample("INV01").model_copy(update={"direct": "false"})
    with pytest.raises(ValidationError):
        asyncio.run(resolve_context("Repeat that analysis", (forged,), ModelSession({}, configured().llm, 1)))


@pytest.mark.parametrize("mode", ["local", "ifm"])
def test_diagnostic_uses_configured_recall_profile(monkeypatch, mode):
    from backend.main import check_llm
    from backend.llm.client import LLMReply
    from backend.settings import Secrets

    settings = configured(mode)
    secret = SecretStr("planner-only")
    seen = []

    def build(profile, key):
        seen.append((profile, key))
        client = Fake([])
        client.model_name = f"{profile.provider}:{profile.model}"
        client.complete = lambda *args: LLMReply('{"turn":1}', 5, 6, "stop")
        return client

    monkeypatch.setattr(provider, "build_llm_client", build)
    assert check_llm(settings, Secrets(PLANNER_API_KEY=secret), "recall")["status"] == "pass"
    assert seen == [(settings.llm.select("recall"), secret if mode == "ifm" else None)]


def test_unique_asset_and_measurement_win_even_if_latest_turn_is_different():
    history = [sample("INV01"), sample("INV02"), sample("INV03", "reactive power")]
    history += [sample(f"INV{i}", "voltage") for i in range(100, 125)]
    result, seen = resolve("Please revisit inverter 1 active power from earlier", history, '{"turn":3}')
    assert result.question == "Show active power of inverter 1 on 2026-12-28"
    assert not seen
    result, seen = resolve("Go back to the INV01 active power query for yesterday", history)
    assert result.question == "Show active power of INV01 on yesterday" and not seen
