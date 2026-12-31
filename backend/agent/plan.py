"""Stage 5 contracts. Model proposes intent. Python owns clocks, budgets and scope."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
import re
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from backend.agent.prompts import PLANNER, SQL_GENERATOR
from backend.database.catalog import Rules
from backend.settings import StrictModel, Text
from backend.util.clarification import ReadIntent
from backend.util.question import ASSET_PATTERN, Clarify, is_direct_sql, normalize_question, operation


class Plan(StrictModel):
    intent: ReadIntent | Literal["clarify", "unsupported"]
    assets: list[Annotated[Text, Field(max_length=64)]] = Field(max_length=2)
    signal: Annotated[Text, Field(max_length=128)] | None
    operation: Literal["raw", "count", "avg", "min", "max", "sum"]

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        if len(set(a.casefold() for a in self.assets)) != len(self.assets):
            raise ValueError("duplicate asset")
        if self.intent in {"clarify", "unsupported"}:
            return self
        if len(self.assets) > 1 and self.intent != "compare":
            raise ValueError("two assets require comparison")
        if self.intent == "compare" and len(self.assets) != 2:
            raise ValueError("comparison requires two assets")
        if self.operation in {"avg", "min", "max", "sum"} and self.intent != "readings":
            raise ValueError("numeric aggregate requires readings")
        if self.intent in {"status", "snapshot", "compare", "setpoint"} and self.operation != "raw":
            raise ValueError("raw operation required")
        if self.intent not in {"readings", "compare"} and self.signal is not None:
            raise ValueError("unexpected signal")
        return self


class SQLReply(StrictModel):
    sql: str = Field(min_length=1, max_length=16384)


class InvalidPlan(ValueError):
    """A short reason code for bounded replanning."""


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    assumed_today: bool
    last_n: int | None = None


_NAMED_SIGNAL = re.compile(r"\b(?:(?:active|real|reactive) power(?: set ?point)?|voltage|frequency|running)\b")


def _check_scope(plan: Plan, q: str) -> None:
    """Reject a well-formed plan that drops an explicit business distinction."""
    switching = re.search(r"\b(?:switch(?:ed)?|turn(?:ed)?|went|changed to|became) on\b"
                          r"|\boff[- ]to[- ]on\b|\bon transitions?\b", q)
    switching = switching or re.search(r"\bhow many times\b.*\bstatus was on\b", q)
    setpoint = re.search(r"\bset ?point\b", q)
    comparison = setpoint and re.search(r"\bmeasured\b", q)
    if re.search(r"\balarms?\b", q):
        if switching or comparison:
            raise Clarify("Do you want alarm trigger occurrences or an equipment measurement history?")
        expected = "alarms"
    elif switching:
        expected = "transitions"
    elif comparison:
        expected = "setpoint"
    elif re.search(r"\bevents?\b", q):
        expected = "events"
    elif re.search(r"\bsnapshot\b", q):
        if _NAMED_SIGNAL.search(q):
            raise Clarify("A snapshot includes all measurements. Which time range should I use for this signal?")
        expected = "snapshot"
    elif re.search(r"\bstatus\b", q):
        expected = "status"
    elif re.search(r"\b(?:compare|versus|vs)\b", q):
        expected = "compare"
    elif re.search(r"\b(?:latest|current|last) (?:measurements?|readings?)\b", q):
        # A snapshot includes every measurement, even if the user requested just one.
        if plan.intent not in {"snapshot", "readings"} or (plan.intent == "snapshot" and _NAMED_SIGNAL.search(q)):
            raise InvalidPlan("reading_scope_mismatch")
        return
    elif _NAMED_SIGNAL.search(q) or re.search(r"\b(?:analog|analogue|discrete|readings?|samples?)\b", q):
        expected = "compare" if len(plan.assets) == 2 else "readings"
    elif re.search(r"\b(?:inventory|all (?:the )?assets)\b", q):
        expected = "assets"
    else:
        return
    if plan.intent != expected:
        raise InvalidPlan(expected + "_scope_mismatch")
    if expected in {"readings", "compare"} and setpoint and (
            not plan.signal or not re.search(r"\bset ?point\b", plan.signal, re.I)):
        raise InvalidPlan("setpoint_signal_missing")


def check_plan(plan: Plan, question: str) -> None:
    plan = Plan.model_validate(plan)
    if plan.intent in {"clarify", "unsupported"}:
        return
    q = " ".join(question.casefold().split())
    if operation(q) != plan.operation:
        raise InvalidPlan("operation_mismatch")
    for mention in [*plan.assets, *([plan.signal] if plan.signal else [])]:
        if not re.search(r"(?<!\w)" + re.escape(mention.casefold()) + r"(?!\w)", q):
            raise InvalidPlan("mention_not_in_question")
    mentions = set(re.findall(rf"\b{ASSET_PATTERN}\b", q))
    if not mentions.issubset(a.casefold() for a in plan.assets):
        raise InvalidPlan("missing_asset_mention")
    if mentions and len(plan.assets) > len(mentions):
        # Allow a literal second alias ("INV01 and STATCOM"), not an incidental noun.
        left, right = (re.escape(a.casefold()) for a in plan.assets)
        join = r"\s*(?:,|&|\b(?:and|vs|versus|with|to)\b)\s*(?:the )?"
        if not re.search(rf"(?<!\w)(?:{left}{join}{right}|{right}{join}{left})(?!\w)", q):
            raise InvalidPlan("extra_asset_mention")
    if re.search(r"\b(?:predict|forecast|recommend|anomal\w*|trend|report|why)\b", q):
        raise Clarify("I can retrieve recorded data. Which readings or aggregation would you like?")
    if re.search(r"\b(?:notification|alert|acknowledged|cleared|alarm definition|configuration)\w*\b", q):
        raise Clarify("Do you want alarm trigger occurrences? Notifications and definitions are separate records.")
    if re.search(r"\b(?:(?:good|bad|valid|invalid|high|low)[ -]quality|"
                 r"quality(?: code)?\s*(?:is\s+|=+\s*)?(?:good|bad|\d+))\b", q):
        raise Clarify("Quality filtering is unconfirmed. Would you like readings with their recorded quality codes?")
    if re.search(r"\b(?:switch(?:ed)?|turn(?:ed)?|went|was) off\b|\bon[- ]to[- ]off\b", q):
        raise Clarify("I can count OFF to ON changes. Do you want those or the raw discrete readings?")
    _check_scope(plan, q)
    if re.search(r"\b(?:threshold|greater than|less than|above|below|at least|at most)\b|[<>]", q) and plan.intent != "setpoint":
        raise Clarify("I cannot verify that filter yet. Would you like the raw readings for a time range?")
    if plan.intent == "snapshot" and re.search(r"\b(?:yesterday|since|between|morning|afternoon|evening|night)\b|\d{4}-\d\d-", q):
        raise Clarify("A snapshot gives the latest reading. Which historical measurement should I retrieve instead?")
    if plan.intent == "assets" and not re.search(r"\b(?:assets?|devices?|equipment|inventory|inverters?)\b", q):
        raise InvalidPlan("inventory_scope_mismatch")
    if plan.intent == "assets" and re.search(r"\b(?:virtual|inverters?|statcom|physical)\b", q):
        raise Clarify("Would you like the complete inventory with locations and virtual asset flags?")
    if plan.intent in {"readings", "compare"}:
        signals = _NAMED_SIGNAL.findall(q)
        if len(set(signals)) > 1 or (signals and plan.signal and not re.search(
                rf"\b{re.escape(signals[0])}\b", plan.signal.casefold())):
            raise InvalidPlan("signal_mismatch")
        if signals and not plan.signal:
            raise InvalidPlan("missing_signal_mention")
        if not plan.signal and (plan.intent == "compare" or plan.operation not in {"raw", "count"}):
            raise Clarify("Which measurement should I use, for example active power or reactive power?", slot="signal")
        if not plan.signal and not re.search(r"\b(?:analog|analogue|discrete)\b", q):
            raise Clarify("Which measurement or data type should I retrieve?", slot="signal")
    if plan.intent in {"status", "readings", "transitions", "setpoint"} and not plan.assets:
        raise Clarify("Which asset should I use? Please give its name or alias.", slot="asset")
    if plan.intent == "assets" and plan.assets:
        raise Clarify("Would you like the full asset inventory or readings for one asset?")
    if plan.intent == "setpoint":
        if (not re.search(r"\bset ?point\b.*(?:\bless than\b|\bbelow\b|<(?![=>])).*\bmeasured\b", q)
                or re.search(r"\b(?:reactive|frequency|voltage|plant|poi)\b", q)):
            raise Clarify("Should I list timestamps when the inverter active power setpoint is below measured active power?")


def _clock(hour: str, minute: str | None, suffix: str | None) -> time:
    h = int(hour)
    if suffix:
        if not 1 <= h <= 12:
            raise ValueError
        h = h % 12 + 12 * (suffix == "pm")
    return time(h, int(minute or 0))


def time_window(question: str, now: datetime, rules: Rules) -> Window:
    """Naive wall-clock bounds for timestamp-without-time-zone historian fields."""
    q = question.casefold()
    now = now.replace(tzinfo=None)
    end_now = now + timedelta(microseconds=1)
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b|\byesterday\b|\btoday\b", q)
    relative = re.search(r"\b(?:last|past) (\d+) (minutes?|hours?)\b", q)
    last = re.search(r"\b(?:latest|last|recent|top)\s+(\d+)\b(?!\s+(?:minutes?|hours?|days?)\b)", q)
    n = int(last[1]) if last else None
    invalid = "Please specify one date (YYYY-MM-DD) and a clear time range in IST."
    if len(dates) > 1 or re.search(
        r"\b(?:tomorrow|weeks?|months?|years?|days|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may(?=\s+\d)|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|utc|gmt)\b|\d/\d", q
    ):
        raise Clarify(invalid)
    if n is not None and not 1 <= n <= 10000:
        raise Clarify("How many recent timestamps do you want, from 1 to 10000?", slot="limit")
    if relative:
        if dates or not 1 <= int(relative[1]) <= 86400:
            raise Clarify(invalid)
        delta = timedelta(seconds=int(relative[1]) * (3600 if relative[2].startswith("hour") else 60))
        return Window(now - delta, end_now, False, n)
    try:
        day = now.date()
        if dates and dates[0] == "yesterday":
            day -= timedelta(days=1)
        elif dates and dates[0] != "today":
            day = datetime.fromisoformat(dates[0]).date()
        start = datetime.combine(day, time())
        end = start + timedelta(days=1)
        body = re.sub(r"\d{4}-\d\d-\d\d", "", q)
        clock = r"(\d{1,2})(?::(\d\d))?\s*(am|pm)?"
        ranges = list(re.finditer(r"\b(?:between\s+|from\s+)?" + clock + r"\s*(?:to|and|[-–])\s*" + clock + r"\b", body))
        since = re.search(r"\bsince\s+" + clock + r"\b", body)
        part = [p for p in rules.daypart_start_hours if re.search(rf"\b{p}\b", q)]
        if len(ranges) + bool(since) + len(part) > 1:
            raise Clarify(invalid)
        if ranges:
            h1, m1, p1, h2, m2, p2 = ranges[0].groups()
            if not (m1 or m2 or p1 or p2):
                raise Clarify(invalid)
            if not p1 and p2 and int(h1) > int(h2) and int(h2) != 12:
                raise Clarify(invalid)
            start = datetime.combine(day, _clock(h1, m1, p1 or p2))
            end = datetime.combine(day, _clock(h2, m2, p2 or p1))
            if end <= start:
                if not (p1 and p2 or m1 and m2) or start == end:
                    raise Clarify(invalid)
                end += timedelta(days=1)
        elif since:
            if not (since[2] or since[3]):
                raise Clarify(invalid)
            start = datetime.combine(day, _clock(*since.groups()))
            end = end_now
        elif len(part) == 1:
            hour = rules.daypart_start_hours[part[0]]
            start += timedelta(hours=hour)
            if "since" in q:
                end = end_now
            else:
                end = start.replace(hour=0) + timedelta(hours=min(
                    (v for v in rules.daypart_start_hours.values() if v > hour), default=24))
        elif part or re.search(r"\b(?:since|between|before|after|until|from \d)\b|\d\s*(?:am|pm)\b|\d:\d", body):
            raise Clarify(invalid)
        if start >= end:
            raise Clarify(invalid)
        return Window(start, end, not dates, n)
    except (OverflowError, ValueError) as exc:
        raise Clarify(invalid) from exc
