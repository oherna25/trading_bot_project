from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any

from bot.journal import Journal
from bot.shapes import (
    BandPaperRun,
    BandPlan,
    BandSweep,
    Bar,
    ChainSnapshot,
    DashboardSettings,
    Holding,
    JournalEntry,
    OperatorProfile,
    OptionContract,
    PaperAccount,
    RiskState,
    StrategyDeployment,
)
from bot.store import SnapshotStore

SNAPSHOTS_FILE = "snapshots.json"
BARS_FILE = "bars.json"
JOURNAL_FILE = "journal.json"
PROFILE_FILE = "profile.json"
IV_FILE = "iv.json"
HOLDINGS_FILE = "holdings.json"
SETTINGS_FILE = "settings.json"
EARNINGS_FILE = "earnings.json"
ALERT_RULES_FILE = "alert_rules.json"
PAPER_ACCOUNTS_FILE = "paper_accounts.json"
DEPLOYMENTS_FILE = "deployments.json"
HISTORY_FILE = "history.json"
BAND_PLAN_FILE = "band_plan.json"
BAND_RUN_FILE = "band_run.json"


def _freeze(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, dict):
        return {str(key): _freeze(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_freeze(item) for item in value]
    return value


def _thaw_datetime(raw: Any) -> datetime:
    if isinstance(raw, dict) and "$datetime" in raw:
        return datetime.fromisoformat(raw["$datetime"])
    if isinstance(raw, str):
        return datetime.fromisoformat(raw)
    raise ValueError(f"bad datetime {raw!r}")


def _thaw_value(raw: Any) -> Any:
    if isinstance(raw, dict):
        if set(raw.keys()) == {"$datetime"}:
            return datetime.fromisoformat(raw["$datetime"])
        return {key: _thaw_value(item) for key, item in raw.items()}
    if isinstance(raw, list):
        return [_thaw_value(item) for item in raw]
    return raw


def _freeze_contract(contract: OptionContract) -> dict[str, Any]:
    return {
        "strike": contract.strike,
        "expiry": contract.expiry,
        "call_or_put": contract.call_or_put,
        "open_interest": contract.open_interest,
        "gamma": contract.gamma,
        "vega": contract.vega,
        "delta": contract.delta,
        "charm": contract.charm,
        "vanna": contract.vanna,
        "price": contract.price,
        "bid": contract.bid,
        "ask": contract.ask,
        "iv": contract.iv,
        "greeks_modelled": contract.greeks_modelled,
    }


def _thaw_contract(raw: dict[str, Any]) -> OptionContract:
    return OptionContract(
        strike=float(raw["strike"]),
        expiry=str(raw["expiry"]),
        call_or_put=str(raw["call_or_put"]),
        open_interest=float(raw["open_interest"]),
        gamma=raw.get("gamma"),
        vega=raw.get("vega"),
        delta=raw.get("delta"),
        charm=raw.get("charm"),
        vanna=raw.get("vanna"),
        price=raw.get("price"),
        bid=raw.get("bid"),
        ask=raw.get("ask"),
        iv=raw.get("iv"),
        greeks_modelled=bool(raw.get("greeks_modelled", False)),
    )


def _freeze_snapshot(snapshot_id: str, snapshot: ChainSnapshot) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot_id,
        "underlying": snapshot.underlying,
        "timestamp_utc": _freeze(snapshot.timestamp_utc),
        "source_name": snapshot.source_name,
        "latency_ms": snapshot.latency_ms,
        "contracts": [_freeze_contract(contract) for contract in snapshot.contracts_list],
    }


def _thaw_snapshot(raw: dict[str, Any]) -> tuple[str, ChainSnapshot]:
    snapshot = ChainSnapshot(
        underlying=str(raw["underlying"]),
        timestamp_utc=_thaw_datetime(raw["timestamp_utc"]),
        source_name=str(raw["source_name"]),
        latency_ms=float(raw["latency_ms"]),
        contracts_list=tuple(_thaw_contract(item) for item in raw.get("contracts", [])),
    )
    return str(raw["snapshot_id"]), snapshot


def _freeze_bar(underlying: str, bar: Bar) -> dict[str, Any]:
    return {
        "underlying": underlying,
        "interval": bar.interval,
        "timestamp_utc": _freeze(bar.timestamp_utc),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
    }


