import math
import re
from datetime import datetime, timedelta, timezone

import pytest

from bot.band import decide
from bot.bandpage import band_result, band_signal, parse_band_form, run_band
from bot.feeds import FeedContext, FeedUnavailableError, ingest_history
from bot.journal import Journal
from bot.muse import dispatch_tool, route_http
from bot.muse_http import FormData
from bot.shapes import BandAction, BandPlan, BandSweep, Bar, default_operator_config
from bot.slash import SLASH_COMMANDS, slash_response
from bot.store import SnapshotStore

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
CONFIG = default_operator_config()
EPOCH = 1761523200
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b")

FORM = {
    "symbol": "SPY", "target": "1000", "cash": "1000", "trend_symbol": "QQQ",
    "band_pct": "10", "trend_band_pct": "50", "fast": "3", "slow": "5",
    "cost_bps": "10", "start": "",
}


def yahoo(closes, with_gap=False, adjclose=None, stamps=None):
    open_ = [None if with_gap and i == 1 else c for i, c in enumerate(closes)]
    indicators = {"quote": [{
        "open": open_, "high": closes, "low": closes, "close": closes, "volume": [1000.0] * len(closes),
    }]}
    if adjclose is not None:
        indicators["adjclose"] = [{"adjclose": adjclose}]
    return {"chart": {"result": [{
        "timestamp": stamps or [EPOCH + 86400 * i for i in range(len(closes))],
        "indicators": indicators,
    }]}}


def wave(n=160):
    return [100.0 * (1 + 0.2 * math.sin(i / 8)) for i in range(n)]


def rising(n=160):
    return [100.0 + i for i in range(n)]


def feed(payloads):
    def http_get(url, **kwargs):
        symbol = url.rsplit("/", 1)[1]
        result = payloads[symbol]
        if isinstance(result, Exception):
            raise result
        return result

    return lambda symbol: FeedContext(underlying=symbol, http_get=http_get)


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr("bot.feeds.live_context", feed({"SPY": yahoo(wave()), "QQQ": yahoo(rising())}))


def post(fields, store, journal):
    return route_http("POST", "/band", FormData(fields), store, journal, CONFIG, NOW)


def get(store, journal=None):
    return route_http("GET", "/band", {}, store, journal or Journal(), CONFIG, NOW)


def test_ingest_history_stores_bars_skips_null_rows_and_journals():
    store, journal = SnapshotStore(), Journal()
    payload = yahoo([10.0, 11.0, None, 13.0], with_gap=True)
    bars = ingest_history("spy", store, journal, NOW, feed({"SPY": payload}))
    assert [b.close for b in bars] == [10.0, 13.0]
    assert [b.close for b in store.read_history("SPY")] == [b.close for b in bars]
    entry = journal.entries()[-1]
    assert entry.kind == "history_ingested"
    assert entry.payload["symbol"] == "SPY" and entry.payload["count"] == 2
    assert entry.payload["first_day"] < entry.payload["last_day"]


def test_ingest_history_scales_ohlc_by_adjclose_and_falls_back_without_it():
    closes = [10.0, 20.0, 40.0]
    adjusted = ingest_history(
        "SPY", SnapshotStore(), Journal(), NOW, feed({"SPY": yahoo(closes, adjclose=[5.0, 10.0, None])})
    )
    assert [b.close for b in adjusted] == [5.0, 10.0, 40.0]
    assert [(b.open, b.high, b.low) for b in adjusted[:2]] == [(5.0, 5.0, 5.0), (10.0, 10.0, 10.0)]
    raw = ingest_history("SPY", SnapshotStore(), Journal(), NOW, feed({"SPY": yahoo(closes)}))
    assert [b.close for b in raw] == closes


def _stamp(year, month, day, hour, minute=30):
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


@pytest.mark.parametrize(
    "now, kept",
    [
        (datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc), 2),
        (datetime(2026, 11, 20, 20, 59, tzinfo=timezone.utc), 2),
        (datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc), 3),
        (datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc), 3),
        (datetime(2026, 11, 21, 16, 0, tzinfo=timezone.utc), 3),
    ],
)
def test_ingest_history_drops_a_bar_for_a_session_still_in_progress(now, kept):
    stamps = [_stamp(2026, 11, 18, 14), _stamp(2026, 11, 19, 14), _stamp(2026, 11, 20, 14)]
    payload = yahoo([10.0, 11.0, 12.0], stamps=stamps)
    bars = ingest_history("SPY", SnapshotStore(), Journal(), now, feed({"SPY": payload}))
    assert len(bars) == kept
    assert [b.close for b in bars[:2]] == [10.0, 11.0]


