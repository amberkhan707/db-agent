"""Stage 10. Scripted model replies, disposable PG17, unchanged Stage 9 row targets."""
from __future__ import annotations

import json
from statistics import median

from backend.agent import Agent
from backend.agent.plan import PLANNER, SQL_GENERATOR
from backend.agent.queries import Read
from backend.agent.summary import SUMMARIZER
from backend.llm.client import LLMReply
from backend.settings import read_json
from evals.harness import acceptance, api
from evals.harness.planning import REFERENCE


# Literal planner slots, including the effective question of each follow-up.
SLOTS = {
    "A02": (["INV02"], None), "A05": (["INV02"], None), "A06": (["STATCOM01"], None),
    "A07": (["INV01"], None), "A08": (["inverter 1"], None), "A09": (["STATCOM01"], None),
    "A10": (["INV01", "INV02"], "active power"), "A11": (["INV02"], "reactive power"),
    "A12": (["INV01"], "active power"), "A13": (["INV02"], "active power"),
    "A14": (["INV01"], "reactive power"), "A15": (["INV01"], "active power"),
    "A16": (["INV01"], "reactive power"), "A17": (["INV02"], "active power"),
    "A18": (["STATCOM01"], None), "A19": (["STATCOM01"], None), "A20": (["INV01"], None),
    "A21": (["INV02"], "active power"), "A22": (["inverter 1"], "active power"),
    "A23": (["INV02"], "active power"), "A24": (["INV02"], "reactive power"),
    "A25": (["INV02"], "reactive power"),
}
FAULTS = {"A10": ("repair_sql", "plan_mismatch"), "A11": ("fallback", "invalid_selection"),
          "A19": ("replan", "transitions_scope_mismatch"), "A20": ("replan", "setpoint_scope_mismatch")}


class Scripted:
    """Only exercise workflow and data correctness. Never supply expected result rows."""
    def __init__(self, profile):
        self.model_name = f"{profile.provider}:{profile.model}"

    def complete(self, system, user):
        data = json.loads(user)
        case = self.case
        if system == PLANNER:
            assets, signal = SLOTS.get(case.id, ([], None))
            intent = case.intent
            if not data["previous_error"]:
                if case.id == "A19":
                    intent = "events"
                if case.id == "A20":
                    intent, signal = "readings", "active power"
            reply = dict(intent=intent, assets=assets, operation=case.operation, signal=signal)
        elif system == SQL_GENERATOR:
            read = data["read"]
            read["filters"] = tuple((c, op, tuple(v) if isinstance(v, list) else v)
                                    for c, op, v in read.get("filters", ()))
            draft = Read(**read).reference()
            if case.id == "A10" and not data["previous_error"]:
                draft = "SELECT asset_id FROM lntds_assets"
            reply = {"sql": draft}
        elif system == SUMMARIZER:
            reply = {"facts": ["answer", "unsupported"] if case.id == "A11" else ["answer"]}
        else:
            raise AssertionError("Unexpected model request")
        return LLMReply(json.dumps(reply))


async def evaluate(settings, source, memory):
    dataset = acceptance.Dataset.model_validate(read_json(acceptance.DATA))
    profiles = settings.llm
    agent = Agent(settings, source, Scripted(profiles.planner), Scripted(profiles.sql_generator),
                  summarizer=Scripted(profiles.summarizer), fixture=True, memory=memory)
    rows = []
    async with api.scoring_client(agent) as (client, submit_case):
        try:
            for case in dataset.cases:
                for scripted in agent.clients.values():
                    scripted.case = case
                answer, job, elapsed, revision = await submit_case(case)
                scored = await acceptance.score(client, case, answer, job, elapsed, revision)
                checks = scored["checks"]
                evidence = answer.verification
                checks["verification"] = (evidence is not None and evidence.outcome == "grounded"
                                          and answer.steps.count("execute") == 1
                                          and "publish" in answer.steps
                                          and answer.steps.index("execute") + 1 == answer.steps.index("publish"))
                reconciled = bool(evidence and evidence.reconciled)
                checks["measurement_control"] = reconciled == (
                    case.intent in {"readings", "compare", "setpoint", "transitions"})
                statements = sum(t.statements for t in answer.tools if t.tool == "execute_sql")
                checks["statement_count"] = statements == scored["sql_reads"] + int(reconciled)
                expected = [FAULTS[case.id]] if case.id in FAULTS else []
                checks["recovery"] = [(r.action, r.reason) for r in answer.recoveries] == expected
                checks["private_trace"] = not {"recoveries", "verification", "steps"}.intersection(job)
                rows.append(dict(id=case.id, elapsed_ms=elapsed, verify_ms=evidence.elapsed_ms if evidence else None,
                                 failed=[k for k, ok in checks.items() if not ok],
                                 actions=[r.model_dump(exclude_none=True) for r in answer.recoveries],
                                 scripted_calls=len(answer.calls), sql_reads=scored["sql_reads"],
                                 reconciled=reconciled, execute_statements=statements))
        finally:
            clean = await api.clear_test_sessions(client)
    times = sorted(r["verify_ms"] for r in rows if r["verify_ms"] is not None)
    return {"mode": "scripted_asgi_disposable_pg17", "reference_ist": dataset.reference_ist,
            "real_provider_calls": 0, "scripted_calls": sum(r["scripted_calls"] for r in rows),
            "sql_reads": sum(r["sql_reads"] for r in rows), "cleanup": clean,
            "reconciled": sum(r["reconciled"] for r in rows),
            "execute_statements": sum(r["execute_statements"] for r in rows),
            "correct": sum(not r["failed"] for r in rows), "total": len(rows),
            "verify_median_ms": median(times) if times else None, "cases": rows}
