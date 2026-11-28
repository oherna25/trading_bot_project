from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from bot.band import backtest, decide, fill, levels, sma, step, strong_trend, sweep_amount
from bot.shapes import BandAction, BandPlan, BandState, BandSweep, BandTransfer, Bar

START = datetime(2025, 1, 2, tzinfo=timezone.utc)


def bar(i: int, open_: float, close: float) -> Bar:
    return Bar("1d", START + timedelta(days=i), open_, max(open_, close), min(open_, close), close, 1000.0)


def flat_bars(closes: list[float]) -> list[Bar]:
    return [bar(i, c, c) for i, c in enumerate(closes)]


PLAN = BandPlan("SPY", 5000.0, 5000.0)
FREE = BandPlan("SPY", 5000.0, 5000.0, cost_bps=0.0)


def holding(value: float, cash: float = 5000.0) -> BandState:
    return BandState(shares=value, cash=cash)


def test_sma_needs_n_values() -> None:
    assert sma([1.0, 2.0, 3.0], 4) is None
    assert sma([1.0, 2.0, 3.0, 5.0], 2) == 4.0


def test_strong_trend_cases() -> None:
    rising = [float(i) for i in range(1, 11)]
    assert strong_trend(rising, 3, 5)
    assert not strong_trend(rising[:4], 3, 5)
    assert not strong_trend(rising + [1.0], 3, 5)  # last close under the fast average
    falling = [float(i) for i in range(10, 0, -1)]
    assert not strong_trend(falling[:-1] + [falling[-2] + 5], 3, 5)  # above fast, fast under slow
    assert not strong_trend([5.0] * 10, 3, 5)


def test_levels() -> None:
    assert levels(PLAN) == pytest.approx((4500.0, 5500.0, 7500.0))


def test_hold_inside_band() -> None:
    assert decide(5180.0, PLAN, False).kind == "hold"


def test_buy_boundary_and_any_market() -> None:
    assert decide(4500.0, PLAN, False).kind == "buy"
    assert decide(4501.0, PLAN, False).kind == "hold"
    assert decide(4500.0, PLAN, True).kind == "buy"


def test_trim_in_ordinary_market() -> None:
    assert decide(5500.0, PLAN, False).kind == "trim"
    assert decide(5499.0, PLAN, False).kind == "hold"


def test_strong_trend_widens_trim() -> None:
    assert decide(5600.0, PLAN, True).kind == "hold"
    assert decide(7500.0, PLAN, True).kind == "trim"


def test_buy_fill_sizes_at_next_open() -> None:
    action = decide(4500.0, PLAN, False)
    state, trade = fill(holding(4400.0), action, 1.0, "2025-01-03", PLAN)
    assert trade is not None and trade.kind == "buy"
    assert trade.dollars == pytest.approx(600.0)
    assert not trade.cash_short
    assert state.cash == pytest.approx(5000.0 - 600.0 * 1.001)
    assert state.shares == pytest.approx(5000.0)
    assert state.pending is None


def test_trim_fill_sizes_at_next_open() -> None:
    action = decide(5500.0, PLAN, False)
    state, trade = fill(holding(5600.0), action, 1.0, "2025-01-03", PLAN)
    assert trade is not None and trade.kind == "trim"
    assert trade.dollars == pytest.approx(600.0)
    assert state.cash == pytest.approx(5000.0 + 600.0 * 0.999)
    assert state.shares == pytest.approx(5000.0)


def test_buy_limited_by_cash() -> None:
    action = BandAction("buy", 4500.0, False)
    state, trade = fill(holding(4400.0, cash=200.0), action, 1.0, "d", PLAN)
    assert trade is not None and trade.cash_short
    assert trade.dollars == pytest.approx(200.0 / 1.001)
    assert state.cash >= 0.0
    assert state.cash == pytest.approx(0.0, abs=1e-9)


def test_buy_with_no_cash_is_no_trade() -> None:
    action = BandAction("buy", 4500.0, False)
    state, trade = fill(holding(4400.0, cash=0.0), action, 1.0, "d", PLAN)
    assert trade is None and state.cash == 0.0


