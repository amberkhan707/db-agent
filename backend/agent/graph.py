"""One tool budget per request. Only explicit, scoped sessions can share turn metadata."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
from time import perf_counter
from typing import TYPE_CHECKING, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command

from backend.agent.followup import anchor_date, resolve_followup
from backend.agent.grounding import Grounder
from backend.agent.plan import Clarify, InvalidPlan, Plan, SQLReply, check_plan, is_direct_sql
from backend.agent.prompts import PLANNER, SQL_GENERATOR
from backend.agent.queries import Grounding, UnreliableResult
from backend.agent.results import ResultPage, ResultTooWide, inline_preview
from backend.agent.summary import Summary, summarize
from backend.agent.verification import Verification, verify_result
from backend.llm.client import Attempt, InferenceStopped, ModelSession
from backend.settings import Features, Identifier, StrictModel
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.historian import TableResult
from backend.tools.memory_contract import SessionAccess, Turn
from backend.tools.session import ToolTrace

if TYPE_CHECKING:
    from backend.agent.service import Agent


class State(TypedDict, total=False):
    question: str
    sources: tuple[str, ...]
    terms: tuple[str, ...]
    plan: Plan
    grounded: Grounding
    candidate: str
    error: str


class Recovery(StrictModel):
    """Internal audit entry. Never used to route a request."""
    stage: Literal["plan", "sql", "result", "summary"]
    action: Literal["replan", "repair_sql", "stop", "fallback"]
    reason: Identifier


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
    verification: Verification | None = None
    recoveries: tuple[Recovery, ...] = ()

    def public(self) -> dict:
        """Only the preview, download reference and user-facing facts leave the backend."""
        output = {"status": self.status, "message": self.message, "assumptions": self.assumptions}
        if self.preview:
            output.update(self.preview.model_dump(mode="json", exclude_none=self.preview.result_id is None))
        if self.summary:
            output["summary"] = self.summary.text
        return output


class _Run:
    """Request-local resources and private evidence. Never store them on the shared workflow."""

    def __init__(self, agent: Agent, now: datetime, progress, owner: str, memory: SessionAccess | None):
        self.agent = agent
        self.config = agent.settings
        self.features = agent.features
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
        self.models = ModelSession(agent.clients, self.config.llm, self.config.agent.max_llm_calls)
        self.steps: list[str] = []
        self.notes: list[str] = ["Synthetic ScadaDB fixture."] if agent.fixture else []
        self.status, self.message, self.reason = "failed", "I could not complete this request.", "incomplete"
        self.result = self.grounding = self.sql = None
        self.verification: Verification | None = None
        self.recoveries: list[Recovery] = []
        self.replans = self.repairs = 0

    def trace(self, step: str) -> None:
        self.steps.append(step)
        if self.progress:
            self.progress(step)

    def done(self, status, message, reason):
        self.status, self.message, self.reason = status, message, reason
        return Command(goto=END)

    async def tool(self, name, **arguments):
        return await self.session.dispatch(ToolCall(name=name, arguments=arguments))

    async def recall(self, state):
        loaded = await self.tool("manage_memory", action="load")
        previous = loaded.turns[-1] if self.features.followups and loaded.turns else None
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
            effective = anchor_date(effective, self.grounding.window)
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
        if is_direct_sql(q):
            return Command(goto="validate_sql", update={"candidate": q})
        if not self.features.memory:
            resolve_followup(q, None)  # Ask for a full question on "again" or a bare slot.
        if re.search(r"(?i)\b(?:passwords?|secrets?|api keys?|credentials?|connection strings?)\b", q):
            return self.done("unsupported", "I can only help with approved historian data.", "restricted")
        if "planner" not in self.agent.clients:
            return self.done("unsupported", "Only direct SQL is available.", "planner_unavailable")
        if not self.features.retrieval:
            sources = tuple(self.agent.knowledge.catalog.tables)
            return Command(goto="plan", update={"sources": sources, "terms": ()})
        return Command(goto="retrieve")

    async def retrieve(self, state):
        question = " ".join(state["question"].split())
        context = await self.tool("search_schema", question=question)
        if context.status == "no_match":
            return self.done("unsupported", "Please ask about historian assets, readings, alarms or events.", "out_of_scope")
        return Command(goto="plan", update={
            "sources": tuple(hit.table for hit in context.tables),
            "terms": tuple(term.name for term in context.terms),
        })

    def retry(self, stage: Literal["plan", "sql"], reason: str):
        limits = self.config.agent
        limit = None
        if not self.features.recovery:
            limit = "recovery_disabled"
        elif stage == "sql" and not self.features.sql_generator:
            limit = "invalid_contract"
        elif stage == "plan" and self.replans >= limits.max_replans:
            limit = "replan_limit"
        elif stage == "sql" and self.repairs >= limits.max_sql_repairs:
            limit = "repair_limit"
        elif self.models.exhausted:
            limit = "model_budget"
        if limit:
            self.recoveries.append(Recovery(stage=stage, action="stop", reason=reason))
            raise InferenceStopped(limit)
        if stage == "plan":
            self.recoveries.append(Recovery(stage=stage, action="replan", reason=reason))
            self.replans += 1
            self.plan_context = None
            return Command(goto="plan", update={"error": reason})
        self.recoveries.append(Recovery(stage=stage, action="repair_sql", reason=reason))
        self.repairs += 1
        return Command(goto="generate", update={"error": reason, "candidate": ""})

    async def plan(self, state):
        payload = {"question": state["question"], "sources": state["sources"],
                   "terms": state["terms"], "previous_error": state.get("error")}
        try:
            plan = await self.models.request("planner", PLANNER, payload, Plan)
            self.plan_context = plan
            check_plan(plan, state["question"])
        except (ValueError, RecursionError) as exc:
            code = str(exc) if isinstance(exc, InvalidPlan) else "invalid_plan_json"
            return self.retry("plan", code)
        if plan.intent == "unsupported":
            return self.done("unsupported", "I can only retrieve approved historian data.", "unsupported")
        if plan.intent == "clarify":
            raise Clarify("Which asset, measurement or time range should I use?")
        return Command(goto="ground", update={"plan": plan, "error": ""})

    async def ground(self, state: State):
        resolver = Grounder(self.agent.knowledge.dictionary.rules, self.now, self.agent.fixture,
                            self.tool, self.notes)
        self.grounding = await resolver.resolve(state["plan"], state["question"], state["sources"])
        if self.replay or not self.features.sql_generator:
            sql = self.replay or self.grounding.read.reference()
            return Command(goto="validate_sql", update={"grounded": self.grounding, "candidate": sql})
        return Command(goto="generate", update={"grounded": self.grounding})

    async def generate(self, state):
        payload = {"read": state["grounded"].read.prompt(), "previous_error": state.get("error")}
        try:
            proposal = await self.models.request("sql_generator", SQL_GENERATOR, payload, SQLReply)
        except (ValueError, RecursionError):
            return self.retry("sql", "invalid_sql_json")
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
            return self.retry("sql", str(exc))
        return Command(goto="execute")

    async def execute(self, state):
        g = state.get("grounded")
        prior = None
        if g and g.prior:
            prior = await self.tool("execute_sql", sql=g.prior.reference())
        self.sql = state["candidate"]
        table = await self.session.dispatch(ToolCall(name="execute_sql", arguments={"sql": self.sql}),
                                            expected_sql=g.read.reference() if g else None)
        # Keep raw rows local. Only a verified result can reach publish.
        started = perf_counter()
        try:
            self.result = verify_result(g, table, prior, self.agent.knowledge.catalog,
                                        self.config.tools.execute_sql.max_read_bytes)
        except UnreliableResult as exc:
            self.verification = Verification(outcome="rejected", reason=str(exc),
                                             elapsed_ms=round((perf_counter()-started)*1000, 3))
            self.recoveries.append(Recovery(stage="result", action="stop", reason=str(exc)))
            raise
        self.verification = Verification(
            outcome="grounded" if g else "structure_only", reason="read_contract" if g else "direct_sql",
            elapsed_ms=round((perf_counter()-started)*1000, 3))
        return Command(goto="publish")

    async def publish(self, state):
        try:
            if self.agent.results:
                self.result, self.preview = self.agent.results.publish(self.result, owner=self.owner)
            else:
                self.preview = inline_preview(self.result, self.config.agent)
                if self.preview.limit_reason == "preview_limit":
                    return self.done("partial", "Only the first page is available. Narrow the request.", "preview_limit")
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
            if self.features.summarizer:
                self.summary = Summary(text="The data is too large to summarize in full.",
                                       source="skipped", reason="partial")
            return self.done("partial", message, "truncated")
        if not self.result.rows:
            return self.done("empty", "No matching data was available.", "no_rows")
        if not self.features.summarizer:
            return self.done("ok", "Query completed.", "completed")
        return Command(goto="summarize")

    async def summarize(self, state):
        self.summary = await summarize(self.result, self.grounding, self.models, recover=self.features.recovery)
        if self.summary is None:
            return self.done("ok", "Query completed. Summary unavailable.", "summary_unavailable")
        if self.summary.source == "deterministic" and self.summary.reason != "disabled":
            self.recoveries.append(Recovery(stage="summary", action="fallback", reason=self.summary.reason))
        return self.done("ok", "Query completed.", "completed")

    async def invoke(self, question: str) -> Answer:
        # Each SQL retry can visit generate and validate_sql.
        limit = 12 + 2 * self.config.agent.max_llm_calls
        try:
            await self.agent.workflow.ainvoke(
                {"question": question}, context=self, config={"recursion_limit": limit}
            )
        except Clarify as exc:
            self.done("clarification", str(exc), "needs_clarification")
        except (InferenceStopped, ToolError, UnreliableResult) as exc:
            message = {"session_idle": "Session locked after inactivity. Resume it explicitly or start a new session.",
                       "session_unavailable": "Session unavailable or expired. Start a new session.",
                       "disabled": "A tool needed for this question is disabled.",
                       "memory_unavailable": "Session memory is unavailable. Please try again later."}
            self.done("failed", message.get(str(exc), "I couldn't verify a reliable result. Try a narrower request."), str(exc))
        await self.save_if_needed(question)
        return Answer(
            status=self.status, message=self.message, reason=self.reason, assumptions=tuple(self.notes),
            table=self.result, preview=self.preview, summary=self.summary, owner=self.owner,
            calls=tuple(self.models.calls), tools=self.session.evidence, steps=tuple(self.steps),
            replans=self.replans, repairs=self.repairs, grounding=self.grounding, sql=self.sql,
            revision=self.revision, verification=self.verification, recoveries=tuple(self.recoveries),
        )

    async def save_if_needed(self, question: str) -> None:
        if not self.memory or not self.effective:
            return
        browser_greeting = self.status == "greeting" and getattr(self.memory, "browser_scope", None)
        if self.status not in {"ok", "partial", "empty", "clarification"} and not browser_greeting:
            return
        self.trace("remember")
        try:
            await self.remember(question)
        except (ToolError, ValueError) as exc:
            if str(exc) not in {"session_conflict", "session_unavailable", "session_idle"}:
                self.notes.append("Session memory was not updated. Restate the full question next time.")
                return
            if self.agent.results and self.preview:
                self.agent.results.discard(self.preview.result_id, owner=self.owner)
            self.result = self.preview = self.summary = None
            self.done("failed", "The session changed. Please check the latest question and retry.", str(exc))


GRAPH_NODES = (
    "recall", "route", "retrieve", "plan", "ground", "generate",
    "validate_sql", "execute", "publish", "summarize",
)


def active_nodes(features: Features) -> tuple[str, ...]:
    optional = {"recall": features.memory, "retrieve": features.retrieval,
                "generate": features.sql_generator, "summarize": features.summarizer}
    return tuple(name for name in GRAPH_NODES if optional.get(name, True))


def _build_workflow(features: Features):
    """Compile once per Agent. Only the current request supplies the node implementations."""
    graph = StateGraph(State, context_schema=_Run)

    async def entry(state: State, runtime: Runtime[_Run]) -> Literal["recall", "route"]:
        return "recall" if runtime.context.memory else "route"

    def node(name: str):
        async def traced(state: State, runtime: Runtime[_Run]):
            run = runtime.context
            run.trace(name)
            return await getattr(run, name)(state)
        return traced

    for name in active_nodes(features):
        graph.add_node(name, node(name))
    if features.memory:
        graph.add_conditional_edges(START, entry)
    else:
        graph.add_edge(START, "route")
    return graph.compile()
