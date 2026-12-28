import asyncio

import pytest
from pydantic import ValidationError

from backend.database import connection
from backend.settings import Secrets, load_settings


@pytest.mark.parametrize("bad_role", ["historian", "memory"])
def test_validate_model_copy_before_pool_construction(monkeypatch, bad_role):
    config = load_settings().databases
    endpoint = getattr(config, bad_role).model_copy(update={"statement_timeout_ms": 0})
    bad = config.model_copy(update={bad_role: endpoint})
    monkeypatch.setattr(connection, "_pool", lambda *args: pytest.fail("Invalid config reached pool"))

    async def run():
        async with connection.open_databases(bad, Secrets()):
            pytest.fail("Invalid config permitted")

    with pytest.raises(ValidationError):
        asyncio.run(run())


def test_timeout_is_sanitized_and_partial_start_closes(monkeypatch):
    closed = []

    class Pool:
        def __init__(self, name, *args):
            self.name = name

        async def open(self, **kwargs):
            if self.name == "memory":
                raise connection.PoolTimeout("never-print-connection-strings")

        async def close(self):
            closed.append(self.name)

    async def verified(*args):
        return (5432, 123)

    monkeypatch.setattr(connection, "_pool", Pool)
    monkeypatch.setattr(connection, "_verify", verified)

    async def run():
        async with connection.open_databases(load_settings().databases, Secrets()):
            pytest.fail("Unexpected successful connection")

    with pytest.raises(connection.DatabaseError) as result:
        asyncio.run(run())
    assert "never-print" not in str(result.value)
    assert "memory unavailable" in str(result.value)
    assert closed == ["memory", "historian"]
