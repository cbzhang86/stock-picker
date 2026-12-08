# 🏛️ A-Share Stock Picker

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](#license)
[![Skill](https://img.shields.io/badge/Skill-SKILL.md-8A2BE2)](SKILL.md)

**Stock-Picker V4.5 (2026-12-08 data-source hardening) — Full-Stack Multi-Factor Quantitative Stock Selection Framework**

17 health-registered source keys / 12 network hosts / 21 factor slots · Short-Term + Long-Term Strategies · Real K-Line Backtest Engine · OOS-Validated Weights · Market-Breadth Gate · Expert Ensemble Second Opinion (coverage gate) · Postmortem Prediction-Reconciliation Loop

[简体中文](README.md) · [English](README.en.md)

> **Current baseline (measured 2026-12-08)**: **1077 unit tests pass / 0 fail** (144 test files, ~2 min); isolated runtime smoke **35 pass / 0 fail**; regression gate **10 pass / 0 fail / 1 warn / 2 skip** (the warn is the performance-drift monitor: PSI=0.276 above 0.25, with only 23 baseline days against the declared 60). The V5 audit chain is not production-accepted yet.
>
> **Historical status (2026-09-21)**: Code frozen (stable v-G), entering the observation period. The scale back then was 565 test cases with gate 9/0 all green.
>
> **This round (2026-12-08)**: five data-source hardening items — a Sina fallback for the Tencent-only quote path, 689/302 code segments added to the universe whitelist, explicit ceding rules for the three long-term factors, audit-chain env vars injected by the scheduler, and candidate-pool 5-minute bars folded into after-close prep. Details under [Data Sources](#data-sources) and [Known Limitations](#known-limitations--real-risks).

---

## Table of Contents

- [Introduction](#introduction)
- [Features](#features)
- [Quick Start](#quick-start)
- [Short-Term Strategy](#short-term-strategy)
- [Backtest Engine](#backtest-engine)
- [Weight System](#weight-system)
- [System Architecture](#system-architecture)
- [Data Sources](#data-sources)
- [Data Inventory (measured 2026-12-08)](#data-inventory-measured-2026-12-08)
- [Automation Schedule](#automation-schedule)
- [Known Limitations & Real Risks](#known-limitations--real-risks)
- [AI Assistant Integration](#ai-assistant-integration)
- [Acknowledgments](#acknowledgments)
- [License](#license)

---

## Introduction

Stock-Picker is a full-stack quantitative stock selection system for the Chinese A-share market, covering the complete closed loop from data acquisition, factor computation, strategy scoring to backtest validation.

Three core problems of A-share quantitative investing:

- **Scattered data sources** — quotes, capital flow, dragon-tiger list, north-bound flow live on different platforms
- **API blocking** — East Money's WAF blocks non-browser HTTP requests, and Tonghuashun only serves the finished same-day list after the fact
- **Hard to validate** — lack of real historical data for proper backtesting

Solved by:

- **Data source priority chain** — mootdx TCP (never banned) → Tencent HTTP → Sina HTTP (fallback) → East Money rate-limited
- **Unified rate limiter** — all East Money APIs go through `em_get()` serial throttling
- **Real K-line backtest** — zero `np.random`, no look-ahead bias, strict T+1 under the open_t1 convention
- **Weights follow tail returns** (since V4.4) — not broker-report medians, and not IC magnitude either: allocation is validated by "train-period optimization → holdout blind test" on top-N realized returns. Plan G passed 2.2 years of market-wide OOS plus six sub-period robustness checks

---

## Features

### 📊 Data — 17 Health Keys / 12 Network Hosts / 8 Independent Fuses

> Counting note (re-verified against the code on 2026-12-08): **8 upstream provider families**
> (mootdx / Tencent / Sina / Tonghuashun / ASHareHub / East Money / akshare / baostock),
> **12 network hosts** actually appearing in `core/data_engine.py`, **17 keys** registered in
> `_source_status` (health report) and **8** registered in `_source_available` (circuit breaker).
> Earlier docs said "8 sources / 16 endpoints" — the endpoint count had no basis in the code and is corrected here.

- **mootdx TCP** — K-line + financial snapshots (37 fields), never banned, ~0.1s/stock
- **Tencent Finance HTTP** — 5000+ stocks real-time quotes, primary source, 400 per batch, whole market in ~3s
- **Sina Finance HTTP (new fallback)** — takes over after two consecutive Tencent batch failures. Field layout differs (volume is in **shares**, not lots — divided by 100 on ingest). It does **not** provide turnover, volume ratio, PE, PB or market cap; those columns are set to `None` rather than faked as 0
- **Tonghuashun 10jqka** — hot stocks + theme attribution, zero auth, ~0.24s
- **ASHareHub** — northbound holdings / capital flow / technical factors / concepts / financials, 100 calls/day quota (local safety gate at 90)
- **East Money datacenter-web** — daily north-bound net inflow summary, zero auth (estimated caliber, flagged T-1 in the briefing)
- **East Money (em_get throttled)** — sector membership / dragon-tiger list
- **akshare** — big-deal capital flow / stock code list (roster is fetched in 18 pages, 85–143 s measured)
- **Independent fuses** — 8 sources fused independently; recovery hook lives in `get_all_quotes()` and fires at most once every 10 minutes
- **Degradation impact registry** — `_SOURCE_FACTOR_IMPACT` explicitly declares which factors (and what aggregate weight) each source failure affects, so the briefing's top-of-screen warning cannot under-count (locked by guard tests)

### 🧠 Strategy

1. **Short-Term EOD** — multi-factor scoring + expert ensemble second opinion + market assessment → prefilter 5000+ → preliminary scoring → Top 200 deep evaluation → dynamic threshold → breadth gate → position allocation
2. **Long-Term Holding** — ROE + PE + PB fundamental scoring, 3-6 month holding period (5 factors: fundamental 0.40 / momentum 0.25 / valuation 0.20 / institutional 0.15 / north_flow 0.00)
3. **Market-Breadth Gate** (V4.5) — decides whether today is investable at all from "share of stocks above MA20": breadth ≤ 40% ⇒ no positions today; ≥ 65% ⇒ 3 names, 55–65% ⇒ 2, otherwise 1
4. **Strategy Health Display** — the kill-switch moved from "trigger = stop recommending" to a health notice: the trailing 20-outcome-day cumulative return ships with each recommendation (`rec['strategy_health']`), rendered as a risk note in the briefing
5. **Shadow Recommendations** (V4.4) — on extreme market regimes (skip / crowding breaker / zero names above threshold) the run still scores and persists rows with `mode='shadow'`, but does not push them and keeps them out of official stats — this breaks the "sample censoring" where no-push days left no evidence about whether the freeze was right
6. **Market Environment** — advance/decline ratio / limit-up sentiment composite (seal rate ×0.4 + promotion rate ×0.3 + yesterday's limit-up premium ×0.3) / median gain / hot stock count / north-bound flow → composite score
7. **Technical Scoring** — 6-dimension: Trend 30 + Bias 20 + Volume 15 + Support 10 + MACD 15 + RSI 10
8. **Portfolio Optimization** — score-weighted allocation, max 40% per stock, min 10% floor
9. **Three Missing-Data Semantics** (V4.4) — a missing factor **cedes** its weight to factors that do have data (never faked as a neutral 50), an under-covered expert dimension **abstains**, everything else is counted as-is; every site declares which one applies, aligned with the NaN-dropping caliber used by OOS. On 2026-12-08 the three long-term factors (fundamental / valuation / institutional) got the same treatment — previously a missing value was silently counted as a neutral 50, quietly neutralising the 0.40 long-term weight
10. **Expert Ensemble Second Opinion** — 5 independent dimensions cross-checked against the main model: agreement nudges up, disagreement downweights, severe conflicts (Δ>25) flagged and position cut; dimension coverage below 40% means **abstention** instead of blind score-dragging (`MIN_EXPERT_COVERAGE=0.40`)
11. **Portfolio Risk Triple** — max 2 stocks per sector + pairwise correlation cap 0.85 + volatility fuse (market median abs-chg > 3% scales positions down)
12. **Chase-high Penalty** — same-day gain >7% linearly cuts the score (up to -50%), grounded in the A-share short-term reversal effect
13. **Execution Evidence Chain** (V5) — every recommendation traces back to the quote snapshot, feature-spec hash and model version in force; enabled once the scheduler injects `V5_SCHEDULER_RUN_ID` and friends (nobody set that variable before 2026-12-08, which is why the chain had been dormant since 2026-12-04)
14. **Postmortem Reconciliation Loop** (V4.4) — a structured note per Top-5 name daily (the LLM fills only thesis / key_factors / prediction / missed_risk), with realized outcome backfilled programmatically and cross-checked; a weekly hit rate ≤50% trips a circuit breaker; monthly distillation turns frequent tags on bad notes into candidate rules (LLM proposes hypotheses, quantitative validation decides adoption)

### 🔄 Self-Learning Feedback Loop

1. SQLite persists every recommendation with its factor breakdown (`(date, code, mode)` unique index, batch-level dedup)
2. Auto backfill T+1/T+5/T+20 realized returns (dedicated `backfill_pending.py` script, 23:00 daily)
3. Ridge regression maps factor scores to actual returns (`check_and_report()` produces reports only — **no auto-write**)
4. Primary calibration path: `calibrate_weights.py` allocates by walk-forward OOS IC (pessimistic value across three return conventions, negative-IC zeroed, single-factor cap 0.50); `--apply` has a **dual gate** — manual approval plus explicit `--accept-ic-objective` (the IC objective is known to diverge from the tail-return criterion, so a human must reconcile them first). A refusal exits with code 2 and leaves `v1.json` untouched
5. New weights persist to `v1.json` (load order v1.json > config.yml > DEFAULT_WEIGHTS), auto-loaded on next startup
6. Collapse protection (skip if single factor ≥ 80%), missing columns auto-fill 0.5

---

## Quick Start

### Requirements

- Python 3.10+, Windows / Linux / macOS
- Network: works both inside and outside China (mootdx TCP and Tencent API are globally accessible)

### Installation

```bash
git clone https://github.com/cbzhang86/stock-picker.git
cd stock-picker
pip install -r requirements.txt

# Optional: register free ASHareHub API Key
export ASHAREHUB_API_KEY="ash_your_key_here"
```

### First Run

```bash
python scripts/daily_job.py --time-mode eod
```

This is the product's only executable deliverable: every trading day within **14:45–14:57** (decision window 14:45–14:56, one minute of slack) `scripts/eod_stock_picker.py --mode short` produces a **ranked list** — code, name, total score, suggested position size (up to 3 names, at most 2 per sector, auto-shrunk in weak markets), sector, and reference buy price, together with **no take-profit / 4.0×ATR adaptive stop / T+5 time stop**, rendered live from `config.yml`. Position count is tiered by market breadth (≥65% ⇒ 3 names, 55–65% ⇒ 2, otherwise 1); below 40% breadth the day is a no-position day. You buy manually between 14:53 and 14:57 and then sell manually under those rules. Outside that window only a reference briefing is produced, never a formal recommendation. Artifacts live in `data/reports/short_<date>.md` and `data/reports/short_<date>_briefing.md`.

### Other Commands

```bash
# View model status
python scripts/eod_stock_picker.py --status

# Long-term strategy
python scripts/eod_stock_picker.py --mode long

# Unified CLI entry (8 subcommands)
python scripts/pick.py pick          # tail short-term picks (formal deliverable; use daily_job for scheduled routing)
python scripts/pick.py health        # fast gate
python scripts/pick.py backfill      # T+1/T+5/T+20 return backfill
python scripts/pick.py oos           # full OOS factor diagnostics
python scripts/pick.py backtest      # backtest
python scripts/pick.py prefetch      # data prefetch
python scripts/pick.py calibrate     # weight calibration proposal (no auto-apply)
python scripts/pick.py slippage      # EOD slippage calibration

# Unified scheduler (6 time modes: auto/eod/afterclose/prefetch/maintenance/nightly)
python scripts/daily_job.py                          # auto: dispatches by clock on trading days
python scripts/daily_job.py --time-mode afterclose   # after 15:05, five data lines
python scripts/daily_job.py --time-mode nightly      # after 19:00, today's V5 daily snapshot

# Backtest (default last 3 months)
python scripts/run_backtest.py --mode short

# Backtest version comparison
python scripts/run_backtest.py --list
python scripts/run_backtest.py --compare 1 2

# Regression gate (must pass after any code/weight change; --full adds OOS panel)
python scripts/evaluate_all.py

# V5 release regression: builds a consistency copy in the system temp dir, then runs V5 + full suite
# Do not run unittest discover directly in the production workspace
python scripts/verify_v5_isolated.py                    # V5 + full + runtime smoke
python scripts/verify_v5_isolated.py --suite smoke      # runtime smoke only (35 checks)

# Postmortem notes (prediction-reconciliation loop)
python scripts/postmortem.py stats --days 7      # hit rate; exit code 1 = circuit breaker
python scripts/postmortem.py candidates --month 2026-09

# Threshold recalibration (after ≥15 trading days of observations)
python scripts/recalibrate_thresholds.py --from-run-context

# Health check (10 items)
python scripts/verify.py
```

`verify_v5_isolated.py` excludes lock files and SQLite WAL/SHM sidecars, takes a stable main-db/WAL
copy in a private staging area and reproduces a verifiable database through the SQLite backup API;
test writes only ever land in the temp workspace. Each run keeps `manifest.json` and per-suite logs
under the system temp dir, deleting the workspace on success and preserving it on failure.
`--suite v5|full|smoke|all` selects scope, `--keep-workspace` keeps the successful copy. This entry
point is a local release gate — it is not the same as a real trading-day schedule, a 60-day
forward OOS, fill/cost accounting or manual review acceptance; the repo has no tracked remote CI.

> ⚠️ `scripts/verify_runtime_smoke.py` refuses to run outside that isolated copy (exit code 2).

---

## Short-Term Strategy

### Pipeline (timings measured on the 2026-12-07/08 production runs)

| Step | Operation | Time |
|------|-----------|------|
| 1 | `get_all_codes()` — read the universe snapshot or the code cache | 0.001s |
| 2 | `get_all_quotes()` — Tencent API, whole market (13 batches × 400, per-batch retry + Sina fallback) | ~3s (5031 stocks in 3.02s measured) |
| 3 | `get_ths_hot_stocks()` — Tonghuashun hot stocks + themes | ~0.24s (82 names) |
| 4 | `_prefilter()` — remove ST / low-volume / limit-up-down | ~0.5s |
| 5 | 5-dim preliminary → Top 200 | ~0.3s |
| 6 | `get_main_fund()` — big-deal fund flow cache | ~25s |
| 7 | `get_kline()` × 200 — mootdx TCP 3-thread parallel | ~25s |
| 8 | Cross-sectional percentiles — RPS / liq_dev / vol_dev (60-day window from kline_df, zero quota) | ~0.1s |
| 9 | `scoring_model.score()` — weighted scoring + gap check | ~0.2s |
| 10 | `expert_ensemble` — coverage gate (<0.40 abstains) | ~0.1s |
| 11 | `portfolio_optimizer` — score-weighted allocation | ~0.05s |
| 12 | Sector + dragon-tiger for Top 3 | ~8s |
| 13 | Four pre-delivery rechecks + briefing + persistence | see below |

**Pre-delivery rechecks** (any failure ⇒ `skip_reason='数据时效熔断：...'`, not even a shadow row is written): quote freshness (≤120 s) → decision window (continuous trading 13:00–14:57) → universe provenance (snapshot id / observed-at / source all present) → K-line completeness (60-day window for candidates). A quote-quality check (bid-ask spread) follows.

**End-to-end**: `daily_job.py --time-mode eod` takes 171–347 s; the 2026-12-07 run started 14:46:11 and finished 14:52:45 (including 217 s burnt on two failed universe-snapshot fetches).

### Factor Weights (V4.5: 9 active factors + 0.30 per-factor cap, hot_theme zeroed)

> **Single source of truth = `data/weights/v1.json`** (ScoringModel load order: v1.json > config.yml > code defaults; the three layers are synchronized and locked by tests).
> The only entry point for weight changes is `python scripts/calibrate_weights.py` (`--apply` requires manual approval + explicit `--accept-ic-objective`).
> **Never hand-edit the numbers.**

| Factor | Weight | Data Source | Logic | OOS IC |
|--------|--------|-------------|-------|--------|
| Hot theme hot_theme | **0%** | 10jqka 3-source fusion | hot list + theme tags (binary 50/70) | zeroed 2026-12-07: the same-day list is a look-ahead quantity (only 272 rows across 684 days, 0.0099% of the tradeable universe), IC +0.0048 last of all factors |
| Volume-shock liq_dev | **30%** | mootdx K-line 60d | Inverted percentile of `log(amount) − 60d norm` | +0.0654 (ICIR 0.535, orthogonal to size at −0.088) |
| Reversal reversal_20d | 22.6% | market-wide ranks | Inverted 20-day return percentile | +0.0506 (t=7.3) |
| Vol-shock vol_dev | 15.8% | mootdx K-line 60d | Inverted percentile of `vol20 − 60d norm` | +0.0263 (ICIR 0.225) |
| Low Volatility | 13.5% | mootdx K-line | Inverted 20-day volatility | low-vol anomaly |
| Momentum/RPS | 4.5% | market-wide ranks | 20-day return percentile → 0-100 | −0.0346 negative, kept as noise spread |
| Technical | 4.5% | mootdx K-line 6-dim | Trend 30 + Bias 20 + Volume 15 + Support 10 + MACD 15 + RSI 10 | −0.0251 negative |
| Volume-Price | 4.5% | volume ratio + tail structure | 0.8~2.0 = 80pt | −0.0172 negative |
| Dragon-Tiger | 2.3% | East Money datacenter | Listed + institution net buy > 0 | −0.0019 noise |
| Capital Flow | 2.3% | big deal / ASHareHub / THS | Cross-sectional percentile | +0.0057 weakly positive (historical coverage only 0.19%) |
| North-bound | 0% | — | Disclosure halted 2024-08, always neutral 50 | — |
| size / liquidity | 0% | valuation snapshot / — | size awaits ≥60 trading days of snapshots; liquidity falsified (84% size effect) | — |
| Valuation / Event (pending) | 0% | TDX / announcements | Pipeline ready, accumulating snapshots | pending |
| Risk | filter | risk_filter.py | Pre-filter, no weight (hard blocks score 0) | — |

**Evidence behind Plan G** (2024-01 ~ 2026-09, 2.99M rows / 647 trading days / 5,225 stocks, near-limit-up names excluded, all costs deducted; hot_theme zeroed and the 0.30 cap added on 2026-12-07, see [product definition](docs/产品定义_20261207.md) §4.15):

- Top5 daily excess **+1.845% (t=21.4)** vs the old baseline (equal hot/reversal) +0.850% (t=9.4)
- Holds across all six sub-periods; train/holdout optimization confirms G sits on the holdout frontier (none of 500 random searches beat it significantly)
- **Key finding: high IC ≠ high profit.** The equal-weight 4-leg plan had the highest IC (0.0743) yet earned only +0.13%/day — weights must follow tail returns, not IC magnitude

### Dynamic Threshold

Strong market **76** / neutral **77** / weak **78** / very weak **78** (`config.yml` baseline 78, overridable via `dynamic_min_score`).

⚠️ Zeroing hot_theme lifted the raw score scale by ~20 points (old caliber: TOP1 median 66.1, 0.0% above 75; new caliber: TOP1 median 85-86, p5 = 79.4), so the thresholds were re-based from 65/70/75 to 76/77/78. Raising them further (80/82/84) monotonically reduces returns (+30.36% → +29.37% → +27.41%) — what actually filters is the breadth gate.

### Market-Breadth Gate

`core/market_gate.py` uses "share of stocks above their 20-day moving average":

| Breadth | Behaviour |
|---|---|
| ≥ 65% | open, 3 names |
| 55% ~ 65% | open, 2 names |
| 40% ~ 55% | open, 1 name |
| ≤ 40% | **closed, no positions today** |

Measured **2026-12-04 breadth 25.64% (5,183 valid) / 2026-12-07 breadth 21.37% (5,184 valid)** — two consecutive closed days. Note that at 14:46 today's bars are not in the database yet, so `_lookup` reads the last *closed* session: what you see intraday is always "yesterday's breadth". That is deliberate, not a caching bug.

---

## Backtest Engine

### Core Characteristics

1. **Data** — mootdx real K-line, zero `np.random`, no look-ahead bias
2. **Execution convention (backtest engine)** — **open_t1 (the backtest engine's only convention)**: decision day T → next trading day's open, enforcing strict T+1; the close_t0 (same-day close buy) branch was removed on 2026-09-17. This is **not** the live convention: live buys on day T between 14:53 and 14:57 and sells under the **no take-profit / 4.0×ATR adaptive stop / T+5 time stop** rules (see [product definition](docs/产品定义_20261207.md) §4.15). The two differ by one overnight gap and their numbers must not be mixed
3. **Cost model** — commission 0.03% + tiered slippage + stamp duty 0.05% (sell only) + transfer fee (earlier versions omitted stamp duty and transfer fee, understating round-trip cost by ~0.051%; fixed). All cost constants now come from `core/costs.py`, which reads `config.yml` — nothing is hard-coded
4. **Trading Rules** — **no take-profit** (`take_profit: 0` → exit target treated as `+inf`), stop-loss **4.0×ATR14** adaptive (`stop_mode: atr`, no longer clamped against `stop_loss`), **T+5** time stop. All read from `config.yml sell` and rendered into the briefing at run time
5. **Position Simulation** — by `allocation_pct`, daily T+1 buy open / sell close
6. **Benchmarks** — CSI 300 (`399300`) + CSI 1000 (`000852`) multi-benchmark comparison
7. **Tradability check** — `tradability_check: true` drops suspended / one-price-limit / unfillable samples

### Output Metrics

Total trades / win rate / avg T+1 & T+5 return / largest single P&L / max drawdown / Sharpe / strategy return / excess return / equity curve / monthly returns / factor IC / win-loss score gap / trade details / optimization suggestions

### Historical Reference (2026-04-01 ~ 2026-06-27, min_score=60 legacy config)

> ⚠️ Caveat: the numbers below were produced under the old `min_score=60` + legacy weights. Today's setup is a dynamic threshold (76/77/78), Plan G weights with hot_theme zeroed, and a market-breadth gate, so **a rerun of the same window looks entirely different** — the historical high returns are not reproducible. This is deliberate de-watering (momentum downweight + limit-up proxy filter + hot_theme neutralized in backtest), not code regression. Always quote results with their min_score and weight version.

| Metric | Value |
|--------|-------|
| Total trades | 95 (over 260 trading days, ~1.5/day) |
| Win rate | 57.9% |
| Avg T+1 return | +1.63% |
| Avg T+5 return | +5.87% |
| Max drawdown | -13.93% |
| Sharpe ratio | 4.36 |
| Strategy return | +62.50% |
| CSI 300 | +7.56% |
| Excess return | +54.94% |

**Important caveat on backtest caliber**: before 2026-09-05, `capital_flow` was force-neutralized in backtest; the fix makes it reuse the historical values passed through by `_prefilter` from `factor_daily.db` snapshots, falling back to `None` only when absent. But `factor_daily.db` historical coverage is only ~10%, so most names still have no historical capital flow — the figures above actually test the three K-line factors (momentum + technical + volume-price), which is not the same scoring system as the live multi-factor model. The two are not directly comparable.

### Known Limitations

- Capital flow / themes / dragon-tiger / north-bound data are unavailable in backtest (intraday big-deal data cannot be reconstructed)
- mootdx covers ~600 trading days (~2.5 years)
- A full-range backtest (260 trading days) is CPU-bound and takes 6+ hours; validate changes on short windows against `--list` historical baselines

---

## Weight System

### Criterion and Validation Flow

```
hypothesis → OOS panel validation (2.2 years × 5,225 stocks) → train-period optimization → holdout blind test → human approval → three-layer sync
```

**Two iron rules**:

1. **No factor or weight goes live without passing OOS** — unvalidated factors start at zero weight and only accumulate data
2. **The criterion is top-N tail return, not IC** — highest IC ≠ most profitable (evidence: equal-weight 4-leg IC 0.0743, Top5 excess only +0.13%/day, t=2.4)

### The Three Weight Layers (hard contract, locked by tests)

| Layer | File | Notes |
|---|---|---|
| Active | `data/weights/v1.json` | What ScoringModel actually loads; the only effective source (15 short keys / 5 long keys) |
| Fallback | `config.yml` `short_term.weights` | Synced to G values with full rationale comments |
| Fallback | `core/scoring_model.py` `DEFAULT_WEIGHTS` | In-code defaults |

All three must agree; changing one alone raises a warning (semantic comparison, printed only on genuine divergence). The only entry point for changes is `calibrate_weights.py`.

### Optimizer (`feedback/optimizer.py`)

- **Algorithm**: `sklearn.linear_model.Ridge(alpha=1.0)`
- **Input**: factor raw scores → actual T+1 returns
- **Output**: normalized weights (negative → 0)
- **Trigger**: win rate < 50% or 50+ new records since last optimization, with freshness check passing
- **Collapse protection**: skip if single factor ≥ 80%
- **3-stage workflow**: `check_and_report()` → approval → `apply_from_report()`
- **Current state**: `apply_from_report()` has no caller (deliberately disabled); accumulated proposal reports under `data/reports/` not landing is expected behavior

### Falsified Factors (avoid re-treading these)

| Candidate | Verdict | Evidence |
|---|---|---|
| `liquidity` (−log amount) | Not enabled | Correlation **0.838** with the size proxy — 84% is a small-cap effect; ICIR 0.418 below the orthogonalized liq_dev (0.535) |
| `amihud20` (illiquidity) | Not enabled | Correlation **0.900** with the size proxy — just size in another guise |
| Volatility **level** component | Superseded by the deviation | vol_dev ICIR 0.225 > vol_level 0.126 |
| Equal-weight 4-leg (best-IC plan) | Rejected | Highest IC yet barely profitable (+0.13%/day, t=2.4) |
| Coordinate-refined "train optimum" | Rejected | Higher train t (18.0), worse holdout (+1.754%) — a textbook overfitting signature |
| `hot_theme` (binary 50/70) | Zeroed 2026-12-07 | the list is a look-ahead quantity; 86.7% of hot names were sealed at the limit that day and unbuyable; the overnight gap (+2.13%) is where the premium lives and a 14:50 entry cannot capture it; in the real backtest most runs bought **zero** hot names |

---

## System Architecture

```
stock-picker/
│
├── core/                          Core Engine (73 modules / 19,508 lines)
│   ├── data_engine.py             Multi-source fusion (17 health keys / 12 hosts / 8 fuses / dual quote path / degradation registry)
│   ├── factor_library.py          21 factor slots mapped to 0-100 (incl. liq_dev / vol_dev deviation factors)
│   ├── factor_registry.py         Single source of truth for the factor list (derived lists are imported)
│   ├── scoring_model.py           Weighted scoring + weight loading + missing-data ceding + chase-high penalty
│   ├── market_gate.py             Market-breadth gate (MA20 breadth → open/close + advised name count)
│   ├── technical_scorer.py        6-dim 100pt technical analysis
│   ├── risk_filter.py             Pre-trade risk filter (incl. board-limit widths)
│   ├── risk_controls_v5.py        Ledger-level pre-trade limit checks (research only, not wired)
│   ├── backtest_engine.py         Backtest engine (open_t1, full costs, multi-benchmark)
│   ├── backtest_store.py          Backtest result persistence
│   ├── portfolio_optimizer.py     Position allocation
│   ├── expert_ensemble.py         5-dim expert second opinion (coverage gate)
│   ├── oos_validator.py           Walk-forward out-of-sample IC validation
│   ├── oos_comparison.py          Plan comparison
│   ├── costs.py                   Single reader of cost constants (from config.yml)
│   ├── trading_calendar.py        Centralized trading calendar (on-disk cache + runtime calendar)
│   ├── ashare_session.py          Continuous-session windows (9:30-11:30 / 13:00-14:57)
│   ├── data_quality_monitor.py    Data patrol (quote freshness / decision window / provenance / K-line completeness)
│   ├── drift_monitor.py           Performance drift monitoring (PSI)
│   ├── fundamental_provider.py    Valuation/fundamentals, point-in-time (read-only cache)
│   ├── event_provider.py          Announcements/event catalysts
│   ├── factor_standardizer.py     Cross-sectional standardization (experimental)
│   ├── v5_kline_cache.py          V5 daily snapshot store (provenance-carrying, read-only)
│   ├── v5_universe_cache.py       V5 universe snapshot store (30-minute TTL)
│   ├── pit_*.py (6)               Point-in-time stores: kline / minute / universe / validation / coverage audit
│   ├── intraday_*.py (4)          Intraday snapshots, features, coverage, OOS panel
│   ├── tail_shadow_*.py (3)       Tail shadow scoring, audit, evaluation
│   ├── model_*.py (5)             Shadow model, challengers, release evidence
│   ├── ledger_*.py (5)            Execution ledger, labels, metrics, comparison, breakdown
│   ├── execution_*.py (3)         Execution costs, evidence, ledger
│   └── numeric.py                 Single numeric-fallback entry (None/NaN/inf)
│
├── strategies/                    Strategy Layer (3 modules / 2,044 lines)
│   ├── short_term.py              Short-term EOD (multi-factor + market assessment + ensemble + risk + shadow mode + pre-delivery rechecks)
│   ├── long_term.py               Long-term strategy (5 fundamental factors)
│   └── base.py                    Abstract strategy base class
│
├── reports/                       Report Layer (5 modules / 1,142 lines)
│   ├── market_briefing.py         Daily briefing (degradation block + three-place registry checks)
│   ├── short_delivery.py          Short-term delivery rendering (exit discipline rendered live)
│   ├── backtest_report.py         Backtest report rendering
│   └── daily_report.py            Markdown report I/O
│
├── feedback/                      Feedback Loop (4 modules / 1,790 lines)
│   ├── tracker.py                 SQLite prediction tracking (batch-level dedup)
│   ├── optimizer.py               Ridge regression weight optimizer
│   ├── drift_sample.py            Drift daily samples
│   └── data_collector.py          Factor warehouse (daily snapshots)
│
├── scripts/                       User Entry Points (64 scripts / 16,180 lines)
│   ├── eod_stock_picker.py        Main entry (tail picks / long-term / --status)
│   ├── daily_job.py               Daily unified scheduler (6 time modes)
│   ├── pick.py                    Unified CLI entry (8 subcommands)
│   ├── verify.py                  10-item health check
│   ├── verify_v5_isolated.py      V5 + full + smoke release gate in an isolated copy
│   ├── verify_runtime_smoke.py    35 runtime smoke checks (isolated copy only)
│   ├── evaluate_all.py            Regression gate (10 pass / 2 skip)
│   ├── calibrate_weights.py       OOS weight calibration (dual gate)
│   ├── recalibrate_thresholds.py  Threshold recalibration (empirical / OOS proxy)
│   ├── postmortem.py              Postmortem notes (prediction-reconciliation loop)
│   ├── backfill_pending.py        T+1/T+5/T+20 backfill
│   ├── prewarm_v5_kline.py        V5 daily snapshot prewarm (bulk + per-code paths)
│   ├── prewarm_v5_universe.py     V5 universe snapshot collection
│   ├── collect_v5_minutes_pool.py Candidate-pool 5-minute bars (--scope pool|market)
│   ├── collect_intraday_quotes.py Intraday snapshot collection
│   ├── update_kline_daily.py      After-close daily bar incremental update
│   ├── snapshot_valuation_daily.py Daily valuation snapshot
│   ├── backup_predictions.py      Daily DB backup (integrity_check + atomic swap)
│   ├── seed_drift_samples.py      Drift sample backfill
│   ├── run_v5_production.py       Audit-grade production runner (injects the evidence env)
│   ├── run_v5_scheduler_daemon.py Login-session daemon (stopped 2026-12-05)
│   ├── calibrate_slippage.py      EOD slippage calibration
│   ├── capacity_check.py          Capital capacity estimation
│   ├── multiple_testing.py        DSR/PBO multiple-testing audit
│   ├── prefetch_tdx.py            TDX valuation/event prefetch
│   └── prefetch_asharehub.py      Non-trading-day quota prefetch
│
├── tests/                         1077 unit tests (144 files / 19,040 lines)
├── config.yml                     Central configuration (weights / gate / exits / costs / maintenance)
├── SKILL.md                       AI assistant skill definition
├── CHEATSHEET.md                  Quick reference
├── requirements.txt               Python dependencies
├── archive/                       Archive (one-off probes, retired modules, stale docs)
│
└── data/                          Runtime data (694 MB, auto-created)
    ├── cache/                     K-line / snapshots / factors / backtests / postmortem notes (681 MB)
    ├── db/                        predictions.db (recommendations + outcomes + three empty evidence tables)
    ├── backup/                    predictions_YYYYMMDD.db (14 kept)
    ├── reports/                   Daily reports + briefings + run_context + calibration proposals
    ├── logs/                      daily_job_YYYYMMDD.log
    ├── run_state/                 Receipts, heartbeats, calendar, locks
    └── weights/                   v1.json active weights + history
```

**Layering rules**: upper layers never read the database directly, bypassing lower layers; the factor list is declared once in `factor_registry.py` and imported elsewhere; numeric fallbacks all go through `core/numeric.py` (locked by the architecture guard test `tests/test_architecture_ssot_20260923.py`).

---

## Data Sources

| Source | Purpose | Protocol | Notes |
|--------|---------|----------|-------|
| mootdx TCP | K-line + financials (37 fields) | TCP 7709 | Never banned, ~0.1s/stock, first in the fallback chain |
| Tencent Finance | Real-time quotes (primary) | HTTP | 5000+ stocks, never banned, 400/batch, whole market ~3s |
| **Sina Finance** | Real-time quotes (**fallback**) | HTTP | takes over after two failed Tencent batches; only price/volume/amount/bid1-ask1 — turnover, volume ratio, PE/PB, market cap are `None`, never faked |
| Tonghuashun 10jqka | Hot stocks + themes | HTTP | Zero auth, ~0.24s; **returns the finished whole-day list — the same-day list is not available intraday** |
| East Money datacenter-web | North-bound summary | HTTP | Daily net inflow (estimated caliber, T-1), zero auth |
| ASHareHub | Holdings/flow/tech/concepts/financials | HTTP | 100 calls/day shared across 4 endpoints (local gate 90) |
| East Money em_get | Sector membership / dragon-tiger | HTTP | Serial throttled, WAF protected |
| akshare | Big-deal flow / stock codes | HTTP | roster fetched in 18 pages, 85–143 s |
| baostock | Daily snapshots (published after 19:00) | TCP | single-process serial; concurrency breaks the login session |

**12 network hosts** (measured in `core/data_engine.py`): `hq.sinajs.cn` / `money.finance.sina.com.cn` / `qt.gtimg.cn` / `zx.10jqka.com.cn` / `data.eastmoney.com` / `datacenter-web.eastmoney.com` / `finance.sina.com.cn` / `kuaixun.eastmoney.com` / `np-weblist.eastmoney.com` / `push2.eastmoney.com` / `push2his.eastmoney.com` / `quote.eastmoney.com`.

**17 health keys**: `akshare_codes` / `tencent_quote` / `sina_quote` / `mootdx_kline` / `baostock_kline` / `akshare_fund_flow` / `akshare_north_flow` / `ths_fund_flow` / `big_deal` / `lockup` / `ths_hot` / `eastmoney_blocks` / `dragon_tiger` / `asharehub_moneyflow` / `asharehub_tech_factors` / `asharehub_concepts` / `asharehub_financial`.

The 8 with independent fuses in `_source_available`: `big_deal` / `ths_fund_flow` / `akshare_north_flow` / `lockup` / `asharehub_moneyflow` / `asharehub_tech_factors` / `asharehub_concepts` / `asharehub_financial`.

All fuses auto-recover every 10 minutes (`_recover_sources()`); the recovery hook lives in `get_all_quotes()`.

**Four-place registration required when adding a source or factor (hard requirement)**:

1. `_source_available` (fuse) and `_source_status` (health report) must use **identical keys** — `_update_source_status()` guards with `if source_key in self._source_status`, so an unregistered key is **silently dropped**: the fuse has tripped but the report still shows green, hiding the failure
2. `_SOURCE_FACTOR_IMPACT` (degradation registry) — omitting a factor makes the briefing's "total affected weight" badly under-count (a K-line outage actually hits liq_dev / vol_dev / volatility / liquidity / reversal_20d; a Sina-fallback outage hits size / valuation_fundamental / liquidity)
3. OOS registration (`oos_validator.K_FACTORS`) — otherwise the new factor can never be validated out-of-sample
4. Board-limit widths (`core/risk_filter.py BOARD_LIMITS`, the limit-up test in `factor_library`, the 20cm test in `backtest_engine`, `is_20cm` in `short_term`, the growth-board test in `oos_validator`) — a new code segment must be added in all five

All are locked by **guard tests**: forget any one when adding a factor and the suite fails immediately.

---

## Data Inventory (measured 2026-12-08)

### Core databases

| DB | Size | Contents |
|---|---|---|
| `data/cache/kline_cache.db` | **430 MB / 3,341,546 rows / 5,241 stocks / 741 sessions** | daily-bar main store, 2023-11-16 ~ 2026-12-07; last 5 sessions 5,208–5,221 stocks; depth: only 1 stock under 20 bars, 13 between 20-60, 5,227 at ≥60 |
| `data/cache/v5_kline_factor_cache.db` | **109 MB / 649,929 rows** | provenance-carrying V5 snapshots; two required_date buckets: 2026-12-04 (5,615 stocks) and 2026-12-07 (5,275) |
| `data/cache/universe_v5.db` | 2 MB / 5 snapshots | universe snapshots, latest **2026-12-08T09:17:36 / 5,031 stocks** (12-05 was 5,222) |
| `data/cache/minute_history_v5.db` | 0.7 MB / 215 snapshots / 13,772 bars | 5-minute bars across 214 stocks, latest **2026-12-08T10:29** (previously stuck at 2026-11-16) |
| `data/cache/factor_daily.db` | 25 MB | valuation_snapshot 161,872 (2026-09-18~12-07) / hot_stocks 55,449 (2024-01-03~12-07) / candidate_daily 5,269 / capital_flow 10,799 / drift_daily_sample 32 (stops 11-10) / dragon_tiger 92 (stops 11-10) / north_flow 178 (stops 2026-07-10) |
| `data/db/predictions.db` | 0.3 MB | predictions 178 / outcomes 178; all three evidence tables (prediction_provenance_v5 / recommendation_artifacts_v5 / recommendation_outbox_v5) hold **0 rows** |
| `data/cache/backtest_cache.db` | 0.5 MB | 112 backtest runs / 5,184 trades / 86 run_meta |
| `data/cache/tail_shadow_v5.db` | 4.3 MB | 2 tail-shadow runs / 20,058 scores (stops 2026-12-04) |
| `data/cache/intraday_quotes_v5.db` | 4.8 MB | 3 intraday snapshots / 15,668 quotes (stops 2026-12-04 14:50) |

### Freshness (by mtime)

**Live**: minute_history_v5 2026-12-08 10:31 · kline_cache 12-08 09:58 · trade_calendar 12-08 09:58 · universe_v5 12-08 09:17 · codes_cache 12-08 09:17 · factor_daily 12-07 23:02 · v5_kline_factor_cache 12-07 23:02 · postmortem_notes 12-07 19:38 · backtest_cache 12-07 18:20

**Stalled**: eastmoney_prefetch 12-05 20:31 · asharehub_prefetch 12-05 14:58 · v5_kline_cache (legacy, unread) 12-04 19:43 · tail_shadow_v5 12-04 15:01 · intraday_quotes_v5 12-04 15:00 · kline_verified_v5 12-04 14:59 · valuation_history 2026-09-18 · tdx_fundamentals 09-05 · events 09-05

> Of the stalled databases only **intraday_quotes_v5 / tail_shadow_v5** were "supposed to be written daily but weren't" — the cause was that nobody injected `V5_SCHEDULER_RUN_ID` (fixed on 2026-12-08 in `daily_job.py`; the first real write lands on the next 14:46 run). The rest are intentionally low-frequency or retired.

### Honest gap list

1. **Minute history is nearly empty** — before 2026-12-08 only 2 stocks / 3,940 bars existed; now part of after-close prep (candidate pool, ~200–250 names/day, ~0.2 MB/day)
2. **Only 5 stocks have long-term fundamentals** — `tdx_fundamentals.db` fundamentals holds 5 rows (600519/300750/002594/600183/002415) and `fundamentals_history` is empty; the 0.40 long-term fundamental weight has effectively been scoring a neutral 50 (as of 2026-12-08 that missing data now *cedes* explicitly instead of being counted silently)
3. **The evidence chain has been dormant since 2026-12-04** — root cause fixed, first persistence pending the next trading day
4. **No north-bound data after 2026-07-10** — official real-time disclosure stopped in 2024-08; weight already 0
5. **Universe caliber drift** — akshare relabelled 192 names as ST this month (108 ST / 84 *ST), so the universe dropped from 5,222 to 5,031 (−3.7%). `universe_provenance_reason` only checks internal consistency, not day-over-day membership, so there is no circuit break; the impact is cross-sectional comparability

---

## Automation Schedule

| Time | Task | What it does |
|------|------|--------------|
| Trading days 14:28 | Pre-open universe snapshot | `prewarm_v5_universe.py`: akshare roster in 18 pages, 85–143 s measured. Fetching early leaves the snapshot 15–18 minutes old at 14:46 — still inside `read_universe(max_age_seconds=1800)` — and moves 100+ seconds out of the critical window |
| Trading days 14:46 | **Tail short-term picks (the only actionable list)** | `daily_job.py --time-mode eod`: market-wide prefilter → multi-factor scoring → breadth gate → ranked list with per-name suggested size, sector, reference buy price and the **no take-profit / 4.0×ATR stop / T+5** rules, written to `data/reports/short_<date>_briefing.md`. **Outside the window only a reference briefing is produced — no formal recommendation.** 171–347 s measured |
| Trading days 15:30 | Post-close prep (**no buy instruction**) | `daily_job.py --time-mode afterclose`: full-market daily bars → back up predictions.db → valuation snapshot → drift daily samples → candidate-pool 5-minute bars → v5 daily snapshot. **Preparatory only, it emits no list.** |
| Trading days 19:05 | Nightly prewarm (**today's V5 snapshot**) | `daily_job.py --time-mode nightly`: baostock only publishes the same-day bar after 19:00, so the 15:30 pass can only fall back to the previous session; a missing bucket makes the *next* 14:46 `get_kline(cache_only)` read empty market-wide and trip the turnover-coverage fuse. Idempotent — names already at 60-day depth return `already_ready` |
| Trading days 19:35 | Post-close postmortem | `postmortem.py` add/backfill; Friday also prints the weekly hit rate (≤50% prints a breaker banner on the first line) |
| Daily 23:00 | T+1 outcome backfill | `pick.py backfill` → `backfill_pending.py`; runs after the daily bars settle, no ordering dependency with the strategy |
| Sundays 20:00 | Weekly health check | `pick.py health` + `eod_stock_picker.py --status` + 7-day status tally + backup verification |
| Mondays 08:30 | OOS factor diagnostics | `evaluate_all.py --full`: IC decay / constant columns / correlation + the OOS panel |
| Monthly 1st 09:00 | Monthly weight-calibration proposal | `calibrate_weights.py --method consensus`, proposal only, never `--apply` |
| Non-trading days | Backup + daily bars + valuation snapshot + V5 prewarm | `daily_job.py` holiday branch dispatches automatically, guarded by a per-day marker (the ASHareHub prefetch idles out at zero quota, which is expected) |

> All 9 scheduled tasks are `active`, provided by the DSH scheduler — **they do not depend on Windows Task Scheduler** (`schtasks` has no entry for this project). The old login-session daemon `run_v5_scheduler_daemon.py` stopped on 2026-12-05 19:05; its role is now covered by the 14:46 and 19:05 tasks.

---

## Known Limitations & Real Risks

### Structural boundaries

1. **The decision moment is 14:46, not the close** — measured 14:50 snapshot vs closing price: median difference **+0.13% (12-04) / −0.08% (12-03)**, median absolute deviation 0.15–0.22 pp, share with |dev| > 1% at 1.6–2.9%. By contrast 10:07 in the morning shows a +0.55% median, 0.82 pp median absolute deviation and **42%** of names past 1%. Earlier is strictly worse; 14:46–14:50 is the latest usable approximation of the close (continuous trading runs to 14:57 and 14:53–14:57 must stay free for manual execution)
2. **Backtest caliber ≠ live caliber** — the backtest buys at the next open, live buys at the tail of day T; one overnight gap apart
3. **The breadth gate leaves many days without a recommendation** — 2026-12-04 (25.6%) and 12-07 (21.4%) were both closed, by design
4. **The Tonghuashun hot list is not available intraday** — a 09:21 request for the current date returned the previous session's 53 rows; the same-day list only starts to grow later in the session and is very sparse. This is one direct reason hot_theme was zeroed
5. **The primary quote source is Tencent alone** — a Sina fallback was added on 2026-12-08, but it lacks 4 field families (turnover / volume ratio / PE / PB / market cap), so those factors go neutral during a failover

### Operational risks

- **The akshare roster is slow and flaky** — 85–143 s; on 2026-12-07 two fetches failed after 109.6 s and 107.2 s. Mitigated by 3 retries, the 14:28 prewarm and column-alias parsing
- **baostock publishes daily bars only after 19:00** — the 15:30 prep can only write the previous session's bucket; today's bucket needs the 19:05 task
- **ASHareHub quota is 100/day** — once a trading day consumes 90, non-trading-day prefetch idles at 0 names (normal, not a fault)
- **Full backtests take 6+ hours** — validate changes on short windows

### When to touch code again

① threshold recalibration gives a clear recommendation; ② the postmortem hit rate trips the breaker repeatedly; ③ a data source fails long-term and raises a degradation alert; ④ you want to add a new factor direction (the process is fixed: OOS first → then weights → linkage points covered by guard tests)

---

## AI Assistant Integration

Supported via `SKILL.md`, a single-file guide written to the generic skill convention and kept at the repository root:

- Assistants with skill support — read `SKILL.md` from the project root and drive the project conversationally
- Other assistants — attach `SKILL.md` as context, or place it wherever that assistant keeps its skills

Example prompts:

> "What's the market like today?" → runs full pipeline
> "Show me fundamentals for 600519" → ROE/EPS/valuation snapshot
> "Run a backtest" → executes backtest engine
> "Compare two backtest runs" → version comparison
> "Check system health" → runs verify.py 10 checks
> "What's the postmortem hit rate?" → runs postmortem.py stats

---

## Acknowledgments

This project draws inspiration and design patterns from the following open-source projects:

- **[a-stock-data](https://github.com/simonlin1212/a-stock-data)** (Simon Lin) — data source architecture, `em_get` rate limiter, THS hot/block/dragon API reference
- **[Sequoia-X](https://github.com/sngyai/Sequoia-X)** — pattern recognition strategies (golden cross, turtle breakout, high-tight flag), RPS ranking
- **[daily-stock-analysis](https://github.com/ZhuLinsen/daily_stock_analysis)** — StockTrendAnalyzer technical scoring system
- **[mootdx](https://github.com/mootdx/mootdx)** — Tongdaxin TCP protocol Python wrapper, providing stable K-line + financial data
- **[akshare](https://github.com/akfamily/akshare)** — A-share data interface standard, providing big-deal data and stock code list

---

## License

MIT (no LICENSE file in the repo yet; this section is the statement)

---

<div align="center">
Maintained by <a href="https://github.com/cbzhang86">cbzhang86</a>

If you find this project helpful, please ⭐
</div>
