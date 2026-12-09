# A-Share Stock Picker

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](#license)
[![Skill](https://img.shields.io/badge/Skill-SKILL.md-8A2BE2)](SKILL.md)

**Stock-Picker V4.5 — full-stack multi-factor quantitative stock selection.** On each trading day at the close, it screens the whole market into a "score ranking + suggested position + sell discipline" shortlist to help you decide. You place and manage all trades yourself — the system never trades automatically.

[简体中文](README.md) · [English](README.en.md)

> **Project status**: 1077 unit tests pass (144 files, ~2 min); isolated runtime smoke 35 pass; regression gate 10 pass / 0 fail / 1 warn / 2 skip. The V5 audit chain has not completed production acceptance — see [Known Limits](#known-limits--real-risks).

---

## Table of Contents

- [About](#about)
- [Features](#features)
- [Quick Start](#quick-start)
- [Usage](#usage)
- [Reading the Results](#reading-the-results)
- [How Picks Are Chosen](#how-picks-are-chosen)
- [Backtesting](#backtesting)
- [Architecture](#architecture)
- [Data Sources](#data-sources)
- [Configuration](#configuration)
- [Quality & Verification](#quality--verification)
- [Data Snapshot](#data-snapshot)
- [Known Limits & Real Risks](#known-limits--real-risks)
- [FAQ](#faq)
- [Contributing](#contributing)
- [More Resources](#more-resources)
- [Credits](#credits)
- [License](#license)

---

## About

A-share quantitative investing has three unavoidable problems:

- **Fragmented data** — quotes, fund flows, dragon-tiger lists and northbound flows live on different platforms
- **Fragile APIs** — Eastmoney's WAF blocks non-browser requests; 10jqka returns the whole day's list only
- **Hard to validate** — no real historical data for backtesting

This project's approach:

- **Source fallback chain** — mootdx TCP (never IP-banned) → Tencent HTTP → Sina HTTP (fallback) → Eastmoney with rate limiting
- **Unified rate limiter** — all Eastmoney endpoints go through serial `em_get()`
- **Real K-line backtesting** — zero `np.random`, no look-ahead, strict open_t1 T+1 convention
- **Weights by tail returns** (since V4.4) — not research-report medians, not IC ranking, but "train-window optimization → hold-window blind test" of Top-N actual returns; scheme G passed 2.2 years of full-market OOS validation and 6 robustness intervals

**For whom**: people who place their own trades and want evidence behind the picks.
**Not for**: fully automated trading or guaranteed returns. This is decision support, not investment advice.

---

## Features

### Selection & strategy

1. **Short-term end-of-day** — multi-factor weighted scoring + expert ensemble second opinion + market environment → prefilter 5000+ → pre-score → Top 200 detailed → dynamic threshold → breadth gate → position allocation
2. **Long-term holding** — ROE + PE + PB fundamental scoring, 3–6 month horizon (5 factors: fundamental 0.40 / momentum 0.25 / valuation 0.20 / institutional 0.15 / north_flow 0.00)
3. **Market-breadth gate** — uses "share of stocks above MA20" to decide whether to take positions: breadth ≤40% → no positions all day; ≥65% → 3 names, 55%–65% → 2, otherwise 1
4. **Strategy health display** — kill-switch changed from "stop on trigger" to "health notice": cumulative return over the last 20 result-bearing trading days is delivered with picks; whether to act is up to you
5. **Shadow recommendations** — extreme markets (no-pick / crowding breaker / zero-qualified) still get scored and logged as `mode='shadow'` but are not published or counted — fixes "no-pick days produce no samples" censoring
6. **Market environment sensing** — advance/decline ratio, hot-money sentiment composite, median change, strong-stock count, northbound flow → composite score
7. **Technical scoring** — 6-dimension system (trend 30 + deviation 20 + volume 15 + support 10 + MACD 15 + RSI 10)
8. **Portfolio optimization** — score-weighted allocation, 40% cap / 10% floor per name
9. **Three semantics for missing data** — factor missing → **cede** weight to available factors (never fake neutral 50); insufficient expert coverage → **abstain**; rest counted as-is; aligned with OOS NaN-exclusion
10. **Expert ensemble second opinion** — 5 independent dimensions vs the main model: aligned → slight boost, disagreement → de-weight, severe conflict (Δ>25) → flagged and de-risked; coverage <40% → abstain
11. **Portfolio risk trio** — ≤2 names per sector + pairwise correlation ≤0.85 + volatility circuit breaker
12. **Chase penalty** — same-day gain >7% linearly penalized (up to -50%), based on A-share short-term reversal

### Data & delivery

- **17 health keys / 12 network hosts / 8 independent circuit breakers** — single-source failure degrades automatically, 10-minute auto-recovery
- **Degradation impact registry** — `_SOURCE_FACTOR_IMPACT` explicitly declares which factors and total weights each failing source affects; the briefing's top banner never undercounts
- **Daily briefing** — picks, market state, source degradation and performance-drift status in one readable page
- **Decision one-pager** — extracts gate status, ensemble conclusions and position factors from `run_context`, answering "how was this decision formed and can it be trusted"; complements the briefing, no duplicate rendering
- **Runtime alerts** — critical / warning / info three levels; key source failure with affected weight ≥30% is critical
- **Execution evidence chain (V5)** — every pick traceable to the quote snapshot, feature spec hash and model version of that moment
- **Postmortem reconciliation loop** — structured notes for Top-5 daily, T+1 actual returns backfilled by program, weekly hit rate ≤50% triggers circuit breaker

### Self-learning feedback loop

1. SQLite persists every pick and factor breakdown (`(date, code, mode)` unique index, batch-level dedup)
2. Auto-backfill T+1/T+5/T+20 real returns (`backfill_pending.py`, 23:00 daily)
3. Ridge regression maps factor scores to actual returns (`check_and_report()` produces a report only — **never auto-writes**)
4. Weight calibration: `calibrate_weights.py` by walk-forward OOS IC (pessimistic of three windows, negative IC → 0, single-factor cap 0.50); `--apply` needs manual approval + `--accept-ic-objective`
5. New weights persisted to `v1.json` (load priority v1.json > config.yml > code defaults), loaded on next start
6. Collapse protection (single factor ≥80% skips), mismatched columns auto-fill 0.5

---

## Quick Start

### Requirements

- Python 3.10+, Windows / Linux / macOS
- Internet access; primary quote sources work both inside and outside China
- ASHareHub is optional — a free signup unlocks more factors

### Install

```bash
git clone https://github.com/cbzhang86/stock-picker.git
cd stock-picker
pip install -r requirements.txt

# Optional: free ASHareHub API key
export ASHAREHUB_API_KEY="ash_your_key_here"   # on Windows, use set or PowerShell $env:
```

### First run

```bash
python scripts/daily_job.py --time-mode eod
```

The script routes by Beijing time automatically. **Formal recommendations are produced only inside the 14:45–14:57 decision window on trading days**; outside it you get a reference briefing only, never a formal list.

### What you get

| File | Contents |
|------|----------|
| `data/reports/short_<date>_briefing.md` | Daily briefing: picks + degradation notices + decision one-pager + runtime alerts |
| `data/reports/short_<date>.md` | Full scoring report |
| `data/reports/decision_onepager_<date>.json` | Machine-readable decision basis for traceability |

Each pick includes code, name, total score, suggested position, sector, reference buy price, and the sell discipline (rendered live from `config.yml`).

---

## Usage

### Your daily routine

| Time (Beijing) | What happens | What you do |
|------|------|------|
| 14:28 (trading day) | Auto pre-fetch of the day's stock-pool snapshot | Nothing |
| 14:46 (trading day) | Auto-generates the end-of-day shortlist | Read the briefing, decide whether to buy |
| 14:53–14:57 (trading day) | Manual buy window | Place your own orders |
| 15:30 (trading day) | After-close data refill, backup, prep (no buy orders) | Nothing |
| 19:05 (trading day) | Auto-fills today's V5 daily-bar snapshot | Nothing |
| 19:35 (trading day) | Postmortem | Check hit rate (≤50% flagged as breaker) |
| 23:00 daily | Backfill T+1/T+5/T+20 actual outcomes | Nothing |
| Sun 20:00 weekly | System health check | Read the health report |
| Mon 08:30 weekly | Factor health diagnostics | Watch for drift alerts |
| 1st of month 09:00 | Weight-calibration proposal | Review proposal; never auto-applied |

> Scheduled tasks are provided by DSH's schedule and are active; they do not rely on Windows Task Scheduler. The old login-session daemon `run_v5_scheduler_daemon.py` has been stopped; its role is covered by the 14:46 / 19:05 tasks.

### Unified CLI

```bash
python scripts/pick.py pick          # end-of-day short picking (formal delivery routes via daily_job)
python scripts/pick.py health        # quick gate
python scripts/pick.py backfill      # T+1/T+5/T+20 backfill
python scripts/pick.py oos           # full OOS factor diagnostics
python scripts/pick.py backtest      # backtest
python scripts/pick.py prefetch      # data pre-fetch
python scripts/pick.py calibrate     # weight-calibration proposal (not auto-applied)
python scripts/pick.py slippage      # end-of-day slippage calibration
```

### Scheduler entry points

```bash
python scripts/daily_job.py                          # auto: routes by time on trading days
python scripts/daily_job.py --time-mode eod          # end-of-day picking (14:45–14:57)
python scripts/daily_job.py --time-mode afterclose   # after-close prep (five data lines)
python scripts/daily_job.py --time-mode nightly      # nightly warm-up (after 19:00)
python scripts/eod_stock_picker.py --status          # model status and recent performance
python scripts/eod_stock_picker.py --mode long       # long-term strategy
```

### Backtest & health checks

```bash
python scripts/run_backtest.py --mode short          # backtest (last 3 months by default)
python scripts/run_backtest.py --list                # past runs
python scripts/run_backtest.py --compare 1 2         # version comparison
python scripts/evaluate_all.py                       # regression gate (--full adds OOS panel)
python scripts/verify.py                             # 10-point health check
python scripts/postmortem.py stats --days 7          # postmortem hit rate (exit 1 = breaker)
```

---

## Reading the Results

### Score & position

- **Total score**: 0–100 weighted multi-factor score; higher ranks first.
- **Suggested position**: score-weighted allocation, 40% cap / 10% floor.
- **Number of picks**: breadth ≥65% → 3, 55%–65% → 2, 40%–55% → 1; ≤40% → no positions.
- **At most 2 names per sector**, correlation ≤0.85, plus volatility circuit-breaker de-risking.

### Sell discipline (live)

- **No take-profit**: let winners run with the trend.
- **4.0×ATR stop-loss**: adaptive to each stock's 14-day true range, avoiding a fixed percentage that would crush volatile names.
- **T+5 time stop**: exit after 5 trading days if the thesis hasn't played out.

> The backtest engine buys at the T+1 open; live trades buy at the T-day close. The return figures are not directly comparable.

### Decision one-pager

The "📋 Decision One-Pager" in the briefing answers "how was today's decision formed and can it be trusted": why the breadth gate opened/closed, whether the ensemble abstained or dropped names, why positions were compressed, which sources degraded. It complements the briefing's "what and what to buy". The structured version is in `decision_onepager_<date>.json`.

### Runtime alerts

- **Critical**: key source failure (affected factor weights ≥30%), or run context missing/stale.
- **Warning**: ensemble dropped names, market gate closed, return circuit breaker triggered, strategy stopped recommending.
- **Info**: budget-limited sources, ensemble disabled, or everything is normal.

### Example (2026-09-23 real run_context)

```
📋 Decision One-Pager (complements the briefing)
────────────────────────────────────────
Date 20260923 | run_id 20260923 | decision status unknown
Market Weak (total 44.5) | effective threshold min 75 / config 75 / cap 2
Risk killswitch No (cumulative 2.33% / 20 days) | position scale 0.5 | skip market No
regime vol breaker No (median abs move 0.63%) | losing streak No (scale 1)
Source degradation: 4 failed / 0 limited; details on briefing top banner
Picks 0 | top score unknown | stop reason none
```

---

## How Picks Are Chosen

### Full pipeline (timings from 2026-12-07/08 production runs)

| Step | Operation | Time |
|------|-----------|------|
| 1 | `get_all_codes()` — read pool snapshot / code cache | 0.001s |
| 2 | `get_all_quotes()` — Tencent API full market (13 batches × 400, retry + Sina fallback) | ~3s (5031 names: 3.02s) |
| 3 | `get_ths_hot_stocks()` — 10jqka strong stocks + theme attribution | ~0.24s (82 names) |
| 4 | `_prefilter()` — non-ST / turnover > 30M / non-limit | ~0.5s |
| 5 | 5-dimension pre-score → Top 200 | ~0.3s |
| 6 | `get_main_fund()` — full fund-flow cache | ~25s |
| 7 | `get_kline()` × 200 — mootdx TCP, 3 threads | ~25s |
| 8 | Cross-sectional percentiles — RPS / liq_dev / vol_dev | ~0.1s |
| 9 | `scoring_model.score()` — weighted score + anti-padding | ~0.2s |
| 10 | `expert_ensemble` — coverage gate (<0.40 abstain) | ~0.1s |
| 11 | `portfolio_optimizer` — weighted allocation | ~0.05s |
| 12 | Sector + dragon-tiger enrichment (Top 3 only) | ~8s |
| 13 | Pre-delivery checks + briefing output + persistence | see below |

**Pre-delivery checks** (any failure halts picks, even shadow rows): quote freshness → decision window → pool provenance → K-line completeness, then bid/ask quality. Live delivery uses the **quote snapshot collection time** as the freshness basis; `short_term.buy.quote_freshness.max_pipeline_seconds` (default 360s) is the hard guard. End-to-end measured 171–347s.

### Factor weights (9 active factors, single-factor cap 0.30)

> **Single source of truth = `data/weights/v1.json`** (load priority v1.json > config.yml > code defaults, all three synced and test-locked).
> Change only via `python scripts/calibrate_weights.py` (`--apply` needs manual approval + `--accept-ic-objective`). **Never hand-edit numbers.**

| Factor | Weight | Source | Method | OOS IC |
|--------|--------|--------|--------|--------|
| Hot theme | **0%** | 10jqka fusion | Strong stocks + theme tag (binary 50/70) | Zeroed 2026-12-07: look-ahead |
| Low-volume deviation liq_dev | **30%** | mootdx K-line 60d | `log(amount) − 60d norm` inverted percentile | +0.0654 (ICIR 0.535) |
| Reversal reversal_20d | 22.6% | Market-wide rank | 20-day return percentile inverted | +0.0506 (t=7.3) |
| Vol-convergence vol_dev | 15.8% | mootdx K-line 60d | `vol20 − 60d norm` inverted percentile | +0.0263 (ICIR 0.225) |
| Low volatility | 13.5% | mootdx K-line | 20-day volatility inverted | low-vol anomaly |
| Momentum/RPS | 4.5% | Market-wide rank | 20-day return percentile → 0-100 | −0.0346 (noise diversifier) |
| Technical | 4.5% | mootdx K-line 6-dim | trend 30 + deviation 20 + volume 15 + support 10 + MACD 15 + RSI 10 | −0.0251 |
| Volume-price | 4.5% | volume ratio + tail structure | 0.8–2.0 = 80 pts | −0.0172 |
| Dragon-tiger | 2.3% | Eastmoney datacenter | listed and institutional net buy positive | −0.0019 |
| Main fund flow | 2.3% | big order / ASHareHub / 10jqka | cross-sectional percentile | +0.0057 |
| Northbound | 0% | — | public real-time disclosure stopped 2024-08, neutral 50 | — |
| size / liquidity | 0% | valuation snapshot / — | size awaiting ≥60d validation; liquidity disproven | — |
| Risk | filter layer | `risk_filter.py` | pre-filter, no weight | — |

**Evidence** (scheme G, 2024-01 ~ 2026-09, 2.999M rows / 647 trading days / 5225 names, all costs deducted): Top5 daily excess **+1.845% (t=21.4)**, valid in all 6 sub-intervals. **Key finding: high IC ≠ more profit** — the equal-weight 4-leg scheme has the highest IC (0.0743) but Top5 excess is only +0.13%/day.

### Dynamic thresholds & breadth gate

Strong **76** / Neutral **77** / Weak **78** / Very weak **78** (`config.yml` baseline 78, overridable by `dynamic_min_score`). After hot_theme was zeroed, score distribution shifted up ~20 points and thresholds were re-marked; the breadth gate is what actually filters.

| Breadth (above MA20) | Behavior |
|---|---|
| ≥ 65% | Open, 3 names |
| 55%–65% | Open, 2 names |
| 40%–55% | Open, 1 name |
| ≤ 40% | **Closed, no positions today** |

> At 14:46 today's K-line isn't in the DB yet, so the gate reads the last closed trading day — "yesterday's breadth" is intentional, not a cache bug.

### Weight validation process

```
hypothesis → OOS panel validation (2.2y × 5225 names) → train-window optimization
→ hold-window blind test → manual approval → three-layer sync write
```

Two iron rules: ① every new factor/weight must pass OOS before going live; ② the criterion is Top-N tail returns, not IC.

Disproven factors (to avoid repeating): `liquidity` (0.838 correlated with size proxy, 84% is small-cap effect), `amihud20` (0.900), volatility **level** component (ceded to deviation component), equal-weight 4-leg (highest IC but almost no profit), coordinate-refined "train-optimal" (textbook overfitting), `hot_theme` (look-ahead; 86.7% of hot-list names hit limit-up and can't be bought).

---

## Backtesting

### Core features

1. **Data** — real mootdx K-lines, zero `np.random`, no look-ahead
2. **Convention** — open_t1 only: decide on T → buy at T+1 open, strict T+1; differs from live T-day close buys, not directly comparable
3. **Costs** — commission 0.03% + tiered slippage + stamp duty 0.05% (sell only) + transfer fee; constants in `core/costs.py` read from `config.yml`
4. **Rules** — no take-profit / 4.0×ATR stop / T+5 time stop; source of truth is `short_term.sell` in `config.yml`
5. **Sizing** — by `allocation_pct`, T+1 open buy / close sell
6. **Benchmarks** — CSI 300 (`399300`) + CSI 1000 (`000852`)
7. **Tradability** — `tradability_check: true`, excludes suspended / one-word limit / unbuyable samples

### Output metrics

Total trades / win rate / avg T+1/T+5 return / max single trade / max drawdown / Sharpe / strategy return / excess return / equity curve / monthly table / factor IC / win-loss spread / trade log.

### Historical reference (2026-04-01 ~ 2026-06-27, min_score=60 old config)

| Metric | Value |
|--------|-------|
| Total trades | 95 (260 trading days) |
| Win rate | 57.9% |
| Avg T+1 | +1.63% |
| Avg T+5 | +5.87% |
| Max drawdown | -13.93% |
| Sharpe | 4.36 |
| Strategy return | +62.50% |
| Excess vs CSI 300 | +54.94% |

> ⚠️ Produced under the old config (min_score=60 + old weights). Current settings are dynamic thresholds 76/77/78 + scheme G weights + breadth gate; **re-running the same period yields completely different results** — do not treat as reproducible.

---

## Architecture

```
stock-picker/
├── core/                          # engine (data_engine / factor_library / scoring_model /
│                                  #   market_gate / backtest_engine / expert_ensemble /
│                                  #   portfolio_optimizer / oos_validator / costs / numeric ...)
├── strategies/                    # short_term / long_term / base
├── reports/                       # market_briefing / decision_onepager / alerts /
│                                  #   short_delivery / backtest_report / daily_report
├── feedback/                      # tracker / optimizer / drift_sample / data_collector
├── scripts/                       # pick / daily_job / eod_stock_picker / verify /
│                                  #   evaluate_all / calibrate_weights / backfill_pending ...
├── tests/                         # 1077 unit tests (144 files)
├── docs/                          # design docs and factor knowledge base (study-vault)
├── config.yml                     # central config (weights / gates / sell rules / costs / switches)
├── SKILL.md                       # AI assistant skill file
├── CHEATSHEET.md                  # command quick reference
├── requirements.txt               # Python dependencies
├── archive/                       # archived probes, retired modules, stale docs
└── data/                          # runtime data (auto-created)
    ├── cache/                     # K-line / snapshots / factors / backtests / notes
    ├── db/                        # predictions.db (picks + outcomes + evidence chain)
    ├── backup/                    # predictions_YYYYMMDD.db (last 14)
    ├── reports/                   # daily reports + briefings + run_context + one-pager
    ├── logs/                      # daily_job_YYYYMMDD.log
    ├── run_state/                 # receipts, heartbeats, calendar, acceptance state
    └── weights/                   # v1.json + history
```

**Layering**: upper layers never bypass lower layers to read the DB directly; the factor list is declared only once in `factor_registry.py`; all numeric fallbacks go through `core/numeric.py` (`None` / `NaN` / `Inf` / non-numbers handled explicitly, business 0 preserved). Architecture guard tests lock these rules.

---

## Data Sources

| Source | Purpose | Protocol | Notes |
|--------|---------|----------|-------|
| mootdx TCP | K-line + 37 financial fields | TCP 7709 | never IP-banned, ~0.1s/name, first in fallback chain |
| Tencent HTTP | full-market real-time quotes (primary) | HTTP | 5000+ names, 400/batch, ~3s full market |
| **Sina HTTP** | full-market quotes (**fallback**) | HTTP | takes over after two consecutive Tencent batch failures; only price/volume/amount/bid-ask — turnover, volume ratio, PE/PB, market cap are all None (never faked) |
| 10jqka | strong stocks + theme attribution | HTTP | no auth, ~0.24s; whole-day list only, intraday not available |
| Eastmoney datacenter-web | northbound flow summary | HTTP | daily net inflow (estimate, T-1), no auth |
| ASHareHub | northbound holdings / flows / technical / concepts / financials | HTTP | 4 endpoints share 100 calls/day (local gate 90) |
| Eastmoney em_get | sector membership / dragon-tiger | HTTP | serial rate-limited, WAF |
| akshare | big-order flows / code list | HTTP | 18-page pagination, 85–143s |
| baostock | daily bars (published after 19:00) | TCP | single process; concurrency breaks login state |

**17 health keys**: `akshare_codes`, `tencent_quote`, `sina_quote`, `mootdx_kline`, `baostock_kline`, `akshare_fund_flow`, `akshare_north_flow`, `ths_fund_flow`, `big_deal`, `lockup`, `ths_hot`, `eastmoney_blocks`, `dragon_tiger`, `asharehub_moneyflow`, `asharehub_tech_factors`, `asharehub_concepts`, `asharehub_financial`. Eight of them have independent circuit breakers with 10-minute auto-recovery.

**Four registration points for any new source/factor (hard requirement)**: ① `_source_available` and `_source_status` key names must match, otherwise unregistered keys are silently dropped; ② `_SOURCE_FACTOR_IMPACT`, omitting it makes the briefing's weight total severely undercount; ③ OOS registration (`oos_validator.K_FACTORS`); ④ board-limit conventions (5 places including `risk_filter.BOARD_LIMITS`). Guard tests lock all of these.

---

## Configuration

`config.yml` is the central config; key sections:

| Section | Purpose |
|---------|---------|
| `short_term.weights` / `long_term.weights` | fallback weight layer (active layer is `data/weights/v1.json`) |
| `short_term.buy` | dynamic threshold, breadth gate, ensemble, killswitch, crowding, quote freshness |
| `short_term.sell` | **single source of sell rules**: take_profit=0 / stop_mode=atr / atr_mult=4.0 / time_stop_days=5 |
| `long_term.hold_period` | compatibility key (3/6 months, no Python production reader, only for external hosts) |
| `backtest` | capital / sizing mode / tradability / commission-slippage-stamp duty / benchmarks |
| `maintenance` | five after-close data lines, weekly prefetch, backup, V5 gate switches |
| `model` | `version_dir` / `min_records_for_optimize` are compatibility keys, not production switches |
| `notifications.console` | compatibility key; actual push is handled by the external host |

Run `python scripts/audit_config_hygiene.py` to see which keys are inert compatibility keys — it only labels, never activates or modifies config.

---

## Quality & Verification

| Check | Command | Notes |
|-------|---------|-------|
| Unit tests | `python -m unittest discover -s tests -v` | 1077 pass |
| Quick gate | `python scripts/evaluate_all.py` | `--full` adds OOS panel |
| 10-point health | `python scripts/verify.py` | data/file consistency |
| Release regression | `python scripts/verify_v5_isolated.py` | consistency copy in a temp dir, runs V5 + full + smoke; **do not run unittest discover directly in the production workspace** |
| Read-only audits | `python scripts/audit_ensemble_oos.py` / `audit_benchmark_window.py` / `audit_maturity_closure.py` / `audit_pipeline_cost.py` / `audit_config_hygiene.py` | coverage, benchmark window, release closure, pipeline cost, config hygiene — all read-only |

> `scripts/verify_runtime_smoke.py` only runs inside an isolated copy; direct execution is refused (exit 2). There is no tracked remote CI workflow in the repo.

---

## Data Snapshot

### Core databases (measured 2026-12-08)

| DB | Size | Contents |
|----|------|----------|
| `data/cache/kline_cache.db` | 430 MB / 3,341,546 rows / 5,241 names / 741 trading days | primary daily bars, 2023-11-16 ~ 2026-12-07 |
| `data/cache/v5_kline_factor_cache.db` | 109 MB / 649,929 rows | V5 K-lines with provenance |
| `data/cache/universe_v5.db` | 2 MB / 5 snapshots | pool snapshot, latest 2026-12-08 / 5,031 names |
| `data/cache/minute_history_v5.db` | 0.7 MB / 215 snapshots / 13,772 bars | 5-minute bars, 214 names |
| `data/cache/factor_daily.db` | 25 MB | valuation snapshots / hot list / candidates / flows / drift samples |
| `data/db/predictions.db` | 0.3 MB | predictions 178 / outcomes 178; evidence-chain tables still empty |
| `data/cache/backtest_cache.db` | 0.5 MB | 112 runs / 5,184 trades |

### Key gaps

1. **Minute history is nearly empty** — now folded into after-close prep (~200–250 names/day)
2. **Long-term fundamentals only 5 names** — `tdx_fundamentals.db` has 5 rows; missing values now explicitly cede weight instead of silently scoring neutral 50
3. **Evidence chain stopped since 2026-12-04** — root cause fixed (scheduler injects run id); awaiting first real write
4. **Northbound flow has no new data after 2026-07-10** — official real-time disclosure stopped 2024-08; weight zeroed
5. **Pool convention drift** — akshare reclassified 192 names as ST this month; pool fell from 5,222 to 5,031 (−3.7%)

### Current read-only audit conclusions

- **Ensemble OOS coverage**: 0/60 OOS sample days across 44 run_contexts — insufficient to conclude on the ensemble
- **Long-cycle benchmark coverage**: 399300 = 620 trading days, 000852 = 652 — both sufficient
- **Release closure**: `production_ready=False`; quote-agent maturity is research only, not release evidence; current verdict=insufficient
- **Pipeline cost**: DBs total 709.6 MiB, largest `kline_cache.db` 430.7 MiB; end-to-end total p90=262s, max=591s

---

## Known Limits & Real Risks

### Structural boundaries

1. **Decision point is 14:46, not the close** — median difference between 14:50 quotes and the close was +0.13% (12-04) / −0.08% (12-03); 14:46–14:50 is the latest usable point approximable by the close
2. **Backtest ≠ live** — backtest buys at T+1 open, live buys at T-day close, one overnight gap apart
3. **Many no-pick days are by design** — 2026-12-04 (25.6%) and 12-07 (21.4%) closed the gate consecutively
4. **10jqka's intraday hot list is unavailable** — direct reason hot_theme was zeroed
5. **Single primary quote source (Tencent)** — Sina fallback added 2026-12-08 but lacks four field types, which go neutral during failure

### Operational risks

- **akshare code list is slow and flaky** — 85–143s; 3 retries + 14:28 pre-fetch added
- **baostock publishes daily bars only after 19:00** — 15:30 prep writes the previous day's bucket; today's is filled at 19:05
- **ASHareHub 100 calls/day** — after 90 are used, non-trading-day prefetch is a no-op (normal, not a fault)
- **Backtest cache & semantic checks** — a full run takes 6+ hours; use short windows for changes

---

## FAQ

**Q: Why no picks today?**
A: Usually the breadth gate closed (≤40%), or a pre-delivery check (quote/pool provenance) failed. The decision one-pager in the briefing states the reason. By design, not a fault.

**Q: Backtest looks great but live results differ?**
A: Backtest buys at T+1 open, live at T-day close — one overnight gap. Also historical backtest figures came from an old config and aren't comparable.

**Q: Can it place orders automatically?**
A: No, and that's not the goal. It produces lists and briefings; you trade manually.

**Q: Why is a factor weight zero?**
A: It failed OOS validation, was disproven (liquidity, hot_theme), or official disclosure stopped (northbound). Change weights only via `calibrate_weights.py`, never by hand.

**Q: What if a data source degrades?**
A: The briefing's top banner lists failed sources and the affected weight total; ≥30% is a critical alert. Use the alert level to decide whether to reduce size or skip.

**Q: How does the one-pager relate to the daily briefing?**
A: The briefing answers "how's the market and what to buy"; the one-pager answers "how was this decision formed and can it be trusted". One is human narrative, the other is extracted from the run record — complementary, not merged.

---

## Contributing

- New factors/sources must follow "OOS validation → four registration points → guard tests" — see [Data Sources](#data-sources) and [Weight validation process](#how-picks-are-chosen).
- The single source of truth for weights is `data/weights/v1.json`; change only via `scripts/calibrate_weights.py`.
- After any code/weight change run `python scripts/evaluate_all.py` and `python scripts/verify_v5_isolated.py`.
- Maintenance backlogs: [docs/下一步工作方案_2026-09-18.md](docs/下一步工作方案_2026-09-18.md); historical fix records under [docs/](docs/).

---

## More Resources

- [CHEATSHEET.md](CHEATSHEET.md) — command quick reference
- [SKILL.md](SKILL.md) — use through an AI assistant conversationally
- [docs/项目介绍_20261207.md](docs/项目介绍_20261207.md) — design and runtime mechanics
- [docs/产品定义_20261207.md](docs/产品定义_20261207.md) — strategy and weight definition
- [docs/因子扩容与权重论证_20260918.md](docs/因子扩容与权重论证_20260918.md) — factor OOS evidence
- [docs/study-vault/README.md](docs/study-vault/README.md) — factor knowledge base

---

## Credits

Built on ideas from these open-source projects:

- **[a-stock-data](https://github.com/simonlin1212/a-stock-data)** — data-source architecture, `em_get` rate limiting
- **[Sequoia-X](https://github.com/sngyai/Sequoia-X)** — pattern recognition and RPS ranking
- **[daily-stock-analysis](https://github.com/ZhuLinsen/daily_stock_analysis)** — technical scoring system design
- **[mootdx](https://github.com/mootdx/mootdx)** — TDX TCP quote protocol Python wrapper
- **[akshare](https://github.com/akfamily/akshare)** — A-share data interface standard

---

## License

MIT (there is no LICENSE file in the repo yet; this section is the declaration).

---

<div align="center">
Maintained by <a href="https://github.com/cbzhang86">cbzhang86</a> · If this project helps you, please give it a ⭐
</div>
