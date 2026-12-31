"""Loopback FastAPI application. One process owns active jobs and temporary exports."""
from __future__ import annotations

from contextlib import asynccontextmanager
import os
import re
import secrets

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError, field_validator

from backend.agent import Agent, PageRequest, ResultUnavailable, SessionKey, local_agent
from backend.agent.plan import normalize_question
from backend.jobs import EXPIRED, PROGRESS, Jobs
from backend.settings import StrictModel, load_settings, parse_json
from backend.tools import ToolError
from backend.util.clarification import ReplyId

OWNER = "db_agent_owner"
COOKIE = "db_agent_session"
BROWSER = "db_agent_browser"
UNAVAILABLE = "The agent is unavailable. Please reconnect and try again."


class Question(StrictModel):
    # The bounded string also rejects unpaired Unicode surrogates before the job starts.
    question: str = Field(min_length=1, max_length=2048)
    reply_to: ReplyId | None = None

    @field_validator("question")
    @classmethod
    def valid_question(cls, value: str) -> str:
        return normalize_question(value)


async def body(request: Request, model):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send JSON only.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 65536:
            raise HTTPException(413, "Request too large.")
        data.extend(chunk)
    try:
        return model.model_validate(parse_json(data.decode("utf-8")))
    except (ValueError, RecursionError):
        raise HTTPException(422, "Check your question or table options.") from None


def session_key(request: Request, chat_id: str | None = None):
    try:
        return SessionKey(token=chat_id if chat_id is not None else request.cookies.get(COOKIE, ""),
                          browser=request.cookies.get(BROWSER, ""))
    except ValidationError:
        raise HTTPException(401, "Start a new chat to continue.") from None


def create_app(agent: Agent | None = None):
    settings = agent.settings if agent is not None else load_settings()
    features = settings.active
    jobs = Jobs()
    chats = APIRouter()

    @asynccontextmanager
    async def lifespan(app):
        nonlocal agent
        if agent is None:
            agent = await local_agent(fixture=os.getenv("DB_AGENT_FIXTURE") == "1", settings=settings)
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
        if features.memory and expected is not None and expected != current:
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
                "features": features.model_dump(),
                "idle_seconds": agent.settings.agent.session_idle_minutes * 60,
                "retention_days": agent.settings.agent.history_retention_days}

    def set_active(response: Response, key: SessionKey):
        # Only the profile credential is private. A chat ID alone grants no access.
        for name, value in ((COOKIE, key.token), (BROWSER, key.browser)):
            response.set_cookie(name, value, httponly=True, samesite="strict", path="/api/",
                                max_age=agent.settings.agent.history_retention_days * 86400)

    def check_switch(request: Request):
        if COOKIE in request.cookies and BROWSER in request.cookies:
            jobs.require_idle(agent._bind(session_key(request)).thread)

    @chats.post("/api/session")
    async def new_session(request: Request, response: Response):
        check_switch(request)
        browser = request.cookies.get(BROWSER, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser):
            browser = SessionKey.new().token
        key = await agent.start_session(browser=browser)
        set_active(response, key)
        return {"status": "ready", "current": key.token}

    @chats.get("/api/sessions")
    async def recent(request: Request):
        if BROWSER not in request.cookies:
            return {"chats": [], "current": None, "idle_seconds": None}
        # After Clear, there is still a browser scope but no selected chat.
        current = request.cookies.get(COOKIE)
        key = session_key(request, current or SessionKey.new().token)
        result = await agent.recent_sessions(key)
        return {"chats": [c.model_dump() for c in result.chats], "current": current,
                "idle_seconds": result.idle_remaining}

    @chats.post("/api/sessions/{chat_id}/select")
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

    @chats.post("/api/session/resume")
    async def resume(request: Request, response: Response):
        if COOKIE not in request.cookies and BROWSER in request.cookies:
            return await new_session(request, response)
        await agent.resume_session(session_key(request))
        return {"status": "ready"}

    @chats.delete("/api/session")
    async def clear(request: Request, response: Response):
        key = session_key(request)
        owner = agent._bind(key).thread
        jobs.require_idle(owner)
        await agent.clear_session(key)
        jobs.forget(owner)
        response.delete_cookie(COOKIE, path="/api/", httponly=True, samesite="strict")
        return {"status": "cleared"}

    @chats.get("/api/conversation")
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
        recent = jobs.recent_ids(owner)
        for n, turn in enumerate(turns, revision - len(turns) + 1):
            turn["job"] = recent.get(n)
        current = jobs.running(owner)
        return {"has_session": True, "current": key.token, "turns": turns, "idle_seconds": remaining,
                "active": current.public(agent) if current else None}

    if features.memory:
        app.include_router(chats)

    async def access(request: Request, response: Response | None = None):
        if features.memory:
            key = session_key(request)
            owner, _, idle, _ = await agent.browser_session(key)
            return owner, key, idle
        # A session-only cookie scopes jobs and temporary results without a chat record.
        owner = request.cookies.get(OWNER, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", owner):
            if response is None:
                raise HTTPException(401, "Run the question again in this browser.")
            owner = secrets.token_urlsafe(32)
            response.set_cookie(OWNER, owner, httponly=True, samesite="strict", path="/api/")
        return owner, None, None

    @app.post("/api/queries", status_code=202)
    async def submit(request: Request, response: Response):
        item = await body(request, Question)
        owner, key, _ = await access(request, response)
        job = jobs.start(agent, key, owner, item.question, reply_to=item.reply_to)
        return job.public(agent)

    @app.get("/api/queries/{job_id}")
    async def status(job_id: str, request: Request):
        owner, _, idle = await access(request)
        return {**jobs.get(owner, job_id).public(agent), "idle_seconds": idle}

    @app.post("/api/queries/{job_id}/cancel")
    async def stop(job_id: str, request: Request):
        owner, *_ = await access(request)
        job = jobs.get(owner, job_id)
        await jobs.cancel(job)
        return job.public(agent)

    async def page(handle: str, request: Request):
        options = await body(request, PageRequest)
        owner, *_ = await access(request)
        try:
            return agent.results.page(handle, owner=owner, options=options).model_dump(mode="json")
        except ValueError:
            raise HTTPException(422, "Check the page, filter or sort column.") from None

    async def csv(handle: str, request: Request):
        owner, *_ = await access(request)
        content = agent.results.download(handle, owner=owner)
        return Response(content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="historian.csv"'})

    if features.result_cache:
        app.post("/api/results/{handle}/page")(page)
    if features.csv_export:
        app.get("/api/results/{handle}/csv")(csv)
    return app
