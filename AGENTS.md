# AGENTS.md — MarketWingMan

Research-first options trading system. It ingests chains and bars from
free-tier market APIs, computes its own GEX/VEX/DEX exposure from stored
snapshots, answers research questions in chat, and journals every signal,
intent, and fill. Paper trading works. Live ordering ships disabled behind
a toggle on `/live` (blocked by an active halt/kill; every order still
passes risk review).

## Quick start

```bash
python -m venv .venv
.venv/bin/pip install ".[dev]"
.venv/bin/python -m pytest tests/ -q
```

Installs on Windows, macOS, and Linux (Python 3.11+): `pip install .`
provides `marketwingman` and `marketwingman-session`.
On Windows use `py -m venv .venv` and `.venv\Scripts\python` in place of
`.venv/bin/python`.

CI runs install, the console-script `--help` smokes, pytest, `ruff check`,
and `mypy` on Ubuntu, Windows, and macOS with Python 3.11 and 3.12
(`.github/workflows/pytest.yml`). `make test` runs the same suite.

## Operating rules

- Tests are fully offline. `ingest_chain` and `ingest_bars` use canned
  vendor-shaped fixtures when called without arguments. Never add a test
  that needs network or keys.
- Never read `.env`. Copy key names from `.env.example`.
- Secrets never appear in code, journals, or error messages.
- `data/` holds the local JSON bundle and is gitignored. Every scheduled
  run persists there.
- Every signal, intent, fill, and model call lands in the journal.
  A missing journal write is a bug.

## Architecture

One-way data flow, everything journaled:

```text
market APIs -> feeds -> store -> exposure -> research -> risk -> paper venue
```

| Layer | Module | Entry points |
|---|---|---|
| Types | `bot/shapes.py` | Frozen dataclasses. Start here for any data shape |
| Feeds | `bot/feeds.py` | `FEED_REGISTRY`, `ingest_chain`, `ingest_bars`, `live_context` |
| Store | `bot/store.py` | `SnapshotStore`, `read_latest`, `prune`, `restore` |
| Exposure | `bot/exposure.py` | `compute_gex`, `compute_vex`, `compute_dex`, `compute_charm`, `compute_vanna` (one `compute_exposures` pass), `compute_gex_grid` (strike by expiry; sums to the per-strike GEX) |
| Greeks | `bot/greeks.py` | `fill_greeks`, `bs_greeks`, `implied_spot` (Black-Scholes Greeks from quote mids; sets `OptionContract.greeks_modelled`) |
| Research | `bot/research.py` (facade) | `route_chat`, `handle_chat_query`, `live_brief`, `scheduled_brief` |
| Research libs | `bot/research_analyst.py`, `research_formatters.py`, `research_paper.py`, `research_ingest.py` | Analyst backends, brief formatting, paper trading, ingest |
| Risk | `bot/risk.py` | `build_intent`, `review_intent` (runs inside both submits), `submit_paper`, `IntentRejectedError`, `PaperAccount` |
| Autonomy | `bot/autonomy.py` | `check_promotion`, `enable_live`, `kill_switch` |
| HTTP/MCP | `bot/muse.py` (facade) | `TOOL_REGISTRY`, `route_http`, `serve`, `Harness` |
| Muse libs | `bot/muse_tools.py`, `muse_chat.py`, `muse_session.py`, `muse_http.py` | Tool handlers, chat routing, sessions, HTTP routes |
| Ideas/cards | `bot/ideas.py`, `bot/tradecards.py`, `bot/wheel.py` | `rank_ideas`, `query_trade_cards`, `screen_premium` |
| Dollar band | `bot/band.py`, `bot/bandpage.py` | `decide`, `step`, `backtest` (pure fixed-dollar-target buy/trim/hold engine; decisions at a close fill at the next open); `run_band` (fetch long history, journal), `band_result` (store-only read), `/band` page, `band_backtest` tool, `/band` slash. Optional quarterly sweep (`BandPlan.sweep`) moves a share of new quarter-end gains into long-term symbols that are never sold; `bot/bandhistory.py` lists the histories a plan reads |
| Band paper run | `bot/bandrun.py` | `start_band_run`, `stop_band_run`, `run_band_paper` (runs inside every scheduled session; replays stored history from the start day and journals each new daily bar once; a simulated ledger with no intent, venue, or live path) |
| Deployments | `bot/deployments.py`, `bot/optionbook.py`, `bot/capital.py` | `STRATEGY_REGISTRY`, `create_deployment`, `run_deployments` (scheduled premium selling with lifecycle, capital ledger, feedback) |
| Replay | `bot/replay.py` | `replay_week`, `paper_evidence_from_journal` |
| Persist/job | `bot/persist.py`, `bot/schedule.py` | `save_bundle`, `load_bundle`, `run_scheduled_session` |
| Models | `bot/models.py`, `bot/claude.py`, `bot/tiers.py`, `bot/localmodels.py` | `MODEL_REGISTRY`, `claude.chat`, `select_model_tier`, `run_local` |

