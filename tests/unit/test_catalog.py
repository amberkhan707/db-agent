import json
import re

import pytest
from pydantic import ValidationError

from backend.database.catalog import Knowledge, load_knowledge
from backend.database.connection import DatabaseError
from backend.database.inspection import Inventory, check_inventory
from backend.settings import ROOT, load_settings
from evals.harness.metadata import compare_export, main
from evals.harness.profiling import profile


@pytest.fixture
def source():
    return load_settings().databases.historian


@pytest.fixture
def knowledge(source):
    return load_knowledge(source)


def test_approved_grants_match_both_files(source, knowledge):
    script = (ROOT / "deployment/postgres/historian_reader.sql").read_text()
    grants = re.findall(r"GRANT SELECT \(([^)]+)\)\s+ON TABLE public\.(\w+) TO db_agent_reader;", script)
    assert len(grants) == script.count("GRANT ") == 17
    assert {t: set(cols.split(", ")) for cols, t in grants} == {
        t: set(cols) for t, cols in source.allowed_columns.items()}
    assert len(knowledge.catalog.fields()) == 114
    assert len(knowledge.catalog.foreign_keys) == 11
    assert len(knowledge.dictionary.candidate_links) == 7
    assert not {"asset_password", "asset_ipaddr", "asset_userid", "asset_iot_conn_str"}.intersection(
        source.allowed_columns["lntds_assets"])
    assert "asset_id" not in source.allowed_columns["lntds_compliance_data"]
    assert "alm_cfg_id" not in source.allowed_columns["lntds_event_source"]
    assert knowledge.dictionary.terms["on_transition"].status == "unresolved"


@pytest.mark.parametrize("case", [
    "invalid_key", "foreign_table", "bad_type", "missing_fk", "same_link", "bad_alias",
    "duplicate_alias", "out_of_scope", "unknown", "duplicate_hour", "invalid_status",
])
def test_untrusted_metadata_rejected(knowledge, case):
    payload = knowledge.model_dump()
    schema, dictionary = payload["catalog"], payload["dictionary"]
    table = schema["tables"]["lntds_assets"]
    term = dictionary["terms"]["asset"]
    if case == "invalid_key":
        table["primary_key"] = ["unknown"]
    elif case == "foreign_table":
        dictionary["table_roles"]["lntds_users"] = "Forbidden"
    elif case == "bad_type":
        table["columns"]["asset_id"]["type"] = "custom_sql"
    elif case == "missing_fk":
        schema["foreign_keys"][0]["target"] = "missing.id"
    elif case == "same_link":
        dictionary["candidate_links"].append(schema["foreign_keys"][0])
    elif case == "bad_alias":
        term["aliases"].append("  ")
    elif case == "duplicate_alias":
        term["aliases"].append("Active   POWER")
    elif case == "out_of_scope":
        term["fields"].append("lntds_assets.asset_password")
    elif case == "unknown":
        term["sql"] = "untrusted"
    elif case == "duplicate_hour":
        dictionary["rules"]["daypart_start_hours"]["night"] = 17
    elif case == "invalid_status":
        term["status"] = "verified"
    with pytest.raises(ValidationError):
        Knowledge.model_validate(payload)


def test_invalid_grant_scope_and_revalidation(knowledge, source):
    widened = {**source.allowed_columns, "lntds_users": ["user_id"]}
    with pytest.raises(ValueError, match="allowlist"):
        knowledge.checked(source.model_copy(update={"allowed_columns": widened}))
    with pytest.raises(ValidationError):
        Knowledge.model_construct().checked(source)
    altered = knowledge.model_copy(update={"catalog": knowledge.catalog.model_copy(update={"tables": {}})})
    with pytest.raises(ValidationError):
        altered.checked(source)


def fake_inventory(knowledge):
    schema = knowledge.catalog
    fields = {k: (v.type, v.nullable) for k, v in schema.fields().items()}
    return Inventory(fields, {k: v.primary_key for k, v in schema.tables.items()},
                     {(e.source, e.target) for e in schema.foreign_keys}, set(fields), set(), set())


@pytest.mark.parametrize("drift", [
    "dropped", "type", "nullable", "primary", "foreign", "read", "write", "whole", "extra",
])
def test_drift_blocks_reads(knowledge, source, drift):
    live = fake_inventory(knowledge)
    field = "lntds_analog_data.measurement_value"
    live.columns["lntds_assets.unrelated"] = ("integer", True)
    check_inventory(live, knowledge, source)
    if drift == "dropped":
        del live.columns[field]
    elif drift == "type":
        live.columns[field] = ("integer", True)
    elif drift == "nullable":
        live.columns[field] = ("double precision", False)
    elif drift == "primary":
        live.primary_keys.pop("lntds_assets")
    elif drift == "foreign":
        live.foreign_keys.pop()
    elif drift == "read":
        live.readable.remove(field)
    elif drift == "write":
        live.writable.add(field)
    elif drift == "whole":
        live.whole_tables.add("lntds_assets")
    elif drift == "extra":
        live.readable.add("lntds_assets.unrelated")
    with pytest.raises(DatabaseError):
        check_inventory(live, knowledge, source)


def test_markdown_export_compares_precision_and_real_mismatch(knowledge, tmp_path):
    live = fake_inventory(knowledge)
    file = tmp_path / "schema.md"
    file.write_text("## lntds_assets\n| `asset_name` | varchar(99) | Yes |\n"
                    "## lntds_event_source\n| `event_timestamp` | timestamp without time zone | No |\n")
    diff = compare_export(live, file, {"lntds_assets.asset_name"})
    assert diff["type_detail_differences"] == 1
    assert diff["selected_material_differences"] == ["lntds_assets.asset_name"]


def test_boundary_cases_and_data_minimization(knowledge):
    schema = knowledge.catalog
    row = dict(id=1, asset_id="PrivateAsset", measurement_id=8, measurement_value=None, quality=0,
               record_timestamp="2026-12-28T14:39:43", transmit_timestamp="2026-12-28T14:39:26.198")
    report = profile({"lntds_analog_data": [row, dict(row, id=2), dict(row, id=3, record_timestamp=None)]}, schema)
    assert report["analog"]["duplicate_key_extra_rows"] == 1
    assert report["analog"]["null_record_times"] == 1
    assert report["analog"]["null_values"] == 3
    assert report["analog"]["record_minus_transmit_ms"] == [16802, 16802]
    assert report["duplicate_primary_keys"] == 0
    assert "PrivateAsset" not in json.dumps(report)
    for invalid in (dict(row, quality=True), dict(row, asset_id=1), dict(row, id=None),
                    dict(row, measurement_value=float("inf")), dict(row, record_timestamp="yesterday"), {}):
        with pytest.raises(ValueError):
            profile({"lntds_analog_data": [invalid]}, schema)
    with pytest.raises(ValueError):
        profile({"unknown": []}, schema)


def test_offline_harness_and_failure_exit(tmp_path, capsys):
    assert main([]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["real_llm_calls"] == 0 and "live" not in result
    path = tmp_path / "bad.json"
    path.write_text('{"lntds_assets": [], "lntds_assets": []}')
    assert main(["--samples", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["audit"] == "failed"
