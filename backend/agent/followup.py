"""Resolve chat references with local rules or a constrained model selection."""
from __future__ import annotations

from dataclasses import dataclass
import re

from backend.agent.prompts import RECALL
from backend.agent.security import restricted_text, unsafe_reference
from backend.llm.client import InferenceStopped, ModelSession
from backend.tools.memory_contract import Turn
from backend.util.followup import NEED, apply_edit, compare_pair, contextual_edit, simple_edit
from backend.util.question import ASSET_PATTERN, GREETING, SIGNAL_PATTERN, Clarify, is_direct_sql
from backend.util.recall import ORDINAL, TOP_K, Reference, matching_turns, normalize_assets, terms

_REFERENCE = re.compile(r"\b(?:again|agin|same|repeat|rerun|previous|earlier|first|second|third|original|"
                        r"that|those|these|them|it|instead|revisit|before|last query|i meant|what about|"
                        r"how about|both|as well|also|former|latter|back to|once more|prior)\b", re.I)


@dataclass(frozen=True)
class Resolved:
    question: str
    inherited: bool = False
    replay_sql: str | None = None


def search_text(question: str, *, confirmed_followup: bool = False) -> str | None:
    """Slot edits and plain repeats always refer to the latest question."""
    if is_direct_sql(question) or GREETING.fullmatch(question) or restricted_text(question):
        return None
    if simple_edit(question)[0]:
        return None
    if not confirmed_followup and not _REFERENCE.search(question) and re.search(
        rf"\b(?:{ASSET_PATTERN}|assets?|alarms?|events?|inventory|snapshot|status)\b", question, re.I
    ) and re.search(r"\b(?:show|list|what|give|get|display|find|count|compare|how many)\b", question, re.I):
        return None
    return question


def resolve_followup(question: str, previous: Turn | None) -> Resolved:
    slot, candidate = simple_edit(question)
    if not slot:
        if re.match(r"^(?:same|again|i meant|no,? i meant|what about (?:it|that)|run (?:it|that)|"
                    r"repeat|rerun|compare (?:both|them))\b", question, re.I):
            raise Clarify(NEED)
        return Resolved(question)
    if previous is None:
        raise Clarify(NEED)
    previous = Turn.model_validate(previous)
    if slot == "repeat":
        if not previous.sql:
            raise Clarify(previous.message)
        # Only a direct repeat can replay SQL, always through validation and the runtime gate.
        return Resolved(previous.sql if previous.direct else previous.effective, True, previous.sql)
    return Resolved(apply_edit(previous, previous.effective, slot, candidate), True)


async def resolve_context(question: str, turns: tuple[Turn, ...], models: ModelSession, *,
                          confirmed_followup: bool = False) -> Resolved:
    """Resolve explicit positions locally. A model can only choose a supplied reference."""
    if not search_text(question, confirmed_followup=confirmed_followup):
        return resolve_followup(question, turns[-1] if turns else None)
    validated = (Turn.model_validate(t) for t in turns[-TOP_K:])
    previous = tuple(t for t in validated if not t.direct and t.status != "greeting"
                     and not unsafe_reference(t))
    if re.fullmatch(r"compare (?:both|them|the two)(?: (?:assets|inverters))?[?.!]*", question, re.I):
        return Resolved(compare_pair(previous), True)
    # Standalone callers lack the graph's earlier follow-up decision.
    reference = confirmed_followup or bool(_REFERENCE.search(question))
    matches = matching_turns(question, previous)
    if ordinal := ORDINAL.search(question):
        number = {"second": 2, "third": 3}.get(ordinal[1].lower(), 1)
    elif (len(matches) == 1 and reference
          and re.search(ASSET_PATTERN, question, re.I)
          and re.search(rf"\b{SIGNAL_PATTERN}\b", question, re.I)):
        number, = matches
    elif previous and "recall" in models.clients:
        payload = {
            "previous": [{"turn": i, "question": normalize_assets(t.effective)} for i, t in enumerate(previous, 1)],
            "latest_turn": len(previous), "current": normalize_assets(question),
        }
        try:
            number = (await models.request("recall", RECALL, payload, Reference)).turn
        except (InferenceStopped, ValueError, RecursionError) as exc:
            if confirmed_followup:
                if isinstance(exc, InferenceStopped):
                    raise
                raise InferenceStopped("invalid_reference") from None
            if reference:
                raise Clarify(NEED) from None
            return Resolved(question)
        if confirmed_followup and number > len(previous):
            raise InferenceStopped("invalid_reference")
        if 1 <= number <= len(previous):
            selected = previous[number - 1]
            if not reference and not terms(question).intersection(terms(selected.effective)):
                return Resolved(question)
            if matches and number not in matches:
                raise Clarify(NEED)
    else:
        return resolve_followup(question, turns[-1] if turns else None)
    if number == 0:
        return Resolved(question)
    if not 1 <= number <= len(previous):
        raise Clarify(NEED)
    return Resolved(contextual_edit(question, previous[number - 1]), True)
