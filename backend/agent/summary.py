"""Summarize by selecting verified facts. Model-authored text never reaches an answer."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from backend.agent.prompts import SUMMARIZER
from backend.agent.queries import Grounding
from backend.llm.client import InferenceStopped, ModelSession
from backend.settings import Identifier, StrictModel
from backend.tools.historian import TableResult


class Selection(StrictModel):
    facts: list[Identifier] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def valid_keys(self) -> Self:
        if self.facts[0] != "answer" or len(self.facts) != len(set(self.facts)):
            raise ValueError("Invalid fact order or repetition")
        return self


class Summary(StrictModel):
    text: str
    source: Literal["model_selected", "deterministic", "skipped"]
    reason: str
    facts: tuple[str, ...] = ()


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def facts_for(table: TableResult, g: Grounding | None) -> dict[str, str]:
    """No arbitrary cell text, SQL, raw user input or free-form labels in the fact bank."""
    table = TableResult.model_validate(table)
    if not table.rows or table.truncated:
        raise ValueError("Expected complete, nonempty data")
    n = len(table.rows)
    intent = g.plan.intent if g else None
    op = g.plan.operation if g else None
    scalar = table.rows[0][0] if n == len(table.columns) == 1 else None
    unit = ""
    if g and g.signals and g.signals[0].uom in {"kW", "MW", "kVAr", "MVAr", "V", "A", "Hz", "%"}:
        unit = " " + g.signals[0].uom
    answer = f"The query returned {_count(n, 'row')}."
    if op == "count" and type(scalar) is int:
        noun = {"alarms": "alarm occurrence", "events": "event", "assets": "asset",
                "transitions": "OFF to ON transition", "readings": "reading"}.get(intent, "record")
        answer = f"Found {_count(scalar, noun)}."
    elif op in {"avg", "max", "min", "sum"}:
        label = {"avg": "average", "min": "minimum", "max": "maximum", "sum": "sum"}[op]
        answer = (f"The {label} is {scalar}{unit}." if type(scalar) in (int, float)
                  else "No numeric aggregate was available.")
    elif type(scalar) in (int, float):
        answer = f"The query returned {scalar}."
    elif intent == "assets":
        answer = f"Found {_count(n, 'asset')}."
    elif intent == "setpoint":
        answer = f"The active power setpoint was below measured power at {_count(n, 'timestamp')}."
    elif intent == "compare":
        answer = f"The comparison covers {_count(n, 'timestamp')}."
    elif intent == "status" and "status_code" in table.columns:
        code = table.rows[0][table.columns.index("status_code")]
        if code in ("SYN_ON", "SYN_OFF"):
            answer = f"The latest recorded status was {code[4:]}."
    elif intent == "readings":
        answer = f"Retrieved {_count(n, 'row')} of readings."
    facts = {"answer": answer}
    if intent == "compare":
        paired = sum(row[1] is not None and row[3] is not None for row in table.rows)
        facts["coverage"] = f"Both readings were available at {paired} of {n} timestamps."
    missing = sum(row.count(None) for row in table.rows)
    if missing:
        facts["missing"] = f"Missing cells in the returned table: {missing}."
    if "measurement_value" in table.columns and g and len(g.signals) == 1:
        i = table.columns.index("measurement_value")
        values = [r[i] for r in table.rows if type(r[i]) in (int, float)]
        if values:
            facts["range"] = f"Recorded values range from {min(values)} to {max(values)}{unit}."
    for i, column in enumerate(table.columns):
        if column not in {"record_timestamp", "status_timestamp", "event_timestamp", "occurrence_timestamp_datetime"}:
            continue
        try:
            stamps = [datetime.fromisoformat(r[i]) for r in table.rows if r[i] is not None]
            if stamps:
                start, end = min(stamps).isoformat(" "), max(stamps).isoformat(" ")
                facts["period"] = f"Recorded at {start}." if start == end else f"Records span {start} to {end}."
        except (ValueError, TypeError):
            pass
        break
    return facts


def render(facts: dict[str, str], selection: Selection | None, reason: str) -> Summary:
    if selection is not None:
        keys = Selection.model_validate(selection).facts
        if any(key not in facts for key in keys):
            raise ValueError("Unknown fact")
    else:
        keys = list(facts)[:3]
    # Coverage gaps must survive even if the model only picked the primary answer.
    for key in ("coverage", "missing"):
        if key in facts and key not in keys:
            keys = [*keys, key]
    return Summary(text=" ".join(facts[k] for k in keys),
                   source="model_selected" if selection else "deterministic",
                   reason=reason, facts=tuple(keys))


async def summarize(table: TableResult, grounding: Grounding | None, models: ModelSession,
                    *, recover: bool = True) -> Summary | None:
    """Only the choice of facts depends on the model. Recovery can supply a local answer."""
    if table.payload_bytes + 64 > models.profiles.summarizer.max_input_tokens:
        return Summary(text="The data is too large to summarize.", source="skipped", reason="context_limit")
    facts = facts_for(table, grounding)
    if "summarizer" not in models.clients:
        return render(facts, None, "disabled")
    try:
        proposal = await models.request("summarizer", SUMMARIZER, {"facts": facts}, Selection)
        return render(facts, proposal, "verified")
    except InferenceStopped as exc:
        reason = str(exc)
    except (ValueError, RecursionError):
        reason = "invalid_selection"
    return render(facts, None, reason) if recover else None
