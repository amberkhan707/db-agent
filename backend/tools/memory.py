"""Host-scoped session memory. Neither model arguments nor evidence can select a thread."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from hashlib import sha256
import secrets
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from langmem import create_manage_memory_tool
from pydantic import Field, model_validator

from backend.database.connection import Connections, open_databases
from backend.settings import Secrets, Settings, StrictModel, Text


OpaqueId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]


class SessionKey(StrictModel):
    token: OpaqueId = Field(repr=False, exclude=True)
    # Browser chats require both a public selector and the private profile credential.
    browser: OpaqueId | None = Field(default=None, repr=False, exclude=True)

    @classmethod
    def new(cls, *, browser: str | None = None):
        return cls(token=secrets.token_urlsafe(32), browser=browser)


class RecentChat(StrictModel):
    id: OpaqueId
    title: str = Field(min_length=1, max_length=96)


class Turn(StrictModel):
    """Deliberately no table, result handle, raw model text, generated summary or owner."""
    question: str = Field(min_length=1, max_length=2048, repr=False)
    effective: str = Field(min_length=1, max_length=2048, repr=False)
    status: Literal["ok", "empty", "partial", "clarification", "greeting"]
    message: str = Field(min_length=1, max_length=512)
    assets: list[Annotated[Text, Field(max_length=64)]] = Field(max_length=2)
    signal: Annotated[Text, Field(max_length=128)] | None
    sql: str | None = Field(max_length=16384, repr=False)
    direct: bool
    date_ist: str = Field(pattern=r"^\d{4}-\d\d-\d\d$")

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        if (self.sql is None) != (self.status in {"clarification", "greeting"}):
            raise ValueError("Unverified SQL")
        if self.direct and (self.sql is None or self.question != "SQL query" or self.effective != "SQL query"):
            raise ValueError("Direct SQL must be private")
        return self

    def public(self):
        return self.model_dump(include={"question", "effective", "message", "status", "date_ist"})


class MemoryInput(StrictModel):
    action: Literal["open", "load", "save", "history", "clear", "resume", "check", "recent"]


class MemoryResult(StrictModel):
    revision: int = Field(ge=0)
    turns: tuple[Turn, ...] = ()
    chats: tuple[RecentChat, ...] = ()
    idle_remaining: int | None = Field(default=None, ge=0)


class MemoryErrorCode(RuntimeError):
    """Only stable reason codes reach the runtime gate."""


def _manage_memory(arguments, knowledge, settings):
    return MemoryInput.model_validate(arguments)


async def setup_memory(db: Connections):
    """Explicit migration on the verified writable server only, outside the request path."""
    async with db.memory_setup() as conn:
        await AsyncPostgresSaver(conn).setup()
        await AsyncPostgresStore(conn).setup()
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS db_agent_sessions (
                thread_id text PRIMARY KEY,
                revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
                head text,
                created_at timestamptz NOT NULL DEFAULT now(),
                last_seen timestamptz NOT NULL DEFAULT now(),
                expires_at timestamptz NOT NULL,
                CHECK ((revision = 0) = (head IS NULL))
            )""")
        await conn.execute("CREATE INDEX IF NOT EXISTS db_agent_sessions_expiry ON db_agent_sessions(expires_at)")
        await conn.execute("""
            ALTER TABLE db_agent_sessions
                ADD COLUMN IF NOT EXISTS browser_scope text,
                ADD COLUMN IF NOT EXISTS chat_id text,
                ADD COLUMN IF NOT EXISTS title varchar(96),
                ADD COLUMN IF NOT EXISTS last_message_at timestamptz""")
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS db_agent_sessions_recent
            ON db_agent_sessions(browser_scope, last_message_at DESC)
            WHERE browser_scope IS NOT NULL""")


async def _erase(conn, thread):
    await AsyncPostgresSaver(conn).adelete_thread(thread)
    await conn.execute("DELETE FROM store WHERE prefix = %s", ("dbagent." + thread,))


async def purge_expired(db: Connections) -> int:
    """Delete the registry, checkpoints and exact LangMem namespace in one transaction."""
    async with db.memory() as conn:
        rows = await (await conn.execute(
            "DELETE FROM db_agent_sessions WHERE expires_at <= now() RETURNING thread_id")).fetchall()
        for (thread,) in rows:
            await _erase(conn, thread)
        return len(rows)


@dataclass(repr=False)
class MemoryAccess:
    """One binding per request. Pending save content comes only from the host graph."""
    database: Callable[[], AbstractAsyncContextManager[Connections]]
    thread: str
    idle_minutes: int
    days: int
    revision: int | None = None
    pending: Turn | None = field(default=None, repr=False)
    browser_scope: str | None = None
    chat_id: str | None = None
    context_id: str | None = None

    async def _recent(self, conn):
        if not self.browser_scope:
            raise MemoryErrorCode("memory_unbound")
        # Ignore empty chats in Recents. A fresh blank chat still counts for idle time.
        rows = await (await conn.execute("""
            SELECT chat_id, title, ceil(extract(epoch FROM max(least(
                last_seen + make_interval(mins => %s), expires_at)) OVER () - now()))::integer
            FROM db_agent_sessions WHERE browser_scope=%s AND expires_at > now()
            ORDER BY last_message_at DESC NULLS LAST, chat_id
            """, (self.idle_minutes, self.browser_scope))).fetchall()
        remaining = rows[0][2] if rows else None
        if remaining is not None and remaining <= 0:
            raise MemoryErrorCode("session_idle")
        return MemoryResult(revision=0, idle_remaining=remaining,
                            chats=tuple(RecentChat(id=key, title=title) for key, title, _ in rows if title))

    async def dispatch(self, command: MemoryInput) -> MemoryResult:
        action = MemoryInput.model_validate(command).action
        if action == "save" and (self.pending is None or self.revision is None):
            raise MemoryErrorCode("memory_unbound")
        async with self.database() as db:
            if action != "save":
                await purge_expired(db)
            async with db.memory() as conn:
                if action == "recent":
                    return await self._recent(conn)
                if action == "open":
                    await conn.execute("""
                        INSERT INTO db_agent_sessions(thread_id, expires_at, browser_scope, chat_id)
                        VALUES (%s, now() + make_interval(days => %s), %s, %s)""",
                        (self.thread, self.days, self.browser_scope, self.chat_id))
                    return MemoryResult(revision=0)
                row = await (await conn.execute("""
                    SELECT revision, head, ceil(extract(epoch FROM
                        least(last_seen + make_interval(mins => %s), expires_at) - now()))::integer
                    FROM db_agent_sessions WHERE thread_id=%s AND expires_at > now() FOR UPDATE
                    """, (self.idle_minutes, self.thread))).fetchone()
                if not row:
                    raise MemoryErrorCode("session_unavailable")
                revision, head, remaining = row
                if action == "clear":
                    await _erase(conn, self.thread)
                    await conn.execute("DELETE FROM db_agent_sessions WHERE thread_id=%s", (self.thread,))
                    return MemoryResult(revision=0)
                if remaining <= 0 and action != "resume":
                    raise MemoryErrorCode("session_idle")
                # Polls and passive reloads must never keep a shared workstation unlocked.
                if action == "check":
                    return MemoryResult(revision=revision, idle_remaining=remaining)
                if action == "save" and revision != self.revision:
                    raise MemoryErrorCode("session_conflict")
                if action != "history":
                    await conn.execute("UPDATE db_agent_sessions SET last_seen=now() WHERE thread_id=%s",
                                       (self.thread,))
                if action == "resume":
                    return MemoryResult(revision=revision)
                saver = AsyncPostgresSaver(conn)
                store = AsyncPostgresStore(conn)
                namespace = ("dbagent", self.thread)
                config = {"configurable": {"thread_id": self.thread, "checkpoint_ns": ""}}
                if head:
                    config["configurable"]["checkpoint_id"] = head
                if action == "save":
                    turn = Turn.model_validate(self.pending)
                    key = str(uuid4())
                    # LangMem writes a host-assigned turn ID. The model has no mutation interface.
                    writer = create_manage_memory_tool(namespace=namespace, schema=Turn, store=store,
                                                       actions_permitted=("update",))
                    await writer.ainvoke({"action": "update", "id": key, "content": turn})
                    checkpoint = empty_checkpoint()
                    checkpoint.update(v=4, channel_values={"turn": key, "revision": revision+1},
                                      channel_versions={"turn": revision+1, "revision": revision+1})
                    # Greetings belong to the transcript, but never replace SQL follow-up context.
                    if turn.status == "greeting":
                        checkpoint["channel_values"]["context"] = self.context_id
                        checkpoint["channel_versions"]["context"] = revision+1
                    await saver.aput(config, checkpoint, {"source": "update", "step": revision+1}, {})
                    title = " ".join(turn.question.split())[:96] or "Historian query"
                    await conn.execute("""UPDATE db_agent_sessions SET head=%s, revision=revision+1,
                                          title=coalesce(title, %s), last_message_at=now()
                                          WHERE thread_id=%s""",
                                       (checkpoint["id"], title if self.browser_scope else None, self.thread))
                    return MemoryResult(revision=revision+1)
                # Load just the last committed turn for reasoning. History follows parent links.
                turns = []
                for index in range(min(revision, 100 if action == "history" else 1)):
                    item = await saver.aget_tuple(config)
                    if item is None:
                        raise MemoryErrorCode("memory_corrupt")
                    values = item.checkpoint["channel_values"]
                    if (set(values) not in ({"turn", "revision"}, {"turn", "revision", "context"})
                            or type(values["revision"]) is not int
                            or values["revision"] != revision-index or type(values["turn"]) is not str):
                        raise MemoryErrorCode("memory_corrupt")
                    turn = await _read_turn(store, namespace, values["turn"])
                    if ("context" in values) != (turn.status == "greeting"):
                        raise MemoryErrorCode("memory_corrupt")
                    if action == "load":
                        self.context_id = values.get("context", values["turn"])
                        if self.context_id is None:
                            break
                        if turn.status == "greeting":
                            turn = await _read_turn(store, namespace, self.context_id)
                            if turn.status == "greeting":
                                raise MemoryErrorCode("memory_corrupt")
                    turns.append(turn)
                    config = item.parent_config
                    if revision-index > 1 and not config:
                        raise MemoryErrorCode("memory_corrupt")
                if action == "load":
                    self.revision = revision
                return MemoryResult(revision=revision, turns=tuple(reversed(turns)), idle_remaining=remaining)


async def _read_turn(store, namespace, key):
    record = await store.aget(namespace, str(UUID(key)))
    if record is None or set(record.value) != {"content"}:
        raise MemoryErrorCode("memory_corrupt")
    return Turn.model_validate(record.value["content"])


class PostgresMemory:
    def __init__(self, settings: Settings, credentials: Secrets):
        self.settings = Settings.model_validate(settings)
        self.credentials = credentials

    def database(self):
        return open_databases(self.settings.databases, self.credentials)

    def bind(self, key: SessionKey, fixture: bool) -> MemoryAccess:
        key = SessionKey.model_validate(key)
        source = self.settings.databases.historian
        source_scope = (source.host, source.port, source.database, source.schema_name, fixture)
        scope = (*source_scope, key.token)
        profile = None
        if key.browser:
            profile = sha256(repr((*source_scope, "browser", key.browser)).encode()).hexdigest()
            scope = (profile, key.token)
        thread = sha256(repr(scope).encode()).hexdigest()
        limits = self.settings.agent
        return MemoryAccess(self.database, thread, limits.session_idle_minutes, limits.history_retention_days,
                            browser_scope=profile, chat_id=key.token if profile else None)
