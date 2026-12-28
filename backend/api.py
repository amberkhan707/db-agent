"""Loopback FastAPI application. One process owns active jobs and temporary exports."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field
import logging
import os
import re
import secrets
from time import monotonic

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from backend.agent import Agent, PageRequest, ResultUnavailable, SessionKey, local_agent
from backend.settings import StrictModel, parse_json
from backend.tools import ToolError

COOKIE = "db_agent_session"
BROWSER = "db_agent_browser"
PROGRESS = {
    "recall": "Reading session context", "route": "Checking your request",
    "retrieve": "Finding relevant data sources", "plan": "Understanding your question",
    "ground": "Checking assets and measurements", "generate": "Preparing the query",
    "validate_sql": "Verifying the query", "execute": "Reading the historian",
    "publish": "Preparing the table", "summarize": "Checking the summary",
    "remember": "Saving session context",
}
EXPIRED = "This result is no longer available. Please run the question again."
UNAVAILABLE = "The agent is unavailable. Please reconnect and try again."
logger = logging.getLogger("uvicorn.error")


class Question(StrictModel):
    question: str = Field(min_length=1, max_length=2048)


async def body(request: Request, model):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send JSON only.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 65536:
            raise HTTPException(413, "Request too large.")
        data.extend(chunk)
    try:
        value = parse_json(data.decode("utf-8"))
        parsed = model.model_validate(value)
        if isinstance(parsed, Question) and (not parsed.question.strip() or "\x00" in parsed.question):
            raise ValueError
        return parsed
    except (ValueError, RecursionError):
        raise HTTPException(422, "Check your question or table options.") from None


def session_key(request: Request, chat_id: str | None = None):
    try:
        return SessionKey(token=chat_id if chat_id is not None else request.cookies.get(COOKIE, ""),
                          browser=request.cookies.get(BROWSER, ""))
    except ValidationError:
        raise HTTPException(401, "Start a new chat to continue.") from None


@dataclass(repr=False)
class Job:
    owner: str
    label: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    task: asyncio.Task | None = None
    step: str = "route"
    outcome: dict | None = None
    revision: int | None = None
    expires: float = float("inf")

    def progress(self, step):
        self.step = step

    def public(self, agent):
        if self.outcome is None:
            return {"id": self.id, "question": self.label, "status": "working", "progress": PROGRESS[self.step],
                    "can_cancel": self.step != "remember"}
        data = {"id": self.id, "question": self.label, **self.outcome}
        if handle := data.get("result_id"):
            try:
                data.update(agent.results.page(handle, owner=self.owner).model_dump(mode="json"))
            except ResultUnavailable:
                data = {"id": self.id, "question": self.label, "status": "expired", "message": EXPIRED}
        return data


class Jobs:
    """Keep identifiers and small public messages only. Read each page through ResultStore."""
    def __init__(self):
        self.items: dict[str, Job] = {}

    def prune(self):
        for job in list(self.items.values()):
            if job.expires <= monotonic():
                self.items.pop(job.id, None)

    def expire_after(self, job, seconds):
        job.expires = monotonic() + seconds
        asyncio.get_running_loop().call_later(seconds, self.prune, context=Context())

    def running(self, owner):
        return next((j for j in self.items.values() if j.owner == owner and j.outcome is None), None)

    def get(self, owner, job_id):
        self.prune()
        job = self.items.get(job_id)
        if not job or job.owner != owner:
            raise HTTPException(404, EXPIRED)
        return job

    def start(self, agent: Agent, key, owner, text: str):
        self.prune()
        if self.running(owner):
            raise HTTPException(409, "A request is already running in this chat.")
        if sum(j.outcome is None for j in self.items.values()) >= 12:
            raise HTTPException(429, "The agent is busy. Please try again shortly.")
        if len(self.items) >= 128:
            oldest = next(j for j in self.items.values() if j.outcome is not None)
            self.items.pop(oldest.id)
        direct = re.match(r"(?i)^(select|with|insert|delete|update|drop|alter|truncate|create|copy|grant|call)\b", text)
        job = Job(owner, "SQL query" if direct else text)
        self.items[job.id] = job
        job.task = asyncio.create_task(self._run(job, agent, key, text))
        return job

    async def _run(self, job, agent, key, text):
        try:
            answer = await agent.ask(text, session=key, progress=job.progress)
            job.revision = answer.revision
            job.outcome = {k: v for k, v in answer.public().items()
                           if k in {"status", "message", "assumptions", "summary", "result_id"}}
            if answer.calls:
                metrics = [c.metrics for c in answer.calls]
                known = all(m and m.projected_usd is not None for m in metrics)
                logger.info("Completed job %s calls=%d input=%s output=%s projected_usd=%s", job.id, len(metrics),
                            sum(m.input_tokens for m in metrics) if known else "unknown",
                            sum(m.output_tokens for m in metrics) if known else "unknown",
                            sum(m.projected_usd for m in metrics) if known else "unknown")
        except asyncio.CancelledError:
            job.outcome = {"status": "cancelled", "message": "Request stopped."}
        except Exception:
            job.outcome = {"status": "failed", "message": "The request could not be completed. Please try again."}
        finally:
            self.expire_after(job, agent.settings.agent.result_ttl_minutes * 60)
            job.task = None

    async def cancel(self, job):
        task = job.task
        if not task or job.step == "remember":
            raise HTTPException(409, "This request is already finishing.")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if job.outcome is None:  # Cancelled before the coroutine's first scheduled step.
            job.outcome = {"status": "cancelled", "message": "Request stopped."}
            job.task = None
            self.expire_after(job, 60)

    async def close(self):
        tasks = [j.task for j in self.items.values() if j.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def create_app(agent: Agent | None = None):
    jobs = Jobs()

    @asynccontextmanager
    async def lifespan(app):
        nonlocal agent
        if agent is None:
            agent = await local_agent(fixture=os.getenv("DB_AGENT_FIXTURE") == "1")
        try:
            yield
        finally:
            await jobs.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    ui_port = int(os.getenv("UI_PORT", "8888"))
    ui_origins = [f"http://{host}:{ui_port}" for host in ("127.0.0.1", "localhost")]
    app.add_middleware(CORSMiddleware, allow_origins=ui_origins, allow_credentials=True,
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Content-Type", "X-DB-Agent", "X-DB-Chat"])

    @app.middleware("http")
    async def local_only(request, call_next):
        host = request.headers.get("host", "").lower()
        origin = request.headers.get("origin")
        frontend = origin in ui_origins and origin == f"http://{host.split(':')[0]}:{ui_port}"
        preflight = request.method == "OPTIONS" and frontend
        if (not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host)
                or (origin is not None and origin != "http://" + host and not frontend)
                or (request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
                    and not (frontend and request.headers.get("sec-fetch-site") == "same-site"))
                or (not preflight and request.url.path != "/api/health" and request.headers.get("x-db-agent") != "1")):
            return JSONResponse({"detail": "Use the local historian workspace."}, status_code=403)
        if (request.method in {"POST", "DELETE"} and
                (request.url.path.startswith("/api/session") or request.url.path.endswith("/cancel"))):
            async for chunk in request.stream():
                if chunk:
                    return JSONResponse({"detail": "This action takes no arguments."}, status_code=422)
        expected = request.headers.get("x-db-chat")
        current = request.cookies.get(COOKIE, "none") if BROWSER in request.cookies else "none"
        if expected is not None and expected != current:
            return JSONResponse({"detail": "Chat changed in another tab. Reconnect to continue."}, status_code=409)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(ToolError)
    async def handle_session_error(request, exc):
        status, msg = {"session_idle": (423, "This chat is locked after inactivity."),
                       "session_unavailable": (401, "Session expired. Start a new chat.")}.get(str(exc), (503, UNAVAILABLE))
        return JSONResponse({"detail": msg}, status_code=status)

    @app.exception_handler(ResultUnavailable)
    async def gone(request, exc):
        return JSONResponse({"detail": EXPIRED}, status_code=404)

    @app.get("/api/health")
    async def health():
        return {"ready": agent is not None, "fixture": agent.fixture,
                "idle_seconds": agent.settings.agent.session_idle_minutes * 60,
                "retention_days": agent.settings.agent.history_retention_days}

    def set_active(response: Response, key: SessionKey):
        # Only the profile credential is private. A chat ID alone grants no access.
        for name, value in ((COOKIE, key.token), (BROWSER, key.browser)):
            response.set_cookie(name, value, httponly=True, samesite="strict", path="/api/",
                                max_age=agent.settings.agent.history_retention_days * 86400)

    def check_switch(request: Request):
        if COOKIE in request.cookies and BROWSER in request.cookies:
            if jobs.running(agent._bind(session_key(request)).thread):
                raise HTTPException(409, "Stop the current request first.")

    @app.post("/api/session")
    async def new_session(request: Request, response: Response):
        check_switch(request)
        browser = request.cookies.get(BROWSER, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser):
            browser = SessionKey.new().token
        key = await agent.start_session(browser=browser)
        set_active(response, key)
        return {"status": "ready", "current": key.token}

    @app.get("/api/sessions")
    async def recent(request: Request):
        if BROWSER not in request.cookies:
            return {"chats": [], "current": None, "idle_seconds": None}
        # After Clear, there is still a browser scope but no selected chat.
        current = request.cookies.get(COOKIE)
        key = session_key(request, current or SessionKey.new().token)
        result = await agent.recent_sessions(key)
        return {"chats": [c.model_dump() for c in result.chats], "current": current,
                "idle_seconds": result.idle_remaining}

    @app.post("/api/sessions/{chat_id}/select")
    async def select_chat(chat_id: str, request: Request, response: Response):
        check_switch(request)
        try:
            key = session_key(request, chat_id)
            await agent.resume_session(key)
        except (HTTPException, ToolError) as exc:
            if isinstance(exc, ToolError) and str(exc) != "session_unavailable":
                raise
            raise HTTPException(404, "This chat is no longer available.") from None
        set_active(response, key)
        return {"status": "ready"}

    @app.post("/api/session/resume")
    async def resume(request: Request, response: Response):
        if COOKIE not in request.cookies and BROWSER in request.cookies:
            return await new_session(request, response)
        await agent.resume_session(session_key(request))
        return {"status": "ready"}

    @app.delete("/api/session")
    async def clear(request: Request, response: Response):
        key = session_key(request)
        owner = agent._bind(key).thread
        if jobs.running(owner):
            raise HTTPException(409, "Stop the current request first.")
        await agent.clear_session(key)
        for job in list(jobs.items.values()):
            if job.owner == owner:
                jobs.items.pop(job.id, None)
        response.delete_cookie(COOKIE, path="/api/", httponly=True, samesite="strict")
        return {"status": "cleared"}

    @app.get("/api/conversation")
    async def conversation(request: Request, response: Response):
        if COOKIE not in request.cookies or BROWSER not in request.cookies:
            return {"has_session": False, "turns": [], "active": None}
        key = session_key(request)
        try:
            owner, revision, remaining, turns = await agent.browser_session(key, history=True)
        except ToolError as exc:
            if str(exc) != "session_unavailable":
                raise
            response.delete_cookie(COOKIE, path="/api/", httponly=True, samesite="strict")
            return {"has_session": False, "turns": [], "active": None}
        jobs.prune()
        recent = {j.revision: j.id for j in jobs.items.values() if j.owner == owner and j.revision}
        for n, turn in enumerate(turns, revision - len(turns) + 1):
            turn["job"] = recent.get(n)
        current = jobs.running(owner)
        return {"has_session": True, "current": key.token, "turns": turns, "idle_seconds": remaining,
                "active": current.public(agent) if current else None}

    @app.post("/api/queries", status_code=202)
    async def submit(request: Request):
        text = (await body(request, Question)).question.strip()
        key = session_key(request)
        owner, *_ = await agent.browser_session(key)
        job = jobs.start(agent, key, owner, text)
        return job.public(agent)

    @app.get("/api/queries/{job_id}")
    async def status(job_id: str, request: Request):
        owner, _, idle, _ = await agent.browser_session(session_key(request))
        return {**jobs.get(owner, job_id).public(agent), "idle_seconds": idle}

    @app.post("/api/queries/{job_id}/cancel")
    async def stop(job_id: str, request: Request):
        owner, *_ = await agent.browser_session(session_key(request))
        job = jobs.get(owner, job_id)
        await jobs.cancel(job)
        return job.public(agent)

    @app.post("/api/results/{handle}/page")
    async def page(handle: str, request: Request):
        options = await body(request, PageRequest)
        owner, *_ = await agent.browser_session(session_key(request))
        try:
            return agent.results.page(handle, owner=owner, options=options).model_dump(mode="json")
        except ValueError:
            raise HTTPException(422, "Check the page, filter or sort column.") from None

    @app.get("/api/results/{handle}/csv")
    async def csv(handle: str, request: Request):
        owner, *_ = await agent.browser_session(session_key(request))
        content = agent.results.download(handle, owner=owner)
        return Response(content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="historian.csv"'})

    return app
