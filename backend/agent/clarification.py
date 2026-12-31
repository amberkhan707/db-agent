"""Build narrow questions and apply one human edit. No model or tool calls here."""
from __future__ import annotations

from dataclasses import dataclass
import re

from backend.agent.plan import Plan, check_plan
from backend.agent.security import restricted_text
from backend.tools.memory_contract import Turn
from backend.tools.resolution import Asset, Resolution
from backend.util.clarification import Choice
from backend.util.followup import SLOTS, apply_edit, contextual_edit, simple_edit
from backend.util.question import (
    ASSET_PATTERN, SIGNAL_PATTERN, Clarify, is_direct_sql, normalize_question,
    operation, without_greeting,
)
from backend.util.recall import matching_turns, terms

_SIGNAL_PAIR = re.compile(rf"\b({SIGNAL_PATTERN})\s+(?:or|and)\s+({SIGNAL_PATTERN})\b", re.I)


def plan_ambiguity(question: str) -> None:
    """One operation and one measurement per read, even if the planner guessed one."""
    operation(question)
    pair = _SIGNAL_PAIR.search(question)
    if pair and pair[1].casefold() != pair[2].casefold():
        raise Clarify("Which single measurement should I use?", slot="signal",
                      choices=tuple(Choice(label=name) for name in pair.groups()))


def reference_prompt(question: str, turns: tuple[Turn, ...], *, tied_only: bool = False) -> Clarify | None:
    """Offer the resulting questions, including the user's requested edit, never SQL."""
    eligible = tuple(t for t in turns if not t.direct and t.status in {"ok", "empty", "partial"})
    matches = matching_turns(question, eligible)
    if tied_only:
        # An explicit asset or signal shared by different requests gives a selector
        # no basis to guess. Preserve ordinal, recency and more specific references.
        if len(matches) < 2 or re.search(
                r"\b(first|second|third|original|earliest|former|latter|latest|last|most recent|previous)\b",
                question, re.I):
            return None
        words = terms(question)
        scores = {i: len(words & terms(eligible[i-1].effective)) for i in matches}
        matches = {i for i, score in scores.items() if score == max(scores.values())}
        if len(matches) < 2:
            return None
    labels = {}
    for index, turn in enumerate(eligible, 1):
        if matches and index not in matches:
            continue
        try:
            label = contextual_edit(question, turn)
        except Clarify:
            continue
        if safe_question(label):
            labels[label.casefold()] = label
    if labels and (not tied_only or len(labels) > 1):
        return Clarify("Which previous request should I use? Choose the question to run.",
                       slot="reference", choices=tuple(Choice(label=v) for v in labels.values()))
    return None


def plan_prompt(question: str) -> Clarify:
    """The model's 'clarify' intent supplies no trusted prompt or suggested values."""
    if not re.search(rf"\b{ASSET_PATTERN}\b", question, re.I) and re.search(
            rf"\b(?:status|{SIGNAL_PATTERN})\b", question, re.I):
        return Clarify("Which asset should I use? Please give its name or alias.", slot="asset")
    if not re.search(rf"\b{SIGNAL_PATTERN}\b", question, re.I) and re.search(
            r"\b(?:power|performance|readings?|measurements?)\b", question, re.I):
        return Clarify("Which measurement should I retrieve?", slot="signal")
    return Clarify("Which asset, measurement or time range should I use?", slot="detail")


def plan_choices(question: str, exc: Clarify) -> tuple[Choice, ...]:
    if not exc.choices and exc.slot == "signal" and re.search(r"\bpower\b", question, re.I) and not re.search(
            rf"\b{SIGNAL_PATTERN}\b", question, re.I):
        return (Choice(label="active power"), Choice(label="reactive power"))
    return exc.choices


def safe_question(text: str) -> bool:
    return not (is_direct_sql(without_greeting(text)) or restricted_text(text) or ";" in text)


def mapping_choices(match: Resolution) -> tuple[Choice, ...]:
    """An incomplete scan or conflicting mapping cannot be settled by a click."""
    if match.status not in {"ambiguous", "clarification_required"} or match.truncated:
        return ()
    choices = []
    for item in match.candidates:
        if item.asset_type_seq is None or len(item.asset_id) > 64:
            continue
        if isinstance(item, Asset):
            label = next((v for v in (item.asset_alias, item.asset_name, item.asset_id)
                          if v and re.fullmatch(ASSET_PATTERN, v, re.I)), "")
            key = None
        else:
            label = item.measurement_name.replace("_", " ").strip()
            key = item.measurement_id
        if (len(label) <= (64 if key is None else 128) and safe_question(label)
                and re.fullmatch(r"[\w][\w .-]*", label)):
            choices.append(Choice(label=label, asset_id=item.asset_id, measurement_id=key))
    # A repeated alias is not a unique identifier.
    if len({c.label.casefold() for c in choices}) != len(choices):
        return ()
    return tuple(choices)


