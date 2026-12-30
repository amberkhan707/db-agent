"""Stage 8. In-process FastAPI with real local database sessions and optional IFM calls."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import csv
from decimal import Decimal
from io import StringIO
import json
from time import monotonic, perf_counter

from httpx import ASGITransport, AsyncClient

from backend.agent import local_agent
from backend.agent.results import ResultStore
from backend.api import COOKIE, create_app
from evals.harness.planning import REFERENCE


async def submit(client, text):
    start = perf_counter()
    accepted = await client.post("/api/queries", json={"question": text})
    accepted.raise_for_status()
    job = accepted.json()
    statuses = set()
    async with asyncio.timeout(240):
        while job["status"] == "working":
            statuses.add(job["progress"])
            await asyncio.sleep(.15)
            response = await client.get("/api/queries/" + job["id"])
            response.raise_for_status()
            job = response.json()
    return job, round((perf_counter()-start)*1000, 3), len(statuses)


async def _clear_chat(client):
    if COOKIE in client.cookies:
        (await client.delete("/api/session")).raise_for_status()


async def clear_test_sessions(client):
    await _clear_chat(client)
    recent = (await client.get("/api/sessions")).raise_for_status().json()
    return COOKIE not in client.cookies and recent["chats"] == []


@asynccontextmanager
async def scoring_client(agent):
    """Sequential ASGI cases share a chat only for follow-ups. Traces stay outside HTTP."""
    original = agent.ask
    captured = []
    revision = 0

    async def capture(*args, **kwargs):
        answer = await original(*args, now=REFERENCE, **kwargs)
        captured.append(answer)
        return answer

    async def submit_case(case):
        nonlocal revision
        if not case.followup:
            await _clear_chat(client)
            (await client.post("/api/session")).raise_for_status()
            revision = 0
        revision += 1
        job, elapsed, _ = await submit(client, case.question)
        if len(captured) != 1:
            raise RuntimeError("Expected one trace for the current HTTP request")
        return captured.pop(), job, elapsed, revision

    app = create_app(agent)
    agent.ask = capture
    try:
        async with app.router.lifespan_context(app), AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1", headers={"X-DB-Agent": "1"}
        ) as client:
            yield client, submit_case
    finally:
        agent.ask = original


async def evaluate(with_model):
    agent = await local_agent(fixture=True)
    offset = [0]
    agent.results = ResultStore(agent.settings.agent, clock=lambda: monotonic()+offset[0])
    calls = []
    original = agent.ask

    async def record(*args, **kwargs):
        answer = await original(*args, now=REFERENCE, **kwargs)
        for c in answer.calls:
            m = c.metrics
            calls.append({"purpose": c.purpose, "outcome": c.outcome,
                          "input_tokens": m.input_tokens if m else None, "output_tokens": m.output_tokens if m else None,
                          "projected_usd": str(m.projected_usd) if m and m.projected_usd is not None else None})
        return answer

    agent.ask = record
    app = create_app(agent)

    def client():
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1",
                           headers={"X-DB-Agent": "1"})

    checks, cases = {}, []
    async with app.router.lifespan_context(app), client() as a, client() as b:
        try:
            for c in (a, b):
                (await c.post("/api/session")).raise_for_status()
            checks["independent_cookies"] = a.cookies[COOKIE] != b.cookies[COOKIE]
            if with_model:
                for name, question, asset in (
                    ("base", "Show reactive power of INV01 between 10 and 11 PM on 2026-12-27", "SYN_INV01"),
                    ("follow_up", "What about INV02?", "SYN_INV02"),
                ):
                    answer, duration, steps = await submit(a, question)
                    ok = answer["status"] == "ok" and answer["returned_rows"] == 12
                    if ok:
                        url = "/api/results/" + answer["result_id"]
                        second = (await a.post(url + "/page", json={"page": 2})).json()
                        rows = answer["rows"] + second["rows"]
                        exported = (await a.get(url + "/csv")).content
                        parsed = list(csv.reader(StringIO(exported.decode(), newline="")))
                        ok = (len(answer["rows"]) == 10 and len(second["rows"]) == 2
                              and len(exported) == answer["csv_bytes"] <= 2_000_000
                              and parsed == [answer["columns"]] + [[str(v) for v in r] for r in rows]
                              and all(row[:4] == [f"2026-12-27T22:{i*5:02d}:00", asset, -919999, round(-3+i/12, 2)]
                                      for i, row in enumerate(reversed(rows)))
                              and "12 rows" in answer["summary"])
                    cases.append({"case": name, "status": answer["status"], "elapsed_ms": duration,
                                  "progress_states_seen": steps, "pass": ok})
            table, elapsed, _ = await submit(a, "SELECT asset_id, record_timestamp, measurement_value "
                                               "FROM lntds_analog_data ORDER BY record_timestamp DESC")
            checks["raw_preview"] = table["returned_rows"] == 2958 and len(table["rows"]) == 10
            checks["no_private_fields"] = (not {"owner", "sql", "calls", "tools", "grounding"} & set(table)
                                           and table["question"] == "SQL query" and a.cookies[COOKIE] not in str(table))
            url = "/api/results/" + table["result_id"]
            page = (await a.post(url+"/page", json={"filters": {"asset_id": "inv01"}, "sort_by": "measurement_value",
                                                     "descending": True, "page": 2})).json()
            file = await a.get(url+"/csv")
            rows = list(csv.reader(StringIO(file.content.decode(), newline="")))
            checks["csv"] = len(rows) == 2959 and len(file.content) == table["csv_bytes"] <= 2_000_000
            expected = sorted((r for r in rows[1:] if r[0] == "SYN_INV01"), key=lambda r: float(r[2]), reverse=True)
            checks["view"] = page["matched_rows"] == 1479 and [[str(v) for v in r] for r in page["rows"]] == expected[10:20]
            checks["cross_session"] = (not (await b.get("/api/conversation")).json()["turns"]
                                       and (await b.get(url+"/csv")).status_code == 404
                                       and (await b.post(url+"/page", json={})).status_code == 404
                                       and (await b.get("/api/queries/"+table["id"])).status_code == 404)
            checks["rejected"] = (await submit(b, "DELETE FROM lntds_assets"))[0]["status"] == "rejected"
            offset[0] += 1800  # Advance only this harness's result clock.
            checks["expired"] = ((await a.get(url+"/csv")).status_code == 404
                                 and (await a.post(url+"/page", json={})).status_code == 404)
            checks["history_survives"] = len((await a.get("/api/conversation")).json()["turns"]) == len(cases)+1
        finally:
            for c in (a, b):
                if COOKIE in c.cookies:
                    (await c.delete("/api/session")).raise_for_status()
        checks["clear"] = (await a.get("/api/conversation")).json()["has_session"] is False
    known = all(c["projected_usd"] is not None for c in calls)
    return {"evidence": "FastAPI ASGI, local synthetic ScadaDB and PostgreSQL session store",
            "reference_ist": REFERENCE.isoformat(), "model": agent.clients["planner"].model_name if with_model else None,
            "checks": checks, "cases": cases, "direct_sql_ms": elapsed, "calls": calls, "real_llm_calls": len(calls),
            "input_tokens": sum(c["input_tokens"] for c in calls) if known else None,
            "output_tokens": sum(c["output_tokens"] for c in calls) if known else None,
            "projected_usd": str(sum(Decimal(c["projected_usd"]) for c in calls)) if known else None,
            "pass": all(checks.values()) and all(c["pass"] for c in cases)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Also run two questions with IFM")
    report = asyncio.run(evaluate(parser.parse_args().live))
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(not report["pass"]))