@pytest.mark.parametrize(
    "symbol", ["A/B", "A?B", "A#B", "A%2F", "A B", "SP Y", "A..B", "..", "ABCDEFGHIJK", "-SPY", "SPY\n^X", "<b>"]
)
def test_symbols_with_url_characters_are_rejected_before_any_fetch(symbol, monkeypatch):
    def boom(name):
        raise AssertionError("must not build a feed context")

    monkeypatch.setattr("bot.feeds.live_context", boom)
    with pytest.raises(ValueError, match="symbol"):
        parse_band_form({**FORM, "symbol": symbol})
    with pytest.raises(ValueError, match="trend_symbol"):
        parse_band_form({**FORM, "trend_symbol": symbol})
    with pytest.raises(ValueError, match="symbol"):
        ingest_history(symbol, SnapshotStore(), Journal(), NOW, boom)


def test_band_tool_rejects_a_bad_symbol_without_fetching(monkeypatch):
    def boom(name):
        raise AssertionError("must not fetch")

    monkeypatch.setattr("bot.feeds.live_context", boom)
    reply = dispatch_tool("band_backtest", {"symbol": "A/B?x=1", "target": "1000", "cash": "0"},
                          SnapshotStore(), Journal(), CONFIG, NOW, "SPY")
    assert not reply.ok and "symbol" in (reply.error or "")


def test_post_band_requires_the_bearer_token_when_one_is_set(live):
    store, journal = SnapshotStore(), Journal()
    for auth in ("", "Bearer nope"):
        denied = route_http("POST", "/band", FormData(FORM), store, journal, CONFIG, NOW,
                            auth_token="secret", authorization=auth)
        assert denied.status == 401
    assert store.read_band_plan() is None and store.read_history("SPY") == []
    allowed = route_http("POST", "/band", FormData(FORM), store, journal, CONFIG, NOW,
                         auth_token="secret", authorization="Bearer secret")
    assert allowed.status == 302
    assert store.read_band_plan() is not None
    assert route_http("GET", "/band", {}, store, journal, CONFIG, NOW, auth_token="secret").status == 401


def test_ingest_history_raises_when_the_feed_has_no_rows():
    with pytest.raises(FeedUnavailableError):
        ingest_history("SPY", SnapshotStore(), Journal(), NOW, feed({"SPY": {"chart": {"result": []}}}))


@pytest.mark.parametrize(
    "change, field",
    [
        ({"symbol": ""}, "symbol"),
        ({"symbol": "<script>"}, "symbol"),
        ({"symbol": "ABCDEFGHIJK"}, "symbol"),
        ({"trend_symbol": "a b"}, "trend_symbol"),
        ({"target": ""}, "target"),
        ({"target": "0"}, "target"),
        ({"target": "1000000001"}, "target"),
        ({"target": "abc"}, "target"),
        ({"target": "nan"}, "target"),
        ({"cash": "-1"}, "cash"),
        ({"cash": "1000000001"}, "cash"),
        ({"band_pct": "0.5"}, "band_pct"),
        ({"band_pct": "51"}, "band_pct"),
        ({"trend_band_pct": "10"}, "trend_band_pct"),
        ({"trend_band_pct": "301"}, "trend_band_pct"),
        ({"fast": "1"}, "fast"),
        ({"fast": "2.5"}, "fast"),
        ({"fast": "5", "slow": "5"}, "fast"),
        ({"slow": "401"}, "slow"),
        ({"cost_bps": "-1"}, "cost_bps"),
        ({"cost_bps": "201"}, "cost_bps"),
        ({"start": "last tuesday"}, "start"),
    ],
)
def test_parse_band_form_rejects_each_bound_naming_the_field(change, field):
    with pytest.raises(ValueError, match=field):
        parse_band_form({**FORM, **change})


