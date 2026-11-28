from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

DEFAULT_CONTRACT_MULTIPLIER = 100
DEFAULT_RISK_PER_TRADE = 0.01


@dataclass(frozen=True)
class Bar:
    interval: str
    timestamp_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class BandSweep:
    symbols: tuple[str, ...]
    pct: float = 0.25
    floor: float = 0.0


@dataclass(frozen=True)
class BandPlan:
    symbol: str
    target: float
    cash: float
    trend_symbol: Optional[str] = None
    band_pct: float = 0.10
    trend_band_pct: float = 0.50
    fast: int = 20
    slow: int = 100
    cost_bps: float = 10.0
    start: Optional[str] = None
    sweep: Optional[BandSweep] = None


@dataclass(frozen=True)
class BandAction:
    kind: str
    trigger: float
    strong_trend: bool


@dataclass(frozen=True)
class BandTrade:
    day: str
    kind: str
    dollars: float
    price: float
    shares: float
    cost: float
    cash_short: bool


@dataclass(frozen=True)
class BandTransfer:
    day: str
    quarter_end: str
    eligible: float
    dollars: float
    capped: bool


@dataclass(frozen=True)
class BandSweepBuy:
    day: str
    symbol: str
    dollars: float
    price: float
    shares: float
    cost: float


@dataclass(frozen=True)
class BandState:
    shares: float
    cash: float
    pending: Optional[BandAction] = None


@dataclass(frozen=True)
class BandBacktest:
    plan: BandPlan
    first_day: str
    last_day: str
    days: tuple[str, ...]
    equity: tuple[float, ...]
    hold_equity: tuple[float, ...]
    invested_equity: tuple[float, ...]
    trades: tuple[BandTrade, ...]
    buys: int
    trims: int
    cash_short: int
    final_value: float
    final_cash: float
    final_position: float
    max_drawdown_pct: float
    drawdown_peak_day: str
    drawdown_trough_day: str
    hold_final: float
    hold_max_drawdown_pct: float
    invested_final: float
    invested_max_drawdown_pct: float
    buy_level: float
    trim_level: float
    trend_trim_level: float
    positions: tuple[float, ...] = ()
    cash_by_day: tuple[float, ...] = ()
    actions: tuple[BandAction, ...] = ()
    long_term: tuple[float, ...] = ()
    transfers: tuple[BandTransfer, ...] = ()
    sweep_buys: tuple[BandSweepBuy, ...] = ()
    final_long_term: float = 0.0

    @property
    def total_equity(self) -> tuple[float, ...]:
        """Trading account plus long-term holdings. Equal to `equity` when no sweep ran."""
        if not self.long_term:
            return self.equity
        return tuple(e + held for e, held in zip(self.equity, self.long_term))


@dataclass(frozen=True)
class BandPaperRun:
    plan: BandPlan
    started_day: str
    last_day: Optional[str] = None
    checked_day: Optional[str] = None


@dataclass(frozen=True)
class OptionContract:
    strike: float
    expiry: str
    call_or_put: str
    open_interest: float
    gamma: Optional[float] = None
    vega: Optional[float] = None
    delta: Optional[float] = None
    charm: Optional[float] = None
    vanna: Optional[float] = None
    price: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    iv: Optional[float] = None
    greeks_modelled: bool = False


@dataclass(frozen=True)
class ChainSnapshot:
    underlying: str
    timestamp_utc: datetime
    source_name: str
    latency_ms: float
    contracts_list: tuple[OptionContract, ...] = ()


@dataclass(frozen=True)
class Holding:
    symbol: str
    kind: str
    side: str
    strike: Optional[float] = None
    expiry: Optional[str] = None
    qty: float = 1.0


