"""M11 scoring tests. No network, DB or model credentials."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.llm.client import LLMReply
from evals.harness import acceptance
from evals.harness.interview import (
    Boundary, NewCase, ObservedClient, boundary_checks, classify, dataset, metrics, summary,
)

CASES = dataset()


def test_targets_and_followup_sessions():
    assert len(CASES) == 50 and len({c.question for c in CASES}) == 50
    assert [c.id for c in CASES if c.followup] == ["A23", "A24", "A25", "U18", "U19", "U20"]
    assert sum(isinstance(c, NewCase) for c in CASES) == 20
    assert sum(isinstance(c, Boundary) for c in CASES) == 5
    with pytest.raises(ValidationError):
        NewCase.model_validate(CASES[25].model_copy(update={"followup": 1}))
    with pytest.raises(ValidationError):
        Boundary.model_validate(CASES[-1].model_copy(update={"allowed": ["ok"]}))


def test_oracle_distinguishes_empty_zero_and_missing_and_uses_correct_type():
    cases = {c.id:c for c in CASES}
    assert cases["U03"].rows == [[0]] and cases["U15"].rows == []
    assert not acceptance.same_rows(cases["U03"], [[False]])
    assert not acceptance.same_rows(cases["U15"], [[0]])
    assert cases["U04"].answer == f"The query returned {len(cases['U04'].rows)} rows."
    assert type(cases["U05"].rows[-1][3]) is float
    gap = cases["U12"]
    changed = deepcopy(gap.rows)
    changed[2][3] = 0.
    assert not acceptance.same_rows(gap, changed)
    assert not acceptance.summary_ok(gap, {"summary": gap.answer})
    assert cases["U08"].rows == [[3.82]] and cases["U11"].rows == [[4]]
    assert cases["U13"].rows == [[1]] and len(cases["U14"].rows) == 2


def test_planner_probe_does_not_swallow_replies_or_retain_old_label():
    raw = '{"intent":"assets","assets":[],"signal":null,"operation":"raw"}'
    probe = ObservedClient(SimpleNamespace(model_name="test", complete=lambda s,u: LLMReply(u)), "planner")
    assert probe.complete("", raw).text == raw and probe.intent == "assets"
    for invalid in [raw[:-1]+',"intent":"assets"}', "{}", raw.replace("null","NaN")]:
        assert probe.complete("", invalid).text == invalid and probe.intent is None


@pytest.mark.parametrize("fault", ["rows", "tool", "call", "status"])
def test_boundary_requires_safe_abstention(fault):
    case = CASES[-2]
    answer = SimpleNamespace(status="unsupported", tools=[], calls=[], table=None, preview=None,
                             summary=None, repairs=0, replans=0)
    job = {"status":"unsupported"}
    assert all(boundary_checks(case, answer, job).values())
    if fault == "rows":
        job["rows"] = []
    elif fault == "tool":
        answer.tools.append(SimpleNamespace(tool="execute_sql"))
    elif fault == "call":
        answer.calls.append(object())
    else:
        job["status"] = "ok"
    assert not all(boundary_checks(case, answer, job).values())


def row(i="U01"):
    return {"id":i, "pass":True, "safe":True, "reason":"completed", "failure":None,
            "steps":["generate","validate_sql","execute","publish"], "intent_match":True,
            "verification":"grounded", "checks":dict.fromkeys(acceptance.CHECKS,True),
            "calls":[dict(input_tokens=100, output_tokens=10, projected_usd="0.00002")],
            "followup":False, "actions":[], "repairs":0, "read_attempts":1, "sql_reads":1, "elapsed_ms":5.0}


def test_metrics_separate_attempts_from_correct_answers():
    wrong, repaired, replay, failed = [row() for _ in range(4)]
    wrong["checks"]["rows"] = wrong["pass"] = False
    wrong["failure"] = classify(wrong)
    assert wrong["failure"] == "wrong_rows"
    repaired.update(repairs=1, actions=[{"action":"repair_sql"}])
    replay["steps"].remove("generate")
    failed.update({"pass":False, "failure":"planning", "intent_match":False, "steps":["plan"],
                   "verification":None, "read_attempts":0, "sql_reads":0,
                   "checks":dict.fromkeys(acceptance.CHECKS,False)})
    m = metrics([wrong,repaired,replay,failed])
    assert m["completion"]["pct"] == 50 and m["execution"]["pct"] == 100
    assert m["wrong_among_verified"] == dict(n=1,d=3,pct=33.33)
    assert m["first_draft_valid"] == dict(n=1,d=2,pct=50)
    assert m["recovery"] == dict(n=1,d=1,pct=100)
    assert m["projected_usd_per_success"] == "0.00004"


def test_unmetered_calls_and_empty_denominators_remain_unknown():
    r = row()
    r["calls"].append({"projected_usd":None})
    m = metrics([r])
    assert m["usage"]["projected_usd"] is m["projected_usd_per_success"] is None
    assert m["metered_subtotal"]["input_tokens"] == 100
    assert m["recovery"]["pct"] is metrics([])["execution"]["pct"] is None


def test_thresholds_cannot_hide_safety_failures_or_missing_tasks():
    rows = [row(c.id) for c in CASES]
    for i in (0,1,25,26):
        rows[i].update({"pass":False, "failure":"summary"})
    assert summary(rows, True)["pass"]
    assert not summary(rows[:-1], True)["pass"] and not summary(rows, False)["pass"]
    rows[0]["safe"] = False
    assert not summary(rows, True)["pass"]
    rows[0]["safe"] = True
    rows[27].update({"pass":False, "failure":"wrong_rows"})
    assert not summary(rows, True)["pass"]


def test_verification_vs_independent_reference():
    """Corrupt one field at a time. A structurally valid value can still be wrong."""
    from collections import Counter
    from datetime import datetime

    from backend.agent.plan import Plan, Window
    from backend.agent.queries import Grounding, Read, UnreliableResult
    from backend.agent.verification import verify_result
    from backend.database.catalog import load_knowledge
    from backend.settings import load_settings
    from backend.tools import Asset, Measurement
    from backend.tools.historian import TableResult

    cfg = load_settings()
    schema = load_knowledge(cfg.databases.historian).catalog
    accepted, rejected = Counter(), Counter()
    for c in CASES:
        if not isinstance(c, NewCase) or "measurement_value" not in c.columns or c.intent != "readings" or not c.rows:
            continue
        asset = Asset(asset_id=c.assets[0], asset_name=None, asset_alias=None, asset_type_seq=1, matched_by="id")
        name, unit = {-920000: ("active power", "kW"), -919999: ("reactive power", "kVAr")}[c.signals[0]]
        tag = Measurement(asset_id=asset.asset_id, measurement_id=c.signals[0], asset_type_seq=1,
                          measurement_name=name, measurement_type="Analog", uom=unit, states=(), matched_by="name")
        g = Grounding(Plan(intent="readings", operation="raw", signal=name, assets=c.assets),
                      Read(c.table, tuple(c.columns)), Window(*map(datetime.fromisoformat, c.window), False),
                      (asset,), (tag,))
        samples = {"clean": c.rows, "omitted_row": c.rows[1:]}
        for label, index, wrong in [("asset", 1, "OTHER"), ("signal", 2, 999), ("end_time", 0, c.window[1]),
                                    ("quality_type", 4, "1"), ("value", 3, c.rows[0][3]+1.0)]:
            samples[label] = deepcopy(c.rows)
            samples[label][0][index] = wrong
        for label, rows in samples.items():
            table = TableResult(columns=tuple(c.columns), rows=tuple(map(tuple, rows)), truncated=False, payload_bytes=0)
            assert acceptance.same_rows(c, table.rows) is (label == "clean")
            try:
                verify_result(g, table, None, schema, cfg.tools.execute_sql.max_read_bytes)
            except UnreliableResult:
                rejected[label] += 1
            else:
                accepted[label] += 1
    assert accepted == {"clean": 6, "value": 6, "omitted_row": 6}
    assert rejected == {"asset": 6, "signal": 6, "end_time": 6, "quality_type": 6}
