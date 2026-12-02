"""Audit local V5 scheduler coverage without modifying production state."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.scheduler_receipts_v5 import load_receipts, verify_briefing


def audit_receipts(directory, start, end, *, min_trading_days=5, trading_day_fn=None):
    if start > end or min_trading_days < 1:
        raise ValueError('日期区间或最少交易日无效')
    if trading_day_fn is None:
        from core.trading_calendar import is_trading_day_readonly
        trading_day_fn = is_trading_day_readonly
    receipts, parse_errors = load_receipts(directory)
    by_day = {}
    for receipt in receipts:
        by_day.setdefault(receipt['scheduled_date'], []).append(receipt)
    rows, current = [], start
    while current <= end:
        calendar_state = trading_day_fn(current)
        day_receipts = by_day.get(current.isoformat(), [])
        finished = [row for row in day_receipts if row.get('phase') == 'finished']
        successes = [row for row in finished if row.get('outcome') == 'briefing_ready'
                     and row.get('exit_code') == 0]
        artifact_errors = []
        for success in successes:
            try:
                verify_briefing(success)
            except (OSError, ValueError) as exc:
                artifact_errors.append(str(exc))
        start_times = [datetime.fromisoformat(row['started_at_beijing']) for row in successes]
        on_time = any(time(14, 45) <= at.time() < time(14, 57) for at in start_times)
        rows.append({'date': current.isoformat(), 'trading_day': calendar_state,
                     'attempts': len(day_receipts), 'finished_attempts': len(finished),
                     'briefing_successes': len(successes), 'on_time_start': on_time,
                     'host_statuses': sorted({row.get('host_status') for row in successes if row.get('host_status')}),
                     'outcomes': [row.get('outcome') for row in finished],
                     'artifact_errors': artifact_errors})
        current += timedelta(days=1)
    expected = [row for row in rows if row['trading_day'] is True]
    unknown = [row['date'] for row in rows if row['trading_day'] is None]
    missing = [row['date'] for row in expected if row['briefing_successes'] == 0]
    broken = [row['date'] for row in expected if row['artifact_errors']]
    duplicate_success = [row['date'] for row in expected if row['briefing_successes'] > 1]
    late = [row['date'] for row in expected if row['briefing_successes'] and not row['on_time_start']]
    passed = (len(expected) >= min_trading_days and not unknown and not missing and not broken
              and not duplicate_success and not parse_errors)
    return {'version': 1, 'start': start.isoformat(), 'end': end.isoformat(),
            'minimum_trading_days': min_trading_days, 'trading_days': len(expected),
            'coverage_passed': passed, 'missing_trading_days': missing,
            'late_but_available': late, 'duplicate_success_days': duplicate_success,
            'unknown_calendar_days': unknown, 'receipt_parse_errors': parse_errors,
            'days': rows,
            'notice': '晚跑但同日生成的参考简报计入可用覆盖，准时率单独报告；该审计不证明模型收益或用户已阅读。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipts', type=Path,
                        default=ROOT / 'data' / 'run_state' / 'v5_scheduler')
    parser.add_argument('--start', type=date.fromisoformat, required=True)
    parser.add_argument('--end', type=date.fromisoformat, required=True)
    parser.add_argument('--min-trading-days', type=int, default=5)
    args = parser.parse_args()
    print(json.dumps(audit_receipts(args.receipts, args.start, args.end,
                                    min_trading_days=args.min_trading_days),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
