"""Check a saved historical BaoStock roster against independent reference rows."""
import argparse
import json
import sys
from collections import Counter
from datetime import date, datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.exchange_status_v5 import exchange_exclusions_as_of


def index_rows(rows):
    indexed = {}
    for row in rows:
        symbol = row.get('code', '')
        market, _, code = symbol.partition('.')
        if (market not in ('sh', 'sz') or len(code) != 6 or not code.isascii() or not code.isdigit() or
                symbol in indexed):
            raise ValueError('证券代码无效或重复')
        indexed[symbol] = row
    return indexed


def audit_security_types(indexed, day, security_master):
    """Measure the coverage of an explicitly retrospective security-type join."""
    retrieved = datetime.fromisoformat(security_master['retrieved_at'])
    if retrieved.tzinfo is not None or retrieved.date() < day:
        raise ValueError('证券基础资料下载时间无效')
    master = index_rows(security_master['rows'])
    by_exchange = {market: Counter() for market in ('sh', 'sz')}
    details = {'missing_from_master': [], 'unknown_type': [], 'stock_date_uncertain': [],
               'stock_date_conflict': []}
    for symbol in sorted(indexed):
        row = master.get(symbol)
        kind = row.get('type') if row is not None else None
        if row is None:
            category = 'missing_from_master'
        elif kind not in ('1', '2', '3', '4', '5'):
            category = 'unknown_type'
        elif kind != '1':
            category = f'provider_type_{kind}'
        else:
            try:
                ipo = date.fromisoformat(row.get('ipoDate') or '')
                out = date.fromisoformat(row['outDate']) if row.get('outDate') else None
            except (ValueError, TypeError):
                category = 'stock_date_uncertain'
            else:
                # A roster entry on outDate needs independent evidence of the last trading day.
                if ipo > day or (out is not None and out <= day):
                    category = 'stock_date_conflict'
                else:
                    category = 'provider_stock_date_compatible'
        by_exchange[symbol[:2]][category] += 1
        if category in details:
            details[category].append(symbol)
    return {'master_retrieved_at': retrieved.isoformat(), 'master_rows': len(master),
            'matched_rows': len(master.keys() & indexed.keys()),
            'by_exchange': {key: dict(counts) for key, counts in by_exchange.items()}, 'review_codes': details,
            'notice': '证券类型及上市、退市日期来自事后基础资料。未使用当前上市状态或名称认定历史资格；'
                      '匹配结果不构成独立股票池或历史时点证据。'}


def audit_roster_snapshot(snapshot, reference_rows, *, security_master=None, exchange_events=None):
    """Keep full exchange-qualified codes and report discrepancies by field."""
    day = date.fromisoformat(snapshot['date'])
    retrieved = datetime.fromisoformat(snapshot['retrieved_at'])
    if retrieved.tzinfo is not None or retrieved.date() < day:
        raise ValueError('名单下载时间无效')
    indexed = index_rows(snapshot['rows'])

    results = []
    for reference in reference_rows:
        if reference.get('date') != day.isoformat():
            continue
        symbol = reference['code']
        source = reference.get('source')
        if not isinstance(source, str) or not source.strip():
            raise ValueError('对照行缺少独立证据来源')
        observed = indexed.get(symbol)
        actual = {'present': observed is not None,
                  'code_name': observed.get('code_name') if observed is not None else None,
                  'tradeStatus': observed.get('tradeStatus') if observed is not None else None}
        expected = {key: reference[key] for key in actual if key in reference}
        if not expected:
            raise ValueError('对照行缺少待验证字段')
        different = [key for key, value in expected.items() if actual[key] != value]
        results.append({'code': symbol, 'source': source, 'expected': expected,
                        'observed': actual, 'different_fields': different})

    report = {'date': day.isoformat(), 'retrieved_at': retrieved.isoformat(), 'provider_rows': len(indexed),
            'exchange_counts': dict(Counter(code.split('.')[0] for code in indexed)),
            'provider_trade_status_counts': dict(Counter(row.get('tradeStatus') or 'missing'
                                                         for row in indexed.values())),
            'checks': results, 'discrepancies': sum(bool(row['different_fields']) for row in results),
            'notice': '名单包含多种证券。抽查字段用于研究，无法证明完整历史股票池或决策时点可用性。'}
    if security_master is not None:
        report['retrospective_security_types'] = audit_security_types(indexed, day, security_master)
    if exchange_events is not None:
        decision = datetime.combine(day, time(14, 50))
        exclusions = exchange_exclusions_as_of(exchange_events, decision)
        report['exchange_exclusions_at_1450'] = [
            {**row, 'provider_present': row['code'] in indexed,
             'provider_trade_status': indexed.get(row['code'], {}).get('tradeStatus')}
            for row in exclusions]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True, type=Path)
    parser.add_argument('--reference', required=True, type=Path)
    parser.add_argument('--security-master', type=Path, help='可选，独立保存的 BaoStock 证券基础资料原始响应')
    parser.add_argument('--exchange-events', type=Path, help='可选，逐条核验过的交易所或发行人公告 JSON')
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_text(encoding='utf-8'))
    reference = json.loads(args.reference.read_text(encoding='utf-8'))
    master = json.loads(args.security_master.read_text(encoding='utf-8')) if args.security_master else None
    events = json.loads(args.exchange_events.read_text(encoding='utf-8')) if args.exchange_events else None
    print(json.dumps(audit_roster_snapshot(snapshot, reference, security_master=master, exchange_events=events),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
