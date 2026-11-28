from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, time as clock, timezone
from typing import Any, Callable, Mapping

from bot.config import env_value, read_dotenv as _read_dotenv
from bot.greeks import ET_ZONE, fill_greeks
from bot.journal import Journal
from bot.shapes import Bar, ChainSnapshot, DashboardSettings, OptionContract
from bot.store import SnapshotStore

TRADIER_SANDBOX_URL = "https://sandbox.tradier.com/v1"
TRADIER_PRODUCTION_URL = "https://api.tradier.com/v1"
ALPACA_BASE_URL = "https://data.alpaca.markets"
FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
MARKETDATA_BASE_URL = "https://api.marketdata.app/v1"
YAHOO_BASE_URL = "https://query1.finance.yahoo.com"
ALPHA_VANTAGE_URL = "https://www.alphavantage.co/query"

HTTP_TIMEOUT_SECONDS = 10.0
BAR_DAYS = 5
TRADIER_MAX_EXPIRIES = 3
# Expiries are picked by days-to-expiry targets, not by position: the
# nearest two expiries of a daily name are 0-1 DTE, which left the
# 7-30 DTE deployment band and month-timeframe cards with no chain.
TRADIER_EXPIRY_DTE_TARGETS = (0, 7, 21)
FEED_CACHE_TTL_SECONDS = 60.0
_FEED_CACHE: dict[str, tuple[float, object]] = {}

HttpGet = Callable[..., Any]


class FeedConfigError(ValueError):
    pass


class FeedUnavailableError(RuntimeError):
    pass


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _feed_timeout(explicit: float | None = None) -> float:
    if explicit is not None and explicit > 0:
        return explicit
    try:
        configured = float(os.environ.get("FEED_TIMEOUT_SECONDS", "") or 0)
    except ValueError:
        configured = 0.0
    return configured if configured > 0 else HTTP_TIMEOUT_SECONDS


def _feed_cache_ttl() -> float:
    try:
        configured = float(os.environ.get("FEED_CACHE_TTL_SECONDS", "") or 0)
    except ValueError:
        configured = 0.0
    return configured if configured >= 0 else FEED_CACHE_TTL_SECONDS


def _cache_key(url: str, params: dict[str, Any] | None) -> str:
    items = sorted((k, "" if v is None else str(v)) for k, v in (params or {}).items())
    return f"{url}?{'&'.join(f'{k}={v}' for k, v in items)}"


def clear_feed_cache() -> None:
    _FEED_CACHE.clear()


def _urllib_get(url: str, headers: dict[str, str] | None, params: dict[str, Any] | None, timeout: float) -> Any:
    effective_timeout = _feed_timeout(timeout)
    ttl = _feed_cache_ttl()
    key = _cache_key(url, params)
    if ttl > 0:
        hit = _FEED_CACHE.get(key)
        if hit is not None and hit[0] > time.time():
            return hit[1]
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    full_url = url + ("?" + query if query else "")
    request = urllib.request.Request(full_url, headers=headers or {})
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=effective_timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
                if ttl > 0:
                    _FEED_CACHE[key] = (time.time() + ttl, payload)
                return payload
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
        if attempt < 2:
            time.sleep(0.15 * (2**attempt))
    raise FeedUnavailableError(f"feed request failed after retries: {type(last_error).__name__}") from last_error


