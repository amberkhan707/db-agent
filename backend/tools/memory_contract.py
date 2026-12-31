"""Session keys and validated tool I/O shared by the API, graph and storage adapter."""
from __future__ import annotations

import secrets
from typing import Annotated, Literal, Protocol, Self

from pydantic import Field, model_validator

from backend.settings import StrictModel, Text
from backend.util.clarification import Pending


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
    clarification: Pending | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        if (self.sql is None) != (self.status in {"clarification", "greeting"}):
            raise ValueError("Unverified SQL")
        if self.clarification and self.status != "clarification":
            raise ValueError("Unexpected clarification state")
        if self.direct and (self.sql is None or self.question != "SQL query" or self.effective != "SQL query"):
            raise ValueError("Direct SQL must be private")
        return self

    def public(self, *, revision: int | None = None):
        data = self.model_dump(include={"question", "effective", "message", "status", "date_ist"})
        if self.clarification and self.clarification.revision == revision:
            data["clarification"] = self.clarification.public()
        return data


class MemoryInput(StrictModel):
    action: Literal["open", "load", "save", "history", "clear", "resume", "check", "recent"]
    question: str | None = Field(default=None, min_length=1, max_length=2048, repr=False)

    @model_validator(mode="after")
    def load_only(self) -> Self:
        if self.question is not None and self.action != "load":
            raise ValueError("Only load accepts a search question")
        return self


class MemoryResult(StrictModel):
    revision: int = Field(ge=0)
    turns: tuple[Turn, ...] = ()
    chats: tuple[RecentChat, ...] = ()
    idle_remaining: int | None = Field(default=None, ge=0)


class MemoryErrorCode(RuntimeError):
    """Only stable reason codes reach the runtime gate."""


def _manage_memory(arguments, knowledge, settings):
    return MemoryInput.model_validate(arguments)


class SessionAccess(Protocol):
    thread: str
    pending: Turn | None

    async def dispatch(self, command: MemoryInput) -> MemoryResult: ...


class MemoryBackend(Protocol):
    def bind(self, key: SessionKey, fixture: bool) -> SessionAccess: ...