def test_pending_order_at_target_is_no_trade_and_hold_never_trades() -> None:
    buy = BandAction("buy", 4500.0, False)
    trim = BandAction("trim", 5500.0, False)
    hold = BandAction("hold", 5500.0, False)
    assert fill(holding(5000.0), buy, 1.0, "d", PLAN)[1] is None
    assert fill(holding(5000.0), trim, 1.0, "d", PLAN)[1] is None
    state, trade = fill(holding(5285.0), hold, 1.0, "d", PLAN)
    assert trade is None and state.shares == 5285.0 and state.pending is None


def test_pending_buy_trims_back_when_the_open_gaps_above_target() -> None:
    buy = BandAction("buy", 4500.0, False)
    state, trade = fill(holding(5285.0), buy, 1.0, "d", PLAN)
    assert trade is not None and trade.kind == "trim"
    assert trade.dollars == pytest.approx(285.0) and not trade.cash_short
    assert state.shares == pytest.approx(5000.0)
    assert state.cash == pytest.approx(5000.0 + 285.0 * 0.999)


def test_pending_trim_buys_back_when_the_open_gaps_below_target() -> None:
    trim = BandAction("trim", 5500.0, False)
    state, trade = fill(holding(4700.0), trim, 1.0, "d", PLAN)
    assert trade is not None and trade.kind == "buy"
    assert trade.dollars == pytest.approx(300.0) and not trade.cash_short
    assert state.shares == pytest.approx(5000.0)
    assert state.cash == pytest.approx(5000.0 - 300.0 * 1.001)
    short, short_trade = fill(holding(4700.0, cash=100.0), trim, 1.0, "d", PLAN)
    assert short_trade is not None and short_trade.kind == "buy" and short_trade.cash_short
    assert short_trade.dollars == pytest.approx(100.0 / 1.001)
    assert short.cash == pytest.approx(0.0, abs=1e-9)


def test_trend_loss_triggers_trim() -> None:
    plan = BandPlan("SPY", 5000.0, 5000.0, fast=3, slow=5)
    closes = [float(i) for i in range(1, 11)]
    assert strong_trend(closes, 3, 5)
    state = holding(6200.0)
    day = bar(0, 1.0, 1.0)
    state, trade = step(state, day, strong_trend(closes, 3, 5), plan)
    assert trade is None and state.pending is not None and state.pending.kind == "hold"
    broken = closes + [1.0]
    assert not strong_trend(broken, 3, 5)
    state, trade = step(state, bar(1, 1.0, 1.0), strong_trend(broken, 3, 5), plan)
    assert trade is None and state.pending is not None and state.pending.kind == "trim"
    state, trade = step(state, bar(2, 1.0, 1.0), False, plan)
    assert trade is not None and trade.kind == "trim"
    assert trade.dollars == pytest.approx(1200.0)


def wobble(n: int, seed: int = 7) -> list[Bar]:
    rng = random.Random(seed)
    price = 100.0
    out = []
    for i in range(n):
        open_ = price * (1 + rng.uniform(-0.01, 0.01))
        price = open_ * (1 + rng.uniform(-0.03, 0.03))
        out.append(bar(i, open_, price))
    return out


def test_no_lookahead() -> None:
    plan = BandPlan("SPY", 5000.0, 5000.0, trend_symbol="QQQ", fast=3, slow=8)
    bars = wobble(80)
    trend = wobble(80, seed=11)
    base = backtest(bars, plan, trend)
    last = bars[-1]
    changed = bars[:-1] + [bar(79, last.open * 0.5, last.close * 2.0)]
    other = backtest(changed, plan, trend)
    assert base.equity[:-1] == other.equity[:-1]
    assert [t for t in base.trades if t.day < base.last_day] == [t for t in other.trades if t.day < other.last_day]


