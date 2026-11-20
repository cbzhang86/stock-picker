"""Read-only coverage audit for BaoStock five-minute research snapshots."""
import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.five_minute_coverage_v5 import audit_five_minute_coverage
from core.trading_calendar import beijing_now, cached_trading_days_readonly


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('codes', nargs='+')
    parser.add_argument('--db', required=True)
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--as-of', type=datetime.fromisoformat)
    args = parser.parse_args()
    sessions = cached_trading_days_readonly(args.start, args.end)
    if not sessions:
        parser.error('只读日历未覆盖该区间')
    now = beijing_now()
    audit_at = args.as_of or now
    if audit_at.tzinfo is not None or audit_at > now:
        parser.error('审计时间必须为无时区北京时间且不晚于当前时间')
    report = {'audit_at': audit_at.isoformat(), 'calendar': 'project_readonly_cache',
              'notice': '历史 K 线标签覆盖审计。不能据此认定当时已获取报价，不能据此模拟盘口成交。',
              'symbols': [audit_five_minute_coverage(args.db, code, sessions, audit_at=audit_at) for code in args.codes]}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
