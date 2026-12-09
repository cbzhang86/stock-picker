# A-Share Stock Picker

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](#license)
[![Skill](https://img.shields.io/badge/Skill-SKILL.md-8A2BE2)](SKILL.md)

**In one line**: on each trading day at the close, it screens the whole market into a "score ranking + suggested position + sell discipline" shortlist to help you decide. You place and manage all trades yourself — the system never trades automatically.

[简体中文](README.md) · [English](README.en.md)

---

## Table of Contents

- [What it does for you](#what-it-does-for-you)
- [Quick Start](#quick-start)
- [Your Daily Routine](#your-daily-routine)
- [Reading the Results](#reading-the-results)
- [Common Commands](#common-commands)
- [How Picks Are Chosen](#how-picks-are-chosen)
- [Limits You Should Know](#limits-you-should-know)
- [More Resources](#more-resources)
- [Credits & License](#credits--license)

---

## What it does for you

- **End-of-day shortlist (core)**: every trading day at 14:46, produces up to 3 names with score ranking, suggested position, sector and a reference buy price, plus a uniform sell discipline.
- **Daily briefing**: a readable document covering the day's market, recommendations, any data-source degradation, and "how this decision was reached and whether to trust it".
- **Decision one-pager**: extracts gate status, ensemble conclusions and position-compression reasons from the run record, answering "why today's decision looks like this". It complements the daily briefing rather than duplicating it.
- **Runtime alerts**: graded notices (critical / warning / info) in the briefing when a key data source fails, the market gate closes, or the strategy stops recommending.
- **Long-term watchlist**: a medium-to-long-term list based on fundamentals and valuation, with a 3–6 month holding suggestion.
- **Advanced tools** (as needed): real K-line backtesting, factor health checks, weight-calibration proposals, and postmortem reconciliation.

Built for **people who place their own trades and want evidence behind the picks**; not for fully automated trading or guaranteed returns.

---

## Quick Start

### Requirements

- Python 3.10+, on Windows / Linux / macOS
- Internet access; the primary quote source works from both inside and outside China
- ASHareHub is optional — a free signup unlocks more factors

### Install

```bash
git clone https://github.com/cbzhang86/stock-picker.git
cd stock-picker
pip install -r requirements.txt

# Optional: enable ASHareHub data (northbound holdings / fund flow / technical factors)
export ASHAREHUB_API_KEY="ash_your_key_here"   # on Windows, use set or PowerShell $env:
```

### First run

```bash
python scripts/daily_job.py --time-mode eod
```

The script routes by Beijing time automatically. **Formal recommendations are produced only inside the 14:45–14:57 decision window on trading days**; running outside the window yields a reference briefing only, never a formal list.

### What you get after running

| File | Contents |
|------|----------|
| `data/reports/short_<date>_briefing.md` | Daily briefing: picks + degradation notices + decision one-pager + runtime alerts |
| `data/reports/short_<date>.md` | Full scoring report |
| `data/reports/decision_onepager_<date>.json` | Machine-readable decision basis for traceability |

The same briefing is printed to the terminal. Each pick includes:

- Code, name, total score, rating
- Suggested position, sector, reference buy price
- Sell discipline: no take-profit / stop-loss at 4.0×ATR (adaptive) / T+5 time stop

---

## Your Daily Routine

Collection and computation run on scheduled tasks; you only decide and place trades in the decision window.

| Time (Beijing) | What happens | What you do |
|------|------|------|
| 14:28 (trading day) | Auto pre-fetch of the day's stock-pool snapshot | Nothing |
| 14:46 (trading day) | Auto-generates the end-of-day shortlist | Read the briefing, decide whether to buy |
| 14:53–14:57 (trading day) | Manual buy window | Place your own orders from the list |
| 15:30 (trading day) | After-close data refill, backup, prep | Nothing (no buy orders produced) |
| 19:05 (trading day) | Auto-fills today's daily-bar snapshot | Nothing |
| 23:00 daily | Auto-records T+1/T+5/T+20 actual outcomes | Nothing |
| Mon 08:30 weekly | Factor health check | Watch for drift alerts |

> Scheduled tasks are provided by DSH's schedule and are active; they do not rely on Windows Task Scheduler.

---

## Reading the Results

### Score & position

- **Total score**: 0–100 weighted multi-factor score; higher ranks first.
- **Suggested position**: score-weighted allocation, 40% cap and 10% floor per name.
- **Number of picks**: by market breadth — ≥65% → 3 names, 55%~65% → 2, 40%~55% → 1; breadth ≤40% → no positions that day.
- **At most 2 names per sector**, a correlation ceiling of 0.85, plus a volatility-circuit-breaker de-risking.

### Sell discipline (live trading)

- **No take-profit**: let winning positions run with the trend.
- **4.0×ATR stop-loss**: adaptive to each stock's 14-day true range, avoiding a fixed percentage that would crush volatile names.
- **T+5 time stop**: exit after 5 trading days if the thesis hasn't played out.

> Note: the backtest engine uses a "buy at T+1 open" convention, versus the live "buy at T-day close", so the two return figures are not directly comparable.

### Decision one-pager

The "📋 Decision One-Pager" section in the briefing tells you how today's decision was formed: why the market-breadth gate opened or closed, whether the ensemble abstained or dropped names, why positions were compressed, and which data sources degraded. It answers "can this be trusted" and complements — not duplicates — the daily briefing. The full structured version is in the same day's `decision_onepager_<date>.json`.

### Runtime alerts

The "🚨 Runtime Alerts" section in the briefing has three levels:

- **Critical**: a key data source failed (affected factor weights ≥30%), or the run context is missing/stale.
- **Warning**: ensemble dropped names, market gate closed, return circuit breaker triggered, or the strategy stopped recommending.
- **Info**: budget-limited sources, ensemble disabled, or everything is normal.

---

## Common Commands

The day-to-day entry points; see [CHEATSHEET.md](CHEATSHEET.md) for the full list.

```bash
# End-of-day picking (formal delivery is routed by time via daily_job)
python scripts/daily_job.py --time-mode eod

# Model status and recent performance
python scripts/eod_stock_picker.py --status

# Unified CLI
python scripts/pick.py pick          # end-of-day short-term picking
python scripts/pick.py health        # quick gate check
python scripts/pick.py backfill      # T+1/T+5/T+20 result backfill
python scripts/pick.py oos           # full OOS factor diagnostics
python scripts/pick.py backtest      # backtest
python scripts/pick.py prefetch      # data pre-fetch
python scripts/pick.py calibrate     # weight-calibration proposal (not auto-applied)
python scripts/pick.py slippage      # end-of-day slippage calibration

# Long-term strategy
python scripts/eod_stock_picker.py --mode long

# Backtest (last 3 months by default)
python scripts/run_backtest.py --mode short

# Health check
python scripts/verify.py
```

---

## How Picks Are Chosen

1. **Prefilter**: exclude ST names, low turnover, and limit-up/limit-down names that can't be bought.
2. **Multi-factor scoring**: weighted scoring on low-volume deviation, short-term reversal, volatility convergence, low volatility, and more; hot-theme weight is zeroed out due to look-ahead bias.
3. **Ensemble second opinion**: 5 independent dimensions scored against the main model — aligned → slight boost, disagreement → de-weight, severe conflict → flagged and de-risked; insufficient expert coverage → abstain rather than blindly suppress.
4. **Market-breadth gate**: the share of stocks above their 20-day MA decides whether to take positions and how many.
5. **Portfolio risk controls**: at most 2 names per sector, correlation ceiling, volatility circuit breaker, chase penalty.
6. **Pre-delivery checks**: quote freshness, decision window, pool provenance, K-line completeness — any failure halts formal picks and yields only a reference briefing.

**Where weights come from**: every new factor must pass out-of-sample (OOS) validation before going live, judged by top-N tail returns rather than IC. The single source of truth for weights is `data/weights/v1.json`; change them only via `scripts/calibrate_weights.py`, never by hand. See [docs/产品定义_20261207.md](docs/产品定义_20261207.md) and [docs/因子扩容与权重论证_20260918.md](docs/因子扩容与权重论证_20260918.md) for the rationale.

---

## Limits You Should Know

- **This is a decision-support tool, not investment advice; you decide and trade, and you bear the gains and losses.**
- **The decision point is 14:46, not the close**: earlier is harder to approximate with the closing price; 14:46–14:50 is the latest usable point available.
- **Backtest ≠ live**: backtests buy at the T+1 open, live trades buy at the T-day close — one overnight gap apart.
- **Many days with no picks is by design**: the gate closes when breadth is insufficient — better to skip than force it.
- **Data sources may degrade**: the briefing's top section shows which sources failed and which factors are affected; severe cases are flagged as alerts.
- **Long-term fundamental coverage is limited**: factors with insufficient history cede weight rather than fake a neutral value.
- Data-pipeline and internal-validation details are maintenance material — see [docs/项目介绍_20261207.md](docs/项目介绍_20261207.md) and the [docs/](docs/) folder; they are no longer expanded on the front page.

---

## More Resources

- [CHEATSHEET.md](CHEATSHEET.md) — command quick reference
- [SKILL.md](SKILL.md) — use through an AI assistant conversationally
- [docs/项目介绍_20261207.md](docs/项目介绍_20261207.md) — design and runtime mechanics
- [docs/产品定义_20261207.md](docs/产品定义_20261207.md) — strategy and weight definition
- [docs/study-vault/README.md](docs/study-vault/README.md) — factor knowledge base

---

## Credits & License

Built on ideas from a-stock-data, Sequoia-X, daily-stock-analysis, mootdx and akshare (see their respective project pages).

MIT (there is no LICENSE file in the repo yet; this section is the declaration).

---

<div align="center">
Maintained by <a href="https://github.com/cbzhang86">cbzhang86</a> · If this project helps you, please give it a ⭐
</div>