def test_trend_alignment_ignores_future_trend_bars() -> None:
    plan = BandPlan("SPY", 5000.0, 5000.0, trend_symbol="QQQ", fast=3, slow=8)
    bars = wobble(40)
    trend = wobble(60, seed=3)
    assert backtest(bars, plan, trend) == backtest(bars, plan, trend[:40])


def test_equity_equals_cash_plus_position_every_day() -> None:
    bars = wobble(120)
    plan = BandPlan("SPY", 5000.0, 2000.0)
    result = backtest(bars, plan)
    cash = plan.cash
    shares = plan.target / bars[0].open
    trades = {t.day: t for t in result.trades}
    for b, day, eq in zip(bars, result.days, result.equity):
        t = trades.get(day)
        if t is not None:
            if t.kind == "buy":
                shares += t.shares
                cash -= t.dollars + t.cost
            else:
                shares -= t.shares
                cash += t.dollars - t.cost
        assert cash >= 0.0
        assert eq == pytest.approx(cash + shares * b.close)


def test_flat_series_has_no_trades() -> None:
    result = backtest(flat_bars([100.0] * 12), BandPlan("SPY", 5000.0, 5000.0, cost_bps=0.0))
    assert result.trades == ()
    assert set(result.equity) == {10000.0}


def test_benchmarks() -> None:
    bars = [bar(0, 100.0, 101.0), bar(1, 102.0, 110.0), bar(2, 108.0, 95.0)]
    result = backtest(bars, PLAN)
    shares = 5000.0 / 100.0
    assert result.hold_equity == pytest.approx(tuple(shares * b.close + 5000.0 for b in bars))
    assert result.invested_equity == pytest.approx(tuple(10000.0 / 100.0 * b.close for b in bars))
    assert result.hold_final == result.hold_equity[-1]
    assert result.invested_final == result.invested_equity[-1]


def test_drawdown_hand_computed() -> None:
    wide = BandPlan("SPY", 5000.0, 5000.0, band_pct=10.0, trend_band_pct=10.0)
    closes = [100.0, 110.0, 90.0, 95.0, 80.0, 120.0]
    result = backtest(flat_bars(closes), wide)
    assert result.trades == ()
    assert result.equity == pytest.approx((10000.0, 10500.0, 9500.0, 9750.0, 9000.0, 11000.0))
    assert result.max_drawdown_pct == pytest.approx(1500.0 / 10500.0 * 100)
    assert result.drawdown_peak_day == "2025-01-03"
    assert result.drawdown_trough_day == "2025-01-06"
    assert result.invested_max_drawdown_pct == pytest.approx(3000.0 / 11000.0 * 100)
    assert result.hold_max_drawdown_pct == pytest.approx(result.max_drawdown_pct)


def test_trade_counts() -> None:
    result = backtest(wobble(200), BandPlan("SPY", 5000.0, 1000.0))
    assert result.buys == sum(1 for t in result.trades if t.kind == "buy")
    assert result.trims == sum(1 for t in result.trades if t.kind == "trim")
    assert result.buys + result.trims == len(result.trades)
    assert result.cash_short == sum(1 for t in result.trades if t.cash_short)


def test_long_decline_exhausts_cash() -> None:
    closes = [100.0 * 0.9**i for i in range(30)]
    result = backtest(flat_bars(closes), PLAN)
    assert result.cash_short == 1
    assert result.trades[-1].cash_short
    assert result.final_cash == pytest.approx(0.0, abs=1e-9)
    assert min(result.equity) > 0


def test_unsorted_and_duplicate_bars_are_normalised() -> None:
    bars = flat_bars([100.0, 101.0, 102.0, 103.0])
    shuffled = [bars[2], bars[0], bars[3], bars[1], bars[1]]
    assert backtest(shuffled, PLAN).equity == backtest(bars, PLAN).equity


