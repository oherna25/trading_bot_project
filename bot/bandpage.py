"""Dollar-band backtest: fetch history, run the rule, parse the form, render /band.

Research only. Nothing here places an order or touches a venue.
"""

from __future__ import annotations

import html
import math
from datetime import date, datetime
from typing import Any, Callable, Mapping, Optional

from bot import feeds
from bot.band import backtest, decide, levels, strong_trend
from bot.bandhistory import plan_symbols, sweep_history
from bot.bandrun import LEDGER_NOTE, band_run_result
from bot.feeds import FeedContext, ingest_history, validate_symbol
from bot.journal import Journal
from bot.shapes import BandAction, BandBacktest, BandPaperRun, BandPlan, BandSweep, BandSweepBuy, Bar
from bot.store import SnapshotStore

BAND_FIELDS = (
    "symbol", "target", "cash", "trend_symbol", "band_pct", "trend_band_pct",
    "fast", "slow", "cost_bps", "start", "sweep_symbols", "sweep_pct", "sweep_floor",
)
MAX_SWEEP_SYMBOLS = 5
MAX_DOLLARS = 1e9
CHART_POINTS = 400
TRADES_SHOWN = 20
CHART_WIDTH = 920
CHART_HEIGHT = 260

_DEFAULTS = BandPlan("", 0.0, 0.0)
_SWEEP_DEFAULTS = BandSweep(())


def _symbol(fields: Mapping[str, Any], name: str, required: bool) -> Optional[str]:
    raw = str(fields.get(name, "") or "").strip()
    if not raw:
        if required:
            raise ValueError(f"{name} is required")
        return None
    return validate_symbol(raw, name)


def _number(
    fields: Mapping[str, Any], name: str, low: float, high: float,
    default: Optional[float] = None, low_open: bool = False, whole: bool = False,
) -> float:
    raw = str(fields.get(name, "") or "").strip().replace(",", "")
    if not raw:
        if default is None:
            raise ValueError(f"{name} is required")
        return default
    bound = f"above {low:g}" if low_open else f"from {low:g}"
    problem = f"{name} must be a {'whole ' if whole else ''}number {bound} up to {high:g}"
    try:
        value = float(raw.lstrip("$"))
    except ValueError:
        raise ValueError(problem) from None
    if not math.isfinite(value) or (whole and not value.is_integer()):
        raise ValueError(problem)
    if value < low or value > high or (low_open and value <= low):
        raise ValueError(problem)
    return value


def _sweep(fields: Mapping[str, Any], symbol: str, cash: float) -> Optional[BandSweep]:
    """The sweep is off until long-term symbols are named. The cash floor defaults to the reserve."""
    raw = fields.get("sweep_symbols", "")
    names = raw if isinstance(raw, (list, tuple)) else str(raw or "").replace(",", " ").split()
    symbols = tuple(dict.fromkeys(validate_symbol(str(name), "sweep_symbols") for name in names))
    if not symbols:
        return None
    if len(symbols) > MAX_SWEEP_SYMBOLS:
        raise ValueError(f"sweep_symbols takes at most {MAX_SWEEP_SYMBOLS} symbols")
    if symbol in symbols:
        raise ValueError("sweep_symbols must not include the traded symbol")
    pct = _number(fields, "sweep_pct", 0.0, 100.0, _SWEEP_DEFAULTS.pct * 100, low_open=True)
    floor = _number(fields, "sweep_floor", 0.0, MAX_DOLLARS, cash)
    return BandSweep(symbols, pct / 100.0, floor)


