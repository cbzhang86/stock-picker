"""Immutable, source-labelled daily bar snapshots in a separate V5 cache."""
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, time
from pathlib import Path
import pandas as pd
import numpy as np


def append_snapshot(path, code, frame, *, source, retrieved_at, required_date):
    if not source or not isinstance(retrieved_at, datetime) or retrieved_at.tzinfo is not None:
        raise ValueError('缺少来源或北京时间')
    if frame is None or frame.empty or not {'date', 'open', 'high', 'low', 'close', 'volume'} <= set(frame.columns):
        raise ValueError('日线字段不完整')
    frame = frame.copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='raise')
    if frame['date'].duplicated().any() or frame['date'].max().date() != required_date:
        raise ValueError('日线重复或末端不匹配')
    if required_date > retrieved_at.date() or (required_date == retrieved_at.date() and retrieved_at.time() < time(15)):
        raise ValueError('不能将当日未完成日线写入历史快照')
    values = frame[['open', 'high', 'low', 'close', 'volume']].apply(pd.to_numeric, errors='coerce')
    if (values.isna().any().any() or not np.isfinite(values.to_numpy()).all() or
            not (values[['open', 'high', 'low', 'close']] > 0).all().all() or
            not (values['volume'] >= 0).all() or
            not (values['high'] >= values[['open', 'low', 'close']].max(axis=1)).all() or
            not (values['low'] <= values[['open', 'high', 'close']].min(axis=1)).all()):
        raise ValueError('日线价格或成交量无效')
    snapshot_id = uuid.uuid4().hex
    rows = []
    for row in frame.itertuples(index=False):
        amount = getattr(row, 'amount', None)
        amount = None if amount is None or pd.isna(amount) else float(amount)
        if amount is not None and (not np.isfinite(amount) or amount < 0):
            raise ValueError('成交额无效')
        rows.append((snapshot_id, pd.Timestamp(row.date).date().isoformat(), float(row.open),
                     float(row.high), float(row.low), float(row.close), float(row.volume), amount))
    with closing(sqlite3.connect(str(path), timeout=10)) as conn, conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'kline_snapshots_v5', 'kline_bars_v5'}:
            raise ValueError('只能使用独立 V5 日线缓存')
        conn.execute('''CREATE TABLE IF NOT EXISTS kline_snapshots_v5 (
            snapshot_id TEXT PRIMARY KEY, code TEXT NOT NULL, source TEXT NOT NULL,
            retrieved_at TEXT NOT NULL, required_date TEXT NOT NULL, adjustment TEXT NOT NULL,
            volume_unit TEXT NOT NULL, amount_unit TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS kline_bars_v5 (
            snapshot_id TEXT NOT NULL REFERENCES kline_snapshots_v5(snapshot_id), date TEXT NOT NULL,
            open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
            volume REAL NOT NULL, amount REAL, PRIMARY KEY(snapshot_id,date))''')
        if conn.execute('''SELECT 1 FROM kline_snapshots_v5
                           WHERE code=? AND required_date=? AND retrieved_at=?''',
                        (str(code), required_date.isoformat(), retrieved_at.isoformat())).fetchone():
            raise ValueError('日线快照采集时间冲突')
        volume_unit = 'lots_100_shares' if source == 'eastmoney' else 'source_native_unknown'
        amount_unit = 'CNY' if source == 'eastmoney' else 'source_native_unknown'
        conn.execute('INSERT INTO kline_snapshots_v5 VALUES (?,?,?,?,?,?,?,?)',
                     (snapshot_id, str(code), str(source), retrieved_at.isoformat(), required_date.isoformat(), 'none', volume_unit, amount_unit))
        conn.executemany('INSERT INTO kline_bars_v5 VALUES (?,?,?,?,?,?,?,?)', rows)
    return snapshot_id


def read_snapshot(path, code, *, as_of, required_date, start_date, source=None):
    path = Path(path)
    if not path.is_file():
        return None
    if not isinstance(as_of, datetime) or as_of.tzinfo is not None:
        raise ValueError('as_of 必须是无时区北京时间')
    # This renewable cache is read once per symbol during full-market prewarm;
    # copying the whole database for every lookup would violate the production
    # latency budget. Frozen evidence and audit databases use
    # ``sqlite_read_snapshot`` instead.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        rows = conn.execute('''SELECT snapshot_id,source,retrieved_at,adjustment,volume_unit,amount_unit FROM kline_snapshots_v5
            WHERE code=? AND required_date=? AND retrieved_at<=? AND adjustment='none' AND (? IS NULL OR source=?)
            ORDER BY retrieved_at DESC,snapshot_id DESC LIMIT 2''',
            (str(code), required_date.isoformat(), as_of.isoformat(), source, source)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0][2] == rows[1][2]:
            raise ValueError('日线快照采集时间冲突')
        snapshot_id, source, retrieved_at, adjustment, volume_unit, amount_unit = rows[0]
        df = pd.read_sql_query('''SELECT date,open,high,low,close,volume,amount FROM kline_bars_v5
            WHERE snapshot_id=? AND date>=? AND date<=? ORDER BY date''', conn,
            params=(snapshot_id, str(start_date), required_date.isoformat()))
    if df.empty:
        return None
    df['date'] = pd.to_datetime(df['date'])
    df.attrs['v5_provenance'] = {'source': source, 'retrieved_at': retrieved_at,
                                 'adjustment': adjustment, 'required_date': required_date.isoformat(),
                                 'snapshot_id': snapshot_id, 'volume_unit': volume_unit, 'amount_unit': amount_unit}
    return df
