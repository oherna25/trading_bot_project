from datetime import datetime, timedelta, timezone

import pytest

from bot.bandpage import run_band
from bot.bandrun import band_run_result, last_closed_weekday, run_band_paper, start_band_run, stop_band_run
from bot.feeds import FeedContext, FeedUnavailableError, default_context, ingest_history
from bot.journal import Journal
from bot.muse import route_http
from bot.muse_http import FormData
from bot.persist import load_bundle, save_bundle
from bot.shapes import BandPaperRun, BandPlan, default_operator_config
from bot.store import SnapshotStore

CONFIG = default_operator_config()
FIRST = datetime(2026, 10, 26, 14, 30, tzinfo=timezone.utc)
START = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
PLAN = BandPlan("SPY", 1000.0, 1000.0)
BEFORE = [100.0] * 6
AFTER = [100.0, 85.0, 86.0, 86.0, 86.0, 120.0, 120.0]


def weekdays(count):
    days, day = [], FIRST
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def payload(closes, scale=1.0):
    scaled = [c * scale for c in closes]
    return {"chart": {"result": [{
        "timestamp": [int(d.timestamp()) for d in weekdays(len(closes))],
        "indicators": {"quote": [{
            "open": scaled, "high": scaled, "low": scaled, "close": scaled,
            "volume": [1000.0] * len(closes),
        }]},
    }]}}


class Feed:
    def __init__(self, closes, scale=1.0):
        self.closes, self.scale, self.calls = closes, scale, 0

    def __call__(self, symbol):
        def http_get(url, **kwargs):
            self.calls += 1
            if isinstance(self.closes, Exception):
                raise self.closes
            return payload(self.closes, self.scale)

        return FeedContext(underlying=symbol, http_get=http_get)


def after_close(day):
    return datetime(2026, 11, day, 22, 0, tzinfo=timezone.utc)


def started(plan=PLAN):
    store, journal = SnapshotStore(), Journal()
    store.save_band_plan(plan)
    start_band_run(store, journal, START)
    return store, journal


def kinds(journal, prefix="band_paper_"):
    return [e.kind for e in journal.entries() if e.kind.startswith(prefix)]


def entries(journal, kind):
    return [e.payload for e in journal.entries() if e.kind == kind]


@pytest.mark.parametrize(
    "now,day",
    [
        (datetime(2026, 11, 3, 22, 0, tzinfo=timezone.utc), "2026-11-03"),
        (datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc), "2026-11-02"),
        (datetime(2026, 11, 7, 18, 0, tzinfo=timezone.utc), "2026-11-06"),
        (datetime(2026, 11, 9, 14, 0, tzinfo=timezone.utc), "2026-11-06"),
    ],
)
def test_last_closed_weekday_waits_for_the_close_and_skips_weekends(now, day):
    assert last_closed_weekday(now) == day


def test_start_snapshots_the_plan_and_needs_one_and_refuses_a_second():
    store, journal = SnapshotStore(), Journal()
    with pytest.raises(ValueError, match="backtest first"):
        start_band_run(store, journal, START)
    store.save_band_plan(BandPlan("SPY", 1000.0, 1000.0, start="2020-01-01"))
    run = start_band_run(store, journal, START)
    assert run == BandPaperRun(PLAN, "2026-11-02", None)
    with pytest.raises(ValueError, match="already going"):
        start_band_run(store, journal, START)
    stop_band_run(store, journal, START)
    assert store.read_band_run() is None
    with pytest.raises(ValueError, match="no paper run"):
        stop_band_run(store, journal, START)
    assert kinds(journal) == ["band_paper_started", "band_paper_stopped"]


def test_no_run_means_no_fetch_and_no_journal():
    store, journal = SnapshotStore(), Journal()
    store.save_band_plan(PLAN)
    feed = Feed(BEFORE + AFTER)
    assert run_band_paper(store, journal, after_close(3), feed) is None
    assert feed.calls == 0 and not journal.entries()


def test_before_the_first_close_after_start_nothing_is_fetched():
    store, journal = started()
    feed = Feed(BEFORE + AFTER[:1])
    assert run_band_paper(store, journal, START, feed) is None
    assert run_band_paper(store, journal, datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc), feed) is None
    assert feed.calls == 0 and kinds(journal) == ["band_paper_started"]


def test_first_close_opens_the_position_once_however_often_the_session_runs():
    store, journal = started()
    feed = Feed(BEFORE + AFTER[:1])
    text = run_band_paper(store, journal, after_close(3), feed)
    assert "band paper SPY 2026-11-03" in text and "No order was placed" in text
    assert store.read_band_run().last_day == "2026-11-03"
    assert kinds(journal) == ["band_paper_started", "band_paper_opened", "band_paper_decision"]
    opened = entries(journal, "band_paper_opened")[0]
    assert opened == {"symbol": "SPY", "day": "2026-11-03", "dollars": 1000.0, "price": 100.0}

    calls = feed.calls
    assert run_band_paper(store, journal, after_close(3), feed) is None
    assert run_band_paper(store, journal, datetime(2026, 11, 4, 15, 0, tzinfo=timezone.utc), feed) is None
    assert feed.calls == calls
    assert len(kinds(journal)) == 3


