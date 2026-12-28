import pytest

from backend.database.catalog import load_knowledge
from backend.settings import load_settings
from backend.tools.sql_validation import SQLRejected, compile_select


@pytest.fixture(scope="module")
def compile_sql():
    s = load_settings()
    k = load_knowledge(s.databases.historian)
    return lambda sql: compile_select(sql, k, s.tools.execute_sql)


@pytest.mark.parametrize("bad", [
    "", "  ", "select (", "select '", "SELECT asset_id FROM lntds_assets\0",
    "SELECT asset_id FROM lntds_assets; SELECT asset_id FROM lntds_assets",
    "UPDATE lntds_assets SET asset_id='x'", "DELETE FROM lntds_assets",
    "SELECT asset_id INTO copy FROM lntds_assets", "SELECT asset_id FROM lntds_assets FOR UPDATE",
    "SELECT asset_id FROM lntds_assets -- note", "SELECT /*note*/ asset_id FROM lntds_assets",
    "SELECT * FROM lntds_assets", "SELECT a.* FROM lntds_assets a", "SELECT a FROM lntds_assets a",
    "SELECT asset_password FROM lntds_assets", "SELECT ctid FROM lntds_assets",
    "SELECT asset_id FROM lntds_assets WHERE asset_password='x'",
    "SELECT asset_id FROM lntds_assets ORDER BY asset_password", "SELECT asset_id FROM lntds_users",
    "SELECT asset_id FROM other.lntds_assets", "SELECT relname FROM pg_catalog.pg_class",
    "SELECT asset_id FROM lntds_assets, lntds_assets a",
    "SELECT a.asset_id FROM lntds_assets a JOIN lntds_analog_data b ON a.asset_id=b.measurement_id",
    "SELECT a.asset_id FROM lntds_assets a JOIN lntds_analog_data b ON true",
    "SELECT asset_id FROM lntds_assets a JOIN lntds_analog_data b ON a.asset_id=b.asset_id",
    "SELECT a.asset_id FROM lntds_assets a JOIN lntds_analog_data b ON a.asset_id=b.asset_id "
    "JOIN lntds_analog_data c ON a.asset_id=b.asset_id",
    "SELECT max(asset_password) FROM lntds_assets", "SELECT lower(asset_name) FROM lntds_assets",
    "SELECT public.max(asset_id) FROM lntds_assets", "SELECT asset_id::text FROM lntds_assets",
    "WITH t AS (SELECT asset_id FROM lntds_assets) SELECT asset_id FROM t",
    "SELECT asset_id FROM (SELECT asset_id FROM lntds_assets) t",
    "SELECT asset_id FROM lntds_assets UNION SELECT asset_id FROM lntds_assets",
    "SELECT count(*) FILTER (WHERE asset_password IS NULL) FROM lntds_assets",
    "SELECT asset_id FROM lntds_assets WHERE asset_id = $1",
    "SELECT asset_id FROM lntds_assets OFFSET 10", "SELECT asset_id FROM lntds_assets LIMIT 10001",
    "SELECT asset_id FROM lntds_assets LIMIT ALL", "SELECT asset_id FROM lntds_assets LIMIT -1",
    "SELECT asset_id,asset_id FROM lntds_assets", "SELECT asset_id AS \"bad alias\" FROM lntds_assets",
    "SELECT asset_id FROM lntds_assets" + " " * 8192,
    "SELECT asset_id FROM lntds_assets WHERE " + "("*26 + "asset_id='x'" + ")"*26,
])
def test_outside_grammar_or_scope_fails_closed(compile_sql, bad):
    with pytest.raises(SQLRejected):
        compile_sql(bad)


def test_comments_and_semicolons_in_literal_are_data(compile_sql):
    q = compile_sql("SELECT asset_id FROM lntds_assets WHERE asset_name='a; -- b''c %s' LIMIT 1")
    assert "b'c" not in q.statement
    assert '"public"."lntds_assets"' in q.statement
    assert q.parameters == ("a; -- b'c %s", 1)


def test_aggregate_parameters_follow_statement_order(compile_sql):
    q = compile_sql("""
        SELECT d.asset_id, max(d.measurement_value) FILTER (WHERE m.measurement_name='active_power') AS power
        FROM lntds_analog_data d LEFT JOIN lntds_asset_types_measurements m ON m.id=d.measurement_id
        WHERE d.quality=0 AND (d.measurement_value > 3.5 OR d.measurement_value IS NULL)
        GROUP BY d.asset_id ORDER BY d.asset_id DESC LIMIT 50
    """)
    assert q.parameters == ("active_power", 0, 3.5, 50)
    assert q.tables == ("lntds_analog_data", "lntds_asset_types_measurements")
    assert "lntds_analog_data.quality" in q.columns and "pg_catalog.max" in q.statement


def test_default_sentinel_and_count(compile_sql):
    q = compile_sql("SELECT count(DISTINCT asset_id) FROM public.lntds_assets;")
    assert q.parameters == (10001,) and q.row_cap == 10000
    assert q.columns == ("lntds_assets.asset_id",)
