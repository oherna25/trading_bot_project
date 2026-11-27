from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from typing import Optional, Sequence

from bot.shapes import Bar, BandAction, BandBacktest, BandPlan, BandState, BandTrade

_EPS = 1e-9


def sma(values: Sequence[float], n: int) -> Optional[float]:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def strong_trend(closes: Sequence[float], fast: int, slow: int) -> bool:
    if len(closes) < slow:
        return False
    fast_avg = sma(closes, fast)
    slow_avg = sma(closes, slow)
    if fast_avg is None or slow_avg is None:
        return False
    return closes[-1] > fast_avg and fast_avg > slow_avg


def levels(plan: BandPlan) -> tuple[float, float, float]:
    return (
        plan.target * (1 - plan.band_pct),
        plan.target * (1 + plan.band_pct),
        plan.target * (1 + plan.trend_band_pct),
    )


def decide(position_value: float, plan: BandPlan, strong: bool) -> BandAction:
    buy_level, trim_level, trend_trim_level = levels(plan)
    if position_value <= buy_level:
        return BandAction("buy", buy_level, strong)
    upper = trend_trim_level if strong else trim_level
    return BandAction("trim" if position_value >= upper else "hold", upper, strong)


def fill(
    state: BandState, action: BandAction, open_price: float, day: str, plan: BandPlan
) -> tuple[BandState, Optional[BandTrade]]:
    cleared = replace(state, pending=None)
    if action.kind == "hold":
        return cleared, None
    c = plan.cost_bps / 10_000.0
    value = state.shares * open_price
    # A pending buy or trim is sized at the open and returns the position to
    # the target from whichever side the gap left it.
    gap = plan.target - value
    if abs(gap) <= _EPS:
        return cleared, None
    if gap > 0:
        notional = min(gap, state.cash / (1 + c))
        if notional <= 0:
            return cleared, None
        cost = notional * c
        shares = notional / open_price
        trade = BandTrade(day, "buy", notional, open_price, shares, cost, notional < gap - _EPS)
        return BandState(state.shares + shares, max(0.0, state.cash - notional - cost)), trade
    notional = -gap
    cost = notional * c
    shares = notional / open_price
    trade = BandTrade(day, "trim", notional, open_price, shares, cost, False)
    return BandState(state.shares - shares, state.cash + notional - cost), trade


def step(
    state: BandState, bar: Bar, strong: bool, plan: BandPlan
) -> tuple[BandState, Optional[BandTrade]]:
    trade: Optional[BandTrade] = None
    if state.pending is not None:
        state, trade = fill(state, state.pending, bar.open, _day(bar), plan)
    action = decide(state.shares * bar.close, plan, strong)
    return replace(state, pending=action), trade


def backtest(
    bars: Sequence[Bar], plan: BandPlan, trend_bars: Optional[Sequence[Bar]] = None
) -> BandBacktest:
    series = _daily(bars)
    if not series:
        raise ValueError("a band backtest needs at least 1 daily bar")
    if plan.target <= 0:
        raise ValueError("target must be positive")
    if plan.cash < 0:
        raise ValueError("cash must not be negative")
    if any(b.open <= 0 or b.close <= 0 for b in series):
        raise ValueError("bar prices must be positive")

    use_trend = plan.trend_symbol is not None and trend_bars is not None
    trend_days: list[str] = []
    trend_closes: list[float] = []
    if use_trend:
        assert trend_bars is not None
        for b in _daily(trend_bars):
            trend_days.append(_day(b))
            trend_closes.append(b.close)

    def flag(day: str) -> bool:
        if not use_trend:
            return False
        # bisect_right keeps only trend closes dated on or before the day.
        return strong_trend(trend_closes[: bisect_right(trend_days, day)], plan.fast, plan.slow)

    first = series[0]
    open0 = first.open
    shares0 = plan.target / open0
    state = BandState(shares0, plan.cash)
    days: list[str] = []
    equity: list[float] = []
    positions: list[float] = []
    cash_by_day: list[float] = []
    actions: list[BandAction] = []
    trades: list[BandTrade] = []
    for i, bar in enumerate(series):
        day = _day(bar)
        if i == 0:
            action = decide(state.shares * bar.close, plan, flag(day))
            state = replace(state, pending=action)
        else:
            state, trade = step(state, bar, flag(day), plan)
            if trade is not None:
                trades.append(trade)
        days.append(day)
        equity.append(state.cash + state.shares * bar.close)
        positions.append(state.shares * bar.close)
        cash_by_day.append(state.cash)
        assert state.pending is not None
        actions.append(state.pending)

    hold = tuple(shares0 * b.close + plan.cash for b in series)
    invested_shares = (plan.target + plan.cash) / open0
    invested = tuple(invested_shares * b.close for b in series)
    dd, peak_day, trough_day = _drawdown(days, equity)
    hold_dd, _, _ = _drawdown(days, hold)
    inv_dd, _, _ = _drawdown(days, invested)
    buy_level, trim_level, trend_trim_level = levels(plan)
    return BandBacktest(
        plan=plan,
        first_day=days[0],
        last_day=days[-1],
        days=tuple(days),
        equity=tuple(equity),
        hold_equity=hold,
        invested_equity=invested,
        trades=tuple(trades),
        buys=sum(1 for t in trades if t.kind == "buy"),
        trims=sum(1 for t in trades if t.kind == "trim"),
        cash_short=sum(1 for t in trades if t.cash_short),
        final_value=equity[-1],
        final_cash=state.cash,
        final_position=state.shares * series[-1].close,
        max_drawdown_pct=dd,
        drawdown_peak_day=peak_day,
        drawdown_trough_day=trough_day,
        hold_final=hold[-1],
        hold_max_drawdown_pct=hold_dd,
        invested_final=invested[-1],
        invested_max_drawdown_pct=inv_dd,
        buy_level=buy_level,
        trim_level=trim_level,
        trend_trim_level=trend_trim_level,
        positions=tuple(positions),
        cash_by_day=tuple(cash_by_day),
        actions=tuple(actions),
    )


def _day(bar: Bar) -> str:
    return bar.timestamp_utc.date().isoformat()


def _daily(bars: Sequence[Bar]) -> list[Bar]:
    by_day: dict[str, Bar] = {}
    for b in sorted(bars, key=lambda b: b.timestamp_utc):
        by_day[_day(b)] = b
    return [by_day[d] for d in sorted(by_day)]


def _drawdown(days: Sequence[str], values: Sequence[float]) -> tuple[float, str, str]:
    """Largest peak-to-trough fall as a positive percent, with the two days."""
    peak_i = 0
    worst = 0.0
    best = (days[0], days[0])
    for i, v in enumerate(values):
        if v > values[peak_i]:
            peak_i = i
        fall = (values[peak_i] - v) / values[peak_i] * 100.0
        if fall > worst:
            worst = fall
            best = (days[peak_i], days[i])
    return worst, best[0], best[1]
