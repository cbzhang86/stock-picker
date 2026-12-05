"""Read-only maturity report for frozen G and ElasticNet shadow rankings."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--intraday-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'intraday_quotes_v5.db')
    parser.add_argument('--model-shadow-db', type=Path,
                        default=ROOT / 'data' / 'cache' / 'model_shadow_v5.db')
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--top-n', type=int, default=3)
    args = parser.parse_args(argv)
    from core.intraday_oos_panel_v5 import build_t1_quote_panel
    from core.model_shadow_evaluation_v5 import (
        join_model_shadow_scores, summarize_model_shadow,
    )
    from core.trading_calendar import is_trading_day_readonly
    try:
        panel = build_t1_quote_panel(args.intraday_db, args.start, args.end,
                                     is_trading_day=is_trading_day_readonly)
        joined = join_model_shadow_scores(args.model_shadow_db, panel)
        result = {'status': 'available',
                  **summarize_model_shadow(joined, top_n=args.top_n)}
        exit_code = 0
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        result = {'status': 'unavailable', 'reason': str(exc),
                  'models': [], 'comparisons_vs_g': [], 'cost_comparisons_vs_g': [],
                  'top_n': args.top_n,
                  'execution_verified': False, 'costs_applied': False,
                  'cost_sensitivity_applied': False}
        exit_code = 1
    result.update({'version': 1, 'start': args.start.isoformat(),
                   'end': args.end.isoformat(),
                   'notice': ('T+1 买一/卖一报价代理；成本敏感性采用冻结假设，'
                              '不含数量、排队、部分成交或实际券商费用，'
                              '不得作为生产模型放行证据。')})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