def test_parse_band_form_converts_percent_and_cleans_symbols():
    plan = parse_band_form({**FORM, "symbol": " brk.b ", "target": "$12,500", "start": "2022-01-03"})
    assert plan.symbol == "BRK-B" and plan.trend_symbol == "QQQ"
    assert plan.target == 12500.0 and plan.cash == 1000.0
    assert plan.band_pct == pytest.approx(0.10) and plan.trend_band_pct == pytest.approx(0.50)
    assert (plan.fast, plan.slow, plan.cost_bps, plan.start) == (3, 5, 10.0, "2022-01-03")
    bare = parse_band_form({"symbol": "SPY", "target": "5000", "cash": "0"})
    assert bare.trend_symbol is None and bare.start is None
    assert (bare.band_pct, bare.fast, bare.slow) == (pytest.approx(0.10), 20, 100)


def test_get_with_empty_store_shows_the_form_and_never_fetches(monkeypatch):
    def boom(symbol):
        raise AssertionError("GET must not fetch")

    monkeypatch.setattr("bot.feeds.live_context", boom)
    response = get(SnapshotStore())
    body = response.body.decode()
    assert response.status == 200
    assert 'method="post" action="/band"' in body and 'name="symbol"' in body
    assert "Add when it falls to the lower edge" in body
    assert 'aria-current="page">Band strategy' in body
    assert "Last 20 trades" not in body


def test_post_runs_the_backtest_saves_the_plan_and_the_page_shows_it(live, monkeypatch):
    store, journal = SnapshotStore(), Journal()
    response = post(FORM, store, journal)
    assert response.status == 302 and dict(response.headers)["Location"] == "/band"
    assert store.read_band_plan().symbol == "SPY"
    kinds = [e.kind for e in journal.entries()]
    assert kinds.count("history_ingested") == 2 and kinds.count("band_backtest") == 1
    summary = [e for e in journal.entries() if e.kind == "band_backtest"][0].payload
    assert summary["symbol"] == "SPY" and summary["buys"] + summary["trims"] > 0

    monkeypatch.setattr("bot.feeds.live_context", lambda s: pytest.fail("GET must not fetch"))
    page = get(store, journal)
    body = page.body.decode()
    assert page.status == 200
    for text in ("$900", "$1,100", "$1,500", "$1,000", "What the rule says now", "simulated account",
                 "The rules", "The opening position left alone", "Everything invested at the start",
                 "<svg", 'class="line"', 'class="ref"', "Last 20 trades", "Caveats",
                 "adjusted daily prices (splits and dividends)", "10 bps per trade", "depends heavily on the start date"):
        assert text in body, text
    assert 1 <= body.count("<tr><td>20") <= 20
    assert body.index("<tr><td>20") < body.index("Caveats")
    outside_style = re.sub(r"<style>.*?</style>", "", body, flags=re.S)
    assert not HEX_COLOR.findall(outside_style)
    assert 'value="SPY"' in body and 'value="10"' in body


def test_post_with_a_bad_field_returns_400_escaped_and_saves_nothing(live):
    store, journal = SnapshotStore(), Journal()
    response = post({**FORM, "symbol": "<script>alert(1)</script>"}, store, journal)
    body = response.body.decode()
    assert response.status == 400
    assert "symbol must be" in body
    assert "<script>alert" not in body and "&lt;script&gt;" in body
    assert store.read_band_plan() is None and journal.entries() == []
    bad_cash = post({**FORM, "cash": "-5"}, store, journal)
    assert bad_cash.status == 400 and "cash must be" in bad_cash.body.decode()


def test_feed_failure_returns_400_and_keeps_the_previous_plan(live, monkeypatch):
    store, journal = SnapshotStore(), Journal()
    post(FORM, store, journal)
    before = store.read_band_plan()
    monkeypatch.setattr("bot.feeds.live_context", feed({"SPY": FeedUnavailableError("feed request failed"), "QQQ": yahoo(rising())}))
    response = post({**FORM, "target": "2000"}, store, journal)
    assert response.status == 400 and "feed request failed" in response.body.decode()
    assert store.read_band_plan() == before


def test_a_start_date_past_the_history_is_rejected_without_saving(live):
    store, journal = SnapshotStore(), Journal()
    response = post({**FORM, "start": "2031-01-01"}, store, journal)
    assert response.status == 400 and "not enough daily history" in response.body.decode()
    assert store.read_band_plan() is None


