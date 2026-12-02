"""Read-only maturity audit for frozen tail trend/reversal shadow scores."""
import argparse
import json
import os
import sys
from datetime import date

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--intraday-db', default=os.path.join(
        PROJECT_ROOT, 'data', 'cache', 'intraday_quotes_v5.db'))
    parser.add_argument('--shadow-db', default=os.path.join(
        PROJECT_ROOT, 'data', 'cache', 'tail_shadow_v5.db'))
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--top-n', type=int, default=5)
    args = parser.parse_args()
    from core.intraday_oos_panel_v5 import build_t1_quote_panel
    from core.tail_shadow_evaluation_v5 import join_shadow_scores, summarize_shadow_models
    from core.trading_calendar import is_trading_day_readonly
    panel = build_t1_quote_panel(args.intraday_db, args.start, args.end,
                                 is_trading_day=is_trading_day_readonly)
    joined = join_shadow_scores(args.shadow_db, panel)
    summary = summarize_shadow_models(joined, top_n=args.top_n)
    result = {'version': 1, 'start': args.start.isoformat(), 'end': args.end.isoformat(),
              'top_n': args.top_n, 'models': summary.to_dict('records'),
              'notice': ('报价代理成熟度，不含成交、盘口数量验证或成本；'
                         '不得作为生产模型证据。')}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
