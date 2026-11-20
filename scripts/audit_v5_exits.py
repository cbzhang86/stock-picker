"""Read-only audit of research-ledger exit attribution, never sends orders."""
import argparse
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.exit_attribution_v5 import exit_attribution
from core.ledger_store import load_ledger
from core.research_run import audit_research_cohort
from core.trading_calendar import is_trading_day_readonly


def audit(db_path, run_id):
    # Loading and reconstructing recorded fills does not infer a trading day.
    ledger = load_ledger(db_path, run_id, is_trading_day=lambda day: None)
    report = exit_attribution(ledger)
    report['run_id'] = run_id
    report['missing_exit_reason_allocations'] = sum(
        item['exit_reason'] is None for item in report['allocations'])
    report['notice'] = '仅为研究账本的成交归因；不证明真实成交、行情或退出原因的真实性'
    return report


def _json(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f'无法序列化: {type(value).__name__}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='独立 V5 研究账本路径（只读）')
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--include-signals', action='store_true', help='使用本地只读日历复核完整信号清单与 T+1')
    args = parser.parse_args()
    report = audit(args.db, args.run_id)
    if args.include_signals:
        report['recommendation_cohort'] = audit_research_cohort(args.db, args.run_id, is_trading_day_readonly)
    print(json.dumps(report, ensure_ascii=False, default=_json, indent=2))


if __name__ == '__main__':
    main()
