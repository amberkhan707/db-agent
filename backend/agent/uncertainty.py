"""User-facing caveats based on verified evidence, independent of the summarizer."""
from datetime import datetime
import re

from backend.agent.queries import Grounding, UnreliableResult
from backend.agent.reconciliation import Totals
from backend.database.catalog import Rules
from backend.tools.historian import TableResult


def evidence_notes(g: Grounding, table: TableResult, control: Totals | None, *, prior: TableResult | None,
                   now: datetime, question: str, rules: Rules, fixture: bool) -> list[str]:
    notes = []
    if control and control.samples > control.present:
        notes.append(f"{control.samples - control.present} of {control.samples} recorded values are missing.")
    reference = now.replace(tzinfo=None)
    if control and control.newest and datetime.fromisoformat(control.newest) > reference:
        raise UnreliableResult("future_sample")
    if not table.rows:
        return notes
    if "quality" in table.columns or control:
        missing = (control.samples - control.qualities if control else
                   sum(row[table.columns.index("quality")] is None for row in table.rows))
        if missing:
            notes.append(f"Quality codes are missing for {missing} samples.")
        notes.append("Quality codes have no confirmed good/bad mapping. No quality filter was applied.")
    if "record_timestamp" not in table.columns:
        return notes
    current = g.plan.intent == "snapshot" or (
        (not g.window or g.window.end >= reference) and re.search(r"\b(?:latest|current|now)\b", question, re.I))
    columns = table.columns
    clock = columns.index("record_timestamp")
    times = [datetime.fromisoformat(r[clock]) for r in table.rows]
    if max(times) > reference:
        raise UnreliableResult("future_sample")
    if g.plan.intent == "snapshot":
        notes.append(f"Snapshot timestamps span {min(times)} to {max(times)} IST. Freshness is unconfirmed.")
        return notes
    if g.plan.intent not in {"readings", "compare", "setpoint", "transitions"}:
        return notes
    unknown, stale, gaps = 0, 0, 0
    for signal in g.signals:
        stamps = [t for t, row in zip(times, table.rows)
                  if row[columns.index("asset_id")] == signal.asset_id
                  and row[columns.index("measurement_id")] == signal.measurement_id]
        if not stamps:
            unknown += 1
            continue
        periodic = fixture or signal.measurement_id in rules.verified_periodic_ids
        cadence = signal.interval_seconds if periodic else None
        timeout = signal.stale_timeout if fixture or signal.measurement_id in rules.verified_timeout_seconds_ids else None
        if cadence and cadence > 0:
            if g.plan.intent == "transitions":
                # A missing prefix or tail can hide an entire OFF → ON cycle.
                end = min(reference, g.window.end)
                if ((end - stamps[0]).total_seconds() > cadence
                        or (stamps[-1] - g.window.start).total_seconds() >= cadence):
                    raise UnreliableResult("incomplete_history")
                if prior and prior.rows:
                    stamps.append(datetime.fromisoformat(prior.rows[0][0]))
            gaps += sum((later - earlier).total_seconds() > cadence for later, earlier in zip(stamps, stamps[1:]))
            if not timeout or timeout <= 0:
                timeout = cadence * rules.periodic_stale_intervals
        if not timeout or timeout <= 0:
            unknown += 1
        elif (reference - stamps[0]).total_seconds() > timeout:
            stale += 1
    if gaps:
        if g.plan.intent == "transitions":
            raise UnreliableResult("incomplete_history")
        notes.append(f"Found {gaps} gaps longer than the confirmed sampling interval. Only recorded samples are shown.")
    if current:
        notes.append(f"Latest returned timestamp is {max(times)} IST.")
        if stale:
            notes.append(f"Stale data for {stale} signals. These readings may no longer reflect current conditions.")
        if unknown or not g.signals:
            notes.append("Freshness is unconfirmed for one or more signals.")
    return notes
