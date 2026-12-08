"""Immutable, source-labelled daily bar snapshots in a separate V5 cache."""
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, time
from pathlib import Path
import pandas as pd
import numpy as np


SOURCE_UNITS = {
    'eastmoney': ('lots_100_shares', 'CNY'),
    # BaoStock official daily-bar documentation defines volume as shares and
    # amount as RMB yuan.  Keep this explicit instead of treating all fallback
    # sources as unit-unknown.
    'baostock': ('shares', 'CNY'),
}


def _source_units(source):
    return SOURCE_UNITS.get(str(source), ('source_native_unknown',
                                          'source_native_unknown'))


def _validated_frame_rows(frame, required_date):
    if frame is None or frame.empty or not {'date', 'open', 'high', 'low', 'close', 'volume'} <= set(frame.columns):
        raise ValueError('日线字段不完整')
    frame = frame.copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='raise')
    if frame['date'].duplicated().any() or frame['date'].max().date() != required_date:
        raise ValueError('日线重复或末端不匹配')
    values = frame[['open', 'high', 'low', 'close', 'volume']].apply(pd.to_numeric, errors='coerce')
    if (values.isna().any().any() or not np.isfinite(values.to_numpy()).all() or
            not (values[['open', 'high', 'low', 'close']] > 0).all().all() or
            not (values['volume'] >= 0).all() or
            not (values['high'] >= values[['open', 'low', 'close']].max(axis=1)).all() or
            not (values['low'] <= values[['open', 'high', 'close']].min(axis=1)).all()):
        raise ValueError('日线价格或成交量无效')
    rows = []
    for row in frame.itertuples(index=False):
        amount = getattr(row, 'amount', None)
        amount = None if amount is None or pd.isna(amount) else float(amount)
        preclose = getattr(row, 'preclose', None)
        preclose = None if preclose is None or pd.isna(preclose) else float(preclose)
        if amount is not None and (not np.isfinite(amount) or amount < 0):
            raise ValueError('成交额无效')
        if preclose is not None and (not np.isfinite(preclose) or preclose <= 0):
            raise ValueError('除权参考价无效')
        rows.append((pd.Timestamp(row.date).date().isoformat(), float(row.open),
                     float(row.high), float(row.low), float(row.close),
                     float(row.volume), amount, preclose))
    return rows


def _ensure_schema(conn):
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
        volume REAL NOT NULL, amount REAL, preclose REAL,
        PRIMARY KEY(snapshot_id,date))''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(kline_bars_v5)')}
    if 'preclose' not in columns:
        conn.execute('ALTER TABLE kline_bars_v5 ADD COLUMN preclose REAL')


