"""Pure, deterministic edits to a previously validated question."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from backend.util.question import ASSET_PATTERN, SIGNAL_PATTERN, Clarify, is_direct_sql, operation
from backend.util.recall import terms

if TYPE_CHECKING:
    from backend.agent.plan import Window
    from backend.tools.memory_contract import Turn

_DATE = r"\b(?:today|yesterday|\d{4}-\d\d-\d\d)\b"
_CLOCK = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?"
_PERIOD = (rf"\b(?:(?:between |from )?{_CLOCK}\s*(?:to|and|[-–])\s*{_CLOCK}|"
           rf"since {_CLOCK}|(?:since )?(?:morning|afternoon|evening|night)|(?:last|past) \d+ (?:minutes?|hours?))\b")
_AGG = r"\b(?:avg|average|mean|maximum|max|minimum|min|sum|count)\b"
_LIMIT = r"\b(?:last|latest|top|recent) \d+\b(?! (?:minutes?|hours?|days?)\b)"
_PREFIX = r"(?:(?:no|sorry)[, ]+)?(?:i meant|use|actually|what about|how about|same(?: for)?|and|instead use|change (?:it|that) to|make it|now|for) +"
REPEAT = r"(?:(?:run|rerun|repeat|show|refresh)(?: (?:that|it|this|the last query|the previous query|the same query|the query))?(?: again)?|again|same again)"
NEED = "Please give the full question, including the asset, measurement and time range."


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
        raise Clarify(NEED)
    return result


SLOTS = {
    "asset": ASSET_PATTERN, "signal": SIGNAL_PATTERN, "date": _DATE, "period": _PERIOD,
    "limit": _LIMIT, "aggregate": _AGG,
}


def slot_type(text: str) -> str | None:
    return next((name for name, pattern in SLOTS.items() if re.fullmatch(pattern, text, re.I)), None)


def simple_edit(question: str) -> tuple[str | None, str]:
    text = " ".join(question.strip(" .?!").split())
    if re.fullmatch(REPEAT, text, re.I):
        return "repeat", text
    candidate = re.sub(r"^" + _PREFIX, "", text, count=1, flags=re.I)
    candidate = re.sub(r" (?:instead|please)$", "", candidate, flags=re.I)
    return slot_type(candidate), candidate


def apply_edit(previous: Turn, base: str, slot: str, candidate: str) -> str:
    if previous.direct:
        raise Clarify("Please give a complete English question or a new read-only SQL query.")
    base = base.rstrip(" .?!")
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
            raise Clarify(NEED)
    elif slot == "date":
        if re.search(r"\b(?:last|past) \d+ (?:hours?|minutes?)\b", base, re.I):
            raise Clarify(NEED)
        dates = re.findall(_DATE, base, re.I)
        if len(dates) > 1:
            raise Clarify(NEED)
        base = _replace(base, dates[0], candidate) if dates else base + " on " + candidate
    elif slot == "period":
        # Mask ISO dates so their digits are never interpreted as clock ranges.
        masked = re.sub(_DATE, lambda match: " " * len(match[0]), base, flags=re.I)
        ranges = list(re.finditer(_PERIOD, masked, re.I))
        if len(ranges) > 1:
            raise Clarify(NEED)
        if ranges:
            start, end = ranges[0].span()
            base = base[:start] + candidate + base[end:]
        else:
            base += " " + candidate
    elif slot == "limit":
        matches = re.findall(_LIMIT, base, re.I)
        if len(matches) != 1:
            raise Clarify(NEED)
        base = _replace(base, matches[0], candidate)
    elif slot == "aggregate":
        if not previous.signal or len(previous.assets) != 1 or re.search(_LIMIT, base, re.I):
            raise Clarify("Which measurement and time range should I aggregate?")
        ops = re.findall(_AGG, base, re.I)
        if len(ops) > 1 or re.search(r"\b(?:how many|number of)\b", base, re.I):
            raise Clarify(NEED)
        base = _replace(base, ops[0], candidate) if ops else candidate + " " + base
    if len(base) > 2048:
        raise Clarify(NEED)
    return base


def contextual_edit(question: str, source: Turn) -> str:
    """Only explicit user text can modify a stored question. Never accept generated SQL."""
    if source.direct or is_direct_sql(source.effective):
        raise Clarify(NEED)
    base = source.effective
    for slot, pattern in SLOTS.items():
        text = re.sub(_DATE, " ", question, flags=re.I) if slot == "period" else question
        matches = re.findall(rf"\b(?:{pattern})\b", text, re.I)
        if len(matches) > 1:
            raise Clarify(NEED)
        if matches and not re.search(rf"(?<!\w){re.escape(matches[0])}(?!\w)", base, re.I):
            base = apply_edit(source, base, slot, matches[0])
    # A reference must never silently drop unsupported constraints or change topic.
    scope = r"alarms?|events?|status|set ?point|snapshot|analog|discrete|compare|versus|vs|transitions?"
    for token in re.findall(rf"\b(?:{scope})\b", question, re.I):
        if not re.search(rf"\b{re.escape(token)}\b", base, re.I):
            raise Clarify(NEED)
    if re.search(r"[<>;]|\b(?:why|above|below|except|not|without|less|greater|before|after|"
                 r"tomorrow|weeks?|months?|years?|forecast|predict|recommend|threshold|delete|drop|"
                 r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|temperatures?|trends?|anomal\w*|"
                 r"insert|update|select|passwords?|secrets?|credentials?)\b", question, re.I):
        raise Clarify(NEED)
    if any(n not in re.findall(r"\d+", base) for n in re.findall(r"\d+", question)):
        raise Clarify(NEED)
    return base


def compare_pair(turns: tuple[Turn, ...]) -> str:
    """Combine two questions only when the asset is their sole difference."""
    if len(turns) != 2 or any(t.direct or not t.sql or not t.signal or len(t.assets) != 1
                              or not re.fullmatch(ASSET_PATTERN, t.assets[0], re.I) for t in turns):
        raise Clarify(NEED)
    left, right = turns
    a, b = left.assets[0], right.assets[0]
    if (terms(a) == terms(b) or left.signal != right.signal or operation(left.effective) != "raw"
            or _replace(left.effective, a, b).casefold() != right.effective.casefold()):
        raise Clarify(NEED)
    base = _replace(left.effective, a, f"{a} and {b}")
    question = "Compare " + re.sub(r"^(?:show|get|display|list) +", "", base, flags=re.I)
    if len(question) > 2048:
        raise Clarify(NEED)
    return question


def context_summary(turns: tuple[Turn, ...]) -> str:
    """Describe request topics only. Never copy free-form history or old values into an answer."""
    topics = []
    for turn in turns:
        if turn.direct or turn.status == "greeting":
            continue
        fields = [a for a in turn.assets if re.fullmatch(ASSET_PATTERN, a, re.I)]
        if turn.signal and re.fullmatch(SIGNAL_PATTERN, turn.signal, re.I):
            fields.append(turn.signal)
        elif topic := re.search(r"\b(alarms?|events?|status|assets?|inventory|snapshot|readings?)\b",
                                turn.effective, re.I):
            fields.append(topic[0].lower())
        if date := re.search(r"\b\d{4}-\d\d-\d\d\b", turn.effective):
            fields.append(date[0])
        if fields:
            topics.append(" ".join(fields))
    return " · ".join(dict.fromkeys(topics))
