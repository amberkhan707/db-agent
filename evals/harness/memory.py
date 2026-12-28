"""Stage 7 session checks. No raw questions from sessions, SQL, keys or rows in the report."""
from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import json
from statistics import median
from time import perf_counter

from backend.agent import ResultUnavailable, local_agent
from backend.agent.followup import resolve_followup
from backend.agent.plan import Clarify
from backend.tools.memory import Turn
from evals.harness.planning import REFERENCE


def offline():
    question = "Show reactive power of INV01 between 10 and 11 PM on 2026-12-27"
    prior = Turn(question=question, effective=question, status="ok", message="Query completed.",
                 assets=["INV01"], signal="reactive power", sql="SELECT asset_id FROM lntds_assets",
                 direct=False, date_ist="2026-12-28")
    pending = prior.model_copy(update={"status": "clarification", "sql": None, "assets": [],
                                        "effective": "Show reactive power yesterday"})
    cases = [
        ("asset", "What about INV02?", prior, question.replace("INV01", "INV02")),
        ("correction", "No, I meant INV02", prior, question.replace("INV01", "INV02")),
        ("signal", "Active power instead", prior, question.replace("reactive", "Active")),
        ("time", "Morning", prior, question.replace("between 10 and 11 PM", "Morning")),
        ("date", "Yesterday", prior, question.replace("2026-12-27", "Yesterday")),
        ("pending_asset", "INV02", pending, "Show reactive power yesterday for INV02"),
        ("new_topic", "List all assets", prior, "List all assets"),
        ("isolation", "What about INV02?", None, None),
        ("two_assets", "Use INV02", prior.model_copy(update={"assets": ["INV01", "INV03"]}), None),
        ("repeat_pending", "Repeat", pending, None),
    ]
    checks = {}
    for label, user, previous, expected in cases:
        try:
            resolved = resolve_followup(user, previous)
            checks[label] = resolved.question == expected and resolved.inherited == (label != "new_topic")
        except Clarify:
            checks[label] = expected is None
    return {"evidence": "offline_fixture", "checks": checks, "pass": all(checks.values())}


def _expected(answer, asset):
    if answer.status != "ok" or not answer.table or not answer.grounding or answer.table.truncated:
        return False
    rows = answer.table.rows
    return (len(rows) == 12 and all(
        row[:4] == (f"2026-12-27T22:{i*5:02d}:00", "SYN_"+asset, -919999, round(-3+i/12, 2))
        for i, row in enumerate(reversed(rows))))


async def _audit(agent, key):
    access = agent.memory.bind(key, True)
    async with access.database() as db, db.memory() as conn:
        rows = await (await conn.execute("SELECT value FROM store WHERE prefix=%s",
                                         ("dbagent."+access.thread,))).fetchall()
        states = await (await conn.execute("SELECT checkpoint->'channel_values' FROM checkpoints WHERE thread_id=%s",
                                           (access.thread,))).fetchall()
        blobs = await (await conn.execute("""SELECT (SELECT count(*) FROM checkpoint_blobs WHERE thread_id=%s)
                   + (SELECT count(*) FROM checkpoint_writes WHERE thread_id=%s)""",
                                           (access.thread, access.thread))).fetchone()
        registry = await (await conn.execute("SELECT count(*) FROM db_agent_sessions WHERE thread_id=%s",
                                             (access.thread,))).fetchone()
    return {"turns": len(rows), "checkpoints": len(states), "blobs_and_writes": blobs[0], "registry": registry[0],
            "fields_ok": all(set(v) == {"content"} and set(v["content"]) ==
                             {"question", "effective", "status", "message", "assets", "signal", "sql", "direct", "date_ist"}
                             for v, in rows) and all(set(v) == {"turn", "revision"} for v, in states),
            "no_raw_token": key.token not in str((rows, states))}


