"""Read-only completeness audit for genuine 14:50 to T+1 quote panels."""
import argparse
import json
import os
import sys
from datetime import date

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.path.join(
        PROJECT_ROOT, 'data', 'cache', 'intraday_quotes_v5.db'))
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    args = parser.parse_args()
    from core.intraday_oos_panel_v5 import build_t1_quote_panel, summarize_t1_quote_panel
    from core.trading_calendar import is_trading_day_readonly
    panel = build_t1_quote_panel(args.db, args.start, args.end,
                                 is_trading_day=is_trading_day_readonly)
    result = {'version': 1, 'start': args.start.isoformat(), 'end': args.end.isoformat(),
              **summarize_t1_quote_panel(panel)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