def _thaw_bar(raw: dict[str, Any]) -> tuple[str, Bar]:
    bar = Bar(
        interval=str(raw["interval"]),
        timestamp_utc=_thaw_datetime(raw["timestamp_utc"]),
        open=float(raw["open"]),
        high=float(raw["high"]),
        low=float(raw["low"]),
        close=float(raw["close"]),
        volume=float(raw["volume"]),
    )
    return str(raw["underlying"]), bar


def _freeze_entry(entry: JournalEntry) -> dict[str, Any]:
    return {
        "timestamp_utc": _freeze(entry.timestamp_utc),
        "kind": entry.kind,
        "payload": _freeze(entry.payload),
    }


def _freeze_profile(profile: OperatorProfile) -> dict[str, Any]:
    return {
        "risk_tolerance": profile.risk_tolerance,
        "portfolio_size": profile.portfolio_size,
        "knowledge": profile.knowledge,
        "options_ok": profile.options_ok,
    }


def _freeze_settings(settings: DashboardSettings) -> dict[str, Any]:
    return {
        "theme": settings.theme,
        "default_underlying": settings.default_underlying,
        "refresh_seconds": settings.refresh_seconds,
        "live_auto_send": settings.live_auto_send,
        "live_min_confidence": settings.live_min_confidence,
    }


def _thaw_settings(raw: Any) -> DashboardSettings:
    from bot.shapes import dashboard_settings_from

    return dashboard_settings_from(raw if isinstance(raw, dict) else {})


def _freeze_holding(holding: Holding) -> dict[str, Any]:
    return {
        "symbol": holding.symbol,
        "kind": holding.kind,
        "side": holding.side,
        "strike": holding.strike,
        "expiry": holding.expiry,
        "qty": holding.qty,
    }


def _thaw_holding(raw: dict[str, Any]) -> Holding:
    strike = raw.get("strike")
    expiry = raw.get("expiry")
    return Holding(
        symbol=str(raw.get("symbol", "")),
        kind=str(raw.get("kind", "")),
        side=str(raw.get("side", "")),
        strike=None if strike is None else float(strike),
        expiry=None if expiry is None else str(expiry),
        qty=float(raw.get("qty", 1.0)),
    )


def _thaw_profile(raw: dict[str, Any]) -> OperatorProfile:
    return OperatorProfile(
        risk_tolerance=str(raw["risk_tolerance"]),
        portfolio_size=float(raw["portfolio_size"]),
        knowledge=str(raw["knowledge"]),
        options_ok=bool(raw["options_ok"]),
    )


def _freeze_paper_account(account: PaperAccount) -> dict[str, Any]:
    return {
        "account_id": account.account_id,
        "state": {
            "account_size": account.state.account_size,
            "risk_per_trade": account.state.risk_per_trade,
            "day_pnl": account.state.day_pnl,
            "halt_active": account.state.halt_active,
            "kill_active": account.state.kill_active,
        },
        "total_pnl": account.total_pnl,
        "day_pnl": dict(account.day_pnl),
        "equity_curve": [[day, equity] for day, equity in account.equity_curve],
        "peak_equity": account.peak_equity,
        "peak_day_pnl": account.peak_day_pnl,
        "last_day": account.last_day,
    }


def _thaw_paper_account(raw: dict[str, Any]) -> PaperAccount:
    state = raw.get("state", {})
    peak = raw.get("peak_day_pnl")
    return PaperAccount(
        account_id=str(raw.get("account_id", "")),
        state=RiskState(
            account_size=float(state.get("account_size", 0.0)),
            risk_per_trade=float(state.get("risk_per_trade", 0.0)),
            day_pnl=float(state.get("day_pnl", 0.0)),
            halt_active=bool(state.get("halt_active", False)),
            kill_active=bool(state.get("kill_active", False)),
        ),
        total_pnl=float(raw.get("total_pnl", 0.0)),
        day_pnl={str(day): float(pnl) for day, pnl in (raw.get("day_pnl") or {}).items()},
        equity_curve=tuple(
            (str(day), float(equity)) for day, equity in (raw.get("equity_curve") or [])
        ),
        peak_equity=float(raw.get("peak_equity", 0.0)),
        peak_day_pnl=None if peak is None else float(peak),
        last_day=str(raw.get("last_day", "")),
    )