async def live():
    agent = await local_agent(fixture=True, summarize=False)
    a = await agent.start_session()
    b = None
    cases, calls, checks = [], [], {}
    try:
        b = await agent.start_session()
        for label, text, expected in (
            ("base", "Show reactive power of INV01 between 10 and 11 PM on 2026-12-27", "INV01"),
            ("other_session", "What about INV02?", None),
            ("follow_up", "What about INV02?", "INV02"),
            ("correction", "No, I meant INV01", "INV01"),
            ("repeat", "Run that again", "INV01"),
        ):
            if label == "follow_up":
                # Construct a fresh graph, clients and cache before using the previous turn.
                agent = await local_agent(fixture=True, summarize=False)
            start = perf_counter()
            result = await agent.ask(text, now=REFERENCE, session=b if expected is None else a)
            duration = round((perf_counter()-start)*1000, 3)
            for c in result.calls:
                m = c.metrics
                calls.append({"case": label, "purpose": c.purpose, "outcome": c.outcome,
                              "input_tokens": m.input_tokens if m else None, "output_tokens": m.output_tokens if m else None,
                              "projected_usd": str(m.projected_usd) if m and m.projected_usd is not None else None})
            traces = [t for t in result.tools if t.tool == "manage_memory"]
            executed = sum(t.tool == "execute_sql" and t.outcome == "ok" for t in result.tools)
            if expected:
                valid = (_expected(result, expected) and executed == 1 and
                         [t.result_status for t in traces] == ["load", "save"])
            else:
                valid = result.status == "clarification" and not result.calls and not executed
            if label == "repeat":
                valid = valid and all(c.purpose != "sql_generator" for c in result.calls)
            cases.append({"case": label, "status": result.status, "reason": result.reason, "pass": valid,
                          "sql_executions": executed, "elapsed_ms": duration,
                          "memory_ms": round(sum(t.elapsed_ms for t in traces), 3)})
        audit = await _audit(agent, a)
        checks["storage"] = (audit["turns"] == audit["checkpoints"] == 4 and audit["registry"] == 1
                             and audit["blobs_and_writes"] == 0 and audit["fields_ok"] and audit["no_raw_token"])
        checks["other_history_empty"] = not await agent.history(b)
        history = await agent.history(a)
        checks["history"] = (len(history) == 4 and all(
            set(h) == {"question", "effective", "status", "message", "date_ist"} for h in history)
            and all("INV01" in h["effective"] for h in history[-2:]))
        checks["private"] = a.token not in str(result.public()) and result.owner not in str(result.public())
    finally:
        await agent.clear_session(a)
        if b:
            await agent.clear_session(b)
    after = await _audit(agent, a)
    checks["cleared"] = not any(after[k] for k in ("turns", "registry", "checkpoints", "blobs_and_writes"))
    checks["revoked"] = (await agent.ask("Repeat", session=a)).reason == "session_unavailable"
    checks["cache_cleared"] = False
    if result.preview:
        try:
            agent.results.download(result.preview.result_id, owner=result.owner)
        except ResultUnavailable:
            checks["cache_cleared"] = True
    usage = all(c["projected_usd"] is not None for c in calls)
    return {"evidence": "live_provider_synthetic_historian", "reference_ist": REFERENCE.isoformat(),
            "model": agent.clients["planner"].model_name, "summarizer": False,
            "cases": cases, "checks": checks, "before_clear": audit, "after_clear": after,
            "calls": calls, "real_llm_calls": len(calls),
            "input_tokens": sum(c["input_tokens"] for c in calls) if usage else None,
            "output_tokens": sum(c["output_tokens"] for c in calls) if usage else None,
            "projected_usd": str(sum(Decimal(c["projected_usd"]) for c in calls)) if usage else None,
            "median_answer_ms": median(c["elapsed_ms"] for c in cases if c["sql_executions"]),
            "median_memory_ms": median(c["memory_ms"] for c in cases if c["sql_executions"]),
            "pass": all(c["pass"] for c in cases) and all(checks.values())}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use temporary PostgreSQL sessions and the configured IFM model")
    args = parser.parse_args()
    report = {"offline": offline(), "live": asyncio.run(live()) if args.live else None}
    report["pass"] = report["offline"]["pass"] and (not args.live or report["live"]["pass"])
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(not report["pass"]))
