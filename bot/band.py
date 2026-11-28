from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from typing import Mapping, Optional, Sequence

from bot.shapes import (
    Bar,
    BandAction,
    BandBacktest,
    BandPlan,
    BandState,
    BandSweep,
    BandSweepBuy,
    BandTrade,
    BandTransfer,
)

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


def sweep_amount(eligible: float, cash: float, sweep: BandSweep) -> float:
    """Dollars to move out: a share of the new gains, limited to cash above the floor."""
    return max(0.0, min(eligible * sweep.pct, cash - sweep.floor))


class _LongTerm:
    """Holdings bought with swept cash. They are only ever bought, never sold."""

    def __init__(self, sweep: BandSweep, bars: Mapping[str, Sequence[Bar]], cost_rate: float) -> None:
        self.symbols = sweep.symbols
        self.cost_rate = cost_rate
        self.days: dict[str, list[str]] = {}
        self.opens: dict[str, dict[str, float]] = {}
        self.closes: dict[str, list[float]] = {}
        for symbol in self.symbols:
            series = _daily(bars.get(symbol, ()))
            self.days[symbol] = [_day(b) for b in series]
            self.opens[symbol] = {_day(b): b.open for b in series}
            self.closes[symbol] = [b.close for b in series]
        self.shares = dict.fromkeys(self.symbols, 0.0)
        self.waiting = dict.fromkeys(self.symbols, 0.0)
        self.buys: list[BandSweepBuy] = []

    def receive(self, dollars: float) -> None:
        for symbol in self.symbols:
            self.waiting[symbol] += dollars / len(self.symbols)

    def buy_at_open(self, day: str) -> None:
        # A symbol with no bar today keeps its dollars waiting, so none are dropped.
        for symbol in self.symbols:
            dollars = self.waiting[symbol]
            price = self.opens[symbol].get(day)
            if dollars <= _EPS or price is None or price <= 0:
                continue
            notional = dollars / (1 + self.cost_rate)
            shares = notional / price
            self.shares[symbol] += shares
            self.waiting[symbol] = 0.0
            self.buys.append(BandSweepBuy(day, symbol, dollars, price, shares, dollars - notional))

    def value(self, day: str) -> float:
        total = 0.0
        for symbol in self.symbols:
            total += self.waiting[symbol]
            seen = bisect_right(self.days[symbol], day)
            if seen and self.shares[symbol]:
                total += self.shares[symbol] * self.closes[symbol][seen - 1]
        return total


def backtest(
    bars: Sequence[Bar],
    plan: BandPlan,
    trend_bars: Optional[Sequence[Bar]] = None,
    sweep_bars: Optional[Mapping[str, Sequence[Bar]]] = None,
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
    sweep = plan.sweep
    if sweep is not None:
        if sweep_bars is None:
            raise ValueError("a plan with a sweep needs the long-term symbols' daily bars")
        if not sweep.symbols:
            raise ValueError("a sweep needs at least 1 long-term symbol")
        if not 0 < sweep.pct <= 1 or sweep.floor < 0:
            raise ValueError("sweep share must be above 0 and at most 1, and the cash floor must not be negative")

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
    long_term = _LongTerm(sweep, sweep_bars or {}, plan.cost_bps / 10_000.0) if sweep is not None else None
    held: list[float] = []
    transfers: list[BandTransfer] = []
    moved = 0.0
    high = plan.target + plan.cash
    for i, bar in enumerate(series):
        day = _day(bar)
        if i == 0:
            action = decide(state.shares * bar.close, plan, flag(day))
            state = replace(state, pending=action)
        else:
            if sweep is not None and long_term is not None:
                # A quarter's last close is only known once the next quarter's first bar
                # arrives, so the cash moves at this open, sized on that close.
                if _quarter(day) != _quarter(days[-1]):
                    gained = equity[-1] + moved
                    eligible = max(0.0, gained - high)
                    high = max(high, gained)
                    dollars = sweep_amount(eligible, state.cash, sweep)
                    if dollars > _EPS:
                        capped = dollars < eligible * sweep.pct - _EPS
                        transfers.append(BandTransfer(day, days[-1], eligible, dollars, capped))
                        state = replace(state, cash=state.cash - dollars)
                        moved += dollars
                        long_term.receive(dollars)
                long_term.buy_at_open(day)
            state, trade = step(state, bar, flag(day), plan)
            if trade is not None:
                trades.append(trade)
        days.append(day)
        equity.append(state.cash + state.shares * bar.close)
        positions.append(state.shares * bar.close)
        cash_by_day.append(state.cash)
        assert state.pending is not None
        actions.append(state.pending)
        held.append(long_term.value(day) if long_term is not None else 0.0)

    total = [e + h for e, h in zip(equity, held)]
    hold = tuple(shares0 * b.close + plan.cash for b in series)
    invested_shares = (plan.target + plan.cash) / open0
    invested = tuple(invested_shares * b.close for b in series)
    dd, peak_day, trough_day = _drawdown(days, total)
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
        final_value=total[-1],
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
        long_term=tuple(held),
        transfers=tuple(transfers),
        sweep_buys=tuple(long_term.buys) if long_term is not None else (),
        final_long_term=held[-1],
    )


def _day(bar: Bar) -> str:
    return bar.timestamp_utc.date().isoformat()


def _quarter(day: str) -> tuple[int, int]:
    return int(day[:4]), (int(day[5:7]) - 1) // 3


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
