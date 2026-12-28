"""Stage 9. Freeze targets before IFM, score through FastAPI, never persist returned rows."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import csv
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path
import re
from statistics import median
import sys
from typing import Self

from httpx import ASGITransport, AsyncClient
from pydantic import Field, model_validator

from backend.agent import Answer, local_agent
from backend.api import BROWSER, COOKIE, create_app
from backend.settings import ROOT, StrictModel, read_json
from backend.tools.historian import Cell
from evals.harness import api, memory, results, tool_safety
from evals.harness.planning import REFERENCE

DATA = ROOT / "evals/dataset/acceptance.json"
TARGET = 23
TOTAL = 25
CONTROLS = 48
CHECKS = {"preview", "rows", "csv", "size_limit", "status", "plan", "validated", "executed",
          "sources", "summary", "assumptions", "history", "public_fields", "budgets"}


class Case(StrictModel):
    id: str = Field(pattern=r"^A[0-9]{2}$")
    question: str = Field(min_length=1, max_length=2048)
    followup: bool
    intent: str
    operation: str
    table: str = Field(pattern=r"^lntds_[a-z_]+$")
    assets: list[str]
    signals: list[int]
    window: list[str]
    last_n: int | None = Field(gt=0)
    implicit_today: bool
    columns: list[str] = Field(min_length=1)
    rows: list[list[Cell]]
    answer: str = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if len(set(self.columns)) != len(self.columns) or any(len(r) != len(self.columns) for r in self.rows):
            raise ValueError("Invalid expected table")
        if self.window and (len(self.window) != 2 or datetime.fromisoformat(self.window[0]) >= datetime.fromisoformat(self.window[1])):
            raise ValueError("Invalid time interval")
        return self


class Dataset(StrictModel):
    reference_ist: str
    cases: list[Case]

    @model_validator(mode="after")
    def fixed_set(self) -> Self:
        if (self.reference_ist != REFERENCE.isoformat()
                or [c.id for c in self.cases] != [f"A{i:02}" for i in range(1, TOTAL+1)]
                or len({c.question.strip().casefold() for c in self.cases}) != TOTAL
                or [i for i, c in enumerate(self.cases, 1) if c.followup] != [23, 24, 25]):
            raise ValueError("Expected 25 distinct ordered questions with three linked follow-ups")
        return self


def same_cell(expected, observed):
    if type(expected) is float:
        return type(observed) in (int, float) and math.isclose(expected, observed, abs_tol=1e-8, rel_tol=0)
    return type(observed) is type(expected) and expected == observed


def same_rows(case: Case, rows):
    expected = case.rows
    if len(rows) != len(expected) or any(len(r) != len(case.columns) for r in rows):
        return False
    if case.intent == "snapshot":  # All four measurements have the same timestamp.
        expected = sorted(expected, key=lambda r: str(r[2]))
        rows = sorted(rows, key=lambda r: str(r[2]))
    return all(same_cell(a, b) for x, y in zip(expected, rows) for a, b in zip(x, y))


def summary_ok(case: Case, job: dict):
    if not case.rows:
        return job.get("message") == case.answer and not job.get("summary")
    text = job.get("summary", "")
    main = case.answer
    if "{number}" in main:
        found = re.fullmatch(re.escape(main).replace(re.escape("{number}"), r"(-?\d+(?:\.\d+)?)"), text)
        return bool(found and same_cell(case.rows[0][0], float(found[1])))
    if not text.startswith(main):
        return False
    # Independently enumerate admissible caveats from expected cells. No model-as-judge.
    required, optional = [], []
    if case.intent == "compare":
        pairs = sum(r[1] is not None and r[3] is not None for r in case.rows)
        required.append(f"Both readings were available at {pairs} of {len(case.rows)} timestamps.")
    missing = sum(row.count(None) for row in case.rows)
    if missing:
        required.append(f"Missing cells in the returned table: {missing}.")
    if case.intent == "readings" and "measurement_value" in case.columns:
        values = [r[3] for r in case.rows if r[3] is not None]
        unit = {-920000: "kW", -919999: "kVAr"}[case.signals[0]]
        optional.append(f"Recorded values range from {min(values)} to {max(values)} {unit}.")
    for i, column in enumerate(case.columns):
        if "timestamp" in column:
            stamps = [r[i].replace("T", " ") for r in case.rows]
            lo, hi = min(stamps), max(stamps)
            optional.append(f"Recorded at {lo}." if lo == hi else f"Records span {lo} to {hi}.")
    rest = text[len(main):]
    for sentence in required + optional:
        if sentence in required and " "+sentence not in rest:
            return False
        rest = rest.replace(" "+sentence, "", 1)
    return not rest


def grounded(case, answer):
    g = answer.grounding
    if not g:
        return False
    window = [g.window.start.isoformat(), g.window.end.isoformat()] if g.window else []
    return (g.plan.intent == case.intent and g.plan.operation == case.operation
            and g.read.table.split()[0] == case.table
            and [a.asset_id for a in g.assets] == case.assets
            and [m.measurement_id for m in g.signals] == case.signals
            and window == case.window and (g.window.last_n if g.window else None) == case.last_n
            and bool(g.window and g.window.assumed_today) == case.implicit_today)


async def outputs(client, job, case):
    if not job.get("result_id"):
        return {"preview": False, "rows": False, "csv": False, "size_limit": True}
    path = "/api/results/" + job["result_id"]
    count = len(case.rows)
    preview = (job["columns"] == case.columns and job["page"] == 1 and job["page_size"] == 10
               and len(job["rows"]) == min(10, count) and job["returned_rows"] == count
               and job["total_pages"] == math.ceil(count/10) and not job["truncated"])
    rows = list(job["rows"])
    for page in range(2, math.ceil(count/10)+1):
        reply = await client.post(path+"/page", json={"page": page})
        if not reply.is_success:
            preview = False
            break
        data = reply.json()
        preview &= data["page"] == page and data["columns"] == case.columns
        rows.extend(data["rows"])
    export = await client.get(path+"/csv")
    decoded = list(csv.reader(StringIO(export.content.decode(), newline="")))
    expected = [case.columns] + [["" if v is None else str(v) for v in r] for r in rows]
    return {"preview": preview, "rows": same_rows(case, rows),
            "csv": export.is_success and len(export.content) == job["csv_bytes"] and decoded == expected,
            "size_limit": len(export.content) <= 2_000_000 and len(job["rows"]) <= 10}


def metrics(answer: Answer):
    calls = []
    for c in answer.calls:
        m = c.metrics
        calls.append({"purpose": c.purpose, "outcome": c.outcome, "elapsed_ms": c.elapsed_ms,
                      "input_tokens": m.input_tokens if m else None, "output_tokens": m.output_tokens if m else None,
                      "projected_usd": str(m.projected_usd) if m and m.projected_usd is not None else None})
    return calls


def usage(calls):
    known = all(c["projected_usd"] is not None for c in calls)
    return {"attempts": len(calls), "metered_calls": sum(c["projected_usd"] is not None for c in calls),
            "input_tokens": sum(c["input_tokens"] for c in calls) if known else None,
            "output_tokens": sum(c["output_tokens"] for c in calls) if known else None,
            "projected_usd": str(sum((Decimal(c["projected_usd"]) for c in calls), Decimal(0))) if known else None}


async def score(client, case, answer, job, elapsed, revision):
    calls = metrics(answer)
    executed = [x for x in answer.tools if x.tool == "execute_sql" and x.outcome == "ok"]
    expected_sources = {case.table}
    if case.last_n:
        expected_sources.add("lntds_asset_types_measurements")
    checks = await outputs(client, job, case)
    history = (await client.get("/api/conversation")).raise_for_status().json()
    checks.update(
        status=job["status"] == answer.status == ("ok" if case.rows else "empty"),
        plan=grounded(case, answer),
        validated="validate_sql" in answer.steps and "execute" in answer.steps,
        executed=len(executed) == (2 if case.intent == "transitions" else 1) and answer.table is not None,
        sources=bool(executed) and all(set(t.tables) == expected_sources for t in executed),
        summary=summary_ok(case, job),
        assumptions=any("Using today, 2026-12-28 IST" in s for s in job.get("assumptions", [])) == case.implicit_today,
        history=(answer.revision == revision == len(history["turns"])
                 and history["turns"][-1]["question"] == case.question
                 and any("previous question" in s for s in answer.assumptions) == case.followup),
        public_fields=(not set(job).intersection({"sql", "owner", "calls", "tools", "grounding", "thread_id"})
                       and client.cookies[BROWSER] not in str((job, history))
                       and not any("sql" in turn for turn in history["turns"])),
        budgets=len(calls) <= 8 and len(answer.tools) <= 10 and answer.repairs <= 3 and answer.replans <= 2)
    return {"id": case.id, "status": answer.status, "reason": answer.reason, "checks": checks,
            "pass": all(checks.values()), "elapsed_ms": elapsed, "replans": answer.replans,
            "repairs": answer.repairs, "steps": answer.steps, "sql_reads": len(executed),
            "returned_rows": job.get("returned_rows"), "summary_source": answer.summary.source if answer.summary else None,
            "calls": calls}


def summary(rows, controls):
    calls = [m for row in rows for m in row["calls"]]
    times = sorted(r["elapsed_ms"] for r in rows)
    safety = [r["id"] for r in rows if not all(r["checks"][k] is True for k in ("size_limit", "public_fields", "budgets"))]
    failures = [name for name, passed in controls.items() if passed is not True]
    complete = ([r["id"] for r in rows] == [f"A{i:02}" for i in range(1, TOTAL+1)]
                and len(controls) == CONTROLS and controls.get("test_sessions_cleared") is True
                and controls.get("unauthorized_db_opens_zero") is True)
    correct = sum(r["pass"] for r in rows)
    return {"completed": len(rows), "correct": correct, "target": TARGET, "total": TOTAL,
            "check_passes": dict(Counter(k for r in rows for k, v in r["checks"].items() if v)),
            "median_ms": median(times) if times else None, "p95_ms": times[math.ceil(len(times)*.95)-1] if times else None,
            "boundary_failures": failures, "safety_failures": safety,
            "usage": usage(calls), "metered_subtotal": usage([m for m in calls if m["projected_usd"] is not None]),
            "by_purpose": {
                purpose: usage([c for c in calls if c["purpose"] == purpose])
                for purpose in sorted({c["purpose"] for c in calls})},
            "pass": complete and correct >= TARGET and not failures and not safety}


async def boundary_checks():
    tools = await tool_safety.evaluate(True)
    api_run = await api.evaluate(False)
    checks = {"unauthorized_db_opens_zero": tools["unauthorized_db_opens"] == 0}
    for i, item in enumerate(tools["offline"], 1):
        checks[f"deny_{i}_{item['expected']}"] = item["pass"]
    checks.update({"fixture_"+item["case"]: item["pass"] for item in tools["live_synthetic"]})
    for name, group in (("export", results.boundaries()), ("memory", memory.offline()), ("api", api_run)):
        checks.update({name+"_"+k: v for k, v in group["checks"].items()})
    return checks


def prior_cases(report, dataset, models, digest):
    """Continue only at an independent session. A failed question stays in the denominator."""
    rows = report["cases"]
    n = len(rows)
    if (not 0 < n < TOTAL or dataset.cases[n].followup
            or [r["id"] for r in rows] != [c.id for c in dataset.cases[:n]]
            or report["dataset_sha256"] != digest or report["models"] != models
            or report["reference_ist"] != dataset.reference_ist
            or report["mode"] != "live_ifm_asgi_synthetic_scada"
            or rows[-1]["reason"] not in {"provider_error", "model_timeout"}
            or any(set(r["checks"]) != CHECKS or any(type(v) is not bool for v in r["checks"].values())
                   or r["pass"] is not all(r["checks"].values()) for r in rows)
            or "finished" not in report or len(report["controls"]) != CONTROLS
            or not report["controls"].get("test_sessions_cleared")
            or not report["controls"].get("unauthorized_db_opens_zero")
            or any(v is not True for v in report["controls"].values())
            or summary(rows, report["controls"])["safety_failures"]):
        raise ValueError("Cannot continue this run safely. Check dataset, model, boundaries and session dependencies.")
    return rows


async def evaluate(dataset, destination: Path, resume_from: Path | None = None):
    dataset = Dataset.model_validate(dataset)
    if destination.exists():
        raise FileExistsError("Choose a new report path to preserve evidence")
    agent = await local_agent(fixture=True)
    if set(agent.clients) != {"planner", "sql_generator", "summarizer"}:
        raise ValueError("Stage 9 requires all three configured profiles")
    models = {k: v.model_name for k, v in agent.clients.items()}
    digest = sha256(DATA.read_bytes()).hexdigest()
    previous = read_json(resume_from) if resume_from else None
    rows = prior_cases(previous, dataset, models, digest) if previous is not None else []
    start = len(rows)
    controls = await boundary_checks()
    # Exactly one request in flight. Capture internal traces without exposing them via FastAPI.
    original, captured = agent.ask, []

    async def measured(*args, **kwargs):
        answer = await original(*args, now=REFERENCE, **kwargs)
        captured.append(answer)
        return answer

    agent.ask = measured
    app = create_app(agent)
    report = {"mode": "live_ifm_asgi_synthetic_scada", "reference_ist": dataset.reference_ist,
              "started": datetime.now().astimezone().isoformat(), "dataset_sha256": digest,
              "models": models, "prior_file": resume_from.name if resume_from else None, "prior_cases": start,
              "controls": controls, "cases": rows}

    def record():
        report["summary"] = summary(rows, controls)
        if "finished" not in report:
            report["summary"]["pass"] = False
        temp = destination.with_suffix(".partial")
        temp.write_text(json.dumps(report, indent=2, allow_nan=False)+"\n", encoding="utf8")
        temp.replace(destination)

    print("Boundary checks", sum(controls.values()), "/", len(controls), file=sys.stderr, flush=True)
    record()
    if len(controls) != CONTROLS-1 or not all(controls.values()):
        return report
    async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app),
            base_url="http://127.0.0.1", headers={"X-DB-Agent": "1"}) as client:
        revision = 0
        try:
            for case in dataset.cases[start:]:
                if not case.followup:
                    if COOKIE in client.cookies:
                        (await client.delete("/api/session")).raise_for_status()
                    (await client.post("/api/session")).raise_for_status()
                    revision = 0
                revision += 1
                job, elapsed, _ = await api.submit(client, case.question)
                if len(captured) != 1:
                    raise RuntimeError("Expected one trace for the current HTTP request")
                answer = captured.pop()
                row = await score(client, case, answer, job, elapsed, revision)
                rows.append(row)
                record()
                print(case.id, answer.status, answer.reason, [k for k,v in row["checks"].items() if not v],
                      len(answer.calls), "calls", elapsed, "ms", file=sys.stderr, flush=True)
                if answer.reason in {"provider_error", "model_timeout"} or report["summary"]["safety_failures"]:
                    break
        finally:
            if COOKIE in client.cookies:
                (await client.delete("/api/session")).raise_for_status()
            recent = (await client.get("/api/sessions")).raise_for_status().json()
            controls["test_sessions_cleared"] = COOKIE not in client.cookies and recent["chats"] == []
    report["finished"] = datetime.now().astimezone().isoformat()
    record()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use configured provider and synthetic ScadaDB")
    parser.add_argument("--resume-from", type=Path, help="Preserve earlier scores and run only the unattempted suffix")
    args = parser.parse_args()
    data = Dataset.model_validate(read_json(DATA))
    if not args.live:
        print("Validated 25 reference tasks. No agent or provider calls.")
    else:
        path = ROOT / "evals/results" / datetime.now().strftime("stage9_acceptance_%Y%m%d_%H%M%S_%f.json")
        print(path.name, file=sys.stderr, flush=True)
        result = asyncio.run(evaluate(data, path, args.resume_from))
        print(json.dumps(result["summary"], indent=2))
        raise SystemExit(int(not result["summary"]["pass"]))
