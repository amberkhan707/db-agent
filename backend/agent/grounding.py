"""Resolve plan references against the clock and the approved historian."""
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Callable

from backend.agent.clarification import mapping_choices
from backend.agent.plan import Clarify, Plan, Window, time_window
from backend.agent.queries import Grounding, UnreliableResult, contract
from backend.agent.security import restricted_text
from backend.database.catalog import Rules
from backend.tools import Asset, Measurement
from backend.util.clarification import Choice


@dataclass
class Grounder:
    rules: Rules
    now: datetime
    fixture: bool
    tool: Callable
    notes: list[str]
    selected: Choice | None = None

    async def resolve(self, plan: Plan, question: str, sources: tuple[str, ...]) -> Grounding:
        plan = Plan.model_validate(plan)
        window = self.resolve_window(plan, question)
        assets = await self.resolve_assets(plan)
        selected = self.selected
        if selected and selected.asset_id not in {a.asset_id for a in assets}:
            raise UnreliableResult("mapping_changed")
        signals = await self.resolve_signals(plan, assets, question)
        if selected and selected.measurement_id is not None and not any(
                m.asset_id == selected.asset_id and m.measurement_id == selected.measurement_id for m in signals):
            raise UnreliableResult("mapping_changed")
        return contract(plan, sources, window, assets, signals, question, self.fixture)

    def resolve_window(self, plan: Plan, q: str) -> Window | None:
        window = None
        if plan.intent not in {"assets", "snapshot"}:
            try:
                window = time_window(q, self.now, self.rules)
            except Clarify as exc:
                if exc.slot:
                    raise
                raise Clarify(str(exc), slot="time") from exc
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
        for index, mention in enumerate(plan.assets):
            match = await self.tool("resolve_asset", query=mention)
            if match.status == "incomplete":
                raise UnreliableResult("incomplete_mapping")
            if not isinstance(match.selected, Asset):
                choices = mapping_choices(match)
                prompt = ("Which asset should I use?" if choices else
                          "I could not identify a unique asset. What is its exact name or alias?")
                raise Clarify(prompt, slot="asset", choices=choices, asset_index=index)
            # The ID becomes a filter in the SQL generator's input.
            if restricted_text(match.selected.asset_id):
                raise UnreliableResult("incomplete_mapping")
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
            if match.status == "incomplete" or (signal and signal.asset_type_seq != asset.asset_type_seq):
                raise UnreliableResult("incomplete_mapping")
            if not isinstance(signal, Measurement):
                if not plan.signal:
                    raise UnreliableResult("incomplete_mapping")
                raise Clarify("Which exact measurement should I use?", slot="signal",
                              choices=mapping_choices(match))
            if not signal.uom or restricted_text(signal.uom):
                raise UnreliableResult("incomplete_mapping")
            signals.append(signal)
        if signals:
            self.notes.append("Signal units: " + ", ".join(dict.fromkeys(m.uom for m in signals)) + ".")
        return tuple(signals)