def _freeze_deployment(deployment: StrategyDeployment) -> dict[str, Any]:
    return {
        "id": deployment.id,
        "strategy_id": deployment.strategy_id,
        "symbols": list(deployment.symbols),
        "mode": deployment.mode,
        "capital_cap": deployment.capital_cap,
        "target_utilization": deployment.target_utilization,
        "status": deployment.status,
        "profit_target_pct": deployment.profit_target_pct,
        "close_dte": deployment.close_dte,
        "max_per_symbol": deployment.max_per_symbol,
        "sizing_scale": deployment.sizing_scale,
    }


def _thaw_deployment(raw: dict[str, Any]) -> StrategyDeployment:
    return StrategyDeployment(
        id=str(raw.get("id", "")),
        strategy_id=str(raw.get("strategy_id", "")),
        symbols=tuple(str(item).strip().upper() for item in (raw.get("symbols") or []) if str(item).strip()),
        mode=str(raw.get("mode", "paper")),
        capital_cap=float(raw.get("capital_cap", 50000.0)),
        target_utilization=float(raw.get("target_utilization", 0.7)),
        status=str(raw.get("status", "active")),
        profit_target_pct=float(raw.get("profit_target_pct", 0.5)),
        close_dte=int(raw.get("close_dte", 5)),
        max_per_symbol=int(raw.get("max_per_symbol", 3)),
        sizing_scale=float(raw.get("sizing_scale", 1.0)),
    )


def _freeze_band_plan(plan: BandPlan) -> dict[str, Any]:
    return {
        "symbol": plan.symbol,
        "target": plan.target,
        "cash": plan.cash,
        "trend_symbol": plan.trend_symbol,
        "band_pct": plan.band_pct,
        "trend_band_pct": plan.trend_band_pct,
        "fast": plan.fast,
        "slow": plan.slow,
        "cost_bps": plan.cost_bps,
        "start": plan.start,
        "sweep": None if plan.sweep is None else {
            "symbols": list(plan.sweep.symbols),
            "pct": plan.sweep.pct,
            "floor": plan.sweep.floor,
        },
    }


def _thaw_band_plan(raw: dict[str, Any]) -> BandPlan:
    defaults = BandPlan("", 0.0, 0.0)
    trend = raw.get("trend_symbol")
    start = raw.get("start")
    raw_sweep = raw.get("sweep")
    sweep = None
    if isinstance(raw_sweep, dict) and raw_sweep.get("symbols"):
        sweep = BandSweep(
            tuple(str(s) for s in raw_sweep["symbols"]),
            float(raw_sweep.get("pct", BandSweep(()).pct)),
            float(raw_sweep.get("floor", 0.0)),
        )
    return BandPlan(
        symbol=str(raw["symbol"]),
        target=float(raw["target"]),
        cash=float(raw["cash"]),
        trend_symbol=None if trend is None else str(trend),
        band_pct=float(raw.get("band_pct", defaults.band_pct)),
        trend_band_pct=float(raw.get("trend_band_pct", defaults.trend_band_pct)),
        fast=int(raw.get("fast", defaults.fast)),
        slow=int(raw.get("slow", defaults.slow)),
        cost_bps=float(raw.get("cost_bps", defaults.cost_bps)),
        start=None if start is None else str(start),
        sweep=sweep,
    )


def _write_json(path: str, payload: Any) -> None:
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


KEEP_SNAPSHOTS_PER_UNDERLYING = 500
KEEP_BARS_PER_UNDERLYING = 500
KEEP_JOURNAL_ENTRIES = 20000
KEEP_IV_PER_SYMBOL = 600


