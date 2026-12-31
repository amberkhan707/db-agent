"""Bounded background jobs, owner checks and cancellation for the local API."""
from __future__ import annotations

import asyncio
from contextvars import Context
from dataclasses import dataclass, field
import secrets
from time import monotonic

from fastapi import HTTPException

from backend.agent import Agent, ResultPage, ResultUnavailable
from backend.util.question import is_direct_sql, without_greeting
from backend.observability import log_usage

PROGRESS = {
    "recall": "Reading session context", "route": "Checking your request",
    "retrieve": "Finding relevant data sources", "plan": "Understanding your question",
    "ground": "Checking assets and measurements", "generate": "Preparing the query",
    "validate_sql": "Verifying the query", "execute": "Reading the historian",
    "publish": "Preparing the table", "summarize": "Checking the summary",
    "remember": "Saving session context",
}
EXPIRED = "This result is no longer available. Please run the question again."


@dataclass(repr=False)
class Job:
    owner: str
    label: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    task: asyncio.Task | None = None
    step: str = "route"
    outcome: dict | None = None
    revision: int | None = None
    preview: ResultPage | None = None
    expires: float = float("inf")

    def progress(self, step):
        self.step = step

    def public(self, agent):
        if self.outcome is None:
            return {"id": self.id, "question": self.label, "status": "working", "progress": PROGRESS[self.step],
                    "can_cancel": self.step != "remember"}
        data = {"id": self.id, "question": self.label, **self.outcome}
        if self.preview:
            data.update(self.preview.model_dump(mode="json", exclude_none=True))
            self.preview = None
            self.outcome = {"status": "expired", "message": EXPIRED}
        if handle := data.get("result_id"):
            try:
                data.update(agent.results.page(handle, owner=self.owner).model_dump(mode="json"))
            except ResultUnavailable:
                data = {"id": self.id, "question": self.label, "status": "expired", "message": EXPIRED}
        return data


class Jobs:
    """Bounded job responses. Cached pages always pass through the owner check in ResultStore."""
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

    def require_idle(self, owner: str) -> None:
        if self.running(owner):
            raise HTTPException(409, "Stop the current request first.")

    def forget(self, owner: str) -> None:
        for job in list(self.items.values()):
            if job.owner == owner:
                self.items.pop(job.id, None)

    def recent_ids(self, owner: str) -> dict[int, str]:
        self.prune()
        return {j.revision: j.id for j in self.items.values() if j.owner == owner and j.revision}

    def get(self, owner, job_id):
        self.prune()
        job = self.items.get(job_id)
        if not job or job.owner != owner:
            raise HTTPException(404, EXPIRED)
        return job

    def start(self, agent: Agent, key, owner, text: str, *, reply_to: str | None = None):
        self.prune()
        if self.running(owner):
            raise HTTPException(409, "A request is already running in this chat.")
        if sum(j.outcome is None for j in self.items.values()) >= 12:
            raise HTTPException(429, "The agent is busy. Please try again shortly.")
        if len(self.items) >= 128:
            oldest = next(j for j in self.items.values() if j.outcome is not None)
            self.items.pop(oldest.id)
        job = Job(owner, "SQL query" if is_direct_sql(without_greeting(text)) else text)
        self.items[job.id] = job
        job.task = asyncio.create_task(self._run(job, agent, key, text, reply_to))
        return job

    async def _run(self, job, agent, key, text, reply_to):
        try:
            scope = {"session": key} if key else {"owner": job.owner}
            if reply_to:
                scope["reply_to"] = reply_to
            answer = await agent.ask(text, progress=job.progress, **scope)
            job.revision = answer.revision if agent.settings.active.result_cache else None
            job.outcome = {k: v for k, v in answer.public().items()
                           if k in {"status", "message", "assumptions", "summary", "result_id", "clarification"}}
            if not agent.settings.active.result_cache and answer.preview:
                # One bounded page awaits the polling client. Never retain the full table.
                job.preview = answer.preview
            if answer.calls and agent.settings.active.usage_logging:
                log_usage(job.id, answer.calls)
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
