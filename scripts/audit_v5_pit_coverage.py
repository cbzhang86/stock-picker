"""Audit forward PIT universe/status coverage without changing live data."""
import argparse
import json
import sys
from datetime import date, datetime, time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.pit_coverage_audit_v5 import audit_pit_coverage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--universe-db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'universe_v5.db'))
    parser.add_argument('--status-db', default=str(
        PROJECT_ROOT / 'data' / 'cache' / 'universe_status_v5.db'))
    parser.add_argument('--as-of', help='北京时间 YYYY-MM-DDTHH:MM:SS')
    parser.add_argument('--start', help='历史覆盖验收起始日')
    parser.add_argument('--end', help='历史覆盖验收结束日')
    parser.add_argument('--min-history-sessions', type=int, default=60)
    args = parser.parse_args(argv)
    from core.trading_calendar import beijing_now, cached_trading_days_readonly
    as_of = datetime.fromisoformat(args.as_of) if args.as_of else beijing_now().replace(tzinfo=None)
    expected = []
    if bool(args.start) != bool(args.end):
        raise ValueError('--start 与 --end 必须同时提供')
    if args.start:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        expected = cached_trading_days_readonly(start, end)
        if expected is None:
            raise RuntimeError('只读交易日历不足，不能声称历史覆盖完整')
    report = audit_pit_coverage(
        args.universe_db, args.status_db, as_of=as_of,
        expected_sessions=expected, min_history_sessions=args.min_history_sessions)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
