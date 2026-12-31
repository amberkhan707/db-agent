"""Bounded lexical ranking. Only the active chat's validated turns reach this helper."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import Field

from backend.settings import StrictModel
from backend.util.question import ASSET_PATTERN

if TYPE_CHECKING:
    from backend.tools.memory_contract import Turn

TOP_K = 3


class Reference(StrictModel):
    turn: int = Field(ge=-1, le=TOP_K)


ORDINAL = re.compile(r"\b(first|second|third|original|earliest) (one|question|request|query|analysis|asset|inverter)\b", re.I)
_ASSET = re.compile(rf"\b{ASSET_PATTERN}\b", re.I)
_STOP = frozenset("""
    a an the i my me you please can could would do did get give show tell find use for
    about what which of from to at in on and are is it that this those them earlier when
    again previous last first same second third question query analysis before repeat run
    data we asked had back go revisit with as instead now also one rerun agin
    recheck more once pull up these request another
""".split())


def _asset(match: re.Match) -> str:
    kind = "STATCOM" if match[0].casefold().startswith("statcom") else "INV"
    return kind + re.search(r"\d+", match[0])[0].lstrip("0").zfill(2)


def normalize_assets(text: str) -> str:
    """Use the same alias spelling in ranking and the model prompt, never in the saved question."""
    return _ASSET.sub(_asset, text)


def terms(text: str) -> set[str]:
    """Match identifiers as whole words, keeping INV01 distinct from INV10."""
    text = normalize_assets(text).casefold()
    text = re.sub(r"\b(alarms?|events?|assets?|readings?|measurements?|samples?)\b",
                  lambda m: m[0].removesuffix("s"), text)
    words = set(re.findall(r"[a-z]+\d*|\d{4}-\d\d-\d\d|\d+:\d+|\d+", text)) - _STOP
    # A whole signal phrase carries more information than the shared word "power".
    words.update(re.findall(r"\b(?:active|real|reactive) power\b", text))
    return words


def matching_turns(question: str, candidates: tuple[Turn, ...]) -> set[int]:
    """Constrain a past reference by explicit identifiers and measurement phrases."""
    if re.search(r"\b(?:instead|change|replace|switch|but for)\b", question, re.I):
        return set()
    anchors = {t for t in terms(question) if " " in t or re.fullmatch(r"(inv|statcom)\d+", t)
               or t in {"current", "voltage", "frequency", "running"}}
    if not anchors:
        return set()
    return {i for i, turn in enumerate(candidates, 1) if anchors <= terms(turn.effective)}


class TextRecall:
    """Keep at most three candidates while scanning from newest to oldest."""

    def __init__(self, question: str):
        ordinal = ORDINAL.search(question)
        self.descriptive = bool(question)
        self.by_asset = ordinal[2].lower() if ordinal and ordinal[2].lower() in {"asset", "inverter"} else None
        self.query = set() if ordinal else terms(question)
        self.first = bool(ordinal or re.search(r"\b(?:first|earliest|original)\b", question, re.I))
        self.count = 0
        self._best: list[tuple[int, int, Turn]] = []

    @property
    def complete(self) -> bool:
        """Only a latest-first lookup without keywords can finish before the oldest turn."""
        return not self.query and not self.first and len(self._best) == TOP_K

    def consider(self, revision: int, turn: Turn) -> None:
        if turn.status == "greeting" or (self.descriptive and turn.direct):
            return
        if self.by_asset:
            if len(turn.assets) != 1 or not _ASSET.fullmatch(turn.assets[0]):
                return
            asset = terms(turn.assets[0])
            if self.by_asset == "inverter" and not any(a.startswith("inv") for a in asset):
                return
            self._best = [hit for hit in self._best if terms(hit[2].assets[0]) != asset]
        self.count += 1
        tokens = terms(turn.question) | terms(turn.effective) if self.query and not turn.direct else set()
        matched = self.query & tokens
        score = sum(4 if " " in word or re.fullmatch(r"(inv|statcom)\d+", word) else 1 for word in matched)
        self._best.append((score, revision, turn))
        self._best.sort(key=lambda item: (item[0], -item[1] if self.first else item[1]), reverse=True)
        del self._best[TOP_K:]

    def turns(self) -> tuple[Turn, ...]:
        # Preserve chronology for references such as "the earlier of the two".
        matches = self._best
        if self.count > TOP_K and matches and matches[0][0]:
            matches = [hit for hit in matches if hit[0]]
        return tuple(t for _, _, t in sorted(matches, key=lambda item: item[1]))