def test_page_without_history_asks_to_run_again():
    store = SnapshotStore()
    store.save_band_plan(BandPlan("SPY", 1000.0, 1000.0))
    body = get(store).body.decode()
    assert "No stored history covers SPY" in body and "Last 20 trades" not in body


def test_band_tool_runs_then_reports_the_saved_plan_without_fetching(live, monkeypatch):
    store, journal = SnapshotStore(), Journal()
    empty = dispatch_tool("band_backtest", {}, store, journal, CONFIG, NOW)
    assert not empty.ok and "/band SYMBOL TARGET CASH" in empty.error
    reply = dispatch_tool("band_backtest", {k: v for k, v in FORM.items() if v}, store, journal, CONFIG, NOW)
    assert reply.ok
    for text in ("band backtest SPY", "add at or below $900", "final value", "worst drawdown",
                 "opening position left alone", "everything invested at the start", "now:", "Historical simulation"):
        assert text in reply.reply
    monkeypatch.setattr("bot.feeds.live_context", lambda s: pytest.fail("saved read must not fetch"))
    again = dispatch_tool("band_backtest", {}, store, journal, CONFIG, NOW)
    assert again.ok and again.reply == reply.reply


def test_band_tool_reports_validation_and_feed_errors_as_failures(monkeypatch):
    store, journal = SnapshotStore(), Journal()
    bad = dispatch_tool("band_backtest", {"symbol": "SPY", "target": "-1", "cash": "0"}, store, journal, CONFIG, NOW)
    assert not bad.ok and "target must be" in bad.error
    monkeypatch.setattr("bot.feeds.live_context", feed({"SPY": FeedUnavailableError("feed down")}))
    down = dispatch_tool("band_backtest", {"symbol": "SPY", "target": "1000", "cash": "0"}, store, journal, CONFIG, NOW)
    assert not down.ok and "feed down" in down.error


def test_slash_band_parses_into_the_tool_call_and_runs(live):
    command = SLASH_COMMANDS["band"]
    assert command.tool == "band_backtest"
    assert command.args("SPY 1000 500 QQQ") == {
        "symbol": "SPY", "target": "1000", "cash": "500", "trend_symbol": "QQQ",
    }
    assert command.args("SPY 1000 500") == {"symbol": "SPY", "target": "1000", "cash": "500"}
    assert command.args("") == {}
    with pytest.raises(ValueError, match="usage: /band"):
        command.args("SPY 1000")
    reply = slash_response("/band SPY 1000 1000 QQQ", "SPY", SnapshotStore(), Journal(), CONFIG, NOW)
    assert reply.startswith("band backtest SPY")


def _history(store, symbol, opens_closes, start=datetime(2025, 1, 2, tzinfo=timezone.utc)):
    store.save_history(symbol, [
        Bar("1d", start + timedelta(days=i), o, max(o, c), min(o, c), c, 1.0)
        for i, (o, c) in enumerate(opens_closes)
    ])


@pytest.mark.parametrize("last_close, strong, kind", [(8.5, False, "buy"), (11.5, False, "trim"), (11.5, True, "hold")])
def test_band_signal_matches_decide_on_the_last_close(last_close, strong, kind):
    store = SnapshotStore()
    plan = BandPlan("SPY", 1000.0, 500.0, trend_symbol="QQQ" if strong else None, fast=2, slow=3, cost_bps=0.0)
    _history(store, "SPY", [(10.0, 10.0), (10.0, 10.0), (last_close, last_close)])
    if strong:
        _history(store, "QQQ", [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0)])
    result = band_result(plan, store)
    assert result is not None and result.final_position == pytest.approx(100.0 * last_close)
    action = band_signal(plan, store)
    assert action == decide(result.final_position, plan, strong)
    assert action.kind == kind
    assert isinstance(action, BandAction)


def test_band_result_and_signal_are_none_without_history_and_start_filters_the_window():
    store = SnapshotStore()
    plan = BandPlan("SPY", 1000.0, 500.0)
    assert band_result(plan, store) is None and band_signal(plan, store) is None
    _history(store, "SPY", [(10.0, 10.0)] * 10)
    assert band_result(plan, store).first_day == "2025-01-02"
    late = BandPlan("SPY", 1000.0, 500.0, start="2025-01-06")
    assert band_result(late, store).first_day == "2025-01-06"
    trended = BandPlan("SPY", 1000.0, 500.0, trend_symbol="QQQ")
    assert band_result(trended, store) is None


