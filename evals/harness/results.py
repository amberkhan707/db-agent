"""Stage 6. Offline CSV boundaries and optional IFM + read-only fixture verification."""
from __future__ import annotations

import argparse
import asyncio
import csv
from decimal import Decimal
from io import StringIO
import json
from statistics import median
from time import perf_counter

from backend.agent import PageRequest, ResultUnavailable, local_agent
from backend.agent.results import ResultStore, export_table
from backend.settings import load_settings
from backend.tools.historian import TableResult
from evals.harness.planning import QUESTIONS, REFERENCE, matches


def _table(rows):
    return TableResult(columns=("asset", "value"), rows=tuple(rows), payload_bytes=0, truncated=False)


def boundaries():
    cfg = load_settings().agent
    limit = cfg.csv_max_bytes
    original = _table([("₹"*100 + str(i), i) for i in range(8000)])
    oversized = export_table(original, limit)
    remaining = limit-len(oversized.content)
    if remaining < 9:
        raise ValueError("Default fixture requires at least nine bytes of remaining space")
    exact = _table([*oversized.table.rows, ("x"*(remaining-9), 10)])
    fitted = export_table(exact, limit)
    short = export_table(exact, limit-1)
    clock = [0.0]
    store = ResultStore(cfg, clock=lambda: clock[0])
    _, view = store.publish(original, owner="first")
    denied = False
    try:
        store.download(view.result_id, owner="another")
    except ResultUnavailable:
        denied = True
    clock[0] += cfg.result_ttl_minutes*60
    expired = False
    try:
        store.page(view.result_id, owner="first")
    except ResultUnavailable:
        expired = True
    checks = {"exact_size": len(fitted.content) == limit and not fitted.table.truncated,
              "one_byte_less": short.content == oversized.content,
              "no_partial_record": oversized.table.truncated and oversized.content.endswith(b"\r\n"),
              "preview_cap": len(view.rows) == cfg.page_size,
              "owner_denied": denied, "ttl_denied": expired}
    return {"mode": "offline_fixture", "checks": checks, "pass": all(checks.values()),
            "max_bytes": limit, "retrieved_bytes": len(oversized.content),
            "retrieved_rows": len(oversized.table.rows), "input_rows": len(original.rows)}


# Independent expected English claims for the synthetic data. No model judges its own answer.
EXPECTED = {
    "Q02": ({"answer": "Found 3 alarm occurrences."}, {"answer"}),
    "Q04": ({"answer": "Retrieved 50 rows of readings.", "missing": "Missing cells in the returned table: 1.",
             "period": "Records span 2026-12-28 12:55:00 to 2026-12-28 17:00:00."}, {"answer", "missing"}),
    "Q06": ({"answer": "The comparison covers 72 timestamps.",
             "coverage": "Both readings were available at 71 of 72 timestamps.",
             "missing": "Missing cells in the returned table: 2.",
             "period": "Records span 2026-12-28 06:00:00 to 2026-12-28 11:55:00."},
            {"answer", "coverage", "missing"}),
}
LARGE = "SELECT record_timestamp, measurement_value, quality FROM lntds_analog_data ORDER BY record_timestamp DESC"


def _verified(key, summary):
    if not summary:
        return False
    if key == "large":
        return summary.reason == "context_limit" and summary.text == "The data is too large to summarize."
    expected, required = EXPECTED[key]
    return (required <= set(summary.facts) <= expected.keys()
            and summary.text == " ".join(expected[k] for k in summary.facts))


async def live():
    agent = await local_agent(fixture=True)
    owner = agent.results.new_owner()
    cases, calls = [], []
    for key in [*EXPECTED, "large"]:
        start = perf_counter()
        answer = await agent.ask(LARGE if key == "large" else QUESTIONS[key], now=REFERENCE, owner=owner)
        elapsed = round((perf_counter()-start)*1000, 3)
        for c in answer.calls:
            m = c.metrics
            calls.append({"case": key, "purpose": c.purpose, "outcome": c.outcome,
                          "input_tokens": m.input_tokens if m else None,
                          "output_tokens": m.output_tokens if m else None,
                          "projected_usd": str(m.projected_usd) if m and m.projected_usd is not None else None})
        row = {"id": key, "elapsed_ms": elapsed, "status": answer.status, "reason": answer.reason, "pass": False}
        cases.append(row)
        if not answer.preview or not answer.table or not answer.summary:
            continue
        page = answer.preview
        body = agent.results.download(page.result_id, owner=owner)
        decoded = list(csv.reader(StringIO(body.decode("utf-8"), newline="")))
        remaining = []
        for i in range(2, page.total_pages+1):
            remaining.extend(agent.results.page(page.result_id, owner=owner, options=PageRequest(page=i)).rows)
        # These fixtures have no formula-like strings. Check every CSV cell and page against the same data.
        csv_matches = (decoded[0] == list(answer.table.columns)
                       and decoded[1:] == [["" if v is None else str(v) for v in r] for r in answer.table.rows])
        checks = {
            "answer": (len(answer.table.rows) == 2958 if key == "large" else matches(key, answer)),
            "consistent_pages": page.rows + tuple(remaining) == answer.table.rows and len(page.rows) <= 10,
            "csv_round_trip": csv_matches, "size": len(body) == page.csv_bytes <= 2_000_000,
            "supported_claims": _verified(key, answer.summary),
            "model_policy": (not answer.calls if key == "large" else answer.summary.source == "model_selected"),
            "private_fields_hidden": not {"sql", "owner", "tools", "grounding", "calls"} & answer.public().keys(),
        }
        row.update(checks=checks, returned_rows=page.returned_rows, preview_rows=len(page.rows),
                   csv_bytes=page.csv_bytes, summary_source=answer.summary.source,
                   summary_reason=answer.summary.reason, pass_checks=sum(checks.values()))
        row["pass"] = all(checks.values())
    agent.results.clear_owner(owner)
    usage = all(c["projected_usd"] is not None for c in calls)
    summary_calls = [c for c in calls if c["purpose"] == "summarizer"]
    return {"mode": "live_provider_synthetic_historian", "reference_ist": REFERENCE.isoformat(),
            "model": agent.clients["summarizer"].model_name, "cases": cases, "calls": calls,
            "model_attempts": len(calls), "summary_attempts": len(summary_calls),
            "input_tokens": sum(c["input_tokens"] for c in calls) if usage else None,
            "output_tokens": sum(c["output_tokens"] for c in calls) if usage else None,
            "projected_usd": str(sum(Decimal(c["projected_usd"]) for c in calls)) if usage else None,
            "median_nl_ms": median(r["elapsed_ms"] for r in cases if r["id"] != "large"),
            "pass": all(c["pass"] for c in cases)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Read local fixture and call the configured IFM model")
    args = parser.parse_args()
    report = {"boundaries": boundaries(), "live": asyncio.run(live()) if args.live else None}
    report["pass"] = report["boundaries"]["pass"] and (not args.live or report["live"]["pass"])
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(not report["pass"]))