def test_missed_days_are_caught_up_in_order_with_the_fill_before_its_days_decision():
    store, journal = started()
    run_band_paper(store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    text = run_band_paper(store, journal, after_close(6), Feed(BEFORE + AFTER[:4]))
    assert "3 new day(s), 1 fill(s)" in text
    decisions = entries(journal, "band_paper_decision")
    assert [d["day"] for d in decisions] == ["2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]
    assert [d["action"] for d in decisions] == ["hold", "buy", "hold", "hold"]
    fill = entries(journal, "band_paper_fill")
    assert len(fill) == 1 and fill[0]["day"] == "2026-11-05" and fill[0]["kind"] == "buy"
    assert fill[0]["dollars"] == pytest.approx(140.0) and fill[0]["price"] == 86.0
    assert kinds(journal)[-4:] == [
        "band_paper_decision", "band_paper_fill", "band_paper_decision", "band_paper_decision",
    ]
    last = decisions[-1]
    assert last["value"] == pytest.approx(last["position"] + last["cash"])
    assert last["position"] == pytest.approx(1000.0)


def test_a_split_rescale_of_all_history_leaves_the_dollar_figures_unchanged():
    plain, split = started(), started()
    for (store, journal), scale in ((plain, 1.0), (split, 0.25)):
        run_band_paper(store, journal, after_close(6), Feed(BEFORE + AFTER[:4]))
        run_band_paper(store, journal, after_close(11), Feed(BEFORE + AFTER, scale))
    for kind in ("band_paper_fill", "band_paper_decision"):
        a, b = entries(plain[1], kind), entries(split[1], kind)
        assert [e["day"] for e in a] == [e["day"] for e in b]
        for left, right in zip(a, b):
            for key in ("dollars", "position", "cash", "value"):
                if key in left:
                    assert left[key] == pytest.approx(right[key])
    trims = [f for f in entries(split[1], "band_paper_fill") if f["kind"] == "trim"]
    assert len(trims) == 1 and trims[0]["day"] == "2026-11-11"


def test_a_feed_failure_is_journaled_and_the_run_keeps_its_place():
    store, journal = started()
    run_band_paper(store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    assert run_band_paper(store, journal, after_close(4), Feed(FeedUnavailableError("yahoo down"))) is None
    assert kinds(journal)[-1] == "band_paper_failed"
    assert store.read_band_run().last_day == "2026-11-03"
    run_band_paper(store, journal, after_close(4), Feed(BEFORE + AFTER[:2]))
    assert store.read_band_run().last_day == "2026-11-04"


def test_a_raw_transport_error_from_the_real_ingest_does_not_escape():
    import urllib.error

    store, journal = started()
    raw = urllib.error.HTTPError("https://example.invalid", 404, "Not Found", None, None)
    assert run_band_paper(store, journal, after_close(3), Feed(raw)) is None
    failed = entries(journal, "band_paper_failed")
    assert failed == [{"symbol": "SPY", "error": "HTTPError"}]
    assert store.read_band_run().checked_day is None


def test_a_holiday_is_fetched_once_and_the_next_close_catches_up():
    store, journal = started()
    run_band_paper(store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    holiday = Feed(BEFORE + AFTER[:1])
    assert run_band_paper(store, journal, after_close(4), holiday) is None
    assert run_band_paper(store, journal, after_close(4), holiday) is None
    assert holiday.calls == 1
    assert store.read_band_run() == BandPaperRun(PLAN, "2026-11-02", "2026-11-03", "2026-11-04")
    assert run_band_paper(store, journal, after_close(5), Feed(BEFORE + AFTER[:2])) is not None
    assert store.read_band_run().last_day == "2026-11-04"


def test_the_trend_symbol_is_fetched_too():
    store, journal = started(BandPlan("SPY", 1000.0, 1000.0, trend_symbol="QQQ", fast=2, slow=3))
    feed = Feed(BEFORE + AFTER[:1])
    assert run_band_paper(store, journal, after_close(3), feed) is not None
    assert feed.calls == 2
    assert [e["symbol"] for e in entries(journal, "history_ingested")] == ["SPY", "QQQ"]


def test_a_new_backtest_does_not_change_the_running_rules():
    store, journal = started()
    other = BandPlan("SPY", 5000.0, 100.0)
    run_band(other, store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    assert store.read_band_plan() == other
    assert store.read_band_run().plan == PLAN


def test_the_scheduled_session_runs_the_paper_step_and_survives_its_feed_failing(tmp_path, monkeypatch):
    from bot.schedule import run_session_core

    store, journal = started()
    seen = []

    def boom(symbol, *args, **kwargs):
        seen.append(symbol)
        raise FeedUnavailableError("yahoo down")

    monkeypatch.setattr("bot.bandrun.ingest_history", boom)
    reply = run_session_core("SPY", store, journal, str(tmp_path), after_close(3), context_factory=default_context)
    assert seen == ["SPY"]
    assert reply
    all_kinds = [e.kind for e in journal.entries()]
    assert "band_paper_failed" in all_kinds and "session_saved" in all_kinds


def test_the_run_survives_the_bundle_round_trip_and_old_bundles_load(tmp_path):
    store, journal = started()
    run_band_paper(store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    save_bundle(str(tmp_path), store, journal)
    loaded, _ = load_bundle(str(tmp_path))
    assert loaded.read_band_run() == store.read_band_run()
    assert band_run_result(loaded.read_band_run(), loaded).final_position == pytest.approx(1000.0)
    (tmp_path / "band_run.json").unlink()
    assert load_bundle(str(tmp_path))[0].read_band_run() is None
    store.save_band_run(None)
    save_bundle(str(tmp_path), store, journal)
    assert load_bundle(str(tmp_path))[0].read_band_run() is None


def test_restore_copies_the_run_and_merge_only_takes_progress_on_the_same_run():
    store, _ = started()
    scratch = SnapshotStore()
    scratch.restore(store)
    assert scratch.read_band_run() == store.read_band_run()
    advanced = BandPaperRun(PLAN, "2026-11-02", "2026-11-05")
    scratch.save_band_run(advanced)
    store.merge_from(scratch)
    assert store.read_band_run() == advanced
    checked = BandPaperRun(PLAN, "2026-11-02", "2026-11-05", "2026-11-06")
    scratch.save_band_run(checked)
    store.merge_from(scratch)
    assert store.read_band_run() == checked
    advanced = checked

    stale = SnapshotStore()
    stale.save_band_run(BandPaperRun(PLAN, "2026-11-02", "2026-11-03"))
    store.merge_from(stale)
    assert store.read_band_run() == advanced

    store.save_band_run(None)
    store.merge_from(scratch)
    assert store.read_band_run() is None

    store.save_band_run(BandPaperRun(PLAN, "2026-11-09", None))
    store.merge_from(scratch)
    assert store.read_band_run().started_day == "2026-11-09"


def post(fields, store, journal, now=START):
    return route_http("POST", "/band", FormData(fields), store, journal, CONFIG, now)


def page(store, now=START):
    return route_http("GET", "/band", {}, store, Journal(), CONFIG, now).body.decode()


def test_the_page_starts_shows_and_stops_the_run_without_fetching(monkeypatch):
    monkeypatch.setattr("bot.feeds.live_context", lambda s: pytest.fail("must not fetch"))
    store, journal = SnapshotStore(), Journal()
    assert "Run a backtest first" in page(store)
    refused = post({"paper": "start"}, store, journal)
    assert refused.status == 400 and "backtest first" in refused.body.decode()
    assert post({"paper": "pause"}, store, journal).status == 400

    store.save_band_plan(PLAN)
    refused_stop = post({"paper": "stop"}, store, journal)
    assert refused_stop.status == 400 and 'value="SPY"' in refused_stop.body.decode()
    assert 'name="paper" value="start"' in page(store)
    assert post({"paper": "start"}, store, journal).status == 302
    waiting = page(store)
    assert "Waiting for the first daily close after 2026-11-02" in waiting
    assert 'name="paper" value="stop"' in waiting and 'value="start"' not in waiting

    run_band_paper(store, journal, after_close(6), Feed(BEFORE + AFTER[:4]))
    body = page(store, after_close(6))
    for text in ("account value", "days run", "2026-11-06", "Rule at the last close: hold",
                 "<td>2026-11-05</td><td>buy</td><td>$140</td>", "No order is ever placed"):
        assert text in body, text

    assert post({"paper": "stop"}, store, journal).status == 302
    assert store.read_band_run() is None and 'value="start"' in page(store)


def test_the_page_only_shows_days_the_run_has_journaled():
    store, journal = started()
    run_band_paper(store, journal, after_close(3), Feed(BEFORE + AFTER[:1]))
    ingest_history("SPY", store, Journal(), after_close(11), Feed(BEFORE + AFTER))
    body = page(store, after_close(11)).split("Daily paper run")[1]
    assert "2026-11-03" in body and "<td>2026-11-05</td>" not in body
    assert "No fills yet" in body


def test_json_posts_start_and_stop_and_need_the_token_when_one_is_set():
    store, journal = SnapshotStore(), Journal()
    store.save_band_plan(PLAN)
    ok = route_http("POST", "/band", {"paper": "start"}, store, journal, CONFIG, START)
    assert ok.status == 200 and store.read_band_run() is not None
    denied = route_http("POST", "/band", {"paper": "stop"}, store, journal, CONFIG, START,
                        auth_token="secret", authorization="Bearer nope")
    assert denied.status == 401 and store.read_band_run() is not None
