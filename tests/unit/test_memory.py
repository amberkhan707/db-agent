"""Offline session, storage boundary, and follow-up contracts."""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.agent.__main__ import _read_key, _save
from backend.agent.followup import resolve_followup
from backend.agent.plan import Clarify
from backend.settings import Settings, load_settings
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.memory import MemoryAccess, MemoryResult, SessionKey, Turn
from evals.harness.memory import offline


def turn(**kwargs):
    data = dict(question="Show active power of INV01", effective="Show active power of INV01 on 2026-12-28",
                assets=["INV01"], signal="active power", status="ok", message="Query completed.",
                sql="SELECT asset_id FROM lntds_assets", direct=False, date_ist="2026-12-28")
    return Turn.model_validate({**data, **kwargs})


def test_evaluation_examples():
    assert offline()["pass"]


@pytest.mark.parametrize(("text", "prior", "expected"), [
    ("What about inverter 2?", turn(), "Show active power of inverter 2 on 2026-12-28"),
    ("No, I meant reactive power", turn(), "Show reactive power of INV01 on 2026-12-28"),
    ("Yesterday", turn(), "Show active power of INV01 on Yesterday"),
    ("What about 2026-12-26?", turn(), "Show active power of INV01 on 2026-12-26"),
    ("between 4 and 5PM", turn(), "Show active power of INV01 on 2026-12-28 between 4 and 5PM"),
    ("Average", turn(), "Average Show active power of INV01 on 2026-12-28"),
    ("last 25", turn(effective="Last 50 analog data of INV01"), "last 25 analog data of INV01"),
    ("INV02", turn(effective="Show status of inverter", assets=["inverter"], sql=None,
                   status="clarification"), "Show status of INV02"),
    ("Active power", turn(effective="Readings of INV01", signal=None, sql=None,
                          status="clarification"), "Readings of INV01 Active power"),
])
def test_slot_edits(text, prior, expected):
    result = resolve_followup(text, prior)
    assert result.inherited and result.question == expected and not result.replay_sql


@pytest.mark.parametrize("text", ["Again", "I meant INV01", "same for INV02", "morning", "what about it?", "same"])
def test_missing_context_asks_for_full_question(text):
    with pytest.raises(Clarify):
        resolve_followup(text, None)


def test_repeat_direct_query_and_reject_cross_topic_edits():
    direct = turn(question="SQL query", effective="SQL query", direct=True, assets=[], signal=None)
    result = resolve_followup("Repeat", direct)
    assert result.question == direct.sql and result.replay_sql == direct.sql
    with pytest.raises(Clarify):
        resolve_followup("How about INV02", direct)
    assert not resolve_followup("List all assets", direct).inherited


def test_copied_turn_is_revalidated():
    with pytest.raises(ValidationError):
        resolve_followup("INV02", turn().model_copy(update={"direct": "false"}))
    with pytest.raises(ValidationError):
        turn(rows=[[2]])
    with pytest.raises(ValidationError):
        turn(status="clarification")


def test_private_session_key_file_and_forged_token(tmp_path):
    key = SessionKey.new()
    path = tmp_path / "private.session"
    _save(path, key.token.encode())
    assert _read_key(path) == key
    assert key.token not in repr(key) and not key.model_dump()
    with pytest.raises(ValidationError):
        SessionKey.model_validate(key.model_copy(update={"token": "chosen-by-user"}))
    symlink = tmp_path / "link"
    symlink.symlink_to(path)
    with pytest.raises(OSError):
        _read_key(symlink)
    path.chmod(0o644)
    with pytest.raises(ValueError):
        _read_key(path)


@pytest.mark.parametrize("args", [{"action": "load", "thread": "other"}, {"action": "clear", "owner": "other"},
                                  {"action": True}, {"action": "purge"}, {"action": "save", "rows": [["secret"]]}])
def test_scope_and_content_cannot_come_from_arguments(args):
    session = ToolSession(load_settings(), None, permissions=frozenset({"memory_only"}), memory=SimpleNamespace())
    with pytest.raises(ToolError, match="invalid_arguments"):
        asyncio.run(session.dispatch(ToolCall(name="manage_memory", arguments=args)))


def test_binding_and_budget_checks_at_dispatch():
    def memory_session(**kwargs):
        raw = load_settings().model_dump()
        raw["tools"]["manage_memory"].update(kwargs)
        return ToolSession(Settings.model_validate(raw), None, permissions=frozenset({"memory_only"}),
                           memory=MemoryAccess(None, "bound", 15, 7))

    call = ToolCall(name="manage_memory", arguments={"action": "save"})
    session = memory_session(max_attempts=1)
    session.preflight(call)
    with pytest.raises(ToolError, match="memory_unbound"):
        asyncio.run(session.dispatch(call))
    with pytest.raises(ToolError, match="tool_budget"):
        asyncio.run(session.dispatch(call))
    with pytest.raises(ToolError, match="disabled"):
        asyncio.run(memory_session(enabled=False).dispatch(call))


def test_invalid_recalled_turn_never_returns_to_graph():
    async def read(call):
        return MemoryResult.model_construct(revision=1, turns=(turn().model_copy(update={"sql": 1}),))
    gate = ToolSession(load_settings(), None, permissions=frozenset({"memory_only"}),
                       memory=SimpleNamespace(dispatch=read))
    with pytest.raises(ToolError, match="memory_unavailable"):
        asyncio.run(gate.dispatch(ToolCall(name="manage_memory", arguments={"action": "load"})))
