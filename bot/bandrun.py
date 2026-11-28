"""Daily paper run of the dollar-band rule.

A self-contained simulated ledger. It never builds an intent, never reaches
`submit_paper` or a venue, and has no live path. Each scheduled session
replays the rule over stored daily history from the run's start day and
journals every daily bar it has not journaled yet, exactly once.

Only the plan, the start day, the last journaled day, and the last day
checked against the feed persist. Share
counts are rebuilt by the replay, because Yahoo rescales adjusted prices
after every split and dividend and a saved share count would go stale.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from bot import feeds
from bot.band import backtest
from bot.bandhistory import plan_symbols, sweep_history
from bot.feeds import ET_ZONE, SESSION_CLOSE, FeedContext, ingest_history
from bot.journal import Journal
from bot.shapes import BandBacktest, BandPaperRun, Bar
from bot.store import SnapshotStore

LEDGER_NOTE = "Simulated ledger. No order was placed."


def _eastern(now: datetime) -> datetime:
    return (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(ET_ZONE)


def _day(bar: Bar) -> str:
    return bar.timestamp_utc.date().isoformat()


def last_closed_weekday(now: datetime) -> str:
    """The latest weekday whose 16:00 Eastern close has passed. Holidays are not known here."""
    local = _eastern(now)
    day: date = local.date()
    if local.time() < SESSION_CLOSE:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def start_band_run(store: SnapshotStore, journal: Journal, now: datetime) -> BandPaperRun:
    plan = store.read_band_plan()
    if plan is None:
        raise ValueError("run a backtest first so there is a plan to paper trade")
    if store.read_band_run() is not None:
        raise ValueError("a paper run is already going -- stop it before starting another")
    # The run trades bars dated after the start day, so nothing fills in the past.
    run = BandPaperRun(replace(plan, start=None), _eastern(now).date().isoformat())
    store.save_band_run(run)
    journal.append(
        now,
        "band_paper_started",
        {
            "symbol": run.plan.symbol,
            "trend_symbol": run.plan.trend_symbol,
            "target": run.plan.target,
            "cash": run.plan.cash,
            "band_pct": run.plan.band_pct,
            "trend_band_pct": run.plan.trend_band_pct,
            "fast": run.plan.fast,
            "slow": run.plan.slow,
            "cost_bps": run.plan.cost_bps,
            "sweep_symbols": list(run.plan.sweep.symbols) if run.plan.sweep else [],
            "sweep_pct": run.plan.sweep.pct if run.plan.sweep else None,
            "sweep_floor": run.plan.sweep.floor if run.plan.sweep else None,
            "started_day": run.started_day,
        },
    )
    return run


def stop_band_run(store: SnapshotStore, journal: Journal, now: datetime) -> None:
    run = store.read_band_run()
    if run is None:
        raise ValueError("no paper run is going")
    store.save_band_run(None)
    journal.append(
        now,
        "band_paper_stopped",
        {"symbol": run.plan.symbol, "started_day": run.started_day, "last_day": run.last_day},
    )


def _run_bars(run: BandPaperRun, store: SnapshotStore) -> list[Bar]:
    return [b for b in store.read_history(run.plan.symbol) if _day(b) > run.started_day]


def band_run_result(run: BandPaperRun, store: SnapshotStore) -> Optional[BandBacktest]:
    """Replay the run from stored history only. None until a bar closes after the start day."""
    bars = _run_bars(run, store)
    if not bars:
        return None
    trend = None
    if run.plan.trend_symbol:
        trend = store.read_history(run.plan.trend_symbol)
        if not trend:
            return None
    held = sweep_history(run.plan, store)
    if held is None:
        return None
    # Replay only as far as every long-term symbol reaches, so a sweep is never
    # passed without its purchase and days already journaled stay on the page.
    covered = min((_day(series[-1]) for series in held.values()), default=_day(bars[-1]))
    bars = [b for b in bars if _day(b) <= covered]
    if not bars:
        return None
    return backtest(bars, run.plan, trend, held)


def _fetch_due(run: BandPaperRun, store: SnapshotStore, now: datetime) -> bool:
    expected = last_closed_weekday(now)
    if expected <= max(run.started_day, run.last_day or "", run.checked_day or ""):
        return False
    for symbol in plan_symbols(run.plan):
        history = store.read_history(symbol)
        if not history or _day(history[-1]) < expected:
            return True
    return False


def run_band_paper(
    store: SnapshotStore,
    journal: Journal,
    now: datetime,
    context_factory: Optional[Callable[[str], FeedContext]] = None,
) -> Optional[str]:
    """Advance the paper run by every new closed daily bar. None when nothing is new."""
    run = store.read_band_run()
    if run is None:
        return None
    plan = run.plan
    if _fetch_due(run, store, now):
        factory = context_factory or feeds.live_context
        try:
            for symbol in plan_symbols(plan):
                ingest_history(symbol, store, journal, now, factory)
        except Exception as exc:
            # The transport re-raises some HTTP errors raw. None of them may abort the session.
            journal.append(now, "band_paper_failed", {"symbol": plan.symbol, "error": type(exc).__name__})
            return None
        # One fetch per closed weekday, so a market holiday is not refetched all day.
        run = replace(run, checked_day=last_closed_weekday(now))
        store.save_band_run(run)
    result = band_run_result(run, store)
    if result is None:
        return None
    seen = run.last_day or ""
    fresh = [i for i, day in enumerate(result.days) if day > seen]
    if not fresh:
        return None
    fills = {trade.day: trade for trade in result.trades}
    transfers = {transfer.day: transfer for transfer in result.transfers}
    for i in fresh:
        day = result.days[i]
        if i == 0:
            price = _run_bars(run, store)[0].open
            journal.append(
                now,
                "band_paper_opened",
                {"symbol": plan.symbol, "day": day, "dollars": plan.target, "price": price},
            )
        transfer = transfers.get(day)
        if transfer is not None:
            journal.append(
                now,
                "band_paper_sweep",
                {
                    "symbol": plan.symbol,
                    "day": day,
                    "quarter_end": transfer.quarter_end,
                    "eligible": transfer.eligible,
                    "dollars": transfer.dollars,
                    "capped": transfer.capped,
                },
            )
        for buy in result.sweep_buys:
            if buy.day == day:
                journal.append(
                    now,
                    "band_paper_sweep_buy",
                    {
                        "symbol": buy.symbol,
                        "day": day,
                        "dollars": buy.dollars,
                        "price": buy.price,
                        "cost": buy.cost,
                    },
                )
        trade = fills.get(day)
        if trade is not None:
            journal.append(
                now,
                "band_paper_fill",
                {
                    "symbol": plan.symbol,
                    "day": day,
                    "kind": trade.kind,
                    "dollars": trade.dollars,
                    "price": trade.price,
                    "cost": trade.cost,
                    "cash_short": trade.cash_short,
                },
            )
        action = result.actions[i]
        journal.append(
            now,
            "band_paper_decision",
            {
                "symbol": plan.symbol,
                "day": day,
                "action": action.kind,
                "trigger": action.trigger,
                "strong_trend": action.strong_trend,
                "position": result.positions[i],
                "cash": result.cash_by_day[i],
                "long_term": result.long_term[i],
                "value": result.total_equity[i],
            },
        )
    store.save_band_run(replace(run, last_day=result.days[-1]))
    filled = sum(1 for i in fresh if result.days[i] in fills)
    last = result.actions[-1]
    swept = sum(transfers[result.days[i]].dollars for i in fresh if result.days[i] in transfers)
    kept = f"long-term ${result.final_long_term:,.0f}, " if plan.sweep else ""
    return (
        f"band paper {plan.symbol} {result.last_day}: {len(fresh)} new day(s), {filled} fill(s)"
        + (f", ${swept:,.0f} swept to long-term holdings" if swept else "")
        + f". Position ${result.final_position:,.0f}, cash ${result.final_cash:,.0f}, {kept}"
        f"value ${result.final_value:,.0f}. Rule at the close: {last.kind}. {LEDGER_NOTE}"
    )