def _canned_get(url: str, headers: dict[str, str] | None, params: dict[str, Any] | None, timeout: float) -> Any:
    if "alphavantage" in url:
        return {
            "Time Series (Daily)": {
                "2026-10-27": {
                    "1. open": "100.5", "2. high": "103.0", "3. low": "100.0",
                    "4. close": "102.0", "5. volume": "1200",
                },
                "2026-10-26": {
                    "1. open": "100.0", "2. high": "101.0", "3. low": "99.0",
                    "4. close": "100.5", "5. volume": "1000",
                },
            }
        }
    if "options/expirations" in url:
        return {"expirations": {"date": ["2026-11-20"]}}
    if "options/chains" in url:
        return {
            "options": {
                "option": [
                    {
                        "strike": 100.0,
                        "expiration_date": "2026-11-20",
                        "option_type": "call",
                        "open_interest": 1000.0,
                    }
                ]
            }
        }
    if "options/chain" in url:
        return {
            "s": "ok",
            "side": ["call"],
            "strike": [100.0],
            "expiration": [1763596800],
            "openInterest": [500.0],
            "gamma": [0.05],
            "vega": [0.11],
            "delta": [0.55],
            "bid": [2.40],
            "ask": [2.60],
            "last": [2.50],
            "iv": [0.30],
        }
    if "/bars" in url:
        parts = url.split("?")[0].rstrip("/").split("/")
        symbol = parts[parts.index("stocks") + 1] if "stocks" in parts else "SPY"
        return {
            "bars": {
                symbol or "SPY": [
                    {"t": "2026-10-26T00:00:00Z", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 1000.0},
                    {"t": "2026-10-27T00:00:00Z", "o": 100.5, "h": 103.0, "l": 100.0, "c": 102.0, "v": 1200.0},
                ]
            }
        }
    if "quote" in url:
        return {
            "c": 102.0,
            "h": 103.0,
            "l": 100.0,
            "o": 100.5,
            "pc": 100.0,
            "t": 1761609600,
        }
    if "chart" in url:
        return {
            "chart": {
                "result": [
                    {
                        "timestamp": [1761523200, 1761609600],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [100.0, 100.5],
                                    "high": [101.0, 103.0],
                                    "low": [99.0, 100.0],
                                    "close": [100.5, 102.0],
                                    "volume": [1000.0, 1200.0],
                                }
                            ]
                        },
                    }
                ],
                "error": None,
            }
        }
    raise ValueError(f"no canned payload for {url}")


def _credential_or_offline(ctx: FeedContext, name: str) -> str:
    if ctx.http_get is _canned_get:
        return "offline"
    return ctx.require(name)


@dataclass(frozen=True)
class FeedContext:
    underlying: str
    credentials: Mapping[str, str] = field(default_factory=dict)
    http_get: HttpGet = _canned_get
    ledger_dir: str = ""

    def require(self, name: str) -> str:
        try:
            return self.credentials[name]
        except KeyError:
            raise FeedConfigError(f"missing credential {name} for live feed") from None


CREDENTIAL_NAMES = (
    "TRADIER_ACCESS_TOKEN",
    "APCA_API_KEY_ID",
    "APCA_API_SECRET_KEY",
    "FINNHUB_API_KEY",
    "MARKETDATA_API_KEY",
    "ALPHA_VANTAGE_API_KEY",
)


def _read_env(dotenv_path: str = ".env") -> dict[str, str]:
    file_values = _read_dotenv(dotenv_path)
    return {
        name: os.environ.get(name, file_values.get(name, ""))
        for name in CREDENTIAL_NAMES
        if os.environ.get(name) or file_values.get(name)
    }


def _tradier_base() -> str:
    return env_value("TRADIER_BASE_URL", TRADIER_SANDBOX_URL)


def default_context(underlying: str = "SPY") -> FeedContext:
    return FeedContext(
        underlying=underlying, credentials=_read_env(), http_get=_canned_get,
        ledger_dir=env_value("LEDGER_DIR", ""),
    )


def live_context(underlying: str) -> FeedContext:
    return FeedContext(
        underlying=underlying, credentials=_read_env(), http_get=_urllib_get,
        ledger_dir=env_value("LEDGER_DIR", ""),
    )


def _tradier_expiry(entry: Any) -> str | None:
    if isinstance(entry, dict):
        value = entry.get("date") or entry.get("expiration")
        return str(value) if value is not None else None
    return str(entry) if entry is not None else None


def _select_expiries(expiries: list[str], today) -> list[str]:
    picked: list[str] = []
    parsed: list[tuple[int, str]] = []
    for expiry in expiries:
        try:
            day = datetime.fromisoformat(str(expiry)[:10]).date()
        except ValueError:
            continue
        parsed.append(((day - today).days, expiry))
    if not parsed:
        return list(expiries[:TRADIER_MAX_EXPIRIES])
    parsed.sort(key=lambda item: item[0])
    for target in TRADIER_EXPIRY_DTE_TARGETS:
        for dte, expiry in parsed:
            if dte >= target and expiry not in picked:
                picked.append(expiry)
                break
    return picked[:TRADIER_MAX_EXPIRIES]