def parse_band_form(fields: Mapping[str, Any]) -> BandPlan:
    """Validate form or tool input. Percent fields arrive in percent units."""
    symbol = _symbol(fields, "symbol", True)
    assert symbol is not None
    trend_symbol = _symbol(fields, "trend_symbol", False)
    target = _number(fields, "target", 0.0, MAX_DOLLARS, low_open=True)
    cash = _number(fields, "cash", 0.0, MAX_DOLLARS)
    band = _number(fields, "band_pct", 1.0, 50.0, _DEFAULTS.band_pct * 100)
    trend_band = _number(fields, "trend_band_pct", 0.0, 300.0, _DEFAULTS.trend_band_pct * 100, low_open=True)
    if trend_band <= band:
        raise ValueError("trend_band_pct must be above band_pct")
    fast = int(_number(fields, "fast", 2.0, 399.0, float(_DEFAULTS.fast), whole=True))
    slow = int(_number(fields, "slow", 3.0, 400.0, float(_DEFAULTS.slow), whole=True))
    if fast >= slow:
        raise ValueError("fast must be below slow")
    cost = _number(fields, "cost_bps", 0.0, 200.0, _DEFAULTS.cost_bps)
    raw_start = str(fields.get("start", "") or "").strip()
    start: Optional[str] = None
    if raw_start:
        try:
            start = date.fromisoformat(raw_start).isoformat()
        except ValueError:
            raise ValueError("start must be a date like 2020-01-31") from None
    return BandPlan(
        symbol=symbol, target=target, cash=cash, trend_symbol=trend_symbol,
        band_pct=band / 100.0, trend_band_pct=trend_band / 100.0,
        fast=fast, slow=slow, cost_bps=cost, start=start,
        sweep=_sweep(fields, symbol, cash),
    )


def _window(plan: BandPlan, store: SnapshotStore) -> list[Bar]:
    bars = store.read_history(plan.symbol)
    if plan.start:
        bars = [b for b in bars if b.timestamp_utc.date().isoformat() >= plan.start]
    return bars


def band_result(plan: BandPlan, store: SnapshotStore) -> Optional[BandBacktest]:
    """Backtest from stored history only. None when history is missing or too short."""
    bars = _window(plan, store)
    if len(bars) < 2:
        return None
    trend = None
    if plan.trend_symbol:
        trend = store.read_history(plan.trend_symbol)
        if not trend:
            return None
    held = sweep_history(plan, store)
    if held is None:
        return None
    # The trend average gets the full stored history so it is warm on day one.
    return backtest(bars, plan, trend, held)


def band_signal(plan: BandPlan, store: SnapshotStore) -> Optional[BandAction]:
    """The decision pending after the last stored close, given the simulated position."""
    result = band_result(plan, store)
    if result is None:
        return None
    strong = False
    if plan.trend_symbol:
        closes = [
            b.close for b in store.read_history(plan.trend_symbol)
            if b.timestamp_utc.date().isoformat() <= result.last_day
        ]
        strong = strong_trend(closes, plan.fast, plan.slow)
    return decide(result.final_position, plan, strong)


def run_band(
    plan: BandPlan,
    store: SnapshotStore,
    journal: Journal,
    now: datetime,
    context_factory: Optional[Callable[[str], FeedContext]] = None,
) -> BandBacktest:
    # Resolved at call time so a test can patch bot.feeds.live_context.
    factory = context_factory or feeds.live_context
    for symbol in plan_symbols(plan):
        ingest_history(symbol, store, journal, now, factory)
    result = band_result(plan, store)
    if result is None:
        raise ValueError(f"not enough daily history for {plan.symbol} from {plan.start or 'the start'}")
    store.save_band_plan(plan)
    journal.append(
        now,
        "band_backtest",
        {
            "symbol": plan.symbol,
            "trend_symbol": plan.trend_symbol,
            "target": plan.target,
            "cash": plan.cash,
            "band_pct": plan.band_pct,
            "trend_band_pct": plan.trend_band_pct,
            "fast": plan.fast,
            "slow": plan.slow,
            "cost_bps": plan.cost_bps,
            "start": plan.start,
            "sweep_symbols": list(plan.sweep.symbols) if plan.sweep else [],
            "sweep_pct": plan.sweep.pct if plan.sweep else None,
            "sweep_floor": plan.sweep.floor if plan.sweep else None,
            "transfers": len(result.transfers),
            "swept": sum(t.dollars for t in result.transfers),
            "final_long_term": result.final_long_term,
            "first_day": result.first_day,
            "last_day": result.last_day,
            "final_value": result.final_value,
            "buys": result.buys,
            "trims": result.trims,
            "cash_short": result.cash_short,
            "max_drawdown_pct": result.max_drawdown_pct,
            "hold_final": result.hold_final,
            "invested_final": result.invested_final,
        },
    )
    return result


