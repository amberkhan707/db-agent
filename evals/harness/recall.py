"""Reference selection on fixed synthetic chats. Only --live sends requests to IFM."""
from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict

from backend.agent.followup import resolve_context, search_text
from backend.agent.plan import Clarify
from backend.llm.client import InferenceStopped, LLMClient, ModelSession
from backend.llm.provider import build_llm_client
from backend.settings import Providers, load_secrets, load_settings
from backend.tools.memory_contract import Turn
from backend.util.recall import TextRecall


def sample(asset: str, signal: str) -> Turn:
    text = f"Show {signal} of {asset} on 2026-12-28"
    return Turn(question=text, effective=text, assets=[asset], signal=signal, status="ok",
                message="Query completed.", sql="SELECT asset_id FROM lntds_assets",
                direct=False, date_ist="2026-12-28")


def examples():
    first = sample("INV01", "active power")
    second = sample("INV02", "reactive power")
    third = sample("INV03", "voltage")
    history = [first, second, third]
    older = [sample(f"INV0{i}", "voltage") for i in (1, 2, 3)]
    long_chat = older + [sample(f"INV{i}", "active power") for i in range(100, 125)]
    return [
        ("typo", history[:2], "run it agin", second.effective),
        ("asset", history, "Could you bring back that INV01 analysis?", first.effective),
        ("old_turn", long_chat, "Revisit the earliest voltage query", older[0].effective),
        ("date_edit", history, "Please repeat the active power query for yesterday",
         first.effective.replace("2026-12-28", "yesterday")),
        ("hinglish", [first], "Pichle wale ka average batao", "average " + first.effective),
        ("asset_edit", history[:2], "Repeat the same analysis for INV03 instead",
         second.effective.replace("INV02", "INV03")),
    ]


async def evaluate(client: LLMClient, profiles: Providers) -> dict:
    results = []
    for name, history, question, expected in examples():
        rank = TextRecall(search_text(question, confirmed_followup=True) or "")
        for i, turn in reversed(list(enumerate(history, 1))):
            rank.consider(i, turn)
        turns = rank.turns()
        models = ModelSession({"recall": client}, profiles, max_calls=1)
        try:
            result = await resolve_context(question, turns, models, confirmed_followup=True)
            actual = result.question if result.inherited and result.replay_sql is None else None
        except (Clarify, InferenceStopped):
            actual = None
        attempt = models.calls[0] if models.calls else None
        passed = actual == expected and attempt is not None and attempt.outcome == "parsed"
        results.append(dict(case=name, saved=len(history), candidates=len(turns), expected=expected,
                            actual=actual, passed=passed, attempt=asdict(attempt) if attempt else None))
        if attempt and attempt.outcome in {"model_timeout", "provider_error"}:
            break
    return dict(model=client.model_name, cases=results, passed=sum(r["passed"] for r in results),
                total=len(examples()), complete=len(results) == len(examples()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Use the configured IFM planner key")
    parser.parse_args()
    data = load_settings().llm.model_dump()
    data["recall"]["mode"] = "ifm"
    profiles = Providers.model_validate(data)
    client = build_llm_client(profiles.select("recall"), load_secrets().api_key("planner"))
    report = asyncio.run(evaluate(client, profiles))
    print(json.dumps(report, indent=2, default=str, allow_nan=False))
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
