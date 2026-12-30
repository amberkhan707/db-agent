"""Conservative, English, one-turn references. Only recognized slots inherit context."""
from __future__ import annotations

from dataclasses import dataclass
import re

from backend.agent.plan import ASSET_PATTERN, Clarify, Window
from backend.tools.memory_contract import Turn

_SIGNAL = r"(?:(?:active|real|reactive) power|voltage|current|frequency|running)"
_DATE = r"\b(?:today|yesterday|\d{4}-\d\d-\d\d)\b"
_CLOCK = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?"
_PERIOD = (rf"\b(?:(?:between |from )?{_CLOCK}\s*(?:to|and|[-–])\s*{_CLOCK}|"
           rf"since {_CLOCK}|(?:since )?(?:morning|afternoon|evening|night)|(?:last|past) \d+ (?:minutes?|hours?))\b")
_AGG = r"\b(?:avg|average|mean|maximum|max|minimum|min|sum|count)\b"
_LIMIT = r"\b(?:last|latest|top|recent) \d+\b(?! (?:minutes?|hours?|days?)\b)"
_PREFIX = r"(?:(?:no|sorry)[, ]+)?(?:i meant|use|actually|what about|how about|same(?: for)?|and|instead use|change (?:it|that) to|make it|now|for) +"
_REPEAT = r"(?:(?:run|rerun|repeat|show|refresh)(?: (?:that|it|this|the last query|the previous query|the same query|the query))?(?: again)?|again|same again)"
_NEED = "Please give the full question, including the asset, measurement and time range."


@dataclass(frozen=True)
class Resolved:
    question: str
    inherited: bool = False
    replay_sql: str | None = None


def anchor_date(question: str, window: Window) -> str:
    """A follow-up after midnight should keep the original calendar day."""
    date = window.start.date().isoformat()
    text = re.sub(r"\b(?:today|yesterday)\b", date, question, flags=re.I)
    suffix = " on " + date
    if window.assumed_today and len(text) + len(suffix) <= 2048:
        text = text.rstrip(" .?!") + suffix
    return text


def _replace(text, old, new):
    pattern = rf"(?<!\w){re.escape(old)}(?!\w)"
    result, count = re.subn(pattern, lambda _: new, text, flags=re.I)
    if count != 1:
        raise Clarify(_NEED)
    return result


def resolve_followup(question: str, previous: Turn | None) -> Resolved:
    text = " ".join(question.strip(" .?!").split())
    repeat = re.fullmatch(_REPEAT, text, re.I)
    candidate = re.sub(_PREFIX, "", text, count=1, flags=re.I) if re.match(_PREFIX, text, re.I) else text
    candidate = re.sub(r" (?:instead|please)$", "", candidate, flags=re.I)
    slot = next((key for key, pattern in (
        ("asset", ASSET_PATTERN), ("signal", _SIGNAL), ("date", _DATE), ("period", _PERIOD),
        ("limit", _LIMIT), ("aggregate", _AGG),
    ) if re.fullmatch(pattern, candidate, re.I)), None)
    if not repeat and not slot:
        if re.match(r"^(?:same\b|again\b|i meant\b|no,? i meant\b|what about (?:it|that)\b)", text, re.I):
            raise Clarify(_NEED)
        return Resolved(question)
    if previous is None:
        raise Clarify(_NEED)
    previous = Turn.model_validate(previous)
    if repeat:
        if not previous.sql:
            raise Clarify(previous.message)
        # Generated SQL must still equal the freshly grounded read. Direct SQL is revalidated too.
        return Resolved(previous.sql if previous.direct else previous.effective, True, previous.sql)
    if previous.direct:
        raise Clarify("Please give a complete English question or a new read-only SQL query.")
    base = previous.effective.rstrip(" .?!")
    pending = previous.status == "clarification"
    if slot == "asset":
        mentions = previous.assets or re.findall(rf"\b{ASSET_PATTERN}\b", base, re.I)
        if len(mentions) == 1:
            base = _replace(base, mentions[0], candidate)
        elif pending and not mentions:
            base += " for " + candidate
        else:
            raise Clarify("Which asset should I replace? Please give the full question.")
    elif slot == "signal":
        if previous.signal:
            base = _replace(base, previous.signal, candidate)
        elif pending or re.search(r"\banalog\b", base, re.I):
            base += " " + candidate
        else:
            raise Clarify(_NEED)
    elif slot == "date":
        if re.search(r"\b(?:last|past) \d+ (?:hours?|minutes?)\b", base, re.I):
            raise Clarify(_NEED)
        dates = re.findall(_DATE, base, re.I)
        if len(dates) > 1:
            raise Clarify(_NEED)
        base = _replace(base, dates[0], candidate) if dates else base + " on " + candidate
    elif slot == "period":
        # Mask ISO dates so their digits are never interpreted as clock ranges.
        masked = re.sub(_DATE, lambda match: " " * len(match[0]), base, flags=re.I)
        ranges = list(re.finditer(_PERIOD, masked, re.I))
        if len(ranges) > 1:
            raise Clarify(_NEED)
        if ranges:
            start, end = ranges[0].span()
            base = base[:start] + candidate + base[end:]
        else:
            base += " " + candidate
    elif slot == "limit":
        matches = re.findall(_LIMIT, base, re.I)
        if len(matches) != 1:
            raise Clarify(_NEED)
        base = _replace(base, matches[0], candidate)
    elif slot == "aggregate":
        if not previous.signal or len(previous.assets) != 1 or re.search(_LIMIT, base, re.I):
            raise Clarify("Which measurement and time range should I aggregate?")
        ops = re.findall(_AGG, base, re.I)
        if len(ops) > 1 or re.search(r"\b(?:how many|number of)\b", base, re.I):
            raise Clarify(_NEED)
        base = _replace(base, ops[0], candidate) if ops else candidate + " " + base
    if len(base) > 2048:
        raise Clarify(_NEED)
    return Resolved(base, True)