@dataclass(frozen=True)
class Resume:
    question: str
    plan: Plan | None = None
    choice: Choice | None = None


def _replace_once(text: str, old: str, value: str) -> str:
    result, count = re.subn(rf"(?<!\w){re.escape(old)}(?!\w)", lambda _: value, text, flags=re.I)
    if count != 1:
        raise ValueError("Unclear replacement")
    return result


def _aggregate(text: str, value: str) -> str:
    pattern = (r"\b(?:how many|number of|count|avg|average|mean|sum|min|minimum|lowest|"
               r"max|maximum|highest)\b")
    # Remove conjunctions only between competing aggregate names.
    text = re.sub(pattern + r"(?:[ ,/]+(?:and |or )?" + pattern + r")*", "", text, flags=re.I)
    return " ".join((value + " " + text).split())


def _correct_time(previous: Turn, reply: str) -> str:
    """Edit only a recognized date or clock span. Preserve other filters and the asset."""
    date, period = SLOTS["date"], SLOTS["period"]
    match = re.fullmatch(rf"({date})(?:\s+({period}))?", reply, re.I)
    if not match:
        return apply_edit(previous, previous.effective, "period", reply)
    text = previous.effective
    ambiguous = re.search(rf"{date}\s+(?:and|or|to)\s+{date}|\b(?:last week|last month|tomorrow)\b", text, re.I)
    if ambiguous:
        text = _replace_once(text, ambiguous[0], match[1])
    else:
        text = apply_edit(previous, text, "date", match[1])
    return apply_edit(previous, text, "period", match[2]) if match[2] else text


def resume(previous: Turn, reply: str) -> Resume:
    """Resolve one reply against host state. Never accept a caller-supplied plan or ID."""
    previous = Turn.model_validate(previous)
    pending = previous.clarification
    if not pending or not safe_question(reply) or not safe_question(previous.effective):
        raise ValueError("Invalid clarification")
    slot, value = simple_edit(reply)
    choice = next((c for c in pending.choices if c.label.casefold() == reply.casefold()), None)
    if pending.slot == "reference":
        if not choice:
            raise ValueError("Unknown reference")
        selected = normalize_question(choice.label)
        if not safe_question(selected):
            raise ValueError("Invalid reference")
        return Resume(selected)
    if slot == pending.slot and not choice:
        choice = next((c for c in pending.choices if c.label.casefold() == value.casefold()), None)
    if pending.slot == "aggregate":
        value = operation(reply) if slot == "aggregate" else ""
        choice = next((c for c in pending.choices if c.label == value), None)
    if pending.choices and not choice:
        raise ValueError("Unknown choice")
    if choice:
        slot, value = pending.slot, choice.label
    if pending.slot == "limit" and re.fullmatch(r"[0-9]{1,5}", reply):
        slot, value = "limit", "last " + reply
    if pending.slot == "time" and re.fullmatch(rf"{SLOTS['date']}\s+{SLOTS['period']}", reply, re.I):
        slot, value = "date", reply
    if not slot or slot == "repeat" or (
        pending.slot != slot and pending.slot != "detail"
        and not (pending.slot == "time" and slot in {"period", "date"})
    ):
        raise ValueError("Wrong clarification field")

    text = previous.effective.rstrip(" .?!")
    assets, signal = list(previous.assets), previous.signal
    if slot == "aggregate" and pending.slot == "aggregate":
        text = _aggregate(text, value)
    elif pending.slot == "time":
        text = _correct_time(previous, value)
    elif slot == "signal" and pending.stage == "plan" and (pair := _SIGNAL_PAIR.search(text)):
        text = _replace_once(text, pair[0], value)
    elif slot == "asset" and pending.stage == "ground":
        if pending.asset_index >= len(assets):
            raise ValueError("Unknown asset")
        text = _replace_once(text, assets[pending.asset_index], value)
        assets[pending.asset_index] = value
    elif slot == "signal" and pending.stage == "ground":
        if not signal:
            raise ValueError("Unknown signal")
        text = _replace_once(text, signal, value)
        signal = value
    elif slot == "signal" and not re.search(rf"\b{SIGNAL_PATTERN}\b", text, re.I):
        generic = re.search(r"\b(power|performance)\b", text, re.I)
        text = _replace_once(text, generic[0], value) if generic else text + " " + value
    else:
        text = apply_edit(previous, text, slot, value)
    text = normalize_question(text)
    if not safe_question(text):
        raise ValueError("Invalid edit")
    if pending.stage != "ground":
        return Resume(text)
    plan = Plan(intent=pending.intent, assets=assets, signal=signal, operation=operation(previous.effective))
    check_plan(plan, text)
    return Resume(text, plan, choice)
