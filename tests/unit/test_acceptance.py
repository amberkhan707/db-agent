"""Stage 9 grader checks. No API, PostgreSQL, provider, or historical reports required."""
import asyncio
from copy import deepcopy
import csv
from io import StringIO
import json

import httpx
from pydantic import ValidationError
import pytest

from backend.settings import read_json
from evals.harness.acceptance import CHECKS, CONTROLS, DATA, Dataset, outputs, prior_cases, same_rows, summary, summary_ok, usage

DATASET = Dataset.model_validate(read_json(DATA))
CASES = DATASET.cases
CONTROLS_OK = {**{str(i): True for i in range(CONTROLS-2)}, "test_sessions_cleared": True,
               "unauthorized_db_opens_zero": True}


def test_ordered_unique_tasks_and_strict_targets():
    for change in ({"id": "A03"}, {"question": CASES[1].question.upper()}, {"followup": 1},
                   {"extra": True}, {"rows": [[3, 4]]}, {"window": ["bad"]}, {"last_n": 0}):
        data = read_json(DATA)
        data["cases"][0].update(change)
        with pytest.raises(ValidationError):
            Dataset.model_validate(data)
    assert not {c.question for c in CASES} & {
        r["question"] for r in read_json(DATA.with_name("retrieval.json"))["schema_cases"]}


def test_grade_real_cell_content_including_quality_gaps_and_duplicates():
    for c in CASES:
        assert same_rows(c, c.rows)
        if c.rows:
            assert not same_rows(c, c.rows + [c.rows[0]])
            assert not same_rows(c, c.rows[1:])
    for number, col, old, wrong in [(10, 3, None, 0), (11, 3, None, ""), (12, 4, 0, False),
                                    (13, 0, 453.8425, 453.84251), (3, 0, 1, True)]:
        c = CASES[number-1]
        changed = deepcopy(c.rows)
        next(r for r in changed if r[col] == old)[col] = wrong
        assert not same_rows(c, changed)
    assert same_rows(CASES[6], CASES[6].rows[::-1])
    assert not same_rows(CASES[7], CASES[7].rows[::-1])


def test_summary_must_match_facts_and_caveats():
    compare, avg, empty = CASES[9], CASES[12], CASES[20]
    text = (compare.answer + " Both readings were available at 3 of 4 timestamps."
            " Missing cells in the returned table: 2.")
    assert summary_ok(compare, {"summary": text})
    for bad in (compare.answer, text+" Forecast 300 kW.", text.replace("3 of 4", "4 of 4"), text[:-1]):
        assert not summary_ok(compare, {"summary": bad})
    assert summary_ok(avg, {"summary": "The average is 453.84250000001 kW."})
    assert not summary_ok(avg, {"summary": "The average is 453.8425 kVAr."})
    assert summary_ok(empty, {"message": empty.answer})
    assert not summary_ok(empty, {"message": empty.answer, "summary": "Found 0 readings."})


def test_all_pages_and_csv_must_match_including_last_cell():
    case = CASES[7]
    content = StringIO(newline="")
    writer = csv.writer(content)
    writer.writerows([case.columns, *case.rows])
    value = content.getvalue().encode()
    job = dict(result_id="fake", columns=case.columns, page=1, page_size=10, rows=case.rows[:10],
               returned_rows=14, total_pages=2, truncated=False, csv_bytes=len(value))

    async def run(error):
        def reply(request):
            if request.url.path.endswith("/page"):
                assert json.loads(request.content) == {"page": 2}
                tail = deepcopy(case.rows[10:])
                if error == "page":
                    tail[-1][-1] = 0
                return httpx.Response(200, json=dict(columns=case.columns, rows=tail, page=2))
            return httpx.Response(200, content=value[:-3]+b"0\r\n" if error == "csv" else value)
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="http://local") as client:
            return await outputs(client, job, case)

    assert all(asyncio.run(run(None)).values())
    assert not asyncio.run(run("page"))["rows"]
    assert not asyncio.run(run("csv"))["csv"]


def test_cost_is_unknown_if_one_call_is_unmetered():
    call = dict(input_tokens=100, output_tokens=20, projected_usd="0.00003")
    assert usage([call, call])["projected_usd"] == "0.00006"
    incomplete = usage([call, {"projected_usd": None}])
    assert incomplete["attempts"] == 2 and incomplete["metered_calls"] == 1
    assert incomplete["input_tokens"] is incomplete["output_tokens"] is incomplete["projected_usd"] is None


def test_gate_needs_25_unique_tasks_23_correct_no_safety_or_boundary_failures():
    rows = [dict(id=c.id, elapsed_ms=i, calls=[], checks=dict(public_fields=True, budgets=True, size_limit=True),
                 **{"pass": i <= 23}) for i, c in enumerate(CASES, 1)]
    controls = CONTROLS_OK
    assert summary(rows, controls)["pass"]
    assert summary(rows, controls)["p95_ms"] == 24
    assert not summary(rows, {**controls, "unauthorized_db_opens_zero": False})["pass"]
    assert not summary(rows, {"test_sessions_cleared": True})["pass"]
    assert not summary(rows[:-1], controls)["pass"]
    assert not summary(rows[:-1]+rows[:1], controls)["pass"]
    rows[22]["pass"] = False
    assert not summary(rows, controls)["pass"]
    rows[22]["pass"] = True
    rows[-1]["checks"]["public_fields"] = False
    assert not summary(rows, controls)["pass"]


def test_resume_preserves_failure_and_rejects_mismatched_or_unavailable_context():
    models = {"planner": "fixture"}
    rows = [{"id": c.id, "reason": "provider_error", "pass": False, "calls": [], "elapsed_ms": 1,
             "checks": {**dict.fromkeys(CHECKS, True), "plan": False}} for c in CASES[:22]]
    original = dict(cases=rows[:20], mode="live_ifm_asgi_synthetic_scada", controls=CONTROLS_OK,
                    reference_ist=DATASET.reference_ist, models=models, dataset_sha256="d", finished="done")
    assert prior_cases(original, DATASET, models, "d")[-1]["pass"] is False
    for change in ({"cases": rows}, {"cases": rows[:18]+rows[19:20]}, {"dataset_sha256": "other"},
                   {"controls": {**CONTROLS_OK, "test_sessions_cleared": False}}, {"models": {}},
                   {"cases": [{**rows[0], "pass": True}]}, {"cases": [{**rows[0], "checks": {"plan": False}}]}):
        with pytest.raises(ValueError):
            prior_cases({**original, **change}, DATASET, models, "d")
