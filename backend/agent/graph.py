"""One tool budget per request. Only explicit, scoped sessions can share turn metadata."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from time import perf_counter
from typing import TYPE_CHECKING, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command

from backend.agent.clarification import (
    Resume, plan_ambiguity, plan_choices, plan_prompt, reference_prompt, resume, safe_question,
)
from backend.agent.followup import resolve_context, search_text
from backend.agent.grounding import Grounder
from backend.agent.plan import Clarify, InvalidPlan, Plan, SQLReply, check_plan, is_direct_sql, time_window
from backend.agent.prompts import PLANNER, SQL_GENERATOR
from backend.agent.queries import Grounding, UnreliableResult
from backend.agent.reconciliation import needs_totals
from backend.agent.recovery import Recovery, RetryPolicy, failure_message
from backend.agent.results import ResultPage, ResultTooWide, inline_preview
from backend.agent.routing import OUT_OF_SCOPE, RESTRICTED_REPLY, WELCOME, classify
from backend.agent.security import restricted_text, unsafe_reference
from backend.agent.summary import Summary, summarize
from backend.agent.verification import Review, Verification, verify_result
from backend.llm.client import Attempt, InferenceStopped, ModelSession
from backend.settings import Features
from backend.tools import ToolCall, ToolError, ToolSession
from backend.tools.historian import TableResult
from backend.tools.memory_contract import MemoryResult, SessionAccess, Turn
from backend.tools.session import CheckedRead, ToolTrace
from backend.util.clarification import Pending, ReplyId
from backend.util.followup import NEED, anchor_date, context_summary, simple_edit
from backend.util.question import without_greeting

if TYPE_CHECKING:
    from backend.agent.service import Agent


class State(TypedDict, total=False):
    question: str
    followup: bool
    context_summary: str
    sources: tuple[str, ...]
    terms: tuple[str, ...]
    plan: Plan
    grounded: Grounding
    candidate: str
    error: str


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
    clarification: Pending | None = field(default=None, repr=False)

    def public(self) -> dict:
        """Only the preview, download reference and user-facing facts leave the backend."""
        output = {"status": self.status, "message": self.message, "assumptions": self.assumptions}
        if self.clarification:
            output["clarification"] = self.clarification.public()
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
        self.requested_at = now
        self.reply_to: ReplyId | None = None
        self.paused: Pending | None = None
        self.resumed: Resume | None = None
        self.loaded_revision: int | None = None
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
        self.transient = RetryPolicy(self.config.agent, self.features.recovery, self.recoveries)
        self.replans = self.repairs = 0

    def trace(self, step: str) -> None:
        self.steps.append(step)
        if self.progress:
            self.progress(step)

    def done(self, status, message, reason):
        self.status, self.message, self.reason = status, message, reason
        return Command(goto=END)

    async def tool(self, name, **arguments):
        call = ToolCall(name=name, arguments=arguments)
        if name in {"resolve_asset", "resolve_measurement"}:
            return await self.transient.run("ground", lambda: self.session.dispatch(call),
                                            lambda: self.session.can_attempt(name))
        return await self.session.dispatch(call)

    async def route(self, state):
        raw = state["question"]
        if self.reply_to:
            if not self.memory or not self.features.followups or not safe_question(raw):
                return self.invalid_reply()
            return Command(goto="recall", update={"followup": True})
        route = await classify(raw, self.models, self.agent.knowledge)
        if route == "restricted":
            return self.done("unsupported", RESTRICTED_REPLY, "restricted")
        if route == "unrelated":
            return self.done("unsupported", OUT_OF_SCOPE, "out_of_scope")
        if route == "greeting":
            if getattr(self.memory, "browser_scope", None):
                # Bind the save to a session revision without reading old messages.
                await self.tool("manage_memory", action="check")
                self.effective = raw
            return self.done("greeting", WELCOME, "greeting")

        question = without_greeting(raw)
        followup = route == "followup"
        if followup and not (self.memory and self.features.followups):
            raise Clarify(NEED)
        if self.memory:
            return Command(goto="recall", update={"question": question, "followup": followup})
        return self.continue_query(question)

    async def recall(self, state):
        question = state["question"]
        query = search_text(question, confirmed_followup=True) if state["followup"] and not self.reply_to else None
        loaded = await self.tool("manage_memory", action="load", question=query)
        self.loaded_revision = loaded.revision
        if not state["followup"]:
            return self.continue_query(question)
        # Check references before showing options or letting the selector see them.
        # Never drop an unsafe match and silently substitute a different question.
        candidates = loaded.turns if query else loaded.turns[-1:]
        if any(unsafe_reference(turn) for turn in candidates):
            return self.done("unsupported", RESTRICTED_REPLY, "restricted")
        latest = loaded.turns[-1] if loaded.turns else None
        if self.reply_to or (latest and latest.clarification and simple_edit(question)[0]):
            return self.resume_reply(loaded, question)
        if not loaded.turns:
            raise Clarify(NEED)
        if query and (tie := reference_prompt(question, loaded.turns, tied_only=True)):
            self.effective = question
            raise tie
        try:
            resolved = await resolve_context(question, loaded.turns, self.models, confirmed_followup=True)
            if not resolved.inherited:
                raise Clarify(NEED)
        except Clarify:
            prompt = reference_prompt(question, loaded.turns)
            if prompt:
                self.effective = question
                raise prompt from None
            raise
        self.notes.append("Using a previous question in this session. Reading the historian again.")
        self.replay = resolved.replay_sql
        return self.continue_query(resolved.question, context_summary(loaded.turns))

    def invalid_reply(self):
        return self.done("rejected", "Check the latest clarification in this chat or ask a new question.",
                         "invalid_clarification")

    def resume_reply(self, loaded: MemoryResult, question: str):
        previous = loaded.turns[-1] if loaded.turns else None
        pending = previous.clarification if previous else None
        if (not pending or pending.revision != loaded.revision
                or (self.reply_to and pending.id != self.reply_to)):
            return self.invalid_reply()
        try:
            self.resumed = resume(previous, question)
            self.requested_at = datetime.fromisoformat(pending.requested_at)
            rules = self.agent.knowledge.dictionary.rules
            if pending.slot in {"time", "limit"}:
                time_window(self.resumed.question, self.requested_at, rules)
            elif self.resumed.choice and pending.intent not in {"assets", "snapshot"}:
                if (time_window(self.resumed.question, self.requested_at, rules)
                        != time_window(previous.effective, self.requested_at, rules)):
                    return self.invalid_reply()
        except (ValueError, Clarify):
            return self.invalid_reply()
        self.plan_context = self.resumed.plan
        return self.continue_query(self.resumed.question)

    def continue_query(self, question: str, context: str = ""):
        """Dispatch the effective question once, without running the classifier again."""
        self.effective = question
        update = {"question": question, "context_summary": context}
        if is_direct_sql(question):
            return Command(goto="validate_sql", update={**update, "candidate": question})
        if restricted_text(question):
            return self.done("unsupported", RESTRICTED_REPLY, "restricted")
        if "planner" not in self.agent.clients:
            return self.done("unsupported", "Only direct SQL is available.", "planner_unavailable")
        if not self.features.retrieval:
            sources = tuple(self.agent.knowledge.catalog.tables)
            return self.after_retrieval({**update, "sources": sources, "terms": ()})
        return Command(goto="retrieve", update=update)

    def after_retrieval(self, update):
        if self.resumed and self.resumed.plan:
            return Command(goto="ground", update={**update, "plan": self.resumed.plan})
        return Command(goto="plan", update=update)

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
            date_ist=self.now.date().isoformat(), clarification=self.paused)
        self.revision = (await self.tool("manage_memory", action="save")).revision

    async def retrieve(self, state):
        question = " ".join(state["question"].split())
        context = await self.tool("search_schema", question=question)
        if context.status == "no_match":
            return self.done("unsupported", OUT_OF_SCOPE, "out_of_scope")
        return self.after_retrieval({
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
        plan_ambiguity(state["question"])
        payload = {"question": state["question"], "sources": state["sources"],
                   "terms": state["terms"], "previous_error": state.get("error")}
        try:
            plan = await self.transient.run("plan", lambda: self.models.request("planner", PLANNER, payload, Plan),
                                            lambda: not self.models.exhausted)
            check_plan(plan, state["question"])
        except (ValueError, RecursionError) as exc:
            code = str(exc) if isinstance(exc, InvalidPlan) else "invalid_plan_json"
            return self.retry("plan", code)
        if plan.intent == "unsupported":
            return self.done("unsupported", "I can only retrieve approved historian data.", "unsupported")
        if plan.intent == "clarify":
            raise plan_prompt(state["question"])
        self.plan_context = plan
        return Command(goto="ground", update={"plan": plan, "error": ""})

    async def ground(self, state: State):
        resolver = Grounder(self.agent.knowledge.dictionary.rules, self.requested_at, self.agent.fixture,
                            self.tool, self.notes, self.resumed.choice if self.resumed else None)
        self.grounding = await resolver.resolve(state["plan"], state["question"], state["sources"])
        if self.replay or not self.features.sql_generator:
            sql = self.replay or self.grounding.read.reference()
            return Command(goto="validate_sql", update={"grounded": self.grounding, "candidate": sql})
        return Command(goto="generate", update={"grounded": self.grounding})

    async def generate(self, state):
        payload = {"read": state["grounded"].read.prompt(), "previous_error": state.get("error")}
        try:
            proposal = await self.transient.run(
                "sql", lambda: self.models.request("sql_generator", SQL_GENERATOR, payload, SQLReply),
                lambda: not self.models.exhausted)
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
        self.sql = state["candidate"]
        call = ToolCall(name="execute_sql", arguments={"sql": self.sql})
        expected = g.read.reference() if g else None
        prior_sql = g.prior.reference() if g and g.prior else None
        result = await self.transient.run(
            "execute",
            lambda: self.session.dispatch(call, expected_sql=expected, reconcile=needs_totals(g), prior_sql=prior_sql),
            lambda: self.session.can_attempt("execute_sql", 2 if prior_sql else 1))
        if isinstance(result, CheckedRead):
            table, control, prior = result.table, result.control, result.prior
        else:
            table, control, prior = result, None, None
        review = Review(state["question"], self.now, self.agent.knowledge.dictionary.rules,
                        self.agent.fixture, control, self.notes)
        # Keep raw rows local. Only a verified result can reach publish.
        started = perf_counter()
        try:
            self.result = verify_result(g, table, prior, self.agent.knowledge.catalog,
                                        self.config.tools.execute_sql.max_read_bytes, review=review)
        except UnreliableResult as exc:
            self.verification = Verification(outcome="rejected", reason=str(exc),
                                             elapsed_ms=round((perf_counter()-started)*1000, 3))
            self.recoveries.append(Recovery(stage="result", action="stop", reason=str(exc)))
            raise
        self.verification = Verification(
            outcome="grounded" if g else "structure_only", reason="read_contract" if g else "direct_sql",
            reconciled=review.reconciled,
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
        if context := state.get("context_summary"):
            self.notes.append(f"Earlier requests in this chat included {context}.")
        self.summary = await summarize(self.result, self.grounding, self.models, recover=self.features.recovery)
        if self.summary is None:
            return self.done("ok", "Query completed. Summary unavailable.", "summary_unavailable")
        if self.summary.source == "deterministic" and self.summary.reason != "disabled":
            self.recoveries.append(Recovery(stage="summary", action="fallback", reason=self.summary.reason))
        return self.done("ok", "Query completed.", "completed")

    def pause(self, exc: Clarify):
        self.done("clarification", str(exc), "needs_clarification")
        stage = self.steps[-1]
        if (not exc.slot or not self.effective or self.loaded_revision is None or not self.features.followups
                or stage not in {"recall", "plan", "ground"} or not safe_question(self.effective)):
            return
        choices = plan_choices(self.effective, exc) if stage == "plan" else exc.choices
        self.paused = Pending(stage=stage, slot=exc.slot, revision=self.loaded_revision + 1,
                              requested_at=self.requested_at.isoformat(), choices=list(choices),
                              intent=self.plan_context.intent if stage == "ground" else None,
                              asset_index=exc.asset_index)

    async def invoke(self, question: str, *, reply_to: ReplyId | None = None) -> Answer:
        self.reply_to = reply_to
        # Each SQL retry can visit generate and validate_sql.
        limit = 12 + 2 * self.config.agent.max_llm_calls
        try:
            await self.agent.workflow.ainvoke(
                {"question": question}, context=self, config={"recursion_limit": limit}
            )
        except Clarify as exc:
            self.pause(exc)
        except (InferenceStopped, ToolError, UnreliableResult) as exc:
            self.done("failed", failure_message(str(exc)), str(exc))
        await self.save_if_needed(question)
        return Answer(
            status=self.status, message=self.message, reason=self.reason, assumptions=tuple(self.notes),
            table=self.result, preview=self.preview, summary=self.summary, owner=self.owner,
            calls=tuple(self.models.calls), tools=self.session.evidence, steps=tuple(self.steps),
            replans=self.replans, repairs=self.repairs, grounding=self.grounding, sql=self.sql,
            revision=self.revision, verification=self.verification, recoveries=tuple(self.recoveries),
            clarification=self.paused if self.revision is not None else None,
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
    "route", "recall", "retrieve", "plan", "ground", "generate",
    "validate_sql", "execute", "publish", "summarize",
)


def active_nodes(features: Features) -> tuple[str, ...]:
    optional = {"recall": features.memory, "retrieve": features.retrieval,
                "generate": features.sql_generator, "summarize": features.summarizer}
    return tuple(name for name in GRAPH_NODES if optional.get(name, True))


def _build_workflow(features: Features):
    """Compile once per Agent. Only the current request supplies the node implementations."""
    graph = StateGraph(State, context_schema=_Run)

    def node(name: str):
        async def traced(state: State, runtime: Runtime[_Run]):
            run = runtime.context
            run.trace(name)
            return await getattr(run, name)(state)
        return traced

    for name in active_nodes(features):
        graph.add_node(name, node(name))
    graph.add_edge(START, "route")
    return graph.compile()