def _usd(value: float) -> str:
    # compact_dollars rounds to thousands, which hides the differences this page compares.
    return f"-${abs(value):,.0f}" if value < 0 else f"${value:,.0f}"


def _pct(value: float) -> str:
    return f"{value:.1f}%"


def caveat_line(plan: BandPlan) -> str:
    return (
        "Historical simulation, not advice and not a forecast: orders decided at the close fill at the "
        f"next open with {plan.cost_bps:g} bps modelled cost, cash earns no interest, and figures are "
        "before taxes."
    )


def sweep_rule_words(sweep: BandSweep) -> str:
    return (
        f"at each quarter end, move {sweep.pct * 100:g}% of new gains above the last quarter-end high "
        f"into {', '.join(sweep.symbols)}, using only cash above {_usd(sweep.floor)}"
    )


def _signal_sentence(plan: BandPlan, result: BandBacktest, action: BandAction) -> str:
    trend = ""
    if plan.trend_symbol:
        trend = " The uptrend rule was on." if action.strong_trend else " The uptrend rule was off."
    held = f"{_usd(result.final_position)} of {plan.symbol}"
    if action.kind == "buy":
        what = (
            f"add up to the {_usd(plan.target)} target, because the position is at or below the "
            f"add level of {_usd(action.trigger)}, spending only the {_usd(result.final_cash)} of cash on hand"
        )
    elif action.kind == "trim":
        what = (
            f"sell back down to the {_usd(plan.target)} target, because the position is at or above "
            f"the trim level of {_usd(action.trigger)}"
        )
    else:
        what = (
            f"the position sits between the add level of {_usd(result.buy_level)} "
            f"and the trim level of {_usd(action.trigger)}, so nothing changes"
        )
    return (
        f"At the close on {result.last_day} the simulated account held {held}. "
        f"The rule says {action.kind}: {what}.{trend} Any order would be sized at the next open. "
        "This is the simulated account, not your real holdings."
    )


def band_text(plan: BandPlan, result: BandBacktest, action: Optional[BandAction]) -> str:
    lines = [
        f"band backtest {plan.symbol}: keep {_usd(plan.target)}, {_usd(plan.cash)} cash reserve",
        f"rules: add at or below {_usd(result.buy_level)}, trim at or above {_usd(result.trim_level)}"
        + (
            f", trim in an uptrend at or above {_usd(result.trend_trim_level)} (trend {plan.trend_symbol})"
            if plan.trend_symbol else ""
        ),
        f"window: {result.first_day} to {result.last_day} ({len(result.days)} days)",
        f"final value {_usd(result.final_value)} (cash {_usd(result.final_cash)}, "
        f"position {_usd(result.final_position)}"
        + (f", long-term holdings {_usd(result.final_long_term)})" if plan.sweep else ")"),
        f"buys {result.buys}, trims {result.trims}, cash ran short {result.cash_short}",
        f"worst drawdown {_pct(result.max_drawdown_pct)} (peak {result.drawdown_peak_day}, "
        f"trough {result.drawdown_trough_day})",
        f"opening position left alone: {_usd(result.hold_final)}, worst drawdown "
        f"{_pct(result.hold_max_drawdown_pct)}",
        f"everything invested at the start: {_usd(result.invested_final)}, worst drawdown "
        f"{_pct(result.invested_max_drawdown_pct)}",
    ]
    if plan.sweep:
        lines.insert(2, "sweep: " + sweep_rule_words(plan.sweep))
        lines.append(
            f"quarterly sweep: {len(result.transfers)} transfer(s) moved "
            f"{_usd(sum(t.dollars for t in result.transfers))} into {', '.join(plan.sweep.symbols)}"
        )
    if action is not None:
        lines.append("now: " + _signal_sentence(plan, result, action))
    lines.append(caveat_line(plan))
    return "\n".join(lines)


def _sample(count: int, limit: int = CHART_POINTS) -> list[int]:
    if count <= limit:
        return list(range(count))
    return sorted({round(i * (count - 1) / (limit - 1)) for i in range(limit)})


