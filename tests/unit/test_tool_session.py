import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.settings import Settings, ToolPolicy, load_settings
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.session import REGISTRY

SQL = "SELECT asset_id FROM lntds_assets"
READ = frozenset({"historian_read"})


def call(sql=SQL):
    return ToolCall(name="execute_sql", arguments={"sql": sql})


def lookup(table="lntds_assets", column="asset_alias"):
    return ToolCall(name="lookup_values", arguments={"table": table, "column": column})


class Reader:
    def __init__(self, rows=(("INV01",),), error=None):
        self.rows = rows
        self.error = error
        self.opened = 0
        self.queries = []
        self.description = [SimpleNamespace(name="asset_id")]

    @asynccontextmanager
    async def open(self):
        self.opened += 1
        if self.error:
            raise self.error
        yield self

    @asynccontextmanager
    async def cursor(self, *, name):
        yield self

    async def execute(self, sql, params=None):
        if params is not None:
            self.queries.append((sql, params))

    async def __aiter__(self):
        for row in self.rows:
            await asyncio.sleep(0)
            yield row


def session(reader, permissions=READ, **options):
    config = load_settings().model_dump()
    for key, value in options.items():
        name, field = key.split(".")
        target = config["agent"] if name == "agent" else config["tools"][name]
        target[field] = value
    return ToolSession(Settings.model_validate(config), reader.open, permissions=permissions)


def test_registry_matches_config():
    rules = load_settings().tools
    assert set(REGISTRY) == set(type(rules).model_fields) - {"max_attempts"}
    for name in REGISTRY:
        assert isinstance(getattr(rules, name), ToolPolicy)
    with pytest.raises(TypeError):
        REGISTRY["untrusted"] = None


@pytest.mark.parametrize("request_data,code", [
    ('{"name":"execute_sql","arguments":{"sql":"a","sql":"b"}}', "invalid_request"),
    ('{"name":"execute_sql","arguments":{"sql":NaN}}', "invalid_request"),
    ('{"name":"execute_sql","arguments":{"sql":1e999}}', "invalid_request"),
    ('{"name":"execute_sql","arguments":{"sql":"test"},"permission":"historian_read"}', "invalid_request"),
    ('{}{}', "invalid_request"),
    ('{}' * 33000, "invalid_request"),
    (call().model_copy(update={"name": False}), "invalid_request"),
    (ToolCall.model_construct(name="execute_sql", arguments=[]), "invalid_request"),
    (ToolCall(name="fake_tool", arguments={}), "unknown_tool"),
    (ToolCall(name="manage_memory", arguments={}), "permission_denied"),
    (call(True), "invalid_arguments"),
    (call().model_copy(update={"arguments": {"sql": SQL, "extra": True}}), "invalid_arguments"),
    (lookup("lntds_users"), "table_denied"),
    (lookup(column="asset_password"), "unknown_or_ambiguous_column"),
    (lookup(column="bad column"), "invalid_arguments"),
])
def test_rejected_before_connection(request_data, code):
    reader = Reader()
    tools = session(reader)
    with pytest.raises(ToolError, match=code):
        tools.preflight(request_data)
    assert tools.evidence == ()
    with pytest.raises(ToolError, match=code):
        asyncio.run(tools.dispatch(request_data))
    assert reader.opened == 0 and tools.evidence[0].outcome == code


def test_policy_permissions_and_fail_closed_future_tools():
    reader = Reader()
    with pytest.raises(ToolError, match="permission_denied"):
        asyncio.run(session(reader, frozenset({"memory_only"})).dispatch(call()))
    with pytest.raises(ToolError, match="unavailable"):
        asyncio.run(session(reader, frozenset({"memory_only"}), **{"manage_memory.enabled": True}).dispatch(
            ToolCall(name="manage_memory", arguments={})))
    with pytest.raises(ToolError, match="disabled"):
        asyncio.run(session(reader, **{"execute_sql.enabled": False}).dispatch(call()))
    assert reader.opened == 0


def test_reject_copied_policy_and_settings():
    cfg = load_settings()
    forged = cfg.tools.execute_sql.model_copy(update={"permission": "memory_only"})
    tools = cfg.tools.model_copy(update={"execute_sql": forged})
    with pytest.raises(ValidationError):
        ToolSession(cfg.model_copy(update={"tools": tools}), Reader().open, permissions=READ)


def test_runtime_revalidates_mutated_args_and_spends_budget():
    reader = Reader()
    tools = session(reader, **{"execute_sql.max_attempts": 1})
    req = call()
    tools.preflight(req)
    req.arguments["sql"] = "SELECT asset_password FROM lntds_assets"
    with pytest.raises(ToolError, match="unknown_or_ambiguous_column"):
        asyncio.run(tools.dispatch(req))
    with pytest.raises(ToolError, match="tool_budget"):
        asyncio.run(tools.dispatch(call()))
    assert reader.opened == 0


def test_concurrent_preflight_cannot_bypass_budget():
    reader = Reader()
    tools = session(reader)

    async def run():
        for _ in range(8):
            tools.preflight(call())
        return await asyncio.gather(*(tools.dispatch(call()) for _ in range(8)), return_exceptions=True)

    replies = asyncio.run(run())
    assert reader.opened == 3 and len(tools.evidence) == 8
    assert sum(isinstance(r, ToolError) and str(r) == "tool_budget" for r in replies) == 5
    assert asyncio.run(session(reader).dispatch(call())).rows == (("INV01",),)


def test_denied_calls_consume_total_and_end_trace_growth():
    reader = Reader()
    tools = session(reader)
    tools.preflight(call())
    for _ in range(10):
        with pytest.raises(ToolError, match="invalid_request"):
            asyncio.run(tools.dispatch("{}"))
    with pytest.raises(ToolError, match="session_budget"):
        asyncio.run(tools.dispatch(call()))
    assert reader.opened == 0 and len(tools.evidence) == 10


@pytest.mark.parametrize("error,reason", [(TimeoutError("private"), "timeout"),
                                          (OSError("private"), "read_failed")])
def test_database_errors_are_bounded_and_redacted(error, reason):
    reader = Reader(error=error)
    tools = session(reader)
    with pytest.raises(ToolError, match=reason) as exc:
        asyncio.run(tools.dispatch(call()))
    assert "private" not in str(exc.value) + repr(tools.evidence)
    assert tools.evidence[-1].row_count is None


def test_lookup_sentinel_and_empty_result():
    reader = Reader(rows=(("A",), ("B",), ("C",)))
    tools = session(reader, **{"lookup_values.max_values": 2})
    result = asyncio.run(tools.dispatch(lookup().model_dump_json()))
    assert result.truncated and result.rows == (("A",), ("B",))
    assert reader.queries[0][1] == (3,)
    reader.rows = ()
    result = asyncio.run(tools.dispatch(call()))
    assert not result.truncated and result.rows == () and tools.evidence[-1].row_count == 0


def test_byte_limit_accounts_for_utf8_and_escaping():
    row = ('₹"\\',)
    limit = len(json.dumps([["asset_id"], row], separators=(",", ":"), ensure_ascii=False).encode())
    reader = Reader(rows=(row, row))
    tools = session(reader, **{"execute_sql.max_read_bytes": limit})
    result = asyncio.run(tools.dispatch(call()))
    assert result.rows == (row,) and result.payload_bytes == limit and result.truncated
    assert "₹" not in repr(tools.evidence)


def test_unsafe_result_rejected():
    with pytest.raises(ToolError, match="read_failed"):
        asyncio.run(session(Reader(rows=((float("inf"),),))).dispatch(call()))