def test_run_band_accepts_an_explicit_context_factory():
    store, journal = SnapshotStore(), Journal()
    plan = BandPlan("SPY", 1000.0, 1000.0)
    result = run_band(plan, store, journal, NOW, feed({"SPY": yahoo(wave())}))
    assert result.first_day < result.last_day and store.read_band_plan() == plan


SWEEP_FORM = {**FORM, "trend_symbol": "", "sweep_symbols": "vti, vxus", "sweep_floor": "500"}


@pytest.fixture
def live_sweep(monkeypatch):
    payloads = {"SPY": yahoo(wave()), "VTI": yahoo(rising()), "VXUS": yahoo(rising())}
    monkeypatch.setattr("bot.feeds.live_context", feed(payloads))


def test_parse_band_form_reads_the_sweep_and_leaves_it_off_by_default():
    assert parse_band_form(FORM).sweep is None
    sweep = parse_band_form(SWEEP_FORM).sweep
    assert sweep == BandSweep(("VTI", "VXUS"), 0.25, 500.0)
    defaulted = parse_band_form({**FORM, "sweep_symbols": "VTI VTI", "sweep_pct": "40"}).sweep
    assert defaulted == BandSweep(("VTI",), 0.40, 1000.0)
    assert parse_band_form({**FORM, "sweep_symbols": ["vti"]}).sweep.symbols == ("VTI",)


@pytest.mark.parametrize("change", [
    {"sweep_symbols": "A B C D E F"},
    {"sweep_symbols": "SPY"},
    {"sweep_symbols": "../x"},
    {"sweep_symbols": "VTI", "sweep_pct": "0"},
    {"sweep_symbols": "VTI", "sweep_pct": "101"},
    {"sweep_symbols": "VTI", "sweep_floor": "-1"},
])
def test_parse_band_form_rejects_a_bad_sweep(change):
    with pytest.raises(ValueError, match="sweep_"):
        parse_band_form({**FORM, **change})


def test_post_with_a_sweep_fetches_the_long_term_symbols_and_the_page_shows_it(live_sweep, monkeypatch):
    store, journal = SnapshotStore(), Journal()
    assert post(SWEEP_FORM, store, journal).status == 302
    result = band_result(store.read_band_plan(), store)
    assert result.transfers and result.sweep_buys
    assert result.final_value == pytest.approx(result.final_cash + result.final_position + result.final_long_term)
    assert [e.payload["symbol"] for e in journal.entries() if e.kind == "history_ingested"] == ["SPY", "VTI", "VXUS"]
    (entry,) = [e.payload for e in journal.entries() if e.kind == "band_backtest"]
    assert entry["sweep_symbols"] == ["VTI", "VXUS"] and entry["sweep_floor"] == 500.0
    assert entry["transfers"] == len(result.transfers)
    monkeypatch.setattr("bot.feeds.live_context", lambda s: pytest.fail("the page must not fetch"))
    body = get(store).body.decode()
    for text in ("Quarterly sweep", "long-term holdings", "cash moved", "into VTI, VXUS, using", 'value="VTI VXUS"', 'value="500"'):
        assert text in body
    assert not HEX_COLOR.search(body.split("<body", 1)[1].split("<h2>Your rules", 1)[1])
    reply = dispatch_tool("band_backtest", {}, store, journal, CONFIG, NOW)
    assert reply.ok and "quarterly sweep:" in reply.reply and "sweep: at each quarter end" in reply.reply


def test_a_plan_with_a_sweep_has_no_result_until_every_long_term_history_is_stored(live_sweep):
    store, journal = SnapshotStore(), Journal()
    plan = parse_band_form(SWEEP_FORM)
    ingest_history("SPY", store, journal, NOW, feed({"SPY": yahoo(wave())}))
    ingest_history("VTI", store, journal, NOW, feed({"VTI": yahoo(rising())}))
    assert band_result(plan, store) is None
    store.save_band_plan(plan)
    assert "Submit the form again" in get(store).body.decode()