def append_snapshots(path, frames, *, source, retrieved_at, required_date):
    """Atomically append many same-source symbol snapshots.

    Bulk BaoStock prewarming uses one transaction so a partial full-market
    download can never look like a completed daily cache.
    """
    if (not source or not isinstance(retrieved_at, datetime) or
            retrieved_at.tzinfo is not None or not isinstance(frames, dict) or not frames):
        raise ValueError('缺少来源、北京时间或日线批次')
    if required_date > retrieved_at.date() or (required_date == retrieved_at.date() and retrieved_at.time() < time(15)):
        raise ValueError('不能将当日未完成日线写入历史快照')
    prepared = []
    for code, frame in frames.items():
        code = str(code).zfill(6)
        if not code.isdigit() or len(code) != 6:
            raise ValueError('日线证券代码无效')
        prepared.append((code, uuid.uuid4().hex,
                         _validated_frame_rows(frame, required_date)))
    volume_unit, amount_unit = _source_units(source)
    result = {}
    with closing(sqlite3.connect(str(path), timeout=30)) as conn, conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        _ensure_schema(conn)
        for code, snapshot_id, rows in prepared:
            if conn.execute('''SELECT 1 FROM kline_snapshots_v5
                               WHERE code=? AND required_date=? AND retrieved_at=?''',
                            (code, required_date.isoformat(), retrieved_at.isoformat())).fetchone():
                raise ValueError('日线快照采集时间冲突')
            conn.execute('INSERT INTO kline_snapshots_v5 VALUES (?,?,?,?,?,?,?,?)',
                         (snapshot_id, code, str(source), retrieved_at.isoformat(),
                          required_date.isoformat(), 'none', volume_unit, amount_unit))
            conn.executemany('''INSERT INTO kline_bars_v5
                (snapshot_id,date,open,high,low,close,volume,amount,preclose)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                             [(snapshot_id, *row) for row in rows])
            result[code] = snapshot_id
    return result


def append_snapshot(path, code, frame, *, source, retrieved_at, required_date):
    return append_snapshots(path, {str(code): frame}, source=source,
                            retrieved_at=retrieved_at,
                            required_date=required_date)[str(code).zfill(6)]


def read_snapshots(path, *, as_of, required_date, start_date, source):
    """Read the latest non-conflicting snapshot for every code in one query."""
    path = Path(path)
    if not path.is_file():
        return {}
    if not isinstance(as_of, datetime) or as_of.tzinfo is not None or not source:
        raise ValueError('批量日线读取参数无效')
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as probe:
        bar_columns = {row[1] for row in probe.execute('PRAGMA table_info(kline_bars_v5)')}
    preclose_select = 'b.preclose' if 'preclose' in bar_columns else 'NULL AS preclose'
    query = f'''WITH ranked AS (
        SELECT *, ROW_NUMBER() OVER (
            PARTITION BY code ORDER BY retrieved_at DESC,snapshot_id DESC) AS rn,
            COUNT(*) OVER (PARTITION BY code,retrieved_at) AS same_time
        FROM kline_snapshots_v5
        WHERE required_date=? AND retrieved_at<=? AND adjustment='none' AND source=?
    )
    SELECT r.code,r.snapshot_id,r.source,r.retrieved_at,r.adjustment,
           r.volume_unit,r.amount_unit,r.same_time,
           b.date,b.open,b.high,b.low,b.close,b.volume,b.amount,{preclose_select}
    FROM ranked r JOIN kline_bars_v5 b ON b.snapshot_id=r.snapshot_id
    WHERE r.rn=1 AND b.date>=? AND b.date<=?
    ORDER BY r.code,b.date'''
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        conflict = conn.execute('''SELECT code,retrieved_at,COUNT(*)
            FROM kline_snapshots_v5
            WHERE required_date=? AND retrieved_at<=? AND adjustment='none' AND source=?
            GROUP BY code,retrieved_at HAVING COUNT(*)>1 LIMIT 1''',
            (required_date.isoformat(), as_of.isoformat(), str(source))).fetchone()
        if conflict:
            raise ValueError('日线快照采集时间冲突')
        rows = conn.execute(query, (required_date.isoformat(), as_of.isoformat(),
                                    str(source), str(start_date),
                                    required_date.isoformat())).fetchall()
    frames = {}
    columns = ['code', 'snapshot_id', 'source', 'retrieved_at', 'adjustment',
               'volume_unit', 'amount_unit', 'same_time', 'date', 'open',
               'high', 'low', 'close', 'volume', 'amount', 'preclose']
    if not rows:
        return frames
    data = pd.DataFrame(rows, columns=columns)
    if (data['same_time'] > 1).any():
        raise ValueError('日线快照采集时间冲突')
    for code, group in data.groupby('code', sort=False):
        meta = group.iloc[0]
        frame = group[['date', 'open', 'high', 'low', 'close',
                       'volume', 'amount', 'preclose']].copy()
        frame['date'] = pd.to_datetime(frame['date'])
        frame.attrs['v5_provenance'] = {
            'source': meta['source'], 'retrieved_at': meta['retrieved_at'],
            'adjustment': meta['adjustment'],
            'required_date': required_date.isoformat(),
            'snapshot_id': meta['snapshot_id'],
            'volume_unit': meta['volume_unit'], 'amount_unit': meta['amount_unit'],
            'return_reference': ('provider_preclose' if frame['preclose'].notna().all()
                                 else 'unverified_previous_row_close')}
        frames[str(code)] = frame
    return frames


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
        columns = {row[1] for row in conn.execute('PRAGMA table_info(kline_bars_v5)')}
        preclose = 'preclose' if 'preclose' in columns else 'NULL'
        df = pd.read_sql_query(f'''SELECT date,open,high,low,close,volume,amount,{preclose}
            AS preclose FROM kline_bars_v5
            WHERE snapshot_id=? AND date>=? AND date<=? ORDER BY date''', conn,
            params=(snapshot_id, str(start_date), required_date.isoformat()))
    if df.empty:
        return None
    df['date'] = pd.to_datetime(df['date'])
    df.attrs['v5_provenance'] = {'source': source, 'retrieved_at': retrieved_at,
                                 'adjustment': adjustment, 'required_date': required_date.isoformat(),
                                 'snapshot_id': snapshot_id, 'volume_unit': volume_unit,
                                 'amount_unit': amount_unit,
                                 'return_reference': ('provider_preclose' if df['preclose'].notna().all()
                                                      else 'unverified_previous_row_close')}
    return df
