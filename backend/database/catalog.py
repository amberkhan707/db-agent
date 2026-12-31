"""Reviewed metadata only. References are identifiers, never executable SQL."""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from backend.settings import ROOT, Historian, Identifier, StrictModel, Text, read_json

Reference = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}$")]
Version = Annotated[int, Field(ge=1, le=1)]


class Column(StrictModel):
    type: Annotated[str, Field(pattern=(
        r"^(integer|bigint|double precision|boolean|character( varying)?\([0-9]+\)"
        r"|timestamp(\([0-6]\))? without time zone)$"
    ))]
    nullable: bool


class Table(StrictModel):
    columns: dict[Identifier, Column] = Field(min_length=1)
    primary_key: list[Identifier] = Field(min_length=1)

    @model_validator(mode="after")
    def check_key(self) -> Self:
        if (len(set(self.primary_key)) != len(self.primary_key)
                or any(k not in self.columns or self.columns[k].nullable for k in self.primary_key)):
            raise ValueError("invalid primary key")
        return self


class Link(StrictModel):
    source: Reference
    target: Reference


class Schema(StrictModel):
    version: Version
    schema_name: Identifier
    tables: dict[Identifier, Table] = Field(min_length=1)
    foreign_keys: list[Link]

    def fields(self) -> dict[str, Column]:
        return {f"{name}.{field}": col for name, table in self.tables.items()
                for field, col in table.columns.items()}


class Term(StrictModel):
    aliases: list[Text] = Field(min_length=1)
    fields: list[Reference] = Field(min_length=1)
    status: Literal["schema_only", "lookup_required", "unresolved"]
    rule: Text


class Rules(StrictModel):
    timezone: Text
    missing_date: Literal["today_with_disclosure"]
    last_n: Literal["distinct_timestamps_pivot_by_measurement"]
    default_aggregation: Literal["raw"]
    values: Literal["already_scaled"]
    nulls: Literal["preserve"]
    duplicate_conflicts: Literal["flag"]
    comparison: Literal["exact_timestamp_keep_gaps"]
    interval: Literal["start_inclusive_end_exclusive"]
    daypart_start_hours: dict[Literal["morning", "afternoon", "evening", "night"],
                              Annotated[int, Field(ge=0, le=23)]]
    periodic_stale_intervals: int = Field(gt=0)
    verified_periodic_ids: list[int] = Field(default_factory=list)
    verified_timeout_seconds_ids: list[int] = Field(default_factory=list)
    freshness: Text

    @model_validator(mode="after")
    def ordered_hours(self) -> Self:
        names = ("morning", "afternoon", "evening", "night")
        hours = self.daypart_start_hours
        if set(hours) != set(names) or [hours[n] for n in names] != sorted(set(hours.values())):
            raise ValueError("missing, duplicate or unordered daypart boundaries")
        return self


class RetrievalRoute(StrictModel):
    phrases: list[Text] = Field(min_length=1)
    tables: list[Identifier] = Field(min_length=1)
    terms: list[Identifier]


class Dictionary(StrictModel):
    version: Version
    table_roles: dict[Identifier, Text]
    candidate_links: list[Link]
    terms: dict[Identifier, Term] = Field(min_length=1)
    retrieval_routes: dict[Identifier, RetrievalRoute] = Field(min_length=1)
    rules: Rules


class Knowledge(StrictModel):
    catalog: Schema
    dictionary: Dictionary

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        columns = self.catalog.fields()
        if self.catalog.tables.keys() != self.dictionary.table_roles.keys():
            raise ValueError("every approved table needs exactly one role")
        for route in self.dictionary.retrieval_routes.values():
            if (not set(route.tables) <= self.catalog.tables.keys()
                    or not set(route.terms) <= self.dictionary.terms.keys()
                    or len(set(route.tables)) != len(route.tables)):
                raise ValueError("invalid retrieval route")
        edges = set()
        for edge in self.catalog.foreign_keys + self.dictionary.candidate_links:
            pair = edge.source, edge.target
            if pair in edges or edge.source == edge.target or not set(pair) <= columns.keys():
                raise ValueError("duplicate or invalid relationship")
            # Different varchar lengths still support exact comparison. Never trim or cast IDs.
            left, right = columns[edge.source].type, columns[edge.target].type
            if left != right and not all(t.startswith("character varying(") for t in (left, right)):
                raise ValueError("incompatible relationship types")
            target_table, target_key = edge.target.split(".")
            if self.catalog.tables[target_table].primary_key != [target_key]:
                raise ValueError("relationship must target a complete primary key")
            edges.add(pair)
        aliases = set()
        for term in self.dictionary.terms.values():
            if not set(term.fields) <= columns.keys() or len(set(term.fields)) != len(term.fields):
                raise ValueError("term has invalid or duplicate fields")
            for alias in term.aliases:
                label = " ".join(alias.casefold().split())
                if label in aliases:
                    raise ValueError("ambiguous business alias")
                aliases.add(label)
        return self

    def checked(self, config: Historian) -> Self:
        """Revalidate both inputs, even if built with model_copy or model_construct."""
        config = Historian.model_validate(config)
        knowledge = type(self).model_validate(self)
        expected = {name: set(cols) for name, cols in config.allowed_columns.items()}
        actual = {name: set(t.columns) for name, t in knowledge.catalog.tables.items()}
        if expected != actual or config.schema_name != knowledge.catalog.schema_name:
            raise ValueError("catalog must match the configured column allowlist")
        if config.timezone != knowledge.dictionary.rules.timezone:
            raise ValueError("inconsistent historian timezone")
        return knowledge


def load_knowledge(config: Historian, directory: Path = ROOT / "knowledge") -> Knowledge:
    return Knowledge(catalog=read_json(directory / "schema.json"),
                     dictionary=read_json(directory / "business_dictionary.json")).checked(config)