def save_bundle(
    store_dir: str,
    store: SnapshotStore,
    journal: Journal,
    keep_snapshots: int = KEEP_SNAPSHOTS_PER_UNDERLYING,
    keep_bars: int = KEEP_BARS_PER_UNDERLYING,
    keep_journal: int = KEEP_JOURNAL_ENTRIES,
    keep_iv: int = KEEP_IV_PER_SYMBOL,
) -> dict[str, float]:
    os.makedirs(store_dir, exist_ok=True)
    counts: dict[str, int] = {}
    kept: list[tuple[str, ChainSnapshot]] = []
    for snapshot_id, snapshot in reversed(store.snapshots_in_order()):
        seen = counts.get(snapshot.underlying, 0)
        if seen >= keep_snapshots:
            continue
        counts[snapshot.underlying] = seen + 1
        kept.append((snapshot_id, snapshot))
    kept.reverse()
    _write_json(
        os.path.join(store_dir, SNAPSHOTS_FILE),
        [_freeze_snapshot(snapshot_id, snapshot) for snapshot_id, snapshot in kept],
    )
    _write_json(
        os.path.join(store_dir, BARS_FILE),
        [
            _freeze_bar(underlying, bar)
            for underlying, bars in store.all_bars().items()
            for bar in bars[-keep_bars:]
        ],
    )
    _write_json(
        os.path.join(store_dir, JOURNAL_FILE),
        [_freeze_entry(entry) for entry in journal.entries()[-keep_journal:]],
    )
    profile = store.read_profile()
    _write_json(
        os.path.join(store_dir, PROFILE_FILE),
        _freeze_profile(profile) if profile is not None else None,
    )
    _write_json(
        os.path.join(store_dir, IV_FILE),
        {
            symbol: {day: days[day] for day in sorted(days)[-keep_iv:]}
            for symbol, days in store.all_iv().items()
        },
    )
    _write_json(
        os.path.join(store_dir, HOLDINGS_FILE),
        [_freeze_holding(holding) for holding in store.read_holdings()],
    )
    _write_json(os.path.join(store_dir, SETTINGS_FILE), _freeze_settings(store.read_settings()))
    _write_json(
        os.path.join(store_dir, EARNINGS_FILE),
        {symbol: day.isoformat() for symbol, day in store.all_earnings().items()},
    )
    _write_json(os.path.join(store_dir, ALERT_RULES_FILE), store.list_alert_rules())
    _write_json(
        os.path.join(store_dir, PAPER_ACCOUNTS_FILE),
        [_freeze_paper_account(account) for account in store.all_paper_accounts().values()],
    )
    _write_json(
        os.path.join(store_dir, DEPLOYMENTS_FILE),
        [_freeze_deployment(deployment) for deployment in store.list_deployments()],
    )
    _write_json(
        os.path.join(store_dir, HISTORY_FILE),
        [
            _freeze_bar(symbol, bar)
            for symbol, bars in store.all_history().items()
            for bar in bars
        ],
    )
    plan = store.read_band_plan()
    _write_json(
        os.path.join(store_dir, BAND_PLAN_FILE),
        _freeze_band_plan(plan) if plan is not None else None,
    )
    run = store.read_band_run()
    _write_json(
        os.path.join(store_dir, BAND_RUN_FILE),
        None if run is None else {
            "plan": _freeze_band_plan(run.plan),
            "started_day": run.started_day,
            "last_day": run.last_day,
            "checked_day": run.checked_day,
        },
    )
    return bundle_mtimes(store_dir)


