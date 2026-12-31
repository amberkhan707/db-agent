"""Optional exhaustive startup and asset-query smoke test. Run with python -m tests.feature_matrix."""
import asyncio
from itertools import product
import json
from time import perf_counter

from langgraph.graph import END, START

from backend.agent import SessionKey
from backend.settings import Features
from tests.unit.test_agent import ASSETS, ASSET_ROW
from tests.unit.test_features import build


TOOL_STEPS = {"recall": "manage_memory", "retrieve": "search_schema",
              "execute": "execute_sql", "remember": "manage_memory"}


async def evaluate():
    start = perf_counter()
    shapes, configurations = set(), set()
    count = 0
    for bits in product((False, True), repeat=len(Features.model_fields)):
        flags = dict(zip(Features.model_fields, bits))
        agent = build(**flags)
        f = agent.features
        assert f.followups == (flags["memory"] and flags["followups"]), flags
        assert f.csv_export == (flags["result_cache"] and flags["csv_export"]), flags
        configurations.add(f)

        steps = ["route", "plan", "ground", "validate_sql", "execute", "publish"]
        if f.retrieval:
            steps.insert(1, "retrieve")
        if f.sql_generator:
            steps.insert(steps.index("validate_sql"), "generate")
        if f.summarizer:
            steps.append("summarize")
        if f.memory:
            steps.insert(1, "recall")
        assert set(agent.workflow.get_graph().nodes) == {START, END, *steps}, flags
        shapes.add(tuple(steps))

        answer = await agent.ask(ASSETS, session=SessionKey.new() if f.memory else None)
        if f.memory:
            steps.append("remember")
        assert answer.status == "ok" and answer.verification.outcome == "grounded", flags
        assert answer.preview.rows == (ASSET_ROW,) and answer.steps == tuple(steps), flags
        assert bool(answer.summary) == f.summarizer and bool(answer.revision) == f.memory, flags
        assert bool(answer.preview.result_id) == f.result_cache and bool(answer.preview.csv_bytes) == f.csv_export, flags
        assert [c.purpose for c in answer.calls] == list(agent.clients), flags
        tools = [TOOL_STEPS[step] for step in steps if step in TOOL_STEPS]
        assert [t.tool for t in answer.tools] == tools, flags
        if agent.results:
            agent.results.clear_owner(answer.owner)
        count += 1
    return {"flag_combinations": count, "effective_configurations": len(configurations),
            "graph_shapes": len(shapes), "elapsed_seconds": round(perf_counter() - start, 2), "pass": True}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(evaluate()), indent=2))
