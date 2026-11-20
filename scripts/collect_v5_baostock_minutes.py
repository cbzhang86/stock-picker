"""Download BaoStock's unadjusted-labelled five-minute bars into a research database."""
import argparse
import socket
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.pit_minute_store_v5 import append_minutes
from core.trading_calendar import beijing_now
from core.baostock_rows import read_complete_rows

FIELDS = ('date', 'time', 'code', 'open', 'high', 'low', 'close', 'volume', 'amount', 'adjustflag')


def provider_symbol(code):
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or
            not code.isdigit() or not code.startswith(('0', '3', '6'))):
        raise ValueError('请输入六位沪深股票代码')
    return ('sh.' if code.startswith('6') else 'sz.') + code


def five_minute_frame(code, rows, *, start, end):
    """Preserve the provider's clock label; it is not a receipt timestamp."""
    import pandas as pd
    symbol = provider_symbol(code)
    if not rows:
        raise ValueError('该区间没有返回五分钟记录')
    parsed = []
    for row in rows:
        label = row.get('time')
        if (row.get('code') != symbol or row.get('adjustflag') != '3' or
                not isinstance(label, str) or len(label) != 17 or not label.isascii() or not label.isdigit()):
            raise ValueError('五分钟记录的证券、时间标签或复权标识与请求不一致')
        timestamp = datetime.strptime(label, '%Y%m%d%H%M%S%f')
        if (timestamp.date().isoformat() != row.get('date') or not start <= timestamp.date() <= end or
                timestamp.minute % 5 or timestamp.second or timestamp.microsecond):
            raise ValueError('五分钟记录的日期或时间间隔无效')
        parsed.append({'market_time': timestamp, **{name: row[name] for name in FIELDS[3:9]}})
    return pd.DataFrame(parsed)


def collect(db_path, code, start, end):
    import baostock as bs

    if start > end:
        raise ValueError('起始日期不得晚于结束日期')
    symbol = provider_symbol(code)
    login = bs.login()
    if login.error_code != '0':
        raise RuntimeError(f'BaoStock 登录失败：{login.error_msg}')
    try:
        rs = bs.query_history_k_data_plus(symbol, ','.join(FIELDS), start_date=start.isoformat(),
                                         end_date=end.isoformat(), frequency='5', adjustflag='3')
        data = read_complete_rows(rs)
        rows = [dict(zip(rs.fields, row, strict=True)) for row in data]
        retrieved = beijing_now()
    finally:
        bs.logout()
    frame = five_minute_frame(code, rows, start=start, end=end)
    snapshot = append_minutes(db_path, code, frame, source='baostock_5m', retrieved_at=retrieved,
                              frequency='5m_requested', adjustment_recorded='provider_declared_raw')
    return snapshot, len(frame), retrieved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('code')
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--db', required=True, help='独立研究 SQLite 路径')
    args = parser.parse_args()
    socket.setdefaulttimeout(20)
    snapshot, count, retrieved = collect(args.db, args.code, args.start, args.end)
    print(f'已保存 {count} 条五分钟记录，快照 {snapshot}，获取完成 {retrieved.isoformat()}')


if __name__ == '__main__':
    main()
