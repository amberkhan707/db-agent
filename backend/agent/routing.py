"""Classify the raw message without access to session history or tools."""
from __future__ import annotations

import re
from typing import Literal

from backend.agent.prompts import ROUTER
from backend.agent.security import restricted_text
from backend.database.catalog import Knowledge
from backend.llm.client import InferenceStopped, ModelSession
from backend.settings import StrictModel
from backend.util.followup import simple_edit
from backend.util.question import ASSET_PATTERN, GREETING, SIGNAL_PATTERN, is_direct_sql, without_greeting
from backend.util.recall import normalize_assets

Route = Literal["database", "followup", "greeting", "unrelated"]


class RouteDecision(StrictModel):
    route: Route


WELCOME = ("Hello! I can help you check plant assets, readings, alarms and events. "
           "What would you like to see?")
OUT_OF_SCOPE = ("Sorry, I can only help with data from the plant historian. "
                "You can ask me about assets, readings, alarms or events, for example, "
                "“What was the status of INV01 yesterday?”")
RESTRICTED_REPLY = "I can only help with approved historian data."


def _fallback(text: str, knowledge: Knowledge) -> Route:
    """Use reviewed domain phrases and explicit references when no classifier is available."""
    if re.fullmatch(r"(?:hi there|hello there|namaste|bye|help|what can you do)[ !?.]*", text, re.I):
        return "greeting"
    if re.search(r"\b(?:previous|earlier|repeat|rerun|revisit|again|agin|same|i meant|instead|"
                 r"compare (?:both|them|the two)|first one|second one|third one|go back to)\b", text, re.I):
        return "followup"
    if re.search(rf"\b(?:{ASSET_PATTERN}|assets?|inverters?|readings?|measurements?|events?|alarms?|"
                 r"signals?|devices?|inventory|historian|scada|voltage|frequency)\b", text, re.I):
        return "database"
    words = set(re.findall(r"\w+", text.casefold()))
    if words.intersection(knowledge.catalog.tables) or any(
        "_" in column and column in words for table in knowledge.catalog.tables.values() for column in table.columns
    ):
        return "database"
    if any(re.search(rf"\b{re.escape(phrase)}\b", text, re.I)
           for route in knowledge.dictionary.retrieval_routes.values() for phrase in route.phrases):
        return "database"
    return "unrelated"


def _explicit_comparison(text: str) -> bool:
    """A comparison naming both assets and a signal can run in a new chat."""
    if not re.search(r"\b(?:compare|versus|vs)\b", text, re.I):
        return False
    if re.search(r"\b(?:same|previous|earlier|again|before|instead|those|that)\b", text, re.I):
        return False
    assets = re.findall(rf"\b{ASSET_PATTERN}\b", normalize_assets(text), re.I)
    return len(set(assets)) == 2 and bool(re.search(rf"\b{SIGNAL_PATTERN}\b", text, re.I))


async def classify(raw: str, models: ModelSession, knowledge: Knowledge) -> Route | Literal["restricted"]:
    text = without_greeting(raw)
    if is_direct_sql(text):
        return "database"  # SQL stays private and still requires validation.
    if restricted_text(raw):
        return "restricted"
    if GREETING.fullmatch(raw):
        return "greeting"
    if simple_edit(text)[0]:
        return "followup"
    if "route" in models.clients:
        try:
            decision = await models.request("route", ROUTER, {"question": raw}, RouteDecision)
            if decision.route == "followup" and _explicit_comparison(text):
                return "database"
            if decision.route == "greeting" and text != raw and _fallback(text, knowledge) == "database":
                return "database"
            return decision.route
        except (InferenceStopped, ValueError, RecursionError):
            # No cross-provider retries. The attempt stays in the shared model budget.
            pass
    return _fallback(text, knowledge)
