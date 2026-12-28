"""Offline, ranked context from the reviewed projection. No runtime database discovery."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import Field

from backend.database.catalog import Column, Knowledge, Link
from backend.settings import Identifier, Settings, StrictModel, Text


class SearchInput(StrictModel):
    question: Text = Field(max_length=2048)
    top_k: int | None = Field(default=None, ge=1, le=8)


class TableHit(StrictModel):
    table: Identifier
    role: str
    columns: dict[Identifier, Column]
    primary_key: tuple[Identifier, ...]
    matched_by: tuple[str, ...]


class TermHint(StrictModel):
    name: Identifier
    status: Literal["schema_only", "lookup_required", "unresolved"]
    rule: str


class SchemaResult(StrictModel):
    status: Literal["matched", "no_match"]
    schema_name: Identifier
    tables: tuple[TableHit, ...]
    foreign_keys: tuple[Link, ...]
    candidate_links: tuple[Link, ...]
    terms: tuple[TermHint, ...]
    truncated: bool


# Token boundaries keep 'active' out of 'reactive'. Normalize only known vocabulary.
_WORDS = {w + "s": w for w in (
    "asset", "device", "inverter", "type", "unit", "measurement", "signal", "tag",
    "alarm", "notification", "occurrence", "event", "definition", "reading", "trigger",
)}
_WORDS.update(inv="inverter", invertor="inverter", invertors="inverter")


def _words(text: str) -> str:
    return " " + " ".join(_WORDS.get(w, w) for w in re.findall("[a-z]+|[0-9]+", text.casefold())) + " "


def _search_schema(args: dict, knowledge: Knowledge, settings: Settings) -> SchemaResult:
    request = SearchInput.model_validate(args)
    k = settings.tools.search_schema.top_k
    if request.top_k is not None:
        if request.top_k > k:
            raise ValueError("top_k exceeds policy")
        k = request.top_k
    schema, dictionary = knowledge.catalog, knowledge.dictionary
    question = _words(request.question)
    routes = dictionary.retrieval_routes
    active = {key for key, r in routes.items() if any(_words(p) in question for p in r.phrases)}
    terms = {name for name, term in dictionary.terms.items()
             if any(_words(alias) in question for alias in term.aliases)}

    # Specific phrases take precedence over their component words.
    if "transition" in active:
        active -= {"status", "discrete"}
    if "notification_history" in active:
        active.discard("notification")
    if "unit" in active:
        active.discard("measurement")
    if active & {"notification", "notification_history", "alarm_config"} and not (
            " triggered " in question or " occurrence " in question):
        active.discard("trigger")
    if " alarm event " in question and " general event " not in question:
        active.discard("event")
        terms.discard("event")
    if "plant" in active and "asset" not in active:
        active -= {"setpoint", "analog"}
    if "setpoint" in active:
        active.discard("analog")
    if "setpoint" in active and "asset" not in active:
        active.add("plant")
    if "quality" in active and active & {"analog", "discrete", "snapshot"}:
        active.discard("quality")
    if "snapshot" in active and (" status code " in question or re.search(r" latest [0-9]+ ", question)):
        active.discard("snapshot")

    scores: dict[str, int] = {}
    reasons: dict[str, list[str]] = {}

    def vote(table: str, score: int, why: str):
        scores[table] = scores.get(table, 0) + score
        reasons.setdefault(table, []).append(why)

    identifiers = set(re.findall(r"\b[a-z][a-z0-9_]*_[a-z0-9_]+\b", request.question.casefold()))
    for table, info in schema.tables.items():
        if _words(table) in question:
            vote(table, 100, "table_name")
        for field in sorted(identifiers.intersection(info.columns)):
            vote(table, 8, "column:" + field)
    for name in sorted(active):
        route = routes[name]
        terms.update(route.terms)
        weight = 1 if name == "asset" else 12
        for i, table in enumerate(route.tables):
            vote(table, weight - i, name)
    if not scores:
        for name in sorted(terms):
            for ref in dictionary.terms[name].fields:
                vote(ref.split(".")[0], 1, name)

    ranked = sorted(scores, key=lambda t: (-scores[t], t))
    selected = ranked[:k]

    def relevant(links: list[Link]) -> tuple[Link, ...]:
        return tuple(link for link in links if link.source.split(".")[0] in selected
                     and link.target.split(".")[0] in selected)

    return SchemaResult(
        status="matched" if selected else "no_match", schema_name=schema.schema_name,
        tables=tuple(TableHit(table=t, role=dictionary.table_roles[t], columns=schema.tables[t].columns,
                              primary_key=tuple(schema.tables[t].primary_key), matched_by=tuple(reasons[t]))
                     for t in selected),
        foreign_keys=relevant(schema.foreign_keys), candidate_links=relevant(dictionary.candidate_links),
        terms=tuple(TermHint(name=name, status=dictionary.terms[name].status, rule=dictionary.terms[name].rule)
                    for name in sorted(terms)),
        truncated=len(ranked) > k,
    )
