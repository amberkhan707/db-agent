"""Stage 4. Score table selection offline and optionally ground mentions in the local fixture."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from functools import partial
import json
import math
import re
from statistics import mean, median
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from backend.database.catalog import load_knowledge
from backend.database.connection import inspect_historian
from backend.database.inspection import check_inventory, read_inventory
from backend.settings import ROOT, Identifier, StrictModel, Text, load_secrets, load_settings, read_json
from backend.tools import Asset, Measurement, Resolution, SchemaResult, ToolCall, ToolSession


class Question(StrictModel):
    id: Text
    question: Text
    required: list[Identifier] = Field(min_length=1)


class AssetCase(StrictModel):
    query: Text
    status: Literal["resolved", "ambiguous", "not_found"]
    expected_id: Text | None


class MeasurementCase(StrictModel):
    asset_id: Text
    query: Text
    status: Literal["resolved", "ambiguous", "not_found", "clarification_required"]
    expected_id: int | None
    unit: Text | None
    signal: Literal["Analog", "Discrete"] | None


class Dataset(StrictModel):
    schema_cases: list[Question] = Field(min_length=1)
    no_match: list[Text] = Field(min_length=1)
    assets: list[AssetCase] = Field(min_length=1)
    measurements: list[MeasurementCase] = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        for keys in ([q.id for q in self.schema_cases], [q.question for q in self.schema_cases] + self.no_match,
                     [a.query for a in self.assets], [(m.asset_id, m.query) for m in self.measurements]):
            if len(keys) != len(set(keys)):
                raise ValueError("Duplicate evaluation case")
        for case in [*self.assets, *self.measurements]:
            expected = case.status == "resolved"
            if expected != (case.expected_id is not None):
                raise ValueError("Expected ID does not match status")
            if isinstance(case, MeasurementCase) and any((v is not None) != expected for v in (case.unit, case.signal)):
                raise ValueError("Invalid measurement expectations")
        return self


def _tokens(text):
    return set(re.findall("[a-z]+", text.casefold())) - {"lntds", "of", "to", "at", "is", "the", "a"}


def _latencies(cases):
    times = sorted(row["elapsed_ms"] for row in cases)
    return {"median_ms": round(median(times), 3), "p95_ms": times[math.ceil(len(times)*.95)-1]}


def _score(cases, key, catalog):
    counts = [len(set(c[key]) & set(c["required"])) for c in cases]
    expected = [len(c["required"]) for c in cases]
    returned = sum(len(c[key]) for c in cases)
    return {
        "required_hits": sum(counts), "required_total": sum(expected),
        "micro_recall": round(sum(counts)/sum(expected), 5),
        "macro_recall": round(mean(a/b for a, b in zip(counts, expected)), 5),
        "micro_precision": round(sum(counts)/returned, 5) if returned else 0,
        "complete": sum(a == b for a, b in zip(counts, expected)),
        "questions": len(cases),
        "mean_columns": round(mean(sum(len(catalog.tables[t].columns) for t in c[key]) for c in cases), 2),
    }


async def score_schema(settings, catalog, dataset):
    k = settings.tools.search_schema.top_k
    vocabulary = {t: _tokens(" ".join((t, *meta.columns))) for t, meta in catalog.tables.items()}

    def forbidden():
        raise AssertionError("Offline catalog lookup opened a database")

    async def search(question):
        tools = ToolSession(settings, forbidden, permissions=frozenset({"catalog_read"}))
        result = await tools.dispatch(ToolCall(name="search_schema", arguments={"question": question}))
        assert isinstance(result, SchemaResult)
        return result, tools.evidence[-1].elapsed_ms

    cases = []
    for q in dataset.schema_cases:
        if len(set(q.required)) != len(q.required) or not set(q.required) <= catalog.tables.keys():
            raise ValueError("Gold tables must be distinct approved names")
        words = _tokens(q.question)
        scores = {name: len(words & fields) for name, fields in vocabulary.items()}
        baseline = sorted((t for t in scores if scores[t]), key=lambda t: (-scores[t], t))[:k]
        result, elapsed = await search(q.question)
        actual = [hit.table for hit in result.tables]
        cases.append({"id": q.id, "required": q.required, "selected": actual, "keywords": baseline,
                      "missing": sorted(set(q.required)-set(actual)), "elapsed_ms": elapsed})
    abstained = 0
    for question in dataset.no_match:
        result, _ = await search(question)
        abstained += int(result.status == "no_match" and not result.tables)
    # Deterministic ranking. Prefixes measure the smaller context budgets on the same questions.
    curve = {str(n): _score([{**row, "prefix": row["selected"][:n]} for row in cases], "prefix", catalog)
             for n in range(1, k + 1)}
    chosen = curve[str(k)]
    return {"top_k": k, "keyword_baseline": _score(cases, "keywords", catalog),
            "reviewed_routes": chosen, "by_k": curve, **_latencies(cases), "no_match_pass": abstained,
            "no_match_total": len(dataset.no_match), "cases": cases,
            "pass": min(chosen["micro_recall"], chosen["macro_recall"]) >= .95 and abstained == len(dataset.no_match)}


def _correct(case, result: Resolution):
    if result.status != case.status or result.truncated:
        return False
    chosen = result.selected
    if case.status != "resolved":
        return chosen is None and (case.status != "ambiguous" or len(result.candidates) >= 2)
    if isinstance(case, AssetCase):
        return isinstance(chosen, Asset) and chosen.asset_id == case.expected_id
    if not isinstance(chosen, Measurement) or chosen.asset_id != case.asset_id:
        return False
    if case.signal == "Discrete" and [(s.value, s.label) for s in chosen.states] != [(0, "OFF"), (1, "ON")]:
        return False
    return (chosen.measurement_id, chosen.uom, chosen.measurement_type) == (case.expected_id, case.unit, case.signal)


async def score_entities(settings, source, cases):
    rows = []
    for n, case in enumerate(cases, start=1):
        tools = ToolSession(settings, source, permissions=frozenset({"historian_read"}))
        args = {"query": case.query}
        name = "resolve_asset"
        if isinstance(case, MeasurementCase):
            name = "resolve_measurement"
            args["asset_id"] = case.asset_id
        result = await tools.dispatch(ToolCall(name=name, arguments=args))
        assert isinstance(result, Resolution)
        rows.append({"case": n, "expected": case.status, "actual": result.status, "reason": result.reason,
                     "pass": _correct(case, result), "elapsed_ms": tools.evidence[-1].elapsed_ms})
    passed = sum(r["pass"] for r in rows)
    unsafe = sum(not r["pass"] and r["actual"] == "resolved" for r in rows)
    return {"passed": passed, "total": len(rows), "accuracy": round(passed/len(rows), 5),
            "incorrect_resolutions": unsafe, **_latencies(rows), "cases": rows,
            "pass": passed/len(rows) >= .95 and not unsafe}


async def check_chain(settings, source):
    """One tool session, with explicit mentions. No plan generation or natural-language extraction."""
    tools = ToolSession(settings, source, permissions=frozenset({"catalog_read", "historian_read"}))
    context = await tools.dispatch(ToolCall(name="search_schema", arguments={
        "question": "Show reactive power for invertor1"}))
    asset = await tools.dispatch(ToolCall(name="resolve_asset", arguments={"query": "invertor1"}))
    signal = None
    if isinstance(asset.selected, Asset):
        signal = await tools.dispatch(ToolCall(name="resolve_measurement", arguments={
            "asset_id": asset.selected.asset_id, "query": "reactive power"}))
    checks = {
        "context": {"lntds_assets", "lntds_analog_data", "lntds_asset_types_measurements"}
                   <= {hit.table for hit in context.tables},
        "asset": isinstance(asset.selected, Asset) and asset.selected.asset_id == "SYN_INV01",
        "signal": signal is not None and isinstance(signal.selected, Measurement)
                  and signal.selected.asset_type_seq == asset.selected.asset_type_seq
                  and signal.selected.asset_id == asset.selected.asset_id
                  and signal.selected.measurement_id == -919999 and signal.selected.uom == "kVAr",
    }
    return {"pass": all(checks.values()), "checks": checks, "attempts": len(tools.evidence)}


async def evaluate(live=False):
    started = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
    settings = load_settings()
    source = settings.databases.historian
    knowledge = load_knowledge(source)
    dataset = Dataset.model_validate(read_json(ROOT / "evals/dataset/retrieval.json"))
    schema = await score_schema(settings, knowledge.catalog, dataset)
    report = {"started_ist": started,
              "real_llm_calls": 0, "offline_schema": schema, "live_synthetic": None, "pass": schema["pass"]}
    if live:
        reader = partial(inspect_historian, source, load_secrets())
        async with reader() as conn:
            check_inventory(await read_inventory(conn, source.schema_name), knowledge, source)
        assets = await score_entities(settings, reader, dataset.assets)
        measurements = await score_entities(settings, reader, dataset.measurements)
        chain = await check_chain(settings, reader)
        report["live_synthetic"] = {"assets": assets, "measurements": measurements, "chain": chain}
        report["pass"] = schema["pass"] and assets["pass"] and measurements["pass"] and chain["pass"]
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Check IDs and units against the synthetic ScadaDB fixture")
    report = asyncio.run(evaluate(parser.parse_args().live))
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(not report["pass"]))
