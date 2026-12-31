"""Public agent service. Share configuration and clients, isolate each request."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from backend.agent.graph import Answer, _Run, _build_workflow
from backend.agent.plan import normalize_question
from backend.agent.results import ResultStore
from backend.database.catalog import load_knowledge
from backend.llm.client import LLMClient
from backend.settings import ConfigurationError, Settings
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.historian import HistorianSource
from backend.tools.memory_contract import MemoryBackend, SessionKey
from backend.tools.registry import active_tools
from backend.util.clarification import ReplyId


class Agent:
    """Shared clients and settings. Only trusted host code can select fixture mode or inject dependencies."""

    def __init__(self, settings: Settings, source: HistorianSource, planner: LLMClient | None,
                 generator: LLMClient | None = None, *, fixture: bool = False, summarizer: LLMClient | None = None,
                 memory: MemoryBackend | None = None, rewriter: LLMClient | None = None,
                 router: LLMClient | None = None):
        self.settings = Settings.model_validate(settings)
        self.settings.check_runtime()
        self.features = self.settings.active
        self.tools = active_tools(self.settings)
        self.knowledge = load_knowledge(self.settings.databases.historian)
        # A host can supply just a historian for direct SQL.
        self.clients = {"planner": planner} if planner is not None else {}
        if planner is not None and self.features.sql_generator:
            if generator is None:
                raise ConfigurationError("Missing SQL generator client")
            self.clients["sql_generator"] = generator
        if self.features.summarizer and summarizer is not None:
            self.clients["summarizer"] = summarizer
        if planner is not None:
            for role, local in (("route", router), ("recall", rewriter)):
                if role == "recall" and not self.features.followups:
                    continue
                mode = getattr(self.settings.llm, role).mode
                if mode == "ifm":
                    self.clients[role] = planner
                elif mode == "local" and local is not None:
                    self.clients[role] = local
        self.results = (ResultStore(self.settings.agent, export_enabled=self.features.csv_export)
                        if self.features.result_cache else None)
        self.source, self.fixture = source, fixture
        self.memory = memory if self.features.memory else None
        self.workflow = _build_workflow(self.features)

    def _bind(self, key: SessionKey):
        if not self.features.memory:
            raise ToolError("disabled")
        if self.memory is None:
            raise ToolError("memory_unavailable")
        return self.memory.bind(SessionKey.model_validate(key), self.fixture)

    async def _manage(self, key: SessionKey, action: str):
        access = self._bind(key)
        gate = ToolSession(self.settings, self.source, permissions=frozenset({"memory_only"}), memory=access)
        result = await gate.dispatch(ToolCall(name="manage_memory", arguments={"action": action}))
        if action == "clear" and self.results:
            self.results.clear_owner(access.thread)
        return result

    async def start_session(self, *, browser: str | None = None) -> SessionKey:
        key = SessionKey.new(browser=browser)
        await self._manage(key, "open")
        return key

    async def recent_sessions(self, key: SessionKey):
        return await self._manage(key, "recent")

    async def history(self, key: SessionKey) -> list[dict]:
        result = await self._manage(key, "history")
        return [turn.public(revision=result.revision if self.features.followups else None) for turn in result.turns]

    async def browser_session(self, key: SessionKey, *, history: bool = False):
        result = await self._manage(key, "history" if history else "check")
        turns = [t.public(revision=result.revision if self.features.followups else None) for t in result.turns]
        return self._bind(key).thread, result.revision, result.idle_remaining, turns

    async def clear_session(self, key: SessionKey):
        await self._manage(key, "clear")

    async def resume_session(self, key: SessionKey):
        await self._manage(key, "resume")

    async def ask(self, question: str, *, now: datetime | None = None, owner: str | None = None,
                  progress: Callable[[str], None] | None = None, session: SessionKey | None = None,
                  reply_to: ReplyId | None = None) -> Answer:
        question = normalize_question(question)
        if reply_to is not None:
            reply_to = TypeAdapter(ReplyId).validate_python(reply_to, strict=True)
        zone = ZoneInfo(self.settings.databases.historian.timezone)
        if now is not None and now.tzinfo is None:
            raise ValueError("Reference time must include its timezone")
        current = now.astimezone(zone) if now else datetime.now(zone)
        if owner is not None and (type(owner) is not str or not owner.strip()):
            raise ValueError("Invalid result owner")
        if session is not None and owner is not None:
            raise ValueError("Session already determines the result owner")
        access = self._bind(session) if session is not None else None
        run = _Run(self, current, progress, access.thread if access else owner or ResultStore.new_owner(), access)
        try:
            return await run.invoke(question, reply_to=reply_to)
        except asyncio.CancelledError:
            if self.results and run.preview:
                self.results.discard(run.preview.result_id, owner=run.owner)
            raise
