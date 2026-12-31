"""Offline retrieval contracts. All runtime cases enter through ToolSession."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.database.catalog import Knowledge, load_knowledge
from backend.settings import Settings, load_settings
from backend.tools import Asset, Measurement, SchemaResult, ToolCall, ToolError, ToolSession
from evals.harness.retrieval import evaluate


class MetadataReader:
    def __init__(self, *batches):
        self.batches = iter(batches)
        self.opens = 0
        self.statements = []
        self.description = [SimpleNamespace(name="metadata")]

    @asynccontextmanager
    async def open(self):
        self.opens += 1
        yield self

    @asynccontextmanager
    async def cursor(self, *, name):
        yield self

    async def execute(self, statement, parameters=None):
        if parameters:
            self.statements.append((statement, parameters))
            self.rows = next(self.batches)
            if self.rows:
                self.description = [SimpleNamespace(name=f"column_{i}") for i in range(len(self.rows[0]))]

    async def __aiter__(self):
        for row in self.rows:
            yield row


def session(reader, permissions=("catalog_read", "historian_read"), **options):
    config = load_settings().model_dump()
    for name, values in options.items():
        config["tools"][name].update(values)
    return ToolSession(Settings.model_validate(config), reader.open, permissions=frozenset(permissions))


def dispatch(tools, name, **args):
    return asyncio.run(tools.dispatch(ToolCall(name=name, arguments=args)))


def search(question, **kwargs):
    reader = MetadataReader()
    tools = session(reader, ("catalog_read",))
    result = dispatch(tools, "search_schema", question=question, **kwargs)
    assert isinstance(result, SchemaResult) and reader.opens == 0
    assert tools.evidence[-1].result_status == result.status
    return result


def test_offline_dataset_acceptance():
    report = asyncio.run(evaluate())
    assert report["live_synthetic"] is None and report["pass"]
    assert report["offline_schema"]["reviewed_routes"]["questions"] == 25


@pytest.mark.parametrize(("question", "table"), [
    ("What is INV-1's real power?", "analog_data"),
    ("Read the last 24 analogue samples for inverter #2", "analog_data"),
    ("Retrieve alarm notification history for November", "alarm_notifications_history"),
    ("Which alarm definitions are disabled?", "alarm_configuration"),
    ("Show the most recent sequence of events", "event_source"),
    ("Show STATCOM transition times when it went ON", "discrete_data"),
    ("Which equipment is virtual?", "assets"),
    ("Find alarm events for the afternoon", "alarm_events"),
    ("Read the plant-wide active power target", "compliance_data"),
])
def test_other_phrasings_top_one(question, table):
    r = search(question, top_k=1)
    assert [hit.table for hit in r.tables] == ["lntds_" + table]


def test_only_approved_fields_and_in_context_edges():
    result = search("Show analog readings of inverter 3 with active power and quality")
    available = load_settings().databases.historian.allowed_columns
    refs = {f"{hit.table}.{field}" for hit in result.tables for field in hit.columns}
    assert all(set(hit.columns) == set(available[hit.table]) for hit in result.tables)
    assert result.foreign_keys and result.candidate_links
    assert all({link.source, link.target} <= refs for link in result.foreign_keys + result.candidate_links)
    assert "asset_password" not in result.model_dump_json()
    assert {t.name for t in result.terms if t.status == "unresolved"} >= {"communication_quality", "sample_time"}


def test_inverter_setpoint_excludes_plant_and_reactive_is_distinct():
    scoped = search("Compare INV-02 measured power with the set point")
    assert "lntds_compliance_data" not in {r.table for r in scoped.tables}
    assert "lntds_asset_meas_map" in {r.table for r in scoped.tables}
    terms = {t.name for t in search("Reactive power of inverter 7").terms}
    assert "reactive_power" in terms and "active_power" not in terms


def test_search_cannot_redirect_to_unreviewed_table_or_reset_term_status():
    cfg = load_settings().databases.historian
    metadata = load_knowledge(cfg)
    for field, value in [("tables", ["lntds_users"]), ("terms", ["invented"])]:
        bad = metadata.model_dump()
        bad["dictionary"]["retrieval_routes"]["asset"][field] = value
        with pytest.raises(ValidationError):
            Knowledge.model_validate(bad)
    tools = session(MetadataReader())
    answer = dispatch(tools, "search_schema", question="Inverter status")
    answer.tables[0].columns.clear()
    again = dispatch(tools, "search_schema", question="Inverter status")
    assert again.tables[0].columns
    assert any(t.name == "status" and t.status == "unresolved" for t in again.terms)


@pytest.mark.parametrize(("name", "args"), [
    ("search_schema", {"question": "weather", "top_k": True}),
    ("search_schema", {"question": "active power", "top_k": 5}),
    ("search_schema", {"question": " "}),
    ("resolve_asset", {"query": 1}),
    ("resolve_asset", {"query": "INV01", "sql": "extra"}),
    ("resolve_measurement", {"query": "active power", "asset_id": "a\x00"}),
    ("resolve_measurement", {"query": "power", "asset_id": "a", "asset_type_seq": 1}),
])
def test_reject_invalid_before_read(name, args):
    reader = MetadataReader()
    with pytest.raises(ToolError, match="invalid_arguments"):
        dispatch(session(reader), name, **args)
    assert not reader.opens


@pytest.mark.parametrize("tool", ["resolve_asset", "resolve_measurement", "search_schema"])
def test_recheck_permission_and_disable(tool):
    reader = MetadataReader()
    with pytest.raises(ToolError, match="permission_denied"):
        dispatch(session(reader, ("memory_only",)), tool)
    with pytest.raises(ToolError, match="disabled"):
        dispatch(session(reader, **{tool: {"enabled": False}}), tool)
    assert not reader.opens


def test_colliding_aliases_require_clarification_even_when_one_name_is_exact():
    reader = MetadataReader([("private-1", "Inverter 1", None, 1), ("private-2", "Spare", "INV01", 1)])
    tools = session(reader)
    result = dispatch(tools, "resolve_asset", query="Inverter 1")
    assert result.status == "ambiguous" and len(result.candidates) == 2
    assert result.selected is None and "private" not in repr(tools.evidence)
    assert tools.evidence[-1].outcome == "ok" and tools.evidence[-1].result_status == "ambiguous"


def test_incomplete_scan_never_promotes_first_match():
    reader = MetadataReader([("A", "Inverter 2", None, 5), ("B", "Inverter 3", None, 5)])
    r = dispatch(session(reader, resolve_asset={"max_rows": 1}), "resolve_asset", query="INV02")
    assert r.truncated and r.reason == "scan_limit" and not r.candidates and r.selected is None


def test_candidate_cap_and_attempts_are_independent():
    reader = MetadataReader([(str(i), f"Inverter {i}", None, 1) for i in range(1, 6)])
    tools = session(reader, resolve_asset={"max_candidates": 2, "max_attempts": 1})
    r = dispatch(tools, "resolve_asset", query="inverter")
    assert r.truncated and len(r.candidates) == 2 and r.status == "ambiguous"
    with pytest.raises(ToolError, match="tool_budget"):
        dispatch(tools, "resolve_asset", query="INV01")
    assert reader.opens == 1


def tag(name="active_power", unit="kW", key=44, kind=8, signal="Analog", state=(None, None), asset="PRIVATE-ID"):
    return (asset, 8, kind, key, name, None, None, signal, unit, *state, None, None, None)


def measurement(tags, units=(), query="active power", **options):
    reader = MetadataReader(tags, units)
    tools = session(reader, **options)
    result = dispatch(tools, "resolve_measurement", query=query, asset_id="PRIVATE-ID")
    assert reader.opens == 1 and len(tools.evidence) == 1
    assert "PRIVATE-ID" not in repr(tools.evidence)
    assert all("PRIVATE-ID" not in stmt and params[0] == "PRIVATE-ID" for stmt, params in reader.statements)
    return result


def test_exact_asset_then_alias_in_one_session():
    reader = MetadataReader([("PRIVATE-ID", "Inverter 10", None, 8), ("other", "Inverter 1", None, 8)],
                            [tag(), tag(), tag("active_power_setpoint", key=45)], [("active_power", "kW")])
    tools = session(reader)
    asset = dispatch(tools, "resolve_asset", query="INV010").selected
    assert isinstance(asset, Asset) and asset.asset_id == "PRIVATE-ID"
    result = dispatch(tools, "resolve_measurement", asset_id=asset.asset_id, query="real power")
    assert isinstance(result.selected, Measurement) and result.selected.measurement_id == 44
    assert result.selected.uom == "kW" and result.selected.matched_by == "alias"
    assert len(reader.statements) == 3 and reader.opens == 2


@pytest.mark.parametrize(("tags", "units", "reason"), [
    ([tag(kind=9)], [], "invalid_asset_mapping"),
    ([tag(asset="wrong")], [], "invalid_asset_mapping"),
    ([tag(unit=None)], [], "missing_unit"),
    ([tag()], [("active_power", "MW")], "unit_conflict"),
    ([tag()], [("active_power", "kw")], "unit_conflict"),
    ([tag(signal=None)], [], "unknown_signal_type"),
    ([tag(signal="Discrete")], [], "missing_state_map"),
    ([tag(signal="Discrete", state=(1, "ON")), tag(signal="Discrete", state=(1, "OFF"))], [],
     "conflicting_state_map"),
])
def test_incomplete_mapping_never_selects(tags, units, reason):
    result = measurement(tags, units)
    assert result.status == "incomplete" and result.reason == reason and result.selected is None


def test_raw_state_map_is_scoped_and_not_inferred():
    tags = [tag("running", unit="state", signal="Discrete", state=v) for v in ((0, "ON"), (1, "OFF"))]
    result = measurement(tags, query="running")
    assert [(s.value, s.label) for s in result.selected.states] == [(0, "ON"), (1, "OFF")]
    assert measurement(tags, query="status").status == "clarification_required"


def test_truncated_unit_overrides_invalidate_candidate():
    result = measurement([tag()], [("active_power", "kW"), ("active_power", "MW")],
                         resolve_measurement={"max_rows": 1})
    assert result.status == "incomplete" and result.truncated and result.selected is None


def test_ambiguous_tag_or_unavailable_signal():
    assert measurement([tag(), tag(key=45)]).status == "ambiguous"
    assert measurement([tag()], query="reactive power").status == "not_found"
    assert measurement([tag()], query="power").status == "clarification_required"
    assert measurement([tag()], query="active power setpoint").status == "not_found"


def test_generic_display_label_cannot_convert_target_into_measured_signal():
    row = list(tag(name="active_power_setpoint"))
    row[5] = "Active Power"
    result = measurement([tuple(row)])
    assert result.reason == "conflicting_signal_name" and result.selected is None


def test_invalid_driver_shape_cannot_create_tag():
    with pytest.raises(ToolError, match="read_failed"):
        measurement([tag(key=True)])


def test_resolver_runtime_checks_mutation_after_preflight():
    reader = MetadataReader()
    tools = session(reader)
    request = ToolCall(name="resolve_measurement", arguments={"asset_id": "A", "query": "power"})
    tools.preflight(request)
    request.arguments["asset_id"] = False
    with pytest.raises(ToolError, match="invalid_arguments"):
        asyncio.run(tools.dispatch(request))
    assert reader.opens == 0
