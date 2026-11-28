"""Which stored daily histories a band plan reads."""

from __future__ import annotations

from typing import Optional

from bot.shapes import BandPlan, Bar
from bot.store import SnapshotStore


def plan_symbols(plan: BandPlan) -> list[str]:
    """Every symbol the plan needs history for, traded symbol first, without repeats."""
    names = [plan.symbol, plan.trend_symbol, *(plan.sweep.symbols if plan.sweep else ())]
    return list(dict.fromkeys(name for name in names if name))


def sweep_history(plan: BandPlan, store: SnapshotStore) -> Optional[dict[str, list[Bar]]]:
    """Stored history per long-term symbol. None when one is missing, empty when the sweep is off."""
    if plan.sweep is None:
        return {}
    held = {symbol: store.read_history(symbol) for symbol in plan.sweep.symbols}
    return held if all(held.values()) else None