def test_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        backtest([], PLAN)
    with pytest.raises(ValueError):
        backtest(flat_bars([100.0, 101.0]), BandPlan("SPY", 0.0, 100.0))
    with pytest.raises(ValueError):
        backtest(flat_bars([100.0, 0.0]), PLAN)
    with pytest.raises(ValueError):
        backtest(flat_bars([100.0, 101.0]), BandPlan("SPY", 5000.0, -1.0))
    assert backtest(flat_bars([100.0, 101.0]), BandPlan("SPY", 5000.0, 0.0)).final_cash == 0.0


def test_a_single_bar_opens_the_position_and_records_the_decision() -> None:
    result = backtest(flat_bars([100.0]), PLAN)
    assert result.days == result.days[:1] and not result.trades
    assert result.positions == (pytest.approx(PLAN.target),)
    assert result.cash_by_day == (PLAN.cash,)
    assert [a.kind for a in result.actions] == ["hold"]


def test_per_day_series_line_up_with_equity() -> None:
    result = backtest(flat_bars([100.0, 80.0, 80.0, 130.0, 130.0]), PLAN)
    assert len(result.actions) == len(result.positions) == len(result.cash_by_day) == len(result.days)
    for value, position, cash in zip(result.equity, result.positions, result.cash_by_day):
        assert value == pytest.approx(position + cash)


# START is 2025-01-02 and bars are one per calendar day, so index 88 is 2025-03-31,
# index 89 is 2025-04-01, and index 180 is 2025-07-01.
QUARTER_END, NEXT_QUARTER = 88, 89


def gain_then_flat(n: int = 100) -> list[Bar]:
    """One jump from 100 to 140 trims $2,000 into cash, then nothing moves."""
    return [bar(0, 100.0, 100.0)] + [bar(i, 140.0, 140.0) for i in range(1, n)]


def swept(symbols: tuple[str, ...] = ("VTI",), floor: float = 5000.0, cost_bps: float = 0.0) -> BandPlan:
    return BandPlan("SPY", 5000.0, 5000.0, cost_bps=cost_bps, sweep=BandSweep(symbols, 0.25, floor))


def test_sweep_amount_matches_the_two_worked_examples() -> None:
    sweep = BandSweep(("VTI",), 0.25, 5000.0)
    assert sweep_amount(2000.0, 9000.0, sweep) == pytest.approx(500.0)
    assert sweep_amount(2000.0, 5100.0, sweep) == pytest.approx(100.0)
    assert sweep_amount(2000.0, 4000.0, sweep) == 0.0
    assert sweep_amount(0.0, 9000.0, sweep) == 0.0


def test_no_sweep_leaves_the_result_as_it_was() -> None:
    result = backtest(wobble(200), PLAN)
    assert result.transfers == () and result.sweep_buys == ()
    assert set(result.long_term) == {0.0}
    assert result.total_equity == result.equity
    assert result.final_value == result.equity[-1]


def test_quarter_end_gain_moves_a_quarter_of_it_at_the_next_open() -> None:
    result = backtest(gain_then_flat(), swept(), sweep_bars={"VTI": flat_bars([50.0] * 100)})
    assert result.transfers == (BandTransfer("2025-04-01", "2025-03-31", 2000.0, 500.0, False),)
    assert result.cash_by_day[QUARTER_END] == pytest.approx(7000.0)
    assert result.cash_by_day[NEXT_QUARTER] == pytest.approx(6500.0)
    assert result.long_term[QUARTER_END] == 0.0
    assert result.long_term[NEXT_QUARTER] == pytest.approx(500.0)
    (buy,) = result.sweep_buys
    assert (buy.day, buy.symbol, buy.price) == ("2025-04-01", "VTI", 50.0)
    assert buy.shares == pytest.approx(10.0)
    # Moving cash is not a loss: the whole account is worth the same before and after.
    assert result.total_equity[NEXT_QUARTER] == pytest.approx(result.total_equity[QUARTER_END])
    assert result.max_drawdown_pct == pytest.approx(0.0)
    assert result.final_value == pytest.approx(12000.0)


