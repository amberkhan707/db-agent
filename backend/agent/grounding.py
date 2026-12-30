"""Resolve plan references against the clock and the approved historian."""
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Callable

from backend.agent.plan import Clarify, Plan, Window, time_window
from backend.agent.queries import Grounding, contract
from backend.database.catalog import Rules
from backend.tools import Asset, Measurement


@dataclass
class Grounder:
    rules: Rules
    now: datetime
    fixture: bool
    tool: Callable
    notes: list[str]

    async def resolve(self, plan: Plan, question: str, sources: tuple[str, ...]) -> Grounding:
        plan = Plan.model_validate(plan)
        window = self.resolve_window(plan, question)
        assets = await self.resolve_assets(plan)
        signals = await self.resolve_signals(plan, assets, question)
        return contract(plan, sources, window, assets, signals, question, self.fixture)

    def resolve_window(self, plan: Plan, q: str) -> Window | None:
        window = None
        if plan.intent not in {"assets", "snapshot"}:
            window = time_window(q, self.now, self.rules)
            if window.assumed_today:
                self.notes.append(f"No date supplied. Using today, {window.start.date()} IST.")
            self.notes.append(f"IST range [{window.start.isoformat(' ')}, {window.end.isoformat(' ')}).")
        if plan.intent == "alarms":
            self.notes.append("Using alarm event occurrences, separately from notifications.")
        if plan.intent == "status" and self.fixture:
            self.notes.append("Using the latest recorded asset status in the fixture window.")
        return window

    async def resolve_assets(self, plan: Plan) -> tuple[Asset, ...]:
        assets = []
        for mention in plan.assets:
            match = await self.tool("resolve_asset", query=mention)
            if not isinstance(match.selected, Asset):
                raise Clarify("I could not identify a unique asset. What is its exact name or alias?")
            assets.append(match.selected)
        return tuple(assets)

    async def resolve_signals(self, plan: Plan, assets: tuple[Asset, ...], q: str) -> tuple[Measurement, ...]:
        signals = []
        lookups = []
        if plan.intent == "transitions":
            if not self.fixture and "running" not in q.casefold():
                raise Clarify("Which mapped discrete signal should I use to count OFF to ON changes?")
            lookups = [(assets[0], "running")]
        elif plan.intent == "setpoint":
            if not self.fixture and not re.search("active power", q, re.I):
                raise Clarify("Which measured signal and setpoint should I compare?")
            lookups = [(assets[0], "active power setpoint"), (assets[0], "active power")]
            self.notes.append("Comparing asset-level active power setpoint with measured power at exact timestamps.")
        elif plan.signal:
            lookups = [(asset, plan.signal) for asset in assets]
        for asset, name in lookups:
            match = await self.tool("resolve_measurement", asset_id=asset.asset_id, query=name)
            signal = match.selected
            if not isinstance(signal, Measurement) or signal.asset_type_seq != asset.asset_type_seq:
                raise Clarify("I could not verify one signal and its unit. Which exact measurement should I use?")
            signals.append(signal)
        if signals:
            self.notes.append("Signal units: " + ", ".join(dict.fromkeys(m.uom for m in signals)) + ".")
        return tuple(signals)
