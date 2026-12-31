"""Small, JSON-safe checkpoints for a single unanswered question in one session."""
from __future__ import annotations

from datetime import datetime
import secrets
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from backend.settings import StrictModel, Text

ReplyId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32}$")]
Slot = Literal["reference", "asset", "signal", "aggregate", "time", "limit", "detail"]
ReadIntent = Literal["assets", "status", "alarms", "events", "readings", "compare", "transitions",
                     "setpoint", "snapshot"]


class Choice(StrictModel):
    label: str = Field(min_length=1, max_length=2048)
    # Never sent to the client. Recheck the selected mapping after a pause.
    asset_id: Text | None = Field(default=None, max_length=64)
    measurement_id: int | None = None


class Pending(StrictModel):
    id: ReplyId = Field(default_factory=lambda: secrets.token_urlsafe(24))
    revision: int = Field(ge=1)
    stage: Literal["recall", "plan", "ground"]
    slot: Slot
    choices: list[Choice] = Field(max_length=20)
    requested_at: str = Field(max_length=40)
    intent: ReadIntent | None = None
    asset_index: int = Field(default=0, ge=0, le=1)

    @model_validator(mode="after")
    def consistency(self) -> Self:
        if datetime.fromisoformat(self.requested_at).tzinfo is None:
            raise ValueError("Missing reference timezone")
        if (self.stage == "ground") != (self.intent is not None):
            raise ValueError("Only grounding can resume a checked plan")
        if self.stage == "ground" and self.slot not in {"asset", "signal", "time", "limit"}:
            raise ValueError("Invalid grounding field")
        if (self.stage == "recall") != (self.slot == "reference"):
            raise ValueError("Invalid reference step")
        if self.slot == "reference" and not 1 <= len(self.choices) <= 3:
            raise ValueError("Invalid references")
        if len({c.label.casefold() for c in self.choices}) != len(self.choices):
            raise ValueError("Ambiguous options")
        for c in self.choices:
            if (c.asset_id is not None) != (self.stage == "ground" and self.slot in {"asset", "signal"}):
                raise ValueError("Invalid asset option")
            if (c.measurement_id is not None) != (self.stage == "ground" and self.slot == "signal"):
                raise ValueError("Invalid measurement option")
        return self

    def public(self) -> dict:
        return {"id": self.id, "stage": self.stage, "slot": self.slot,
                "options": [c.label for c in self.choices]}
