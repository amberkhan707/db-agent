"""Host-scoped session memory. Neither model arguments nor evidence can select a thread."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID, uuid4

from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from langmem import create_manage_memory_tool

from backend.database.connection import MemoryConnection, open_databases, open_memory
from backend.settings import Secrets, Settings
from backend.tools.memory_contract import (
    MemoryErrorCode, MemoryInput, MemoryResult, RecentChat, SessionKey, Turn,
)
from backend.util.recall import TextRecall


async def setup_memory(db: MemoryConnection):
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


async def purge_expired(db: MemoryConnection) -> int:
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
    database: Callable[[], AbstractAsyncContextManager[MemoryConnection]]
    thread: str
    idle_minutes: int
    days: int
    revision: int | None = None
    pending: Turn | None = field(default=None, repr=False)
    browser_scope: str | None = None
    chat_id: str | None = None
    context_id: str | None = None
    followups: bool = True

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
        command = MemoryInput.model_validate(command)
        action = command.action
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
                    self.revision = revision
                    return MemoryResult(revision=revision, idle_remaining=remaining)
                if action == "save" and revision != self.revision:
                    raise MemoryErrorCode("session_conflict")
                if action != "history":
                    await conn.execute("UPDATE db_agent_sessions SET last_seen=now() WHERE thread_id=%s",
                                       (self.thread,))
                if action == "resume":
                    return MemoryResult(revision=revision)
                config = {"configurable": {"thread_id": self.thread, "checkpoint_ns": ""}}
                if head:
                    config["configurable"]["checkpoint_id"] = head
                if action == "save":
                    return await self._save(conn, config, revision)
                if action == "load":
                    self.revision = revision
                    self.context_id = None
                    if not self.followups:
                        return MemoryResult(revision=revision, idle_remaining=remaining)
                turns = await self._turns(conn, head, revision, command)
                return MemoryResult(revision=revision, turns=turns, idle_remaining=remaining)

    async def _save(self, conn, config, revision: int) -> MemoryResult:
        """Write the turn, checkpoint and session head in the same transaction."""
        saver = AsyncPostgresSaver(conn)
        store = AsyncPostgresStore(conn)
        namespace = ("dbagent", self.thread)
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

    async def _turns(self, conn, head, revision: int, command: MemoryInput) -> tuple[Turn, ...]:
        """Read the committed chain in batches. UI history and recall have independent limits."""
        history = command.action == "history"
        limit = min(revision, 100) if history else revision
        if not limit:
            return ()
        ranking = TextRecall(command.question or "")
        turns = []
        expected = head
        # Both sides of the join are scoped by the host. No search text becomes SQL.
        async with conn.cursor(name="session_turns") as cursor:
            cursor.itersize = 32
            await cursor.execute("""
                SELECT c.checkpoint_id, c.parent_checkpoint_id, c.checkpoint->'channel_values', s.value
                FROM checkpoints c LEFT JOIN store s
                  ON s.prefix = %s AND s.key = c.checkpoint->'channel_values'->>'turn'
                WHERE c.thread_id = %s AND c.checkpoint_ns = ''
                ORDER BY (c.checkpoint->'channel_values'->>'revision')::bigint DESC LIMIT %s
            """, ("dbagent." + self.thread, self.thread, limit))
            remaining = revision
            async for key, parent, values, record in cursor:
                if (key != expected or not isinstance(values, dict)
                        or set(values) not in ({"turn", "revision"}, {"turn", "revision", "context"})
                        or type(values["revision"]) is not int or values["revision"] != remaining
                        or type(values["turn"]) is not str
                        or not isinstance(record, dict) or set(record) != {"content"}
                        or bool(parent) != (remaining > 1)):
                    raise MemoryErrorCode("memory_corrupt")
                turn = Turn.model_validate(record["content"])
                if ("context" in values) != (turn.status == "greeting"):
                    raise MemoryErrorCode("memory_corrupt")
                turn_id = str(UUID(values["turn"]))
                expected, remaining = parent, remaining - 1
                if history:
                    turns.append(turn)
                elif turn.clarification and (command.question or values["revision"] != revision):
                    # Only the current prompt can accept a reply. It is not a past data request.
                    continue
                elif turn.status != "greeting":
                    if self.context_id is None:
                        self.context_id = turn_id
                    ranking.consider(values["revision"], turn)
                    if ranking.complete:
                        break
            else:
                if remaining != revision - limit:
                    raise MemoryErrorCode("memory_corrupt")
        return tuple(reversed(turns)) if history else ranking.turns()


class PostgresMemory:
    def __init__(self, settings: Settings, credentials: Secrets, *, historian_identity: tuple | None = None):
        self.settings = Settings.model_validate(settings)
        if not self.settings.active.memory:
            raise MemoryErrorCode("disabled")
        self.credentials = credentials
        self._historian_identity = historian_identity

    @asynccontextmanager
    async def database(self):
        config = self.settings.databases
        if self._historian_identity is None:
            # Standalone setup can run without the agent bootstrap.
            async with open_databases(config, self.credentials) as db:
                self._historian_identity = db.historian_identity
                yield db
            return
        async with open_memory(config, self.credentials, self._historian_identity) as db:
            yield db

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
                            browser_scope=profile, chat_id=key.token if profile else None,
                            followups=self.settings.active.followups)
