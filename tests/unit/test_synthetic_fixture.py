from datetime import date
from types import SimpleNamespace

import pytest

from backend.settings import load_settings
from tests.fixtures.historian import BASE, SUPPORT, fixture, seed
from evals.harness.tool_safety import transitions


def test_disabled_event_source_and_linked_rows():
    batches = fixture(date(2026, 12, 28))
    approved = set(load_settings().databases.historian.allowed_columns)
    assert batches.keys() == approved | SUPPORT
    assert sum(len(batches[name].rows) for name in approved) == 5013
    identity = batches["lntds_users"]
    assert identity.rows == [(BASE, "SYNTHETIC_EVENT_SOURCE", "Synthetic", BASE, "N", "N", "Y", True)]
    assert not {"password", "token", "api_key", "user_type"}.intersection(identity.fields)
    events = batches["lntds_event_source"].rows
    assert len(events) == 13 and all(row[-1] == BASE for row in events)
    assert batches["lntds_alarm_configuration"].rows[0][-2:] == (False, False)
    for name, batch in batches.items():
        if name not in {"lntds_assets", "lntds_asset_status_codes"}:
            keys = [row[0] for row in batch.rows]
            assert len(keys) == len(set(keys)) and max(keys) < 0


@pytest.mark.parametrize("address,expected", [("127.0.0.2", "Unexpected server"), ("127.0.0.1", "is populated")])
def test_seed_guard_before_first_insert(address, expected):
    class Guard:
        autocommit = False
        info = SimpleNamespace(server_version=170012)
        statements = []

        def execute(self, statement):
            self.statements.append(str(statement))
            return self

        def fetchone(self):
            if "current_database" in self.statements[-1]:
                return "ScadaDB", address, 5432
            return (1,)

    conn = Guard()
    with pytest.raises(RuntimeError, match=expected):
        seed(conn, fixture(date(2026, 12, 28)))
    assert not any("INSERT" in s for s in conn.statements)


def test_transition_oracle_does_not_count_initial_or_repeated_on():
    assert transitions((("unknown", 1), ("a", 1), ("b", 0), ("c", 1)))["off_to_on"] == 1
