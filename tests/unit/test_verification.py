"""Deliberately inconsistent evidence, without any database or provider."""
from dataclasses import replace
from datetime import datetime

import pytest

from backend.agent.plan import Plan, Window
from backend.agent.queries import Grounding, Read, UnreliableResult
from backend.agent.verification import verify_result
from backend.database.catalog import load_knowledge
from backend.settings import load_settings
from backend.tools.historian import TableResult
from backend.tools.resolution import Asset, Measurement, StateLabel

CFG = load_settings()
SCHEMA = load_knowledge(CFG.databases.historian).catalog
WINDOW = Window(datetime(2026, 12, 28, 10), datetime(2026, 12, 28, 11), False)
ASSET = Asset(asset_id="SYN_INV01", asset_name=None, asset_alias="INV01", asset_type_seq=1, matched_by="alias")
TAG = Measurement(asset_id=ASSET.asset_id, measurement_id=10, asset_type_seq=1, measurement_name="active_power",
                  measurement_type="Analog", uom="kW", states=(), matched_by="name")
READ = Read("lntds_analog_data", ("record_timestamp", "asset_id", "measurement_id", "measurement_value", "quality"),
            order="record_timestamp DESC")
PLAN = Plan(intent="readings", assets=["INV01"], signal="active power", operation="raw")
G = Grounding(PLAN, READ, WINDOW, (ASSET,), (TAG,))
ROW = ("2026-12-28T10:00:00", ASSET.asset_id, 10, 0., 0)
TABLE = TableResult(columns=READ.columns, rows=(ROW,), truncated=False, payload_bytes=100)


def verify(table=TABLE, g=G, prior=None):
    return verify_result(g, table, prior, SCHEMA, 4000000)


@pytest.mark.parametrize("updates, code", [
    ({"columns": READ.columns[::-1]}, "unexpected_columns"),
    ({"rows": ((ROW[0], "OTHER", *ROW[2:]),)}, "asset_mismatch"),
    ({"rows": ((ROW[0], ROW[1], 22, 0., 0),)}, "measurement_mismatch"),
    ({"rows": ((ROW[0], ROW[1], 10., 0., 0),)}, "unexpected_cell_type"),
    ({"rows": ((*ROW[:3], False, 1),)}, "unexpected_cell_type"),
    ({"rows": ((*ROW[:4], "1"),)}, "unexpected_cell_type"),
    ({"rows": (("2026-12-28T09:59:59", *ROW[1:]),)}, "window_mismatch"),
    ({"rows": (("2026-12-28T11:00:00", *ROW[1:]),)}, "window_mismatch"),
    ({"rows": (ROW, ("2026-12-28T10:10:00", *ROW[1:]))}, "timestamp_order"),
    ({"rows": (ROW, (*ROW[:3], 50., 0))}, "conflicting_sample"),
    ({"rows": (ROW, (*ROW[:4], 1))}, "conflicting_sample"),
    ({"rows": (("2026-12-28", *ROW[1:]),)}, "invalid_timestamp"),
    ({"rows": ((*ROW[:3], float("inf"), 1),)}, "invalid_evidence"),
    ({"truncated": 1}, "invalid_evidence"),
])
def test_reject_wrong_evidence_before_reduction(updates, code):
    with pytest.raises(UnreliableResult, match=f"^{code}$"):
        verify(TABLE.model_copy(update=updates))


def test_preserve_zero_null_quality_and_partial_state():
    rows = (("2026-12-28T10:10:00", *ROW[1:3], None, None), ROW)
    data = TABLE.model_copy(update={"rows": rows, "truncated": True, "limit_reason": "row_limit"})
    assert verify(data) == data
    assert verify(TABLE.model_copy(update={"rows": ()})).rows == ()
    assert verify(g=None) == TABLE
    with pytest.raises(UnreliableResult, match="invalid_evidence"):
        verify(TableResult.model_construct(rows=()), g=None)


