"""Stage 5 live evaluation. Ten synthetic reference tasks, separate from the Stage 9 acceptance set."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from decimal import Decimal
import json
from statistics import median
import sys
from time import perf_counter
from zoneinfo import ZoneInfo

from backend.agent import Answer, local_agent
from backend.settings import ROOT, read_json

REFERENCE = datetime(2026, 12, 28, 17, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
QUESTIONS = {r["id"]: r["question"] for r in read_json(ROOT / "evals/dataset/retrieval.json")["schema_cases"][:8]}
QUESTIONS["Q05"] = QUESTIONS["Q05"].rstrip("?") + " on 2026-12-27?"
QUESTIONS.update(Q09="What was the average reactive power of INV01 from 22:00 to 23:00 yesterday?",
                 Q10="How many general events occurred yesterday?")
TARGETS = {
    "Q01": "INV01 SYN_ON at 06:00", "Q02": "3 alarm occurrences",
    "Q03": "exactly 3 fixture assets", "Q04": "50 distinct INV02 times, 3 signals, one missing value",
    "Q05": "12 INV01 kVAr samples at five-minute intervals", "Q06": "72 timestamps and 71 paired readings",
    "Q07": "2 OFF to ON transitions", "Q08": "33 exact timestamps, target below measured",
    "Q09": "mean of 12 known kVAr readings", "Q10": "8 general events",
}


def matches(key, answer: Answer):
    t = answer.table
    if answer.status != "ok" or t is None or t.truncated or not answer.grounding:
        return False
    r = t.rows
    if key == "Q01":
        return r == (("2026-12-28T06:00:00", "SYN_INV01", "SYN_ON"),)
    if key in ("Q02", "Q07", "Q10"):
        return r == (({"Q02": 3, "Q07": 2, "Q10": 8}[key],),)
    if key == "Q03":
        return len(r) == 3 and {v[0] for v in r} == {"SYN_INV01", "SYN_INV02", "SYN_STATCOM01"}
    if key == "Q04":
        return (len(r) == len({row[0] for row in r}) == 50 and len(t.columns) == 7
                and r[0][0] == "2026-12-28T17:00:00" and r[-1][0] == "2026-12-28T12:55:00"
                and sum(v.count(None) for v in r) == 1 and answer.grounding.assets[0].asset_id == "SYN_INV02")
    values = [round(-3+i/12, 2) for i in range(12)]
    if key == "Q05":
        return len(r) == 12 and all(row[:4] == (f"2026-12-27T22:{i*5:02d}:00", "SYN_INV01", -919999, values[i])
                                    for i, row in enumerate(reversed(r)))
    if key == "Q06":
        return (len(r) == 72 and t.columns[1::2] == ("SYN_INV01", "SYN_INV02")
                and sum(None not in v for v in r) == 71 and [v[0] for v in r if v[3] is None] == ["2026-12-28T09:00:00"])
    if key == "Q08":
        expected = {f"2026-12-28T{h:02d}:{m:02d}:00" for h in range(6, 18) for m in (0, 5, 10)
                    if (h, m) > (6, 0) and (h, m) <= (17, 0)}
        return len(r) == 33 and {v[0] for v in r} == expected and all(v[1] < v[3] for v in r)
    if key == "Q09":
        return len(r) == 1 and abs(r[0][0] - sum(values)/12) < 1e-8
    return False


def measure(key, answer, duration):
    calls = []
    for call in answer.calls:
        metric = call.metrics
        calls.append({"purpose": call.purpose, "outcome": call.outcome, "elapsed_ms": call.elapsed_ms,
                      "input_tokens": metric.input_tokens if metric else None,
                      "output_tokens": metric.output_tokens if metric else None,
                      "projected_usd": str(metric.projected_usd) if metric and metric.projected_usd is not None else None})
    executed = any(t.tool == "execute_sql" and t.outcome == "ok" for t in answer.tools)
    try:
        correct = matches(key, answer)
    except (IndexError, ValueError, TypeError):
        correct = False
    return {"id": key, "target": TARGETS[key], "status": answer.status, "reason": answer.reason,
            "steps": answer.steps, "replans": answer.replans, "repairs": answer.repairs,
            "validated": "execute" in answer.steps, "executed": executed and answer.table is not None,
            "correct": correct, "calls": calls, "elapsed_ms": round(duration, 3)}


def summarize(results):
    calls = [m for r in results for m in r["calls"]]
    total = len(results)
    validated = sum(r["validated"] for r in results)
    return {"questions": total, "valid_first_draft": sum(r["validated"] and not r["repairs"] for r in results),
            "valid_after_repair": validated, "sql_validity": validated / total,
            "executed": sum(r["executed"] for r in results), "correct": sum(r["correct"] for r in results),
            "model_attempts": len(calls), "provider_replies": sum(m["input_tokens"] is not None for m in calls),
            "input_tokens": sum(m["input_tokens"] for m in calls) if all(m["input_tokens"] is not None for m in calls) else None,
            "output_tokens": sum(m["output_tokens"] for m in calls) if all(m["output_tokens"] is not None for m in calls) else None,
            "projected_usd": str(sum(Decimal(m["projected_usd"]) for m in calls)) if all(m["projected_usd"] is not None for m in calls) else None,
            "median_ms": round(median(r["elapsed_ms"] for r in results), 3),
            "pass": validated / total >= .95 and all(r["correct"] for r in results)}


async def evaluate(keys):
    agent = await local_agent(fixture=True, summarize=False)
    results = []
    for key in keys:
        start = perf_counter()
        answer = await agent.ask(QUESTIONS[key], now=REFERENCE)
        row = measure(key, answer, (perf_counter()-start)*1000)
        results.append(row)
        print(key, answer.status, answer.reason, row["correct"], len(row["calls"]), file=sys.stderr, flush=True)
        if answer.reason in {"provider_error", "model_timeout"}:
            break
    report = {"mode": "live_provider_local_synthetic", "reference_ist": REFERENCE.isoformat(),
              "models": {k:v.model_name for k,v in agent.clients.items()},
              "requested": keys, "cases": results, "summary": summarize(results)}
    if len(results) != len(keys):
        report["summary"]["pass"] = False
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true", help="Call IFM and read local synthetic ScadaDB")
    parser.add_argument("--cases", nargs="+", choices=list(QUESTIONS), default=list(QUESTIONS))
    args = parser.parse_args()
    if len(args.cases) != len(set(args.cases)):
        parser.error("Duplicate case")
    report = asyncio.run(evaluate(args.cases))
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(not report["summary"]["pass"]))
