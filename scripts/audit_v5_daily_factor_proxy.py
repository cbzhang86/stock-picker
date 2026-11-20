"""Audit legacy daily factor calculations as a retrospective diagnostic."""
import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.trading_calendar import beijing_now, cached_trading_days_readonly


def daily_proxy_panel(bars, sessions):
    """Compute per-symbol close-based diagnostics over adjacent exchange sessions."""
    days = pd.DatetimeIndex(sessions)
    if days.empty or days.has_duplicates or not days.is_monotonic_increasing:
        raise ValueError('需要完整、有序的独立交易日历')
    frame = bars.copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='raise')
    frame['session'] = frame['date'].map(dict(zip(days, range(len(days)))))
    if frame.duplicated(['code', 'date']).any():
        raise ValueError('发现重复的证券日线')
    fields = ['open', 'close', 'volume']
    frame[fields] = frame[fields].apply(pd.to_numeric, errors='coerce')
    valid = np.isfinite(frame[fields]).all(axis=1) & frame[fields].gt(0).all(axis=1) & frame['session'].notna()
    frame = frame.loc[valid].sort_values(['code', 'date']).reset_index(drop=True)
    by_code = frame.groupby('code', sort=False)
    frame['overnight_ret_d'] = np.log(frame['open'] / by_code['close'].shift(1)).where(by_code['session'].diff().eq(1))
    frame['intraday_ret_d'] = np.log(frame['close'] / frame['open'])
    for field in ('overnight', 'intraday'):
        rolling = by_code[f'{field}_ret_d'].transform(lambda values: values.rolling(20, min_periods=20).sum())
        frame[f'{field}_20'] = (np.expm1(rolling) * 100).where(by_code['session'].diff(19).eq(19))
    frame['total_20'] = ((frame['close'] / by_code['close'].shift(20) - 1) * 100).where(
        by_code['session'].diff(20).eq(20))
    adjacent = by_code['session'].shift(-1).eq(frame['session'] + 1)
    frame['fwd_date'] = by_code['date'].shift(-1).where(adjacent)
    frame['fwd_open_t1'] = by_code['open'].shift(-1).where(adjacent)
    frame['fwd_close_t1'] = by_code['close'].shift(-1).where(adjacent)
    frame['fwd_return'] = (frame['fwd_close_t1'] / frame['fwd_open_t1'] - 1) * 100
    return frame


def build_decomp_panel(db_path, start_date: str, end_date: str) -> pd.DataFrame:
    start, end = pd.Timestamp(start_date), pd.Timestamp(end_date)
    lookback, lookforward = (start - pd.Timedelta(days=90)).date(), (end + pd.Timedelta(days=15)).date()
    sessions = cached_trading_days_readonly(lookback, lookforward)
    if sessions is None or len(sessions) == 0:
        raise ValueError('只读日历未覆盖研究区间')
    source = Path(db_path).resolve()
    journal = source.with_name(source.name + '-wal')

    def signature(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    # Even mode=ro can create WAL sidecars. Open SQLite only in the temporary directory.
    before = (signature(source), signature(journal))
    with tempfile.TemporaryDirectory(prefix='v5-daily-proxy-') as directory:
        copy = Path(directory) / source.name
        shutil.copyfile(source, copy)
        if before[1] is not None:
            shutil.copyfile(journal, copy.with_name(journal.name))
        if before != (signature(source), signature(journal)):
            raise ValueError('源缓存或 WAL 在复制期间变化，请使用稳定的备份重试')
        with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as conn:
            bars = pd.read_sql_query('''SELECT code,date,open,close,volume FROM kline_cache
                                        WHERE date>=? AND date<=?''', conn,
                                     params=(lookback.isoformat(), lookforward.isoformat()))
    panel = daily_proxy_panel(bars, sessions)
    return panel.loc[panel['date'].between(start, end)].dropna(
        subset=['overnight_20', 'intraday_20', 'total_20', 'fwd_return']).reset_index(drop=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    args = parser.parse_args()
    start, end = pd.Timestamp(args.start), pd.Timestamp(args.end)
    if start > end or any(at != at.normalize() or at.tzinfo is not None for at in (start, end)):
        parser.error('需要递增的无时区起止日期')
    panel = build_decomp_panel(args.db, args.start, args.end)
    columns = ['overnight_20', 'intraday_20', 'total_20', 'fwd_return']
    rows = [daily[columns].corr(method='spearman')['fwd_return'].drop(labels='fwd_return')
            for _, daily in panel.groupby('date') if len(daily) >= 30]
    results = pd.DataFrame(rows, columns=columns[:-1])
    stats = {name: {'mean_daily_spearman': float(values.mean()) if values.count() else None,
                    'days': int(values.count())} for name, values in results.items()}
    report = {'status': 'retrospective_daily_proxy', 'generated_at': beijing_now().isoformat(),
              'start': start.date().isoformat(), 'end': end.date().isoformat(),
              'rows': len(panel), 'symbols': int(panel['code'].nunique()), 'sessions': int(panel['date'].nunique()),
              'daily_spearman': stats,
              'notice': '用事后日线收盘特征与下一交易日开盘至收盘价格差做诊断。未核验时点、复权或完整股票池，不用于 V5 权重或验收。'}
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