@pytest.mark.parametrize("rows, op, reason", [
    ((), "count", "aggregate_cardinality"), (((1,), (2,)), "max", "aggregate_cardinality"),
    (((-1,),), "count", "invalid_count"), (((None,),), "count", "invalid_count"),
    (((True,),), "count", "invalid_count"), ((("5",),), "sum", "invalid_aggregate"),
    (((0,),), "count", None), (((None,),), "avg", None), (((-2.5,),), "min", None),
])
def test_aggregate_shape_and_scalar(rows, op, reason):
    label = "total" if op == "count" else "value"
    expr = "count(*) AS total" if op == "count" else f"{op}(measurement_value) AS value"
    g = replace(G, plan=PLAN.model_copy(update={"operation": op}), read=Read(READ.table, (expr,)))
    data = TableResult(columns=(label,), rows=rows, truncated=False, payload_bytes=30)
    if reason:
        with pytest.raises(UnreliableResult, match=reason):
            verify(data, g)
    else:
        assert verify(data, g).rows == rows


def test_previous_state_is_scoped_too():
    plan = Plan(intent="transitions", assets=["INV01"], signal=None, operation="count")
    tag = TAG.model_copy(update={"measurement_type": "Discrete", "measurement_name": "running", "uom": "state",
                                 "states": (StateLabel(value=0, label="OFF"), StateLabel(value=1, label="ON"))})
    read = replace(READ, table="lntds_discrete_data")
    g = Grounding(plan, read, WINDOW, (ASSET,), (tag,), replace(read, limit=2))
    data = TABLE.model_copy(update={"rows": ((*ROW[:3], 1, 1),)})
    past = ("2026-12-28T09:59:59", ROW[1], 10, 0, 1)
    assert verify(data, g, TABLE.model_copy(update={"rows": (past,)})).rows == ((1,),)
    for rows, reason in [((past,)*3, "row_limit_mismatch"), ((past,)*2, "duplicate_state"),
                         (((ROW[0], *past[1:]),), "prior_window_mismatch"),
                         (((past[0], "OTHER", *past[2:]),), "asset_mismatch"),
                         ((), "unknown_previous_state")]:
        with pytest.raises(UnreliableResult, match=reason):
            verify(data, g, TABLE.model_copy(update={"rows": rows}))
    with pytest.raises(UnreliableResult, match="prior_read_mismatch"):
        verify(data, g)


def test_revalidate_constructed_plan_and_tag():
    for g in (replace(G, plan=PLAN.model_copy(update={"operation": False})),
              replace(G, signals=(TAG.model_copy(update={"measurement_id": True}),))):
        with pytest.raises(UnreliableResult, match="invalid_evidence"):
            verify(g=g)


def test_pivot_checks_asset_and_label_before_discarding_ids_or_older_timestamps():
    columns = ("d.record_timestamp", "d.asset_id", "d.measurement_id", "m.measurement_name",
               "m.uom", "d.measurement_value", "d.quality")
    g = replace(G, signals=(), plan=PLAN.model_copy(update={"signal": None}), window=replace(WINDOW, last_n=1),
                read=Read("lntds_analog_data d", columns, join="lntds_asset_types_measurements m"))
    latest = ("2026-12-28T10:15:00", ROW[1], 10, "power", "kW", 1., 0)
    earlier = (ROW[0], *latest[1:])
    data = TableResult(columns=tuple(c[2:] for c in columns), rows=(latest, earlier),
                       payload_bytes=100, truncated=False)
    assert verify(data, g).rows == ((latest[0], 1., 0),)
    assert "asset_id" not in verify(data.model_copy(update={"rows": ()}), g).columns
    for row, code in [((earlier[0], "OTHER", *earlier[2:]), "asset_mismatch"),
                      ((*earlier[:4], "MW", 1., 0), "inconsistent_signal_label")]:
        with pytest.raises(UnreliableResult, match=code):
            verify(data.model_copy(update={"rows": (latest, row)}), g)
