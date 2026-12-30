"""Two independent async pools. There is deliberately no text-to-SQL entry point here."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

from psycopg import AsyncConnection, Error
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from backend.settings import DatabaseRole, Databases, Endpoint, Historian, Secrets


class DatabaseError(RuntimeError):
    """Connection failure safe to report to a caller."""


def _pool(role: DatabaseRole, config: Endpoint, secrets: Secrets) -> AsyncConnectionPool:
    prefix = role.upper()
    # Pass separate libpq parameters. Credentials never become part of a URL.
    return AsyncConnectionPool(
        name=role, open=False, min_size=config.pool_min, max_size=config.pool_max,
        timeout=config.connect_timeout_seconds, reconnect_timeout=config.connect_timeout_seconds,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "host": config.host, "port": config.port, "dbname": config.database,
            "user": secrets.require(f"{prefix}_DB_USER").get_secret_value(),
            "password": secrets.require(f"{prefix}_DB_PASSWORD").get_secret_value(),
            "sslmode": config.sslmode, "connect_timeout": config.connect_timeout_seconds,
            "application_name": f"db_agent_{role}",
            "options": (
                f"-c default_transaction_read_only={'on' if role == 'historian' else 'off'} "
                f"-c statement_timeout={config.statement_timeout_ms} "
                f"-c timezone={config.timezone} -c search_path={config.schema_name}"
            ),
        },
    )


@dataclass(frozen=True)
class MemoryConnection:
    _memory: AsyncConnectionPool

    @asynccontextmanager
    async def memory(self) -> AsyncIterator[AsyncConnection]:
        async with self._memory.connection() as conn:
            async with conn.transaction():
                yield conn

    @asynccontextmanager
    async def memory_setup(self) -> AsyncIterator[AsyncConnection]:
        """LangGraph's concurrent index migrations require autocommit."""
        async with self._memory.connection() as conn:
            await conn.set_autocommit(True)
            try:
                yield conn
            finally:
                await conn.set_autocommit(False)


@dataclass(frozen=True)
class Connections(MemoryConnection):
    _historian: AsyncConnectionPool
    historian_identity: tuple

    @asynccontextmanager
    async def historian(self) -> AsyncIterator[AsyncConnection]:
        async with self._historian.connection() as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("SET TRANSACTION READ ONLY")
                yield conn


async def server_identity(conn: AsyncConnection) -> tuple:
    result = await conn.execute("SELECT current_setting('port'), pg_postmaster_start_time()")
    return await result.fetchone()


async def _verify(pool: AsyncConnectionPool, config: Endpoint) -> tuple:
    async with pool.connection() as conn:
        if conn.info.server_version // 10000 != config.server_major:
            raise DatabaseError(f"{pool.name} requires PostgreSQL {config.server_major}")
        result = await conn.execute("""
            SELECT current_database(), current_setting('transaction_read_only'),
                   current_setting('port'), pg_postmaster_start_time(),
                   rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
            FROM pg_catalog.pg_roles WHERE rolname = current_user
        """)
        database, read_only, port, started, elevated = await result.fetchone()
        if elevated:
            raise DatabaseError(f"{pool.name} requires a non-administrative application role")
        if database != config.database or read_only != ("on" if pool.name == "historian" else "off"):
            raise DatabaseError(f"{pool.name} database or transaction mode mismatch")
        return port, started


@asynccontextmanager
async def _verified_pool(pool: AsyncConnectionPool, endpoint: Endpoint) -> AsyncIterator[tuple]:
    try:
        try:
            await pool.open(wait=True, timeout=endpoint.connect_timeout_seconds + 1)
            identity = await _verify(pool, endpoint)
        except (Error, PoolTimeout, OSError):
            raise DatabaseError(f"{pool.name} unavailable. Check endpoint, credentials and grants.") from None
        yield identity
    finally:
        await pool.close()


@asynccontextmanager
async def inspect_historian(config: Historian, secrets: Secrets) -> AsyncIterator[AsyncConnection]:
    """A consistent read-only snapshot for metadata checks, independent of agent memory."""
    config = Historian.model_validate(config)
    pool = _pool("historian", config, secrets)
    async with _verified_pool(pool, config), pool.connection() as conn:
        async with conn.transaction(force_rollback=True):
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await conn.execute("SET LOCAL search_path = pg_catalog")
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            yield conn


@asynccontextmanager
async def open_memory(config: Databases, secrets: Secrets, historian_identity: tuple) -> AsyncIterator[MemoryConnection]:
    """Check the writable server against the identity obtained during historian startup."""
    config = Databases.model_validate(config)
    if config.memory is None:
        raise DatabaseError("Missing memory database")
    pool = _pool("memory", config.memory, secrets)
    async with _verified_pool(pool, config.memory) as identity:
        if identity == historian_identity:
            raise DatabaseError("Both connections appear to target the same PostgreSQL server")
        yield MemoryConnection(pool)


@asynccontextmanager
async def open_databases(config: Databases, secrets: Secrets) -> AsyncIterator[Connections]:
    """Explicit setup and diagnostics can request both pools."""
    config = Databases.model_validate(config)
    historian = _pool("historian", config.historian, secrets)
    async with _verified_pool(historian, config.historian) as identity:
        async with open_memory(config, secrets, identity) as db:
            yield Connections(db._memory, historian, identity)