def load_bundle(store_dir: str) -> tuple[SnapshotStore, Journal]:
    store, journal = SnapshotStore(), Journal()
    snapshots_path = os.path.join(store_dir, SNAPSHOTS_FILE)
    if os.path.exists(snapshots_path):
        for raw in _read_json(snapshots_path):
            _, snapshot = _thaw_snapshot(raw)
            store.save(snapshot)
    bars_path = os.path.join(store_dir, BARS_FILE)
    if os.path.exists(bars_path):
        for raw in _read_json(bars_path):
            underlying, bar = _thaw_bar(raw)
            store.save_bar(underlying, bar)
    journal_path = os.path.join(store_dir, JOURNAL_FILE)
    if os.path.exists(journal_path):
        for raw in _read_json(journal_path):
            payload = _thaw_value(raw.get("payload", {}))
            journal.append(_thaw_datetime(raw["timestamp_utc"]), str(raw["kind"]), dict(payload))
    profile_path = os.path.join(store_dir, PROFILE_FILE)
    if os.path.exists(profile_path):
        raw_profile = _read_json(profile_path)
        if raw_profile is not None:
            store.save_profile(_thaw_profile(raw_profile))
    iv_path = os.path.join(store_dir, IV_FILE)
    if os.path.exists(iv_path):
        raw_iv = _read_json(iv_path)
        if isinstance(raw_iv, dict):
            for symbol, days in raw_iv.items():
                if isinstance(days, dict):
                    for day, value in days.items():
                        store.save_iv(str(symbol), str(day), float(value))
    holdings_path = os.path.join(store_dir, HOLDINGS_FILE)
    if os.path.exists(holdings_path):
        raw_holdings = _read_json(holdings_path)
        if isinstance(raw_holdings, list):
            store.save_holdings([_thaw_holding(item) for item in raw_holdings if isinstance(item, dict)])
    settings_path = os.path.join(store_dir, SETTINGS_FILE)
    if os.path.exists(settings_path):
        try:
            store.save_settings(_thaw_settings(_read_json(settings_path)))
        except ValueError:
            pass
    earnings_path = os.path.join(store_dir, EARNINGS_FILE)
    if os.path.exists(earnings_path):
        raw_earnings = _read_json(earnings_path)
        if isinstance(raw_earnings, dict):
            for symbol, day in raw_earnings.items():
                try:
                    store.save_earnings(str(symbol), str(day))
                except ValueError:
                    continue
    rules_path = os.path.join(store_dir, ALERT_RULES_FILE)
    if os.path.exists(rules_path):
        raw_rules = _read_json(rules_path)
        if isinstance(raw_rules, list):
            store.restore_alert_rules([item for item in raw_rules if isinstance(item, dict)])
    accounts_path = os.path.join(store_dir, PAPER_ACCOUNTS_FILE)
    if os.path.exists(accounts_path):
        raw_accounts = _read_json(accounts_path)
        if isinstance(raw_accounts, list):
            for item in raw_accounts:
                if isinstance(item, dict):
                    store.save_paper_account(_thaw_paper_account(item))
    deployments_path = os.path.join(store_dir, DEPLOYMENTS_FILE)
    if os.path.exists(deployments_path):
        raw_deployments = _read_json(deployments_path)
        if isinstance(raw_deployments, list):
            for item in raw_deployments:
                if isinstance(item, dict) and item.get("id"):
                    store.save_deployment(_thaw_deployment(item))
    history_path = os.path.join(store_dir, HISTORY_FILE)
    if os.path.exists(history_path):
        raw_history = _read_json(history_path)
        if isinstance(raw_history, list):
            for item in raw_history:
                if isinstance(item, dict):
                    symbol, bar = _thaw_bar(item)
                    store.save_history(symbol, [bar])
    band_path = os.path.join(store_dir, BAND_PLAN_FILE)
    if os.path.exists(band_path):
        raw_plan = _read_json(band_path)
        if isinstance(raw_plan, dict):
            store.save_band_plan(_thaw_band_plan(raw_plan))
    run_path = os.path.join(store_dir, BAND_RUN_FILE)
    if os.path.exists(run_path):
        raw_run = _read_json(run_path)
        if isinstance(raw_run, dict) and isinstance(raw_run.get("plan"), dict):
            last = raw_run.get("last_day")
            checked = raw_run.get("checked_day")
            store.save_band_run(
                BandPaperRun(
                    _thaw_band_plan(raw_run["plan"]),
                    str(raw_run["started_day"]),
                    None if last is None else str(last),
                    None if checked is None else str(checked),
                )
            )
    return store, journal


BUNDLE_FILES = (
    SNAPSHOTS_FILE, BARS_FILE, JOURNAL_FILE, PROFILE_FILE, IV_FILE, HOLDINGS_FILE,
    SETTINGS_FILE, EARNINGS_FILE, ALERT_RULES_FILE, PAPER_ACCOUNTS_FILE, DEPLOYMENTS_FILE,
    HISTORY_FILE, BAND_PLAN_FILE, BAND_RUN_FILE,
)


def bundle_mtimes(store_dir: str) -> dict[str, float]:
    mtimes: dict[str, float] = {}
    for name in BUNDLE_FILES:
        path = os.path.join(store_dir, name)
        try:
            mtimes[name] = os.path.getmtime(path)
        except OSError:
            continue
    return mtimes


def refresh_bundle(store_dir: str, store: SnapshotStore, journal: Journal) -> bool:
    try:
        fresh_store, fresh_journal = load_bundle(store_dir)
    except (OSError, ValueError):
        return False
    store.restore(fresh_store)
    journal.merge(fresh_journal)
    return True
