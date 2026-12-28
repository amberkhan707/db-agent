"""Stage 1 offline evaluation of accounting against fixed, independently specified targets."""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import Field

from backend.llm.client import InvalidUsage, LLMReply, measured_call
from backend.settings import ROOT, Providers, Purpose, StrictModel, load_settings, read_json


class Case(StrictModel):
    id: str = Field(min_length=1)
    purpose: Purpose
    # Invalid usage types are intentional test inputs, never application settings.
    input_tokens: int | bool | None
    output_tokens: int | bool | None
    expected: str = Field(pattern=r"^(unknown|invalid_usage|[0-9]+(\.[0-9]+)?)$")


class Dataset(StrictModel):
    cases: list[Case] = Field(min_length=1)


@dataclass
class FixtureClient:
    model_name: str
    case: Case

    def complete(self, system: str, user: str) -> LLMReply:
        return LLMReply("OK", self.case.input_tokens, self.case.output_tokens, "stop")


def evaluate(profiles: Providers, path: Path = ROOT / "evals/dataset/foundation.json") -> dict:
    dataset = Dataset.model_validate(read_json(path))
    if len({case.id for case in dataset.cases}) != len(dataset.cases):
        raise ValueError("Duplicate evaluation case ID")
    results = []
    for case in dataset.cases:
        profile = profiles.select(case.purpose)
        fake = FixtureClient(f"{profile.provider}:{profile.model}", case)
        try:
            _, metrics = measured_call(fake, profile, "Test", "Fixture")
            cost = metrics.projected_usd
            actual = "unknown" if cost is None else format(cost, "f")
        except InvalidUsage:
            actual = "invalid_usage"
        passed = actual == case.expected
        if actual[0].isdigit() and case.expected[0].isdigit():
            passed = Decimal(actual) == Decimal(case.expected)
        results.append({"case": case.id, "expected": case.expected, "actual": actual, "pass": passed})
    return {"evidence": "offline_fixture", "real_llm_calls": 0, "cases": results,
            "passed": sum(r["pass"] for r in results), "total": len(results)}


if __name__ == "__main__":
    report = evaluate(load_settings().llm)
    print(json.dumps(report, indent=2))
    raise SystemExit(int(report["passed"] != report["total"]))