def _tradier_sandbox(ctx: FeedContext) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {_credential_or_offline(ctx, 'TRADIER_ACCESS_TOKEN')}", "Accept": "application/json"}
    base = _tradier_base()
    greeks = "false" if base == TRADIER_SANDBOX_URL else "true"
    expirations_payload = ctx.http_get(
        f"{base}/markets/options/expirations",
        headers=headers,
        params={"symbol": ctx.underlying, "includeAllRoots": "true"},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    node = expirations_payload.get("expirations") or {}
    raw_expiries = _as_list(node.get("date") or node.get("expiration"))
    expiries = [e for e in (_tradier_expiry(entry) for entry in raw_expiries) if e]
    contracts: list[dict[str, Any]] = []
    for expiry in _select_expiries(expiries, _now_utc().date()):
        chain_payload = ctx.http_get(
            f"{base}/markets/options/chains",
            headers=headers,
            params={"symbol": ctx.underlying, "expiration": expiry, "greeks": greeks},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        for item in _as_list((chain_payload.get("options") or {}).get("option")):
            side = str(item.get("option_type") or "").lower()
            if item.get("strike") is None or side not in ("call", "put"):
                continue
            greek_values = item.get("greeks") or {}
            contracts.append(
                {
                    "strike": float(item["strike"]),
                    "expiry": str(item.get("expiration_date") or expiry),
                    "call_or_put": side,
                    "open_interest": float(item.get("open_interest") or 0.0),
                    "gamma": greek_values.get("gamma"),
                    "vega": greek_values.get("vega"),
                    "delta": greek_values.get("delta"),
                    "charm": greek_values.get("charm"),
                    "vanna": greek_values.get("vanna"),
                    "price": item.get("last"),
                    "bid": item.get("bid"),
                    "ask": item.get("ask"),
                }
            )
    return {"underlying": ctx.underlying, "contracts": contracts}


def _alpaca(ctx: FeedContext) -> dict[str, Any]:
    headers = {
        "APCA-API-KEY-ID": _credential_or_offline(ctx, "APCA_API_KEY_ID"),
        "APCA-API-SECRET-KEY": _credential_or_offline(ctx, "APCA_API_SECRET_KEY"),
    }
    payload = ctx.http_get(
        f"{ALPACA_BASE_URL}/v2/stocks/{ctx.underlying}/bars",
        headers=headers,
        params={"timeframe": "1Day", "limit": str(BAR_DAYS), "adjustment": "raw", "feed": "iex"},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    node = payload.get("bars")
    rows = node.get(ctx.underlying, []) if isinstance(node, dict) else _as_list(node)
    bars: list[dict[str, Any]] = [
        {
            "timestamp": datetime.fromisoformat(str(row["t"]).replace("Z", "+00:00")),
            "open": float(row["o"]),
            "high": float(row["h"]),
            "low": float(row["l"]),
            "close": float(row["c"]),
            "volume": float(row.get("v") or 0.0),
        }
        for row in rows
        if row.get("t") is not None
    ]
    bars.sort(key=lambda b: b["timestamp"])
    return {"underlying": ctx.underlying, "bars": bars}


def _finnhub(ctx: FeedContext) -> dict[str, Any]:
    payload = ctx.http_get(
        f"{FINNHUB_BASE_URL}/quote",
        headers={},
        params={
            "symbol": ctx.underlying,
            "token": _credential_or_offline(ctx, "FINNHUB_API_KEY"),
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    if payload.get("c") is None:
        return {"underlying": ctx.underlying, "bars": []}
    stamp = payload.get("t")
    timestamp = datetime.fromtimestamp(int(stamp), tz=timezone.utc) if stamp else _now_utc()
    close = float(payload["c"])
    bars = [
        {
            "timestamp": timestamp,
            "open": float(payload.get("o") or close),
            "high": float(payload.get("h") or close),
            "low": float(payload.get("l") or close),
            "close": close,
            "volume": 0.0,
        }
    ]
    return {"underlying": ctx.underlying, "bars": bars}


def _marketdata_eod(ctx: FeedContext) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {_credential_or_offline(ctx, 'MARKETDATA_API_KEY')}", "Accept": "application/json"}
    payload = ctx.http_get(
        f"{MARKETDATA_BASE_URL}/options/chain/{ctx.underlying}/",
        headers=headers,
        params={},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    columns = payload
    count = len(columns.get("strike") or [])
    contracts: list[dict[str, Any]] = []
    for index in range(count):
        side = str((columns.get("side") or [None] * count)[index] or "").lower()
        if side not in ("call", "put"):
            continue
        strike = (columns.get("strike") or [None] * count)[index]
        raw_expiry = (columns.get("expiration") or [None] * count)[index]
        if strike is None or raw_expiry is None:
            continue
        expiry = (
            datetime.fromtimestamp(int(raw_expiry), tz=timezone.utc).date().isoformat()
            if isinstance(raw_expiry, (int, float))
            else str(raw_expiry)
        )

        def at(name: str) -> Any:
            values = columns.get(name) or [None] * count
            return values[index] if index < len(values) else None

        contracts.append(
            {
                "strike": float(strike),
                "expiry": expiry,
                "call_or_put": side,
                "open_interest": float(at("openInterest") or 0.0),
                "gamma": at("gamma"),
                "vega": at("vega"),
                "delta": at("delta"),
                "charm": at("charm"),
                "vanna": at("vanna"),
                "price": at("last"),
                "bid": at("bid"),
                "ask": at("ask"),
                "iv": at("iv"),
            }
        )
    return {"underlying": ctx.underlying, "contracts": contracts}


def _yahoo_bars(
    ctx: FeedContext, interval: str, span: str, strict: bool = False, adjusted: bool = False
) -> dict[str, Any]:
    payload = ctx.http_get(
        f"{YAHOO_BASE_URL}/v8/finance/chart/{ctx.underlying}",
        headers={"User-Agent": "trading-bot/0.1"},
        params={"interval": interval, "range": span},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    results = _as_list((payload.get("chart") or {}).get("result"))
    node = results[0] if results else {}
    stamps = node.get("timestamp") or []
    quotes = _as_list((node.get("indicators") or {}).get("quote"))
    quote = quotes[0] if quotes else {}
    adjclose: list[Any] = []
    if adjusted:
        adj_nodes = _as_list((node.get("indicators") or {}).get("adjclose"))
        adjclose = (adj_nodes[0] if adj_nodes else {}).get("adjclose") or []
    bars: list[dict[str, Any]] = []
    for i, (stamp, o, h, low, c, v) in enumerate(
        zip(
            stamps,
            quote.get("open") or [],
            quote.get("high") or [],
            quote.get("low") or [],
            quote.get("close") or [],
            quote.get("volume") or [],
        )
    ):
        if stamp is None or c is None or (strict and o is None):
            continue
        adj = adjclose[i] if i < len(adjclose) else None
        scale = float(adj) / float(c) if adj is not None and float(c) > 0 else 1.0
        bars.append(
            {
                "timestamp": datetime.fromtimestamp(int(stamp), tz=timezone.utc),
                "open": float(o or c) * scale,
                "high": float(h or c) * scale,
                "low": float(low or c) * scale,
                "close": float(c) * scale,
                "volume": float(v or 0.0),
            }
        )
    bars.sort(key=lambda b: b["timestamp"])
    return {"underlying": ctx.underlying, "bars": bars}


def _yfinance(ctx: FeedContext) -> dict[str, Any]:
    return _yahoo_bars(ctx, "1d", f"{BAR_DAYS}d")


INTRADAY_INTERVAL = "15m"
INTRADAY_SPAN = "5d"

# Top 50 NYSE listings by market cap, Nasdaq screener 2026-11-01.
# Intraday history is fetched on demand for these symbols only.
INTRADAY_TOP50 = (
    "TSM", "LLY", "BRK-A", "BRK-B", "JPM", "XOM", "V", "JNJ", "MA", "ABBV",
    "CVX", "ORCL", "KO", "PG", "UNH", "MRK", "BAC", "HD", "PM", "GE",
    "NVS", "DELL", "MS", "SHEL", "CAT", "HSBC", "SAP", "RY", "AZN", "GS",
    "RTX", "TMO", "MUFG", "TM", "WFC", "IBM", "BABA", "GEV", "ANET", "CCZ",
    "AXP", "C", "BHP", "TD", "TTE", "APH", "KOF", "DIS", "CRM", "BLK",
)


def sanitize_symbol(raw: str) -> str:
    """Yahoo form for a screener-style symbol: BRK/B -> BRK-B."""
    return str(raw or "").strip().upper().replace("/", "-").replace(".", "-")


_SYMBOL_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,9}")
SESSION_CLOSE = clock(16, 0)


def validate_symbol(raw: Any, name: str = "symbol") -> str:
    """Reject anything that is not a plain ticker before it can reach a URL, then normalise it."""
    upper = str(raw or "").strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(upper) or ".." in upper:
        raise ValueError(f"{name} must be 1 to 10 letters, digits, dots or dashes")
    return sanitize_symbol(upper)


def _drop_open_session(bars: list[Bar], now: datetime) -> list[Bar]:
    local = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(ET_ZONE)
    if local.time() >= SESSION_CLOSE:
        return bars
    return [b for b in bars if b.timestamp_utc.astimezone(ET_ZONE).date() != local.date()]


def ingest_intraday(
    symbol: str,
    store: SnapshotStore,
    journal: Journal,
    now: datetime,
    context_factory: Callable[[str], FeedContext] = live_context,
    interval: str = INTRADAY_INTERVAL,
    span: str = INTRADAY_SPAN,
) -> list[Bar]:
    """Fetch one week of intraday bars via Yahoo and store them tagged by interval."""
    context = context_factory(sanitize_symbol(symbol))
    started = time.perf_counter()
    raw = _yahoo_bars(context, interval, span)
    latency_ms = (time.perf_counter() - started) * 1000.0
    bars = [
        Bar(
            interval=interval,
            timestamp_utc=b["timestamp"],
            open=b["open"],
            high=b["high"],
            low=b["low"],
            close=b["close"],
            volume=b["volume"],
        )
        for b in raw["bars"]
    ]
    if not bars:
        raise FeedUnavailableError(f"feed yfinance returned no intraday bars for {symbol}")
    for bar in bars:
        store.save_bar(raw["underlying"], bar)
    journal.append(
        now,
        "bars_ingested",
        {
            "source_name": "yfinance_intraday",
            "underlying": raw["underlying"],
            "count": len(bars),
            "latency_ms": latency_ms,
            "interval": interval,
        },
    )
    return bars


HISTORY_SPAN = "10y"


def ingest_history(
    symbol: str,
    store: SnapshotStore,
    journal: Journal,
    now: datetime,
    context_factory: Callable[[str], FeedContext] = live_context,
    span: str = HISTORY_SPAN,
) -> list[Bar]:
    """Fetch long adjusted daily history via Yahoo into the store's uncapped history map.

    A bar dated today (US/Eastern) is dropped before 16:00 Eastern, since its close is not final.
    """
    context = context_factory(validate_symbol(symbol))
    raw = _yahoo_bars(context, "1d", span, strict=True, adjusted=True)
    bars = [
        Bar(
            interval="1d",
            timestamp_utc=b["timestamp"],
            open=b["open"],
            high=b["high"],
            low=b["low"],
            close=b["close"],
            volume=b["volume"],
        )
        for b in raw["bars"]
        if b["open"] > 0 and b["close"] > 0
    ]
    bars = _drop_open_session(bars, now)
    if not bars:
        raise FeedUnavailableError(f"feed yfinance returned no daily history for {context.underlying}")
    store.save_history(raw["underlying"], bars)
    journal.append(
        now,
        "history_ingested",
        {
            "source_name": "yfinance_history",
            "symbol": raw["underlying"],
            "count": len(bars),
            "first_day": bars[0].timestamp_utc.date().isoformat(),
            "last_day": bars[-1].timestamp_utc.date().isoformat(),
        },
    )
    return bars


def _alpha_vantage(ctx: FeedContext) -> dict[str, Any]:
    payload = ctx.http_get(
        ALPHA_VANTAGE_URL,
        headers={},
        params={
            "function": "TIME_SERIES_DAILY",
            "symbol": ctx.underlying,
            "outputsize": "compact",
            "apikey": _credential_or_offline(ctx, "ALPHA_VANTAGE_API_KEY"),
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    series = payload.get("Time Series (Daily)") or {}
    if not series:
        note = (
            payload.get("Note")
            or payload.get("Information")
            or payload.get("Error Message")
            or "no daily series"
        )
        raise FeedUnavailableError(f"alpha vantage: {note}")
    bars: list[dict[str, Any]] = []
    for day, node in series.items():
        try:
            stamp = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            close = float(node["4. close"])
        except (ValueError, TypeError, KeyError):
            continue
        bars.append(
            {
                "timestamp": stamp,
                "open": float(node.get("1. open") or close),
                "high": float(node.get("2. high") or close),
                "low": float(node.get("3. low") or close),
                "close": close,
                "volume": float(node.get("5. volume") or 0.0),
            }
        )
    bars.sort(key=lambda b: b["timestamp"])
    return {"underlying": ctx.underlying, "bars": bars}


_yahoo_cookies: http.cookiejar.CookieJar = http.cookiejar.CookieJar()


def _yahoo_live_payload(symbol: str) -> Any:
    timeout = _feed_timeout(None)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_yahoo_cookies))
    headers = {"User-Agent": "trading-bot/0.1"}
    crumb_request = urllib.request.Request(f"{YAHOO_BASE_URL}/v1/test/getcrumb", headers=headers)
    crumb = opener.open(crumb_request, timeout=timeout).read().decode().strip()
    url = f"{YAHOO_BASE_URL}/v7/finance/options/{symbol}?crumb={crumb}"
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_alpaca_iv(ctx: FeedContext) -> dict[str, Any]:
    payload = ctx.http_get(
        f"{ALPACA_BASE_URL}/v1beta1/options/snapshots/{ctx.underlying}",
        headers={
            "APCA-API-KEY-ID": _credential_or_offline(ctx, "APCA_API_KEY_ID"),
            "APCA-API-SECRET-KEY": _credential_or_offline(ctx, "APCA_API_SECRET_KEY"),
        },
        params={"feed": "indicative", "limit": "1000"},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    snaps = payload.get("snapshots") if isinstance(payload, dict) else None
    ivs = []
    for snap in (snaps or {}).values():
        if not isinstance(snap, dict):
            continue
        raw_iv = snap.get("impliedVolatility")
        if raw_iv is None:
            continue
        try:
            value = float(raw_iv)
        except (TypeError, ValueError):
            continue
        if value > 0:
            ivs.append(value)
    return {
        "underlying": ctx.underlying,
        "iv_average": sum(ivs) / len(ivs) if ivs else None,
        "count": len(ivs),
    }


def fetch_yahoo_iv(ctx: FeedContext) -> dict[str, Any]:
    if ctx.http_get is _urllib_get:
        payload = _yahoo_live_payload(ctx.underlying)
    else:
        payload = ctx.http_get(
            f"{YAHOO_BASE_URL}/v7/finance/options/{ctx.underlying}",
            headers={"User-Agent": "trading-bot/0.1"},
            params={},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    if not isinstance(payload, dict):
        payload = {}
    results = _as_list((payload.get("optionChain") or {}).get("result"))
    node = results[0] if results else {}
    options = _as_list(node.get("options"))
    leg = options[0] if options else {}
    ivs = []
    for row in _as_list(leg.get("calls")) + _as_list(leg.get("puts")):
        if not isinstance(row, dict):
            continue
        raw_iv = row.get("impliedVolatility")
        if raw_iv is None:
            continue
        try:
            value = float(raw_iv)
        except (TypeError, ValueError):
            continue
        if value > 0:
            ivs.append(value)
    return {
        "underlying": ctx.underlying,
        "iv_average": sum(ivs) / len(ivs) if ivs else None,
        "count": len(ivs),
    }


FEED_REGISTRY: dict[str, Callable[[FeedContext], dict[str, Any]]] = {
    "tradier_sandbox": _tradier_sandbox,
    "alpaca": _alpaca,
    "finnhub": _finnhub,
    "marketdata_eod": _marketdata_eod,
    "yfinance": _yfinance,
    "alpha_vantage": _alpha_vantage,
}

FEED_KIND: dict[str, str] = {
    "tradier_sandbox": "chain",
    "alpaca": "bars",
    "finnhub": "bars",
    "marketdata_eod": "chain",
    "yfinance": "bars",
    "alpha_vantage": "bars",
}

DAILY_QUOTA_FEEDS = frozenset({"alpha_vantage"})

CHAIN_FEEDS = ("tradier_sandbox", "marketdata_eod")
BAR_FEEDS = ("alpaca", "finnhub", "yfinance", "alpha_vantage")


def _fetched_today(feed_name: str, underlying: str, journal: Journal) -> bool:
    today = _now_utc().date()
    return any(
        entry.kind == "bars_ingested"
        and entry.payload.get("source_name") == feed_name
        and entry.payload.get("underlying") == underlying
        and entry.timestamp_utc.date() == today
        for entry in journal.entries()
    )


def ingest_chain(
    feed_name: str, store: SnapshotStore, journal: Journal, ctx: FeedContext | None = None
) -> ChainSnapshot:
    if FEED_KIND[feed_name] != "chain":
        raise ValueError(f"feed {feed_name} carries bars, not chains")
    adapter = FEED_REGISTRY[feed_name]
    started = time.perf_counter()
    raw = adapter(ctx or default_context())
    latency_ms = (time.perf_counter() - started) * 1000.0
    snapshot = ChainSnapshot(
        underlying=raw["underlying"],
        timestamp_utc=_now_utc(),
        source_name=feed_name,
        latency_ms=latency_ms,
        contracts_list=tuple(
            OptionContract(
                strike=c["strike"],
                expiry=c["expiry"],
                call_or_put=c["call_or_put"],
                open_interest=c["open_interest"],
                gamma=c.get("gamma"),
                vega=c.get("vega"),
                delta=c.get("delta"),
                charm=c.get("charm"),
                vanna=c.get("vanna"),
                price=c.get("price"),
                bid=c.get("bid"),
                ask=c.get("ask"),
                iv=c.get("iv"),
            )
            for c in raw["contracts"]
        ),
    )
    latest_bar = store.read_latest_bar(raw["underlying"])
    modelled_contracts, modelled = fill_greeks(
        snapshot.contracts_list, snapshot.timestamp_utc, latest_bar.close if latest_bar is not None else None
    )
    snapshot = replace(snapshot, contracts_list=modelled_contracts)
    snapshot_id = store.save(snapshot)
    journal.append(
        snapshot.timestamp_utc,
        "snapshot_ingested",
        {
            "snapshot_id": snapshot_id, "source_name": feed_name, "latency_ms": latency_ms,
            "modelled_greeks": modelled,
        },
    )
    ivs = [c.iv for c in snapshot.contracts_list if c.iv is not None]
    if ivs:
        store.save_iv(raw["underlying"], snapshot.timestamp_utc.isoformat(), sum(ivs) / len(ivs))
    return snapshot


def ingest_bars(feed_name: str, store: SnapshotStore, journal: Journal, ctx: FeedContext | None = None) -> list[Bar]:
    if FEED_KIND[feed_name] != "bars":
        raise ValueError(f"feed {feed_name} carries chains, not bars")
    adapter = FEED_REGISTRY[feed_name]
    context = ctx or default_context()
    quota_day = ""
    if feed_name in DAILY_QUOTA_FEEDS:
        if context.ledger_dir:
            from bot.ledger import release_quota, reserve_quota

            quota_day = _now_utc().date().isoformat()
            if not reserve_quota(context.ledger_dir, feed_name, context.underlying, quota_day):
                raise FeedUnavailableError(
                    f"feed {feed_name} quota already reserved today for {context.underlying}"
                )
            journal.append(
                _now_utc(), "quota_reserved", {"source_name": feed_name, "underlying": context.underlying}
            )
        elif _fetched_today(feed_name, context.underlying, journal):
            raise FeedUnavailableError(f"feed {feed_name} already fetched today for {context.underlying}")
    try:
        started = time.perf_counter()
        raw = adapter(context)
        latency_ms = (time.perf_counter() - started) * 1000.0
        bars = [
            Bar(
                interval="1d",
                timestamp_utc=b["timestamp"],
                open=b["open"],
                high=b["high"],
                low=b["low"],
                close=b["close"],
                volume=b["volume"],
            )
            for b in raw["bars"]
        ]
        if not bars:
            raise FeedUnavailableError(f"feed {feed_name} returned no bars")
    except Exception:
        if quota_day:
            from bot.ledger import release_quota

            release_quota(context.ledger_dir, feed_name, context.underlying, quota_day)
            journal.append(
                _now_utc(), "quota_released", {"source_name": feed_name, "underlying": context.underlying}
            )
        raise
    for bar in bars:
        store.save_bar(raw["underlying"], bar)
    journal.append(
        _now_utc(),
        "bars_ingested",
        {"source_name": feed_name, "underlying": raw["underlying"], "count": len(bars), "latency_ms": latency_ms},
    )
    return bars


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def feed_health(journal: Journal, now: datetime) -> dict[str, dict[str, Any]]:
    """Per-feed health sourced from journaled ingest outcomes.

    Fallback depth counts consecutive same-kind failures before each success,
    which mirrors how ingest_first_working walks the ordered feed lists.
    """
    stats: dict[str, dict[str, Any]] = {
        name: {
            "kind": FEED_KIND[name],
            "successes": 0,
            "failures": 0,
            "latencies": [],
            "last_success_utc": None,
            "last_error": None,
            "last_depth": None,
            "quota_reserved_today": 0,
            "quota_released_today": 0,
        }
        for name in FEED_REGISTRY
    }
    run_failures = {"chain": 0, "bars": 0}
    today = now.date().isoformat()
    for entry in journal.entries():
        kind = entry.kind
        if kind == "feed_failed":
            feed = entry.payload.get("feed_name")
            if feed in stats:
                stats[feed]["failures"] += 1
                stats[feed]["last_error"] = entry.payload.get("error")
                run_failures[FEED_KIND[feed]] += 1
        elif kind in ("snapshot_ingested", "bars_ingested"):
            feed = entry.payload.get("source_name")
            if feed in stats:
                current = stats[feed]
                current["successes"] += 1
                current["last_success_utc"] = entry.timestamp_utc.isoformat()
                current["last_depth"] = run_failures[FEED_KIND[feed]]
                latency = entry.payload.get("latency_ms")
                if isinstance(latency, (int, float)):
                    current["latencies"].append(float(latency))
                run_failures[FEED_KIND[feed]] = 0
        elif kind == "quota_reserved":
            feed = entry.payload.get("source_name")
            if feed in stats and entry.timestamp_utc.date().isoformat() == today:
                stats[feed]["quota_reserved_today"] += 1
        elif kind == "quota_released":
            feed = entry.payload.get("source_name")
            if feed in stats and entry.timestamp_utc.date().isoformat() == today:
                stats[feed]["quota_released_today"] += 1
    for current in stats.values():
        latencies = current.pop("latencies")
        current["last_latency_ms"] = latencies[-1] if latencies else None
        current["avg_latency_ms"] = sum(latencies) / len(latencies) if latencies else None
        if current["successes"]:
            current["status"] = "ok"
        elif current["failures"]:
            current["status"] = "error"
        else:
            current["status"] = "idle"
    return stats


STATUS_CLASSES = {"ok": "fresh", "error": "stale"}


def feed_health_html(
    feeds: dict[str, dict[str, Any]], settings: DashboardSettings, underlying: str
) -> str:
    from bot.theme import page

    rows = []
    for name in sorted(feeds):
        stat = feeds[name]
        status = str(stat["status"])
        status_cls = STATUS_CLASSES.get(status)
        status_cell = (
            f"<span class=\"{status_cls}\">{html.escape(status)}</span>"
            if status_cls
            else html.escape(status)
        )
        cells = [
            html.escape(name),
            html.escape(str(stat["kind"])),
            status_cell,
            str(stat["successes"]),
            str(stat["failures"]),
            html.escape(str(stat["last_success_utc"] or "-")),
            f"{stat['last_latency_ms']:.0f} ms" if stat["last_latency_ms"] is not None else "-",
            f"{stat['avg_latency_ms']:.0f} ms" if stat["avg_latency_ms"] is not None else "-",
            str(stat["last_depth"]) if stat["last_depth"] is not None else "-",
            f"{stat['quota_reserved_today']}/{stat['quota_released_today']}",
            html.escape(str(stat["last_error"] or "-")),
        ]
        rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    ok_count = sum(1 for stat in feeds.values() if stat["status"] == "ok")
    body = (
        "<div class=\"table-scroll\"><table><thead><tr><th>feed</th><th>kind</th><th>status</th><th>ok</th><th>fail</th>"
        "<th>last success</th><th>last latency</th><th>avg latency</th>"
        "<th>fallback depth</th><th>quota today</th><th>last error</th></tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table></div>"
        "<p class=\"sub\">Status comes from journal lineage only: successes, failures, "
        "latency, and quota holds recorded per source. No feed is contacted to render this page.</p>"
    )
    return page(
        "feed health",
        "feed health",
        f"{ok_count} of {len(feeds)} feeds ok, from journal lineage",
        body,
        underlying,
        "feeds",
        settings,
        "/feeds",
        refresh=True,
    )