def test_sweep_only_spends_cash_above_the_floor() -> None:
    result = backtest(gain_then_flat(), swept(floor=6900.0), sweep_bars={"VTI": flat_bars([50.0] * 100)})
    assert result.transfers == (BandTransfer("2025-04-01", "2025-03-31", 2000.0, 100.0, True),)
    assert min(result.cash_by_day[NEXT_QUARTER:]) == pytest.approx(6900.0)


def test_no_new_high_means_no_second_transfer() -> None:
    result = backtest(gain_then_flat(190), swept(), sweep_bars={"VTI": flat_bars([50.0] * 190)})
    assert [t.day for t in result.transfers] == ["2025-04-01"]


def test_a_capped_quarter_still_raises_the_high() -> None:
    # The first quarter's gain is counted even though no cash was spare, so it is not swept later.
    result = backtest(gain_then_flat(190), swept(floor=7000.0), sweep_bars={"VTI": flat_bars([50.0] * 190)})
    assert result.transfers == ()


def test_sweep_splits_evenly_and_charges_cost() -> None:
    bars = {"VTI": flat_bars([50.0] * 100), "VXUS": flat_bars([25.0] * 100)}
    result = backtest(gain_then_flat(), swept(("VTI", "VXUS"), cost_bps=100.0), sweep_bars=bars)
    (transfer,) = result.transfers
    assert [(b.symbol, b.dollars) for b in result.sweep_buys] == [
        ("VTI", pytest.approx(transfer.dollars / 2)), ("VXUS", pytest.approx(transfer.dollars / 2)),
    ]
    for buy in result.sweep_buys:
        assert buy.shares * buy.price + buy.cost == pytest.approx(buy.dollars)
        assert buy.cost == pytest.approx(buy.shares * buy.price * 0.01)


def test_swept_dollars_wait_when_the_holding_has_no_bar_that_day() -> None:
    vti = [b for i, b in enumerate(flat_bars([50.0] * 100)) if i != NEXT_QUARTER]
    result = backtest(gain_then_flat(), swept(), sweep_bars={"VTI": vti})
    assert result.long_term[NEXT_QUARTER] == pytest.approx(500.0)
    assert [b.day for b in result.sweep_buys] == ["2025-04-02"]
    never = backtest(gain_then_flat(), swept(), sweep_bars={})
    assert never.sweep_buys == () and never.final_long_term == pytest.approx(500.0)


def test_long_term_holdings_are_never_sold_to_fund_a_dip() -> None:
    crash = gain_then_flat(95) + [bar(i, 140.0 * 0.8 ** (i - 94), 140.0 * 0.8 ** (i - 94)) for i in range(95, 125)]
    result = backtest(crash, swept(), sweep_bars={"VTI": flat_bars([50.0] * 125)})
    assert result.cash_short > 0
    assert result.final_long_term == pytest.approx(500.0)
    assert len(result.sweep_buys) == 1


def test_sweep_has_no_lookahead_across_the_quarter_boundary() -> None:
    bars = wobble(200)
    plan = BandPlan("SPY", 5000.0, 5000.0, sweep=BandSweep(("VTI",), 0.25, 1000.0))
    held = {"VTI": wobble(200, seed=5)}
    full = backtest(bars, plan, sweep_bars=held)
    assert full.transfers
    for n in (QUARTER_END, NEXT_QUARTER, NEXT_QUARTER + 1, 181, 182):
        part = backtest(bars[:n], plan, sweep_bars=held)
        assert part.equity == full.equity[:n]
        assert part.long_term == full.long_term[:n]
        assert part.cash_by_day == full.cash_by_day[:n]
        assert part.transfers == tuple(t for t in full.transfers if t.day <= part.last_day)


def test_sweep_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        backtest(gain_then_flat(), swept())
    with pytest.raises(ValueError):
        backtest(gain_then_flat(), swept(symbols=()), sweep_bars={})
    with pytest.raises(ValueError):
        backtest(gain_then_flat(), BandPlan("SPY", 5000.0, 5000.0, sweep=BandSweep(("VTI",), 1.5)), sweep_bars={})