def band_svg(result: BandBacktest) -> str:
    width, height = CHART_WIDTH, CHART_HEIGHT
    left, right, top, bottom = 76, 16, 18, 34
    plot_w, plot_h = width - left - right, height - top - bottom
    picks = _sample(len(result.days))
    total = result.total_equity
    strategy = [total[i] for i in picks]
    held = [result.hold_equity[i] for i in picks]
    low, high = min(strategy + held), max(strategy + held)
    if high == low:
        high = low + 1.0
    span = high - low

    def x_of(i: int) -> float:
        return left + (i / (len(picks) - 1) if len(picks) > 1 else 0.5) * plot_w

    def y_of(value: float) -> float:
        return top + (high - value) / span * plot_h

    parts = [f'<svg class="cx" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    for value in (high, (high + low) / 2, low):
        y = y_of(value)
        parts.append(f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>')
        parts.append(
            f'<text class="dim" x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="12">'
            f"{html.escape(_usd(value))}</text>"
        )
    for series, css in ((held, "ref"), (strategy, "line")):
        points = " ".join(f"{x_of(i):.1f},{y_of(v):.1f}" for i, v in enumerate(series))
        parts.append(f'<polyline class="{css}" points="{points}"/>')
    base = height - 10
    parts.append(f'<text class="dim" x="{left}" y="{base}" font-size="12">{html.escape(result.first_day)}</text>')
    parts.append(
        f'<text class="dim" x="{width - right}" y="{base}" text-anchor="end" font-size="12">'
        f"{html.escape(result.last_day)}</text>"
    )
    parts.append("</svg>")
    return "".join(parts)


def _tile(value: str, label: str) -> str:
    return f'<div class="stat"><b>{html.escape(value)}</b><span>{html.escape(label)}</span></div>'


def _field(name: str, label: str, value: str, placeholder: str = "") -> str:
    return (
        f'<label class="field">{html.escape(label)}'
        f'<input name="{name}" value="{html.escape(value, quote=True)}" '
        f'placeholder="{html.escape(placeholder, quote=True)}" autocomplete="off"></label>'
    )


def _form_values(plan: Optional[BandPlan], fields: Optional[Mapping[str, Any]]) -> dict[str, str]:
    if fields is not None:
        return {name: str(fields.get(name, "") or "") for name in BAND_FIELDS}
    if plan is None:
        shown = {
            "band_pct": f"{_DEFAULTS.band_pct * 100:g}",
            "trend_band_pct": f"{_DEFAULTS.trend_band_pct * 100:g}",
            "fast": str(_DEFAULTS.fast),
            "slow": str(_DEFAULTS.slow),
            "cost_bps": f"{_DEFAULTS.cost_bps:g}",
            "sweep_pct": f"{_SWEEP_DEFAULTS.pct * 100:g}",
        }
        return {name: shown.get(name, "") for name in BAND_FIELDS}
    return {
        "symbol": plan.symbol,
        "target": f"{plan.target:g}",
        "cash": f"{plan.cash:g}",
        "trend_symbol": plan.trend_symbol or "",
        "band_pct": f"{plan.band_pct * 100:g}",
        "trend_band_pct": f"{plan.trend_band_pct * 100:g}",
        "fast": str(plan.fast),
        "slow": str(plan.slow),
        "cost_bps": f"{plan.cost_bps:g}",
        "start": plan.start or "",
        "sweep_symbols": " ".join(plan.sweep.symbols) if plan.sweep else "",
        "sweep_pct": f"{(plan.sweep or _SWEEP_DEFAULTS).pct * 100:g}",
        "sweep_floor": f"{plan.sweep.floor:g}" if plan.sweep else "",
    }


def _form_html(values: Mapping[str, str]) -> str:
    return (
        '<form class="block" method="post" action="/band">'
        + _field("symbol", "symbol", values["symbol"], "ticker")
        + _field("target", "dollars to keep invested", values["target"], "e.g. 10000")
        + _field("cash", "cash reserve", values["cash"], "e.g. 5000")
        + _field("trend_symbol", "trend symbol (optional)", values["trend_symbol"], "ticker")
        + _field("band_pct", "band, percent", values["band_pct"])
        + _field("trend_band_pct", "uptrend band, percent", values["trend_band_pct"])
        + _field("fast", "fast average, days", values["fast"])
        + _field("slow", "slow average, days", values["slow"])
        + _field("cost_bps", "cost per trade, bps", values["cost_bps"])
        + _field("start", "start date (optional)", values["start"], "YYYY-MM-DD")
        + _field("sweep_symbols", "long-term symbols for the quarterly sweep (optional)", values["sweep_symbols"], "tickers, blank for off")
        + _field("sweep_pct", "share of new gains to sweep, percent", values["sweep_pct"])
        + _field("sweep_floor", "cash the sweep never touches", values["sweep_floor"], "blank uses the cash reserve")
        + '<button class="solid" type="submit">fetch history and run</button></form>'
    )


def _intro_html() -> str:
    return (
        "<p class=\"sub\">Keep a fixed dollar amount in one symbol. Once a day, at the close, compare "
        "the position to a band around that amount. Add when it falls to the lower edge, trim back to "
        "the amount when it reaches the upper edge, otherwise hold. Orders are sized at the next open, bring the position "
        "back to the amount, and only spend cash on hand. An optional trend symbol widens the upper edge while it trades "
        "above its fast average and the fast average is above the slow one. An optional quarterly sweep "
        "moves a share of new gains into long-term symbols you name. Those are bought and never sold.</p>"
    )


def _sweep_buys_table(buys: list[BandSweepBuy]) -> str:
    if not buys:
        return '<p class="sub">No long-term purchases yet.</p>'
    return (
        "<table><thead><tr><th>Day</th><th>Bought</th><th>Dollars</th><th>Price</th></tr></thead><tbody>"
        + "".join(
            f"<tr><td>{html.escape(b.day)}</td><td>{html.escape(b.symbol)}</td>"
            f"<td>{html.escape(_usd(b.dollars))}</td><td>{b.price:,.2f}</td></tr>"
            for b in reversed(buys[-TRADES_SHOWN:])
        )
        + "</tbody></table>"
    )


def _sweep_html(sweep: BandSweep, result: BandBacktest, through: Optional[str]) -> str:
    """The sweep block. `through` limits it to days the paper run has journaled."""
    transfers = [t for t in result.transfers if through is None or t.day <= through]
    buys = [b for b in result.sweep_buys if through is None or b.day <= through]
    held = result.final_long_term if through is None else result.long_term[result.days.index(through)]
    words = sweep_rule_words(sweep)
    return (
        f"<h2>Quarterly sweep</h2><p class=\"sub\">{html.escape(words[0].upper() + words[1:])}. "
        "A quarter is judged at its last close and the cash moves at the next open. "
        "Long-term holdings are never sold to fund an add.</p>"
        '<div class="stats">'
        + _tile(str(len(transfers)), "transfers")
        + _tile(_usd(sum(t.dollars for t in transfers)), "cash moved")
        + _tile(_usd(held), "long-term holdings now")
        + _tile(str(sum(1 for t in transfers if t.capped)), "times spare cash limited it")
        + "</div>"
        + _sweep_buys_table(buys)
    )


def _result_html(plan: BandPlan, result: BandBacktest, action: Optional[BandAction]) -> str:
    rules = (
        '<h2>Your rules</h2><div class="stats">'
        + _tile(_usd(result.buy_level), "add at or below")
        + _tile(_usd(result.trim_level), "trim at or above")
        + (
            _tile(_usd(result.trend_trim_level), "trim in an uptrend at or above")
            if plan.trend_symbol else _tile("off", "uptrend rule (no trend symbol)")
        )
        + _tile(_usd(plan.cash), "most cash committed")
        + "</div>"
    )
    now_block = ""
    if action is not None:
        now_block = f"<h2>What the rule says now</h2><p>{html.escape(_signal_sentence(plan, result, action))}</p>"
    tiles = (
        '<h2>Result</h2><div class="stats">'
        + _tile(_usd(result.final_value), "final value")
        + _tile(_usd(result.final_cash), "cash")
        + _tile(_usd(result.final_position), "position")
        + (_tile(_usd(result.final_long_term), "long-term holdings") if plan.sweep else "")
        + _tile(str(result.buys), "buys")
        + _tile(str(result.trims), "trims")
        + _tile(str(result.cash_short), "times cash ran short")
        + _tile(_pct(result.max_drawdown_pct), "worst drawdown")
        + _tile(f"{result.first_day} to {result.last_day}", "window")
        + "</div>"
        f'<p class="sub">Worst drawdown: peak {html.escape(result.drawdown_peak_day)}, '
        f"trough {html.escape(result.drawdown_trough_day)}.</p>"
    )
    rows = (
        ("The rules with the sweep" if plan.sweep else "The rules", result.final_value, result.max_drawdown_pct),
        ("The opening position left alone", result.hold_final, result.hold_max_drawdown_pct),
        ("Everything invested at the start", result.invested_final, result.invested_max_drawdown_pct),
    )
    compare = (
        "<h2>Comparison</h2><table><thead><tr><th>Approach</th><th>Final value</th>"
        "<th>Worst drawdown</th></tr></thead><tbody>"
        + "".join(
            f"<tr><td>{html.escape(name)}</td><td>{html.escape(_usd(value))}</td>"
            f"<td>{html.escape(_pct(dd))}</td></tr>"
            for name, value, dd in rows
        )
        + "</tbody></table>"
    )
    chart = (
        f'<h2>Equity</h2><div class="chart-panel">{band_svg(result)}</div>'
        '<p class="sub">Solid line: the rules'
        + (", long-term holdings included" if plan.sweep else "")
        + ". Dashed line: the opening position left alone.</p>"
    )
    recent = list(reversed(result.trades[-TRADES_SHOWN:]))
    if recent:
        trades = (
            "<h2>Last 20 trades</h2><table><thead><tr><th>Day</th><th>Action</th><th>Dollars</th>"
            "<th>Price</th><th>Cash short</th></tr></thead><tbody>"
            + "".join(
                f"<tr><td>{html.escape(t.day)}</td><td>{html.escape(t.kind)}</td>"
                f"<td>{html.escape(_usd(t.dollars))}</td><td>{t.price:,.2f}</td>"
                f"<td>{'yes' if t.cash_short else 'no'}</td></tr>"
                for t in recent
            )
            + "</tbody></table>"
        )
    else:
        trades = "<h2>Last 20 trades</h2><p>The rules made no trades in this window.</p>"
    caveats = (
        "<h2>Caveats</h2><p class=\"sub\">This is a historical simulation, not advice and not a forecast. "
        "Prices are Yahoo adjusted daily prices (splits and dividends). Orders are decided at the "
        f"close; the order is sized at the next open and brings the position back to the target. The modelled cost is {plan.cost_bps:g} bps per trade. "
        "Cash earns no interest. Figures are before taxes. Drawdowns use closing values. "
        "A result depends heavily on the start date.</p>"
    )
    sweep = _sweep_html(plan.sweep, result, None) if plan.sweep else ""
    return rules + now_block + tiles + compare + chart + sweep + trades + caveats


def _paper_button(mode: str, label: str, solid: bool) -> str:
    css = ' class="solid"' if solid else ""
    return (
        '<form class="block" method="post" action="/band">'
        f'<input type="hidden" name="paper" value="{mode}">'
        f'<button{css} type="submit">{html.escape(label)}</button></form>'
    )


def _paper_rule_words(action: BandAction, plan: BandPlan) -> str:
    if action.kind == "buy":
        return f"add back up to {_usd(plan.target)} at the next open, with cash on hand only"
    if action.kind == "trim":
        return f"sell back down to {_usd(plan.target)} at the next open"
    return "hold"


def _paper_html(plan: Optional[BandPlan], run: Optional[BandPaperRun], store: SnapshotStore) -> str:
    head = "<h2>Daily paper run</h2>"
    if run is None:
        if plan is None:
            return head + "<p class=\"sub\">Run a backtest first. Then you can paper trade its rules day by day.</p>"
        return (
            head
            + f"<p class=\"sub\">Start a simulated account that follows the saved {html.escape(plan.symbol)} "
            "rules forward. Each session reads the new daily close, applies the rule, and journals "
            "the decision and any fill. The first position opens at the first open after today. "
            "Sessions are not on by default. Set a session schedule for after 16:00 Eastern on weekdays, "
            "or run a session by hand. "
            f"{LEDGER_NOTE.replace('was', 'is ever')}</p>"
            + _paper_button("start", "start the daily paper run", True)
        )
    rp = run.plan
    buy_level, trim_level, trend_trim_level = levels(rp)
    rules = (
        f"Following {html.escape(rp.symbol)}: keep {_usd(rp.target)}, {_usd(rp.cash)} starting cash, "
        f"add at or below {_usd(buy_level)}, trim at or above {_usd(trim_level)}"
        + (
            f", or {_usd(trend_trim_level)} while {html.escape(rp.trend_symbol)} is in an uptrend"
            if rp.trend_symbol else ""
        )
        + (f". Sweep: {html.escape(sweep_rule_words(rp.sweep))}" if rp.sweep else "")
        + f". Started {html.escape(run.started_day)}. These rules stay fixed when you run a new backtest."
    )
    body = head + f'<p class="sub">{rules}</p>'
    result = band_run_result(run, store)
    if result is None or run.last_day is None:
        body += (
            f"<p>Waiting for the first daily close after {html.escape(run.started_day)}. "
            "The next session after that close opens the position. Sessions run on the session schedule "
            "or when you run one by hand.</p>"
        )
        return body + _paper_button("stop", "stop the paper run", False)
    shown = [i for i, day in enumerate(result.days) if day <= run.last_day]
    i = shown[-1]
    body += (
        '<div class="stats">'
        + _tile(_usd(result.total_equity[i]), "account value")
        + _tile(_usd(result.positions[i]), "position")
        + _tile(_usd(result.cash_by_day[i]), "cash")
        + (_tile(_usd(result.long_term[i]), "long-term holdings") if rp.sweep else "")
        + _tile(_usd(result.total_equity[i] - rp.target - rp.cash), "change since start")
        + _tile(str(len(shown)), "days run")
        + _tile(result.days[i], "last close read")
        + "</div>"
        f"<p>Rule at the last close: {html.escape(_paper_rule_words(result.actions[i], rp))}.</p>"
    )
    trades = [t for t in result.trades if t.day <= run.last_day]
    if trades:
        body += (
            "<table><thead><tr><th>Day</th><th>Action</th><th>Dollars</th><th>Price</th>"
            "<th>Cash short</th></tr></thead><tbody>"
            + "".join(
                f"<tr><td>{html.escape(t.day)}</td><td>{html.escape(t.kind)}</td>"
                f"<td>{html.escape(_usd(t.dollars))}</td><td>{t.price:,.2f}</td>"
                f"<td>{'yes' if t.cash_short else 'no'}</td></tr>"
                for t in reversed(trades[-TRADES_SHOWN:])
            )
            + "</tbody></table>"
        )
    else:
        body += '<p class="sub">No fills yet.</p>'
    if rp.sweep:
        body += _sweep_html(rp.sweep, result, result.days[i]).replace("<h2>Quarterly sweep</h2>", "<h3>Quarterly sweep</h3>")
    body += (
        f'<p class="sub">{LEDGER_NOTE.replace("No order was", "No order is ever")} Figures are rebuilt from adjusted '
        "prices each session, so a split or dividend can shift past figures slightly. The journal keeps "
        "what was recorded on the day.</p>"
    )
    return body + _paper_button("stop", "stop the paper run", False)


def band_html(
    store: SnapshotStore,
    now: datetime,
    error: Optional[str] = None,
    fields: Optional[Mapping[str, Any]] = None,
) -> str:
    from bot.theme import page

    plan = store.read_band_plan()
    body = _intro_html()
    if error:
        body += f'<p><span class="pill bad" role="alert">{html.escape(error)}</span></p>'
    body += _form_html(_form_values(plan, fields))
    sub = "no plan saved yet"
    if plan is not None:
        sub = f"{plan.symbol} history, read from the store"
        result = band_result(plan, store)
        if result is None:
            body += (
                f"<p>No stored history covers {html.escape(plan.symbol)} for this plan. "
                "Submit the form again to fetch it.</p>"
            )
        else:
            body += _result_html(plan, result, band_signal(plan, store))
    body += _paper_html(plan, store.read_band_run(), store)
    settings = store.read_settings()
    return page(
        "band strategy", "band strategy, a historical simulation", sub, body,
        settings.default_underlying, "band", settings, "/band",
    )