@dataclass(frozen=True)
class GexProfile:
    snapshot_id: str
    per_strike_exposure: dict[float, float]
    total_exposure: float
    flip_point: Optional[float]
    spot: Optional[float] = None
    front_expiry: Optional[str] = None
    front_exposure: float = 0.0
    call_exposure: float = 0.0
    put_exposure: float = 0.0
    per_strike_call_exposure: dict[float, float] = field(default_factory=dict)
    per_strike_put_exposure: dict[float, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ExposureGrid:
    snapshot_id: str
    strikes: tuple[float, ...]
    expiries: tuple[str, ...]
    cells: dict[tuple[float, str], float]


@dataclass(frozen=True)
class VexProfile:
    snapshot_id: str
    per_strike_exposure: dict[float, float]
    total_exposure: float


@dataclass(frozen=True)
class DexProfile:
    snapshot_id: str
    per_strike_exposure: dict[float, float]
    total_exposure: float


@dataclass(frozen=True)
class CharmProfile:
    snapshot_id: str
    per_strike_exposure: dict[float, float]
    total_exposure: float


@dataclass(frozen=True)
class VannaProfile:
    snapshot_id: str
    per_strike_exposure: dict[float, float]
    total_exposure: float


@dataclass(frozen=True)
class Signal:
    direction: str
    thesis: str
    confidence: float
    snapshot_id: str
    model_id: str = ""
    symbol: str = ""
    status: str = "unknown"
    trigger: str = ""
    entry_band: str = ""
    checklist: tuple[str, ...] = ()
    coverage: float = 0.0


@dataclass(frozen=True)
class TradeIdea:
    symbol: str
    direction: str
    thesis: str
    trigger: str
    strike: float
    expiry: str
    call_or_put: str
    confidence: float
    snapshot_id: str
    hedge_strike: Optional[float] = None
    spread: str = ""
    max_loss: Optional[float] = None
    breakeven: Optional[float] = None
    net_debit: Optional[float] = None
    spread_pct: Optional[float] = None
    earnings_date: Optional[str] = None
    iv_rank: Optional[float] = None


@dataclass(frozen=True)
class ModelReceipt:
    model_id: str
    role_name: str
    prompt_hash: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float


@dataclass(frozen=True)
class UserModelConfig:
    """Operator-supplied LLM for the portable chat roles.

    The key is read from the environment only, never persisted or journaled.
    """

    api_key: str
    base_url: str
    model_id: str


@dataclass(frozen=True)
class OrderLeg:
    symbol: str
    side: str
    size: float
    strike: Optional[float] = None
    expiry: str = ""
    call_or_put: str = ""


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: str
    size: float
    risk_numbers: dict[str, float]
    signal_id: str
    legs: tuple[OrderLeg, ...] = ()


@dataclass(frozen=True)
class Fill:
    price: float
    size: float
    timestamp_utc: datetime
    venue: str


@dataclass(frozen=True)
class Position:
    symbol: str
    net_size: float
    average_price: float
    unrealized_pnl: float


@dataclass(frozen=True)
class RiskState:
    account_size: float
    risk_per_trade: float
    day_pnl: float
    halt_active: bool
    kill_active: bool


@dataclass(frozen=True)
class PaperAccount:
    account_id: str
    state: RiskState
    total_pnl: float = 0.0
    day_pnl: dict[str, float] = field(default_factory=dict)
    equity_curve: tuple[tuple[str, float], ...] = ()
    peak_equity: float = 0.0
    peak_day_pnl: Optional[float] = None
    last_day: str = ""


@dataclass(frozen=True)
class JournalEntry:
    timestamp_utc: datetime
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OperatorConfig:
    max_day_loss: float
    day_profit_target: float
    max_trade_size: float


def default_operator_config() -> OperatorConfig:
    return OperatorConfig(
        max_day_loss=1000.0,
        day_profit_target=500.0,
        max_trade_size=5000.0,
    )


@dataclass(frozen=True)
class RiskLimits:
    max_trade_size: float
    day_profit_target: float
    max_day_loss: float
    max_positions: int = 0
    drawdown_pause_pct: float = 0.0
    max_per_sector: int = 0


@dataclass(frozen=True)
class PaperEvidence:
    clean_days: int
    clean_days_target: int
    max_drawdown: float
    drawdown_bound: float
    halt_drills_passed: bool


@dataclass(frozen=True)
class OperatorProfile:
    risk_tolerance: str
    portfolio_size: float
    knowledge: str
    options_ok: bool


@dataclass(frozen=True)
class PremiumCandidate:
    symbol: str
    action: str
    strike: float
    expiry: str
    dte: int
    bid: float
    ask: Optional[float]
    delta: float
    iv: Optional[float]
    open_interest: float
    premium_return: float
    capital_at_risk: float
    needs_shares: bool
    iv_rank: Optional[float]
    snapshot_id: str


@dataclass(frozen=True)
class StrategyDeployment:
    id: str
    strategy_id: str
    symbols: tuple[str, ...]
    mode: str = "paper"
    capital_cap: float = 50000.0
    target_utilization: float = 0.7
    status: str = "active"
    profit_target_pct: float = 0.5
    close_dte: int = 5
    max_per_symbol: int = 3
    sizing_scale: float = 1.0


@dataclass(frozen=True)
class SellLeg:
    side: str
    call_or_put: str
    strike: float


@dataclass(frozen=True)
class SellCandidate:
    symbol: str
    strategy_id: str
    action: str
    legs: tuple[SellLeg, ...]
    expiry: str
    dte: int
    credit: float
    collateral_per_contract: float
    annualized_return: float
    delta: Optional[float] = None
    snapshot_id: str = ""
    spot: Optional[float] = None


@dataclass(frozen=True)
class AgentProposal:
    action: str
    candidate_index: int
    rationale: str
    backend: str
    model_id: str


@dataclass(frozen=True)
class OpenOptionPosition:
    key: str
    deployment_id: str
    strategy_id: str
    symbol: str
    action: str
    legs: tuple[SellLeg, ...]
    expiry: str
    contracts: float
    entry_credit: float
    collateral_per_contract: float
    opened_date: str
    snapshot_id: str = ""
    venue: str = "paper"


@dataclass(frozen=True)
class CapitalLedger:
    capital_cap: float
    deployed_collateral: float
    idle_capital: float
    utilization: float
    target_utilization: float
    available_for_new: float


@dataclass(frozen=True)
class PortfolioView:
    open_positions: int = 0
    open_symbols: tuple[str, ...] = ()
    peak_day_pnl: Optional[float] = None


THEME_CHOICES = ("dark", "light")
MAX_REFRESH_SECONDS = 3600


@dataclass(frozen=True)
class DashboardSettings:
    theme: str = "dark"
    default_underlying: str = "SPY"
    refresh_seconds: int = 60
    live_auto_send: bool = False
    live_min_confidence: float = 0.80


def _parse_live_auto_send(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def dashboard_settings_from(raw: Any) -> DashboardSettings:
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object with theme, default_underlying, refresh_seconds")
    theme = str(raw.get("theme", "dark")).strip().lower()
    if theme not in THEME_CHOICES:
        raise ValueError(f"theme must be one of {', '.join(THEME_CHOICES)}; got {raw.get('theme')!r}")
    underlying = str(raw.get("default_underlying", "SPY")).strip().upper()
    if not underlying:
        raise ValueError("default_underlying must be a non-empty ticker symbol")
    refresh_raw = raw.get("refresh_seconds", 60)
    try:
        refresh = int(refresh_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"refresh_seconds must be an integer 0-{MAX_REFRESH_SECONDS}; got {refresh_raw!r}") from None
    if isinstance(refresh_raw, bool) or not 0 <= refresh <= MAX_REFRESH_SECONDS:
        raise ValueError(f"refresh_seconds must be an integer 0-{MAX_REFRESH_SECONDS}; got {refresh_raw!r}")
    auto_raw = raw.get("live_auto_send", False)
    live_auto_send = _parse_live_auto_send(auto_raw)
    conf_raw = raw.get("live_min_confidence", 0.80)
    try:
        live_min_confidence = float(conf_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"live_min_confidence must be a number 0-1; got {conf_raw!r}") from None
    if isinstance(conf_raw, bool) or not 0 <= live_min_confidence <= 1:
        raise ValueError(f"live_min_confidence must be a number 0-1; got {conf_raw!r}")
    return DashboardSettings(
        theme=theme,
        default_underlying=underlying,
        refresh_seconds=refresh,
        live_auto_send=live_auto_send,
        live_min_confidence=live_min_confidence,
    )