Single-purpose surfaces: `charts` (`CHART_VIEWS` registry behind `/chart?view=`), `alerts`, `customalerts`, `dashboard`,
`debate`, `coach`, `commands`, `cards`, `news`, `holdings`, `shock`,
`diff`, `video`, `profile`, `slash`, `venue`, `config`, `journal`,
`metareason`, `morning`, `earnings`, `explain`, `onboarding`, `trackrecord`,
`theme`, `ledger`. `agent` runs the graded candidate proposal: Baseten
(when keyed) or Claude picks or skips among deterministic deployment
candidates, local code validates, sizes, and gates.

Program entry points: `run_app.py` (brief once, then serve HTTP),
`run_session.py` (one scheduled session). Library server: `bot.muse.serve`.
Docker: one image (`Dockerfile`, full app by default) plus `docker-compose.yml`
services `app` (full app) and `session` (one-shot, `jobs` profile);
all state in the `/data` volume, health on `/healthz`.

## Conventions

- Shared types are frozen dataclasses in `bot/shapes.py`. Add new shared
  types there, never inline.
- Registries over branching: `FEED_REGISTRY`, `MODEL_REGISTRY`,
  `TOOL_REGISTRY`, `SLASH_COMMANDS`, `CHART_VIEWS`.
- Charts carry no hard-coded colors. SVG uses the chart classes in
  `bot/theme.py` (`.cx .pos`, `.cx .neg`, ...), which bind to the theme
  variables. A standalone page (`bot/video.py`) inlines `chart_stylesheet()`.
- Chat and tools take `live_models`/`grounding` flags, both default
  `False`. The offline deterministic path must always work.
- Trade cards need a saved operator profile. Without one every card
  surface asks for profile setup.
- `review_intent` gates every submit path. Options ideas and intents also
  need `options_ok` in the profile.
- Every model call journals a `ModelReceipt` and honors the day budget.
  Missing keys, budget, or weights select the deterministic fallback.
- Claude (`ANTHROPIC_API_KEY`, `bot/claude.py`) is the built-in model for
  text, vision, and web search. It goes through the `anthropic` SDK, an
  optional extra (`pip install ".[claude]"`) imported lazily; the base
  install stays standard library only. Nothing calls a Meta endpoint:
  voice notes, generated card art, and document segmentation were removed.
- Tests never reach the SDK: inject `http_post`, or a fake client as in
  `tests/test_claude.py`.
- Deployments (`STRATEGY_REGISTRY`) run inside every scheduled session.
  Paper is the default mode. Live deployments only submit through the
  armed `submit_live` path when a venue is supplied to the runner.

## Tests

- Mirror module names: `tests/test_<module>.py`.
- Focused run: `.venv/bin/python -m pytest tests/test_risk.py -q`.
- Full suite is about 1140 tests in about 10 seconds.

## Docs map

- `README.md` is the full reference. It is long, so search it.
- `init.md` holds the plan and phase evidence.
- `overview.md` holds the design pseudocode.
- `diagrams/` holds Mermaid sources.
- `IMPROVEMENTS.md` logs what changed and what is next.

## Gotchas

- `live_brief` raises `FeedUnavailableError` when every chain feed fails.
  Bars are best effort.
- Sandbox Tradier chains are delayed about 15 minutes and the vendor sends no Greeks. `ingest_chain` fills them locally (`fill_greeks`) when the chain has bid/ask; contracts with no usable quote stay at no Greeks, which reads as unknown, not flat.
- Ideas expire at least one day out. No 0DTE.
- Naming a ticker with no stored snapshot errors instead of falling back.
- Feed fallback order is fixed. Chains try Tradier then Market Data. Bars
  try Alpaca, Finnhub, Yahoo, then Alpha Vantage.
