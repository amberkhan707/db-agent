"""One tool budget per request. Only explicit, scoped sessions can share turn metadata."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import json
import re
from time import perf_counter
from typing import Callable, TypedDict
from zoneinfo import ZoneInfo

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from backend.agent.followup import resolve_followup
from backend.agent.plan import (
    PLANNER, SQL_GENERATOR, Clarify, InvalidPlan, Plan, SQLReply, check_plan, time_window,
)
from backend.agent.queries import Grounding, UnreliableResult, contract, finish
from backend.agent.results import ResultPage, ResultStore, ResultTooWide
from backend.agent.summary import SUMMARIZER, Selection, Summary, facts_for, render
from backend.database.catalog import load_knowledge
from backend.database.connection import inspect_historian
from backend.database.inspection import check_inventory, read_inventory
from backend.llm.client import CallMetrics, LLMClient, measured_call
from backend.llm.provider import build_llm_client
from backend.settings import ConfigurationError, Settings, load_secrets, load_settings, parse_json
from backend.tools import Asset, Measurement, SchemaResult, ToolCall, ToolError, ToolSession
from backend.tools.historian import HistorianSource, TableResult
from backend.tools.memory import MemoryAccess, PostgresMemory, SessionKey, Turn
from backend.tools.session import ToolTrace


class State(TypedDict, total=False):
    question: str
    context: SchemaResult
    plan: Plan
    grounded: Grounding
    candidate: str
    error: str
    replans: int
    repairs: int


@dataclass(frozen=True)
class Attempt:
    purpose: str
    metrics: CallMetrics | None
    outcome: str
    elapsed_ms: float


@dataclass(frozen=True, repr=False)
class Answer:
    status: str
    message: str
    table: TableResult | None
    assumptions: tuple[str, ...]
    reason: str
    calls: tuple[Attempt, ...]
    tools: tuple[ToolTrace, ...]
    steps: tuple[str, ...]
    replans: int
    repairs: int
    # Internal evidence only. Never include this field in UI responses.
    grounding: Grounding | None
    sql: str | None
    preview: ResultPage | None
    summary: Summary | None
    owner: str = field(repr=False)
    revision: int | None = None

    def public(self) -> dict:
        """Only the preview, download reference and user-facing facts leave the backend."""
        output = {"status": self.status, "message": self.message, "assumptions": self.assumptions}
        if self.preview:
            output.update(self.preview.model_dump(mode="json"))
        if self.summary:
            output["summary"] = self.summary.text
        return output


class Stop(Exception):
    pass


class Agent:
    """Shared clients and settings. Only trusted host code can select fixture mode or inject dependencies."""

    def __init__(self, settings: Settings, source: HistorianSource, planner: LLMClient,
                 generator: LLMClient, *, fixture: bool = False, summarizer: LLMClient | None = None,
                 memory: PostgresMemory | None = None):
        self.settings = Settings.model_validate(settings)
        self.knowledge = load_knowledge(self.settings.databases.historian)
        self.clients = {"planner": planner, "sql_generator": generator}
        if summarizer is not None:
            self.clients["summarizer"] = summarizer
        self.results = ResultStore(self.settings.agent)
        self.source, self.fixture = source, fixture
        self.memory = memory

    def _bind(self, key: SessionKey):
        if self.memory is None:
            raise ToolError("memory_unavailable")
        return self.memory.bind(SessionKey.model_validate(key), self.fixture)

    async def _manage(self, key: SessionKey, action: str):
        access = self._bind(key)
        gate = ToolSession(self.settings, self.source, permissions=frozenset({"memory_only"}), memory=access)
        result = await gate.dispatch(ToolCall(name="manage_memory", arguments={"action": action}))
        if action == "clear":
            self.results.clear_owner(access.thread)
        return result

    async def start_session(self, *, browser: str | None = None) -> SessionKey:
        key = SessionKey.new(browser=browser)
        await self._manage(key, "open")
        return key

    async def recent_sessions(self, key: SessionKey):
        return await self._manage(key, "recent")

    async def history(self, key: SessionKey) -> list[dict]:
        return [turn.public() for turn in (await self._manage(key, "history")).turns]

    async def browser_session(self, key: SessionKey, *, history: bool = False):
        result = await self._manage(key, "history" if history else "check")
        return self._bind(key).thread, result.revision, result.idle_remaining, [t.public() for t in result.turns]

    async def clear_session(self, key: SessionKey):
        await self._manage(key, "clear")

    async def resume_session(self, key: SessionKey):
        await self._manage(key, "resume")

    async def ask(self, question: str, *, now: datetime | None = None, owner: str | None = None,
                  progress: Callable[[str], None] | None = None, session: SessionKey | None = None) -> Answer:
        if type(question) is not str or not question.strip() or len(question) > 2048 or "\x00" in question:
            raise ValueError("Enter a question of 1 to 2048 characters.")
        zone = ZoneInfo(self.settings.databases.historian.timezone)
        if now is not None and now.tzinfo is None:
            raise ValueError("Reference time must include its timezone")
        current = now.astimezone(zone) if now else datetime.now(zone)
        if owner is not None and (type(owner) is not str or not owner.strip()):
            raise ValueError("Invalid result owner")
        if session is not None and owner is not None:
            raise ValueError("Session already determines the result owner")
        access = self._bind(session) if session is not None else None
        run = _Run(self, current, progress, access.thread if access else owner or self.results.new_owner(), access)
        try:
            return await run.invoke(question.strip())
        except asyncio.CancelledError:
            if run.preview:
                self.results.discard(run.preview.result_id, owner=run.owner)
            raise


class _Run:
    def __init__(self, agent: Agent, now: datetime, progress, owner: str, memory: MemoryAccess | None):
        self.agent = agent
        self.config = agent.settings
        self.now = now
        self.progress = progress
        self.owner = owner
        self.preview = self.summary = None
        self.memory = memory
        self.revision = None
        self.effective = self.plan_context = self.replay = None
        permissions = {"catalog_read", "historian_read"}
        if memory:
            permissions.add("memory_only")
        self.session = ToolSession(self.config, agent.source, permissions=frozenset(permissions), memory=memory)
        self.calls: list[Attempt] = []
        self.steps: list[str] = []
        self.notes: list[str] = ["Synthetic ScadaDB fixture."] if agent.fixture else []
        self.status, self.message, self.reason = "failed", "I could not complete this request.", "incomplete"
        self.result = self.grounding = self.sql = None
        self.replans = self.repairs = 0

    def done(self, status, message, reason):
        self.status, self.message, self.reason = status, message, reason
        return Command(goto=END)

    async def model(self, purpose, instruction, payload, shape):
        profile = self.config.llm.select(purpose)
        if len(self.calls) >= self.config.agent.max_llm_calls:
            raise Stop("model_budget")
        content = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        # Conservative UTF-8 input bound. Usage accounting uses reported provider tokens.
        if len((instruction + content).encode()) + 64 > profile.max_input_tokens:
            raise Stop("input_budget")
        started, metrics, status = perf_counter(), None, "provider_error"
        try:
            try:
                reply, metrics = await asyncio.wait_for(
                    asyncio.to_thread(measured_call, self.agent.clients[purpose], profile, instruction, content),
                    timeout=profile.timeout_seconds + 1)
            except TimeoutError:
                status = "model_timeout"
                raise Stop(status) from None
            except Exception:
                raise Stop(status) from None
            status = "invalid_json"
            if reply.finish_reason not in (None, "stop") or len(reply.text) > 65536:
                status = "incomplete_reply"
                raise ValueError(status)
            output = shape.model_validate(parse_json(reply.text))
            status = "parsed"
            return output
        finally:
            self.calls.append(Attempt(purpose, metrics, status, round((perf_counter()-started)*1000, 3)))

    async def tool(self, name, **arguments):
        return await self.session.dispatch(ToolCall(name=name, arguments=arguments))

    async def recall(self, state):
        loaded = await self.tool("manage_memory", action="load")
        previous = loaded.turns[-1] if loaded.turns else None
        resolved = resolve_followup(state["question"], previous)
        if resolved.inherited:
            self.notes.append("Using the previous question in this session. Reading the historian again.")
        self.effective, self.replay = resolved.question, resolved.replay_sql
        return Command(goto="route", update={"question": self.effective})

    async def remember(self, original: str):
        direct = self.sql is not None and self.grounding is None
        plan = self.plan_context
        effective = self.effective
        if self.grounding and self.grounding.window:
            # Anchor implicit dates and yesterday so a follow-up after midnight stays on the same day.
            window = self.grounding.window
            date = window.start.date().isoformat()
            effective = re.sub(r"\b(?:today|yesterday)\b", date, effective, flags=re.I)
            if window.assumed_today and len(effective) <= 2034:
                effective = effective.rstrip(" .?!") + " on " + date
        self.memory.pending = Turn(
            question="SQL query" if direct else original,
            effective="SQL query" if direct else effective,
            signal=plan.signal if plan else None, assets=plan.assets if plan else [],
            status=self.status, message=self.message, sql=self.sql, direct=direct,
            date_ist=self.now.date().isoformat())
        self.revision = (await self.tool("manage_memory", action="save")).revision

    async def route(self, state):
        q = state["question"]
        if re.fullmatch(r"(?:hi|hello|hey|thanks|thank you|good (?:morning|evening|afternoon))[ !.]*", q, re.I):
            return self.done("greeting", "Hello! What would you like to check in the historian?", "greeting")
        if re.match(r"(?i)^(?:select|with|insert|delete|update|drop|alter|truncate|create|copy|grant|call)\b", q):
            return Command(goto="validate_sql", update={"candidate": q})
        if re.search(r"(?i)\b(?:passwords?|secrets?|api keys?|credentials?|connection strings?)\b", q):
            return self.done("unsupported", "I can only help with approved historian data.", "restricted")
        return Command(goto="retrieve")

    async def retrieve(self, state):
        question = " ".join(state["question"].split())
        context = await self.tool("search_schema", question=question)
        if context.status == "no_match":
            return self.done("unsupported", "Please ask about historian assets, readings, alarms or events.", "out_of_scope")
        return Command(goto="plan", update={"context": context})

    async def plan(self, state):
        context = state["context"]
        payload = {"question": state["question"], "sources": [hit.table for hit in context.tables],
                   "terms": [t.name for t in context.terms], "previous_error": state.get("error")}
        try:
            plan = await self.model("planner", PLANNER, payload, Plan)
            self.plan_context = plan
            check_plan(plan, state["question"])
        except (ValueError, RecursionError) as exc:
            if self.replans >= self.config.agent.max_replans:
                raise Stop("replan_limit")
            self.replans += 1
            code = str(exc) if isinstance(exc, InvalidPlan) else "invalid_plan_json"
            return Command(goto="plan", update={"error": code, "replans": self.replans})
        if plan.intent == "unsupported":
            return self.done("unsupported", "I can only retrieve approved historian data.", "unsupported")
        if plan.intent == "clarify":
            raise Clarify("Which asset, measurement or time range should I use?")
        return Command(goto="ground", update={"plan": plan, "error": ""})

    async def ground(self, state):
        plan = Plan.model_validate(state["plan"])
        q = state["question"]
        rules = self.agent.knowledge.dictionary.rules
        window = None
        if plan.intent not in {"assets", "snapshot"}:
            window = time_window(q, self.now, rules)
            if window.assumed_today:
                self.notes.append(f"No date supplied. Using today, {window.start.date()} IST.")
            self.notes.append(f"IST range [{window.start.isoformat(' ')}, {window.end.isoformat(' ')}).")
        if plan.intent == "alarms":
            self.notes.append("Using alarm event occurrences, separately from notifications.")
        if plan.intent == "status" and self.agent.fixture:
            self.notes.append("Using the latest recorded asset status in the fixture window.")
        assets, signals = [], []
        for mention in plan.assets:
            match = await self.tool("resolve_asset", query=mention)
            if not isinstance(match.selected, Asset):
                raise Clarify("I could not identify a unique asset. What is its exact name or alias?")
            assets.append(match.selected)
        lookups = []
        if plan.intent == "transitions":
            if not self.agent.fixture and "running" not in q.casefold():
                raise Clarify("Which mapped discrete signal should I use to count OFF to ON changes?")
            lookups = [(assets[0], "running")]
        elif plan.intent == "setpoint":
            if not self.agent.fixture and not re.search("active power", q, re.I):
                raise Clarify("Which measured signal and setpoint should I compare?")
            lookups = [(assets[0], "active power setpoint"), (assets[0], "active power")]
            self.notes.append("Comparing asset-level active power setpoint with measured power at exact timestamps.")
        elif plan.signal:
            lookups = [(asset, plan.signal) for asset in assets]
        for asset, name in lookups:
            match = await self.tool("resolve_measurement", asset_id=asset.asset_id, query=name)
            signal = match.selected
            if not isinstance(signal, Measurement) or signal.asset_type_seq != asset.asset_type_seq:
                raise Clarify("I could not verify one signal and its unit. Which exact measurement should I use?")
            signals.append(signal)
        if signals:
            self.notes.append("Signal units: " + ", ".join(dict.fromkeys(m.uom for m in signals)) + ".")
        self.grounding = contract(plan, state["context"], window, tuple(assets), tuple(signals), q, self.agent.fixture)
        if self.replay:
            return Command(goto="validate_sql", update={"grounded": self.grounding, "candidate": self.replay})
        return Command(goto="generate", update={"grounded": self.grounding})

    def retry(self, code):
        if self.repairs >= self.config.agent.max_sql_repairs:
            raise Stop("repair_limit")
        self.repairs += 1
        return Command(goto="generate", update={"error": code, "repairs": self.repairs, "candidate": ""})

    async def generate(self, state):
        payload = {"read": state["grounded"].read.prompt(), "previous_error": state.get("error")}
        try:
            proposal = await self.model("sql_generator", SQL_GENERATOR, payload, SQLReply)
        except (ValueError, RecursionError):
            return self.retry("invalid_sql_json")
        return Command(goto="validate_sql", update={"candidate": proposal.sql})

    async def validate_sql(self, state):
        g = state.get("grounded")
        expected = g.read.reference() if g else None
        try:
            self.session.preflight(ToolCall(name="execute_sql", arguments={"sql": state["candidate"]}),
                                   expected_sql=expected)
        except ToolError as exc:
            if not g:
                return self.done("rejected", "Only approved read-only SELECT queries are supported.", "sql_rejected")
            if str(exc) in {"tool_budget", "session_budget", "disabled", "invalid_contract", "permission_denied"}:
                raise
            return self.retry(str(exc))
        return Command(goto="execute")

    async def execute(self, state):
        g = state.get("grounded")
        prior = None
        if g and g.prior:
            prior = await self.tool("execute_sql", sql=g.prior.reference())
        self.sql = state["candidate"]
        table = await self.session.dispatch(ToolCall(name="execute_sql", arguments={"sql": self.sql}),
                                            expected_sql=g.read.reference() if g else None)
        self.result = finish(g, table, prior, self.config.tools.execute_sql.max_read_bytes) if g else table
        return Command(goto="publish")

    async def publish(self, state):
        try:
            self.result, self.preview = self.agent.results.publish(self.result, owner=self.owner)
        except ResultTooWide as exc:
            self.result = None
            return self.done("failed", "A complete CSV header or row cannot fit. Select fewer columns.", str(exc))
        if self.result.truncated:
            if self.result.limit_reason == "csv_limit":
                cap = self.config.agent.csv_max_bytes
                bound = "2 MB" if cap == 2_000_000 else f"{cap:,} bytes"
                message = f"The result exceeds {bound}. Only complete rows that fit are available."
            else:
                message = "The query reached the read limit. Only the retrieved rows are available."
            self.summary = Summary(text="The data is too large to summarize in full.", source="skipped", reason="partial")
            return self.done("partial", message, "truncated")
        if not self.result.rows:
            return self.done("empty", "No matching data was available.", "no_rows")
        return Command(goto="summarize")

    async def summarize(self, state):
        if self.result.payload_bytes + 64 > self.config.llm.summarizer.max_input_tokens:
            self.summary = Summary(text="The data is too large to summarize.", source="skipped", reason="context_limit")
        else:
            facts = facts_for(self.result, self.grounding)
            self.summary = render(facts, None, "disabled")
            if "summarizer" in self.agent.clients:
                try:
                    proposal = await self.model("summarizer", SUMMARIZER, {"facts": facts}, Selection)
                    self.summary = render(facts, proposal, "verified")
                except Stop as exc:
                    self.summary = render(facts, None, str(exc))
                except (ValueError, RecursionError):
                    self.summary = render(facts, None, "invalid_selection")
        return self.done("ok", "Query completed.", "completed")

    async def invoke(self, question):
        graph = StateGraph(State)

        def node(name):
            async def traced(state):
                self.steps.append(name)
                if self.progress:
                    self.progress(name)
                return await getattr(self, name)(state)
            return traced

        for name in ("recall", "route", "retrieve", "plan", "ground", "generate", "validate_sql", "execute",
                     "publish", "summarize"):
            graph.add_node(name, node(name))
        graph.add_edge(START, "recall" if self.memory else "route")
        try:
            await graph.compile().ainvoke({"question": question}, config={
                "recursion_limit": 12 + 2*self.config.agent.max_llm_calls})
        except Clarify as exc:
            self.done("clarification", str(exc), "needs_clarification")
        except (Stop, ToolError, UnreliableResult) as exc:
            message = {"session_idle": "Session locked after inactivity. Resume it explicitly or start a new session.",
                       "session_unavailable": "Session unavailable or expired. Start a new session.",
                       "memory_unavailable": "Session memory is unavailable. Please try again later."}
            self.done("failed", message.get(str(exc), "I couldn't verify a reliable result. Try a narrower request."), str(exc))
        save_greeting = self.status == "greeting" and getattr(self.memory, "browser_scope", None)
        if self.memory and self.effective and (self.status in {"ok", "partial", "empty", "clarification"}
                                               or save_greeting):
            self.steps.append("remember")
            if self.progress:
                self.progress("remember")
            try:
                await self.remember(question)
            except (ToolError, ValueError) as exc:
                if str(exc) in {"session_conflict", "session_unavailable", "session_idle"}:
                    if self.preview:
                        self.agent.results.discard(self.preview.result_id, owner=self.owner)
                    self.result = self.preview = self.summary = None
                    self.done("failed", "The session changed. Please check the latest question and retry.", str(exc))
                else:
                    self.notes.append("Session memory was not updated. Restate the full question next time.")
        return Answer(self.status, self.message, self.result, tuple(self.notes), self.reason,
                      tuple(self.calls), self.session.evidence, tuple(self.steps),
                      self.replans, self.repairs, self.grounding, self.sql, self.preview, self.summary, self.owner,
                      self.revision)


async def local_agent(*, fixture=False, summarize=True) -> Agent:
    cfg, secrets = load_settings(), load_secrets()
    db = cfg.databases.historian
    if fixture and (db.host, db.database, db.port) != ("127.0.0.1", "ScadaDB", 5432):
        raise ValueError("Fixture mode requires local ScadaDB")
    source = partial(inspect_historian, db, secrets)
    async with source() as conn:
        check_inventory(await read_inventory(conn, db.schema_name), load_knowledge(db), db)
    summarizer = None
    if summarize:
        try:
            summarizer = build_llm_client(cfg.llm.summarizer, secrets.api_key("summarizer"))
        except ConfigurationError:
            pass
    return Agent(cfg, source, build_llm_client(cfg.llm.planner, secrets.api_key("planner")),
                 build_llm_client(cfg.llm.sql_generator, secrets.api_key("sql_generator")),
                 fixture=fixture, summarizer=summarizer, memory=PostgresMemory(cfg, secrets))
