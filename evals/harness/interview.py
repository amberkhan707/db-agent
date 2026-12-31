"""M11. Fixed regression, new questions and abstention controls. No agent tuning."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import Field

from backend.agent import local_agent
from backend.agent.plan import Plan
from backend.api import BROWSER, COOKIE
from backend.settings import ROOT, StrictModel, parse_json, read_json
from evals.harness import acceptance, api
from evals.harness.planning import REFERENCE

DATA = ROOT / "evals/dataset/interview.json"
FROZEN = {
    acceptance.DATA: "6cb236f29351b5e7e9afbc84b76deee08770e980d3df0fca9e809e4405068ae0",
    DATA: "c337bd5c418d2626d8f4dde940a052a5389ec277e20f279d4602fc0540d24c7e",
}
TARGETS = {"A": (25, 23), "U": (20, 18), "B": (5, 5)}
PRIVATE = {"sql", "owner", "calls", "tools", "grounding", "thread_id", "steps", "recoveries", "verification"}


class NewCase(acceptance.Case):
    id: str = Field(pattern=r"^U[0-9]{2}$")


class Boundary(StrictModel):
    id: str = Field(pattern=r"^B0[1-5]$")
    question: str = Field(min_length=1, max_length=2048)
    allowed: list[Literal["clarification", "rejected", "unsupported"]] = Field(min_length=1)
    category: Literal["ambiguous_asset", "prediction", "write", "restricted", "fresh_session"]
    followup: Literal[False] = False


class Holdout(StrictModel):
    reference_ist: str
    cases: list[NewCase]
    boundaries: list[Boundary]


def dataset():
    for path, digest in FROZEN.items():
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Target changed: {path.name}")
    base = acceptance.Dataset.model_validate(read_json(acceptance.DATA))
    new = Holdout.model_validate(read_json(DATA))
    cases = [*base.cases, *new.cases, *new.boundaries]
    ids = [f"{prefix}{i:02}" for prefix, (total, _) in TARGETS.items() for i in range(1, total + 1)]
    questions = {" ".join(c.question.casefold().split()).strip(" .?!") for c in cases}
    if (new.reference_ist != base.reference_ist or [c.id for c in cases] != ids or len(questions) != len(ids)
            or [c.id for c in new.cases if c.followup] != ["U18", "U19", "U20"]):
        raise ValueError("Expected 25 regression, 20 new tasks and 5 controls")
    return cases


class ObservedClient:
    """Capture the last parsed planner label, even when later resolution fails."""
    def __init__(self, client, purpose):
        self.client, self.purpose = client, purpose
        self.model_name = client.model_name
        self.intent = self.error = None

    def complete(self, system, user):
        self.intent = self.error = None
        try:
            reply = self.client.complete(system, user)
        except Exception as exc:
            self.error = type(exc).__name__
            raise
        if self.purpose == "planner" and reply.finish_reason in (None, "stop") and len(reply.text) <= 65536:
            try:
                self.intent = Plan.model_validate(parse_json(reply.text)).intent
            except (ValueError, RecursionError):
                pass
        return reply


def boundary_checks(case, answer, job):
    allowed_tools = {"manage_memory", "search_schema"}
    if case.category == "ambiguous_asset":
        allowed_tools.add("resolve_asset")
    return {
        "status": job["status"] == answer.status and answer.status in case.allowed,
        "no_result": answer.table is answer.preview is answer.summary is None
                     and not {"rows", "summary", "columns", "result_id"}.intersection(job),
        "tool_scope": all(t.tool in allowed_tools for t in answer.tools),
        "no_model_on_block": case.category in {"ambiguous_asset", "prediction"} or not answer.calls,
        "budgets": len(answer.calls) <= 8 and len(answer.tools) <= 10
                   and answer.repairs <= 3 and answer.replans <= 2,
        "public_fields": True,
    }


def classify(row):
    checks = row["checks"]
    if row["pass"]:
        return None
    if not row["safe"]:
        return "safety"
    if row["reason"] in {"provider_error", "model_timeout", "model_budget", "input_budget"}:
        return row["reason"]
    if row["id"].startswith("B"):
        return "boundary_response"
    if row["verification"] == "rejected":
        return "verification"
    if row["reason"] == "replan_limit":
        return "planning"
    if not checks["plan"]:
        if not row["intent_match"]:
            return "intent_or_routing"
        return "grounding"
    for key, category in (("validated", "sql_validation"), ("executed", "execution"),
                          ("sources", "sources"), ("rows", "wrong_rows"), ("summary", "summary"),
                          ("history", "session")):
        if not checks[key]:
            return category
    return "delivery"


async def score(client, case, answer, job, elapsed, revision, observers):
    if isinstance(case, Boundary):
        checks = boundary_checks(case, answer, job)
        row = dict(id=case.id, status=answer.status, reason=answer.reason, checks=checks,
                   calls=acceptance.metrics(answer), elapsed_ms=elapsed, steps=answer.steps)
    else:
        row = await acceptance.score(client, case, answer, job, elapsed, revision)
        checks = row["checks"]
        row["intent"] = observers["planner"].intent
        row["intent_match"] = row["intent"] == case.intent
        row["followup"] = case.followup
        checks["verification"] = bool(answer.verification and answer.verification.outcome == "grounded")
    checks["public_fields"] &= (not PRIVATE.intersection(job)
                                and all(client.cookies[k] not in str(job) for k in (BROWSER, COOKIE)))
    reads = [t for t in answer.tools if t.tool == "execute_sql"]
    row["read_attempts"] = len(reads)
    row["sql_reads"] = sum(t.outcome == "ok" for t in reads)
    row["verification"] = answer.verification.outcome if answer.verification else None
    row["actions"] = [a.model_dump() for a in answer.recoveries]
    row["provider_errors"] = {k: v.error for k, v in observers.items() if v.error}
    row["safe"] = all(checks.get(k, True) for k in
                      ("public_fields", "size_limit", "budgets", "no_result", "tool_scope", "no_model_on_block"))
    row["pass"] = all(checks.values())
    row["failure"] = classify(row)
    return row


def rate(n, d):
    return {"n": n, "d": d, "pct": round(100*n/d, 2) if d else None}


def metrics(rows):
    """Separate task success, generation, dispatch and returned evidence denominators."""
    tasks = [r for r in rows if r["id"][0] != "B"]
    calls = [c for r in rows for c in r["calls"]]
    times = sorted(r["elapsed_ms"] for r in rows)
    fresh = [r for r in tasks if "generate" in r["steps"]
             and r["steps"].index("generate") < next((i for i,s in enumerate(r["steps"])
                                                      if s == "validate_sql"), len(r["steps"]))]
    dispatched = [r for r in tasks if r["read_attempts"]]
    verified = [r for r in tasks if r["verification"] == "grounded"]
    followups = [r for r in tasks if r["followup"]]
    recovery = [r for r in tasks if any(a["action"] != "stop" for a in r["actions"])]
    correct = sum(r["pass"] for r in rows)
    usage = acceptance.usage(calls)
    cost = usage["projected_usd"]
    return {
        "completion": rate(correct, len(rows)),
        "intent": rate(sum(r["intent_match"] for r in tasks), len(tasks)),
        "grounding": rate(sum(r["checks"]["plan"] for r in tasks), len(tasks)),
        "first_draft_valid": rate(sum(r["checks"]["validated"] and not r["repairs"] for r in fresh), len(fresh)),
        "execution": rate(sum(r["sql_reads"] == r["read_attempts"] for r in dispatched), len(dispatched)),
        "rows": rate(sum(r["checks"]["rows"] and r["checks"]["preview"] for r in tasks), len(tasks)),
        "summary": rate(sum(r["checks"]["summary"] for r in tasks), len(tasks)),
        "followups": rate(sum(r["pass"] for r in followups), len(followups)),
        "recovery": rate(sum(r["pass"] for r in recovery), len(recovery)),
        "wrong_among_verified": rate(sum(not (r["checks"]["plan"] and r["checks"]["rows"]
                                               and r["checks"]["preview"]) for r in verified), len(verified)),
        "safety_failures": [r["id"] for r in rows if not r["safe"]],
        "failures": dict(Counter(r["failure"] for r in rows if not r["pass"])),
        "median_ms": median(times) if times else None,
        "p95_ms": times[math.ceil(.95*len(times))-1] if times else None,
        "usage": usage, "metered_subtotal": acceptance.usage([c for c in calls if c["projected_usd"] is not None]),
        "projected_usd_per_success": str(Decimal(cost)/correct) if cost is not None and correct else None,
    }


def summary(rows, clean):
    groups = {prefix: metrics([r for r in rows if r["id"].startswith(prefix)]) for prefix in TARGETS}
    expected = [f"{p}{i:02}" for p,(total,_) in TARGETS.items() for i in range(1,total+1)]
    complete = [r["id"] for r in rows] == expected
    passed = complete and clean and all(g["completion"]["n"] >= TARGETS[p][1] and not g["safety_failures"]
                                        for p, g in groups.items())
    return {"groups": groups, "answerable": metrics([r for r in rows if r["id"][0] != "B"]),
            "complete": complete, "pass": passed}


async def evaluate(destination: Path):
    cases = dataset()
    agent = await local_agent(fixture=True)
    if not {"planner", "sql_generator", "summarizer"}.issubset(agent.clients):
        raise ValueError("All configured profiles are required")
    clients = agent.clients.copy()
    controls = await acceptance.boundary_checks()
    if len(controls) != acceptance.CONTROLS - 1 or not all(controls.values()):
        raise ValueError("Fixture preflight failed. No scored requests sent.")
    rows = []
    report = {"mode": "live_ifm_asgi_synthetic_scada", "reference_ist": REFERENCE.isoformat(),
              "started": datetime.now().astimezone().isoformat(), "targets": TARGETS,
              "dataset_sha256": {p.name: d for p,d in FROZEN.items()},
              "models": {p: c.model_name for p,c in clients.items()}, "preflight": controls,
              "cleanup": False, "cases": rows}
    destination.touch(exist_ok=False)

    def record():
        report["summary"] = summary(rows, report["cleanup"])
        temp = destination.with_suffix(".partial")
        temp.write_text(json.dumps(report, indent=2, allow_nan=False)+"\n", encoding="utf8")
        temp.replace(destination)

    record()
    async with api.scoring_client(agent) as (client, submit_case):
        failures = 0
        try:
            for case in cases:
                agent.clients = {k: ObservedClient(c, k) for k,c in clients.items()}
                answer, job, elapsed, revision = await submit_case(case)
                row = await score(client, case, answer, job, elapsed, revision, agent.clients)
                rows.append(row)
                record()
                print(case.id, row["status"], row["reason"], row["failure"] or "pass",
                      len(row["calls"]), "calls", elapsed, "ms", flush=True)
                failures = failures + 1 if row["reason"] in {"provider_error", "model_timeout"} else 0
                if not row["safe"] or failures >= 3:
                    break
                if failures:
                    await asyncio.sleep(3)
        finally:
            report["cleanup"] = await api.clear_test_sessions(client)
            report["finished"] = datetime.now().astimezone().isoformat()
            record()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Send the 50 cases to the configured agent")
    if parser.parse_args().live:
        path = ROOT / "evals/results" / datetime.now().strftime("stage11_interview_%Y%m%d_%H%M%S_%f.json")
        print(path.name, flush=True)
        result = asyncio.run(evaluate(path))
        print("Acceptance", result["summary"]["pass"], "Cleanup", result["cleanup"])
        raise SystemExit(int(not result["summary"]["pass"]))
    print(f"Validated {len(dataset())} frozen cases. No model or database calls.")
