"""Download genuine recent Sina 1-minute-labelled bars for retrospective research.

The provider timestamp convention and units are unverified. Availability is
recorded as download completion, never backdated to the bar's market time.
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def fetch_minutes(code, *, get=None):
    import pandas as pd
    import requests
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError('证券代码必须是六位数字')
    if not code.startswith(('0', '3', '6')):
        raise ValueError('仅支持沪深股票')
    symbol = ('sh' if code.startswith('6') else 'sz') + code
    get = get or requests.get
    response = get('https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData',
                   params={'symbol': symbol, 'scale': '1', 'ma': 'no', 'datalen': '1970'}, timeout=10)
    response.raise_for_status()
    payload = response.text.split('=(', 1)
    if len(payload) != 2 or ');' not in payload[1]:
        raise ValueError('分钟接口响应格式无效')
    rows = json.loads(payload[1].split(');', 1)[0])
    if not isinstance(rows, list) or not rows:
        raise ValueError('分钟接口没有返回数据')
    frame = pd.DataFrame(rows).rename(columns={'day': 'market_time'})
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('code')
    parser.add_argument('--db', default=os.path.join(ROOT, 'data', 'cache', 'minute_history_v5.db'))
    args = parser.parse_args()
    from core.trading_calendar import beijing_now
    from core.pit_minute_store_v5 import append_minutes
    frame = fetch_minutes(args.code)
    retrieved = beijing_now()
    snapshot = append_minutes(args.db, args.code, frame, source='sina_minute', retrieved_at=retrieved)
    print(f'已保存 {len(frame)} 条原始分钟记录，快照 {snapshot}，获取完成 {retrieved.isoformat()}')


if __name__ == '__main__':
    main()
