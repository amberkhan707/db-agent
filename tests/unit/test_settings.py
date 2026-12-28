import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.settings import (
    ROOT, ConfigurationError, Databases, LLMProfile, Secrets, Settings,
    load_secrets, load_settings, read_json,
)


def test_profiles_and_permissions():
    settings = load_settings()
    assert settings.databases.historian.access == "read_only"
    assert settings.databases.memory.access == "read_write"
    columns = settings.databases.historian.allowed_columns
    assert len(columns) == 17 and sum(map(len, columns.values())) == 114
    assert "asset_password" not in columns["lntds_assets"]
    assert settings.agent.max_sql_repairs == 3
    assert settings.tools.max_attempts == 10
    assert settings.tools.execute_sql.max_attempts == 3
    assert {k for k in type(settings.tools).model_fields
            if k != "max_attempts" and getattr(settings.tools, k).enabled} == {
                "search_schema", "resolve_asset", "resolve_measurement", "execute_sql", "lookup_values", "manage_memory"}
    assert settings.tools.manage_memory.permission == "memory_only"
    assert settings.tools.manage_memory.max_attempts == 2
    assert settings.llm.sql_generator.model == "IFM/K2-Horizon-375B-A23B"


@pytest.mark.parametrize("bad", [
    '{"x":{"a":1,"a":2}}', '{"a":1,"a":2}', '{"v":NaN}', '{"v":Infinity}',
    '{"v":-Infinity}', '{"v":1e999}', '{"incomplete"', '{}{}',
])
def test_strict_json(tmp_path, bad):
    path = tmp_path / "test.json"
    path.write_text(bad)
    with pytest.raises(ConfigurationError):
        read_json(path)


@pytest.mark.parametrize(("path", "value"), [
    ("databases.historian.access", "read_write"),
    ("databases.memory.access", "read_only"),
    ("databases.memory.port", "5432"),
    ("databases.memory.host", "a,b"),
    ("databases.historian.timezone", "Invalid/Area"),
    ("databases.historian.statement_timeout_ms", 0),
    ("databases.historian.pool_min", 100),
    ("databases.historian.allowed_columns", {"readings": ["*"]}),
    ("databases.historian.allowed_columns", {"readings": ["id", "id"]}),
    ("databases.historian.password", "forbidden"),
    ("llm.planner.base_url", "https://user:secret@example.test"),
    ("llm.planner.base_url", "https://example.test?token=value"),
    ("llm.planner.max_input_tokens", 512000),
    ("llm.planner.input_usd_per_million", -1),
    ("llm.planner.temperature", False),
    ("llm.planner.timeout_seconds", True),
    ("agent.page_size", 10.1),
    ("agent.page_size", 11),
    ("agent.result_ttl_minutes", 31),
    ("agent.result_cache_entries", 0),
    ("agent.csv_max_bytes", 2000001),
    ("agent.session_idle_minutes", 16),
    ("agent.history_retention_days", 8),
    ("tools.manage_memory.permission", "historian_read"),
    ("tools.execute_sql.permission", "memory_only"),
    ("tools.execute_sql.enabled", 1),
    ("tools.execute_sql.max_rows", True),
    ("tools.execute_sql.max_read_bytes", 0),
    ("tools.execute_sql.max_tables", 0),
    ("tools.execute_sql.max_chars", 65536),
    ("tools.lookup_values.max_values", 0),
    ("tools.resolve_asset.max_attempts", 11),
    ("tools.resolve_asset.max_candidates", 1),
    ("tools.resolve_measurement.max_rows", False),
    ("tools.search_schema.top_k", 0),
    ("tools.search_schema.permission", "historian_read"),
    ("tools.unknown", {}),
])
def test_reject_invalid_boundary(path, value):
    raw = load_settings().model_dump()
    target = raw
    *parents, field = path.split(".")
    for name in parents:
        target = target[name]
    target[field] = value
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_localhost_alias_collision():
    raw = load_settings().databases.model_dump()
    raw["memory"].update(host="localhost", port=5432)
    with pytest.raises(ValidationError, match="different servers"):
        Databases.model_validate(raw)


def test_revalidate_bypassed_instances():
    profiles = load_settings().llm
    corrupt = profiles.planner.model_copy(update={"max_input_tokens": False})
    with pytest.raises(ValidationError):
        profiles.model_copy(update={"planner": corrupt}).select("planner")
    with pytest.raises(ValidationError):
        profiles.model_copy(update={"planner": LLMProfile.model_construct()}).select("planner")
    with pytest.raises(ConfigurationError):
        profiles.select("__dict__")


def test_config_error_is_safe_and_actionable(tmp_path):
    directory = shutil.copytree(ROOT / "config", tmp_path / "config")
    path = directory / "database_config.json"
    data = json.loads(path.read_text())
    data["historian"]["password"] = "NEVER-PRINT"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigurationError) as raised:
        load_settings(directory)
    assert "database_config.json.historian.password" in str(raised.value)
    assert "NEVER-PRINT" not in str(raised.value)
    path.unlink()
    with pytest.raises(ConfigurationError, match="database_config.json"):
        load_settings(directory)


def test_secrets_are_scoped_redacted_and_have_clear_precedence(tmp_path: Path, monkeypatch):
    for name in Secrets.model_fields:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    path.write_text("LLM_API_KEY=file-key\nHISTORIAN_DB_PASSWORD='a${HOME}b'\n")
    monkeypatch.setenv("LLM_API_KEY", "process-key")
    monkeypatch.setenv("PLANNER_API_KEY", "planner-key")
    secrets = load_secrets(path)
    assert secrets.api_key("planner").get_secret_value() == "planner-key"
    assert secrets.api_key("summarizer").get_secret_value() == "process-key"
    assert secrets.require("HISTORIAN_DB_PASSWORD").get_secret_value() == "a${HOME}b"
    assert "process-key" not in repr(secrets)
    assert "planner-key" not in secrets.model_dump_json()
    with pytest.raises(ConfigurationError, match="MEMORY_DB_USER"):
        secrets.require("MEMORY_DB_USER")
    with pytest.raises(ValidationError):
        secrets.model_copy(update={"LLM_API_KEY": 5}).api_key("summarizer")
