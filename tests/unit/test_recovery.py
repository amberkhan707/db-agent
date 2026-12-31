"""Request-wide fault injection with fake model clients and fake read-only cursors."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from psycopg import errors
from pydantic import ValidationError

from backend.agent import Agent
from backend.agent.recovery import RetryPolicy
from backend.settings import Settings, load_settings
from backend.tools import ToolCall, ToolError, ToolSession
from tests.unit.test_agent import ASSET_ROW, ASSET_SQL, Fake, FakeMemory, Reader, ask, memory_ask, plan, sql


def settings(**limits):
    raw = load_settings().model_dump()
    raw["agent"].update({"retry_backoff_ms": 1, **limits})
    return Settings.model_validate(raw)


class TemporaryReader(Reader):
    def __init__(self, faults):
        super().__init__([[ASSET_ROW]])
        self.faults = list(faults)
        self.opens = 0

    @asynccontextmanager
    async def open(self):
        self.opens += 1
        if self.faults:
            raise self.faults.pop(0)
        yield self


class ProviderResponse(Exception):
    def __init__(self, status, delay=False):
        super().__init__("private service response")
        self.status_code = status
        self.response = SimpleNamespace(headers={"Retry-After": "60"} if delay else {})


@pytest.mark.parametrize("stage", ["plan", "sql", "execute"])
def test_same_temporary_fault_with_and_without_recovery(stage):
    for enabled in (False, True):
        cfg = settings().model_dump()
        cfg["features"]["recovery"] = enabled
        memory = FakeMemory()
        planner = Fake([ProviderResponse(503), plan()] if stage == "plan" else [plan()])
        generator = Fake([ConnectionError(), sql()] if stage == "sql" else [sql()])
        reader = TemporaryReader([TimeoutError()] if stage == "execute" else [])
        agent = Agent(Settings.model_validate(cfg), reader.open, planner, generator, fixture=True, memory=memory)
        answer = memory_ask(agent, "List all assets")
        if enabled:
            assert answer.status == "ok" and answer.table.rows == (ASSET_ROW,)
            assert len(memory.turns) == 1 and len(agent.results._entries) == 1
            assert [(item.stage, item.action) for item in answer.recoveries] == [(stage, "retry")]
        else:
            assert answer.status == "failed" and answer.table is answer.preview is None
            assert not memory.turns and not agent.results._entries


@pytest.mark.parametrize("error", [errors.QueryCanceled, errors.InsufficientPrivilege, errors.InvalidPassword])
def test_server_cancellation_or_denied_access_is_final(error):
    reader = TemporaryReader([error("private error")])
    answer = ask(Agent(settings(), reader.open, None), ASSET_SQL)
    assert answer.status == "failed" and reader.opens == 1 and not answer.recoveries
    assert answer.reason == ("read_cancelled" if error == errors.QueryCanceled else "permission_denied")
    assert "private error" not in repr(answer.tools) + str(answer.public())


def test_timeout_of_a_running_worker_does_not_start_a_duplicate(monkeypatch):
    class Expired:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            raise TimeoutError

        def expired(self):
            return True

    monkeypatch.setattr(asyncio, "timeout", lambda *args: Expired())
    planner = Fake([plan()])
    answer = ask(Agent(settings(), None, planner, Fake([])))
    assert answer.status == "failed" and answer.reason == "model_timeout"
    assert len(planner.seen) == 1 and not answer.recoveries


def test_backoff_is_shared_between_generation_and_planning_with_no_duplicate_save():
    reader = TemporaryReader([])
    memory = FakeMemory()
    agent = Agent(settings(), reader.open, Fake([ProviderResponse(503), plan()]),
                  Fake([TimeoutError(), sql()]), fixture=True, memory=memory)
    r = memory_ask(agent, "List all assets")
    assert r.status == "ok" and r.table.rows == (ASSET_ROW,)
    assert [(a.stage, a.action, a.reason, a.delay_ms) for a in r.recoveries] == [
        ("plan", "retry", "provider_busy", 1), ("sql", "retry", "model_timeout", 2)]
    assert [a.outcome for a in r.calls] == ["provider_busy", "parsed", "model_timeout", "parsed"]
    assert r.calls[0].metrics is r.calls[2].metrics is None
    assert r.replans == r.repairs == 0 and len(memory.turns) == reader.opens == 1
    assert "private service" not in str(r.public()) + repr(r.calls)


@pytest.mark.parametrize("exc", [ProviderResponse(401), ProviderResponse(403),
                                 ProviderResponse(429, delay=True), RuntimeError("private service response")])
def test_permanent_failure_or_provider_delay_never_blindly_retried(exc):
    r = ask(Agent(settings(), None, Fake([exc, plan()]), Fake([sql()])))
    assert r.status == "failed" and len(r.calls) == 1 and not r.recoveries
    assert "private service" not in r.message and "model" in r.message


@pytest.mark.parametrize("active,budget,expected", [(False, 8, 1), (True, 1, 1), (True, 8, 3)])
def test_backoff_obeys_switch_and_both_budgets(active, budget, expected):
    cfg = settings(max_llm_calls=budget).model_dump()
    cfg["features"]["recovery"] = active
    agent = Agent(Settings.model_validate(cfg), None, Fake([ConnectionError()] * 4), Fake([]))
    r = ask(agent)
    assert r.status == "failed" and len(r.calls) == expected and r.recoveries[-1].action == "stop"
    assert len(r.recoveries) == expected and r.reason == "provider_transient"


def test_read_retry_goes_through_runtime_gate_and_saves_once():
    reader = TemporaryReader([ConnectionResetError("secret"), TimeoutError("secret")])
    memory = FakeMemory()
    agent = Agent(settings(), reader.open, Fake([plan()]), Fake([sql()]), fixture=True, memory=memory)
    answer = memory_ask(agent, "List all assets")
    assert answer.status == "ok" and reader.opens == 3 and len(memory.turns) == 1
    assert [x.outcome for x in answer.tools if x.tool == "execute_sql"] == ["read_transient", "timeout", "ok"]
    assert len(answer.calls) == 2 and [r.delay_ms for r in answer.recoveries] == [1, 2]
    assert "secret" not in repr(answer.tools) + str(answer.public())


def test_no_budget_reset_between_provider_and_historian():
    reader = TemporaryReader([TimeoutError(), TimeoutError()])
    agent = Agent(settings(), reader.open, Fake([ConnectionError(), plan()]), Fake([sql()]))
    r = ask(agent)
    assert r.status == "failed" and reader.opens == 2 and r.reason == "timeout"
    assert [a.action for a in r.recoveries] == ["retry", "retry", "stop"]
    assert not r.preview and not agent.results._entries


def test_bad_data_and_tool_exhaustion_do_not_reopen_database():
    cfg = settings().model_dump()
    cfg["tools"]["execute_sql"]["max_attempts"] = 1
    for config, fault in [(settings(), ValueError("secret")), (Settings.model_validate(cfg), TimeoutError())]:
        reader = TemporaryReader([fault])
        r = ask(Agent(config, reader.open, None), ASSET_SQL)
        assert r.status == "failed" and reader.opens == len(r.tools) == 1
        assert all(a.action != "retry" for a in r.recoveries)


def test_both_queries_must_pass_the_gate_before_either_can_read():
    reader = TemporaryReader([])
    for limit, expected in [(1, "tool_budget"), (2, "plan_mismatch")]:
        cfg = settings().model_dump()
        cfg["tools"]["execute_sql"]["max_attempts"] = limit
        gate = ToolSession(Settings.model_validate(cfg), reader.open, permissions=frozenset({"historian_read"}))
        good = ToolCall(name="execute_sql", arguments={"sql": ASSET_SQL})
        gate.preflight(good, expected_sql=ASSET_SQL)
        changed = ToolCall(name="execute_sql", arguments={"sql": "SELECT asset_id FROM lntds_assets"})
        with pytest.raises(ToolError, match=expected):
            asyncio.run(gate.dispatch(changed, prior_sql=ASSET_SQL, expected_sql=ASSET_SQL))
        assert reader.opens == 0 and [t.attempt for t in gate.evidence] == [1, 2]
        assert all(t.outcome == expected for t in gate.evidence)


@pytest.mark.parametrize("limit,expected_opens", [(3, 1), (4, 2)])
def test_failed_pair_is_only_repeated_as_a_whole_with_sufficient_budget(limit, expected_opens):
    cfg = settings().model_dump()
    cfg["tools"]["execute_sql"]["max_attempts"] = limit
    config = Settings.model_validate(cfg)
    reader = TemporaryReader([ConnectionResetError("secret")])
    reader.data = iter([[ASSET_ROW], [ASSET_ROW]])
    gate = ToolSession(config, reader.open, permissions=frozenset({"historian_read"}))
    call = ToolCall(name="execute_sql", arguments={"sql": ASSET_SQL})
    policy = RetryPolicy(config.agent, True, [])

    async def run():
        return await policy.run("execute", lambda: gate.dispatch(call, prior_sql=ASSET_SQL, expected_sql=ASSET_SQL),
                                lambda: gate.can_attempt("execute_sql", 2))

    if limit == 3:
        with pytest.raises(ToolError, match="read_transient"):
            asyncio.run(run())
    else:
        result = asyncio.run(run())
        assert result.table.rows == result.prior.rows == (ASSET_ROW,)
    assert reader.opens == expected_opens and len(gate.evidence) == 2 * expected_opens


def test_cancellation_during_backoff_is_final():
    async def scenario():
        entered = asyncio.Event()
        calls = []

        async def work():
            calls.append(1)
            entered.set()
            raise ToolError("timeout")

        policy = RetryPolicy(settings(retry_backoff_ms=1000).agent, True, [])
        task = asyncio.create_task(policy.run("execute", work, lambda: True))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == [1]

    asyncio.run(scenario())


@pytest.mark.parametrize("change", [dict(max_transient_retries=4), dict(max_transient_retries=True),
                                    dict(retry_backoff_ms=0), dict(retry_backoff_ms=1001)])
def test_retry_limits_are_hard_bounded(change):
    with pytest.raises(ValidationError):
        settings(**change)
