"""Immutable, retrospectively downloaded minute observations for research."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from core.sqlite_read_snapshot import sqlite_read_snapshot


def append_minutes(path, code, frame, *, source, retrieved_at, frequency='1m_requested',
                   adjustment_recorded='source_unverified'):
    required = {'market_time', 'open', 'high', 'low', 'close', 'volume', 'amount'}
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
            not isinstance(source, str) or not source.strip() or not isinstance(retrieved_at, datetime) or
            retrieved_at.tzinfo is not None or frequency not in ('1m_requested', '5m_requested') or
            adjustment_recorded not in ('source_unverified', 'provider_declared_raw') or
            frame is None or frame.empty or not required <= set(frame.columns)):
        raise ValueError('分钟数据来源、代码、采集时间或字段无效')
    values = frame.copy()
    values['market_time'] = pd.to_datetime(values['market_time'], errors='coerce')
    if (values['market_time'].isna().any() or values['market_time'].duplicated().any() or
            (values['market_time'] > pd.Timestamp(retrieved_at)).any()):
        raise ValueError('分钟记录时间重复、无效或晚于下载时间')
    fields = ['open', 'high', 'low', 'close', 'volume', 'amount']
    for field in fields:
        values[field] = pd.to_numeric(values[field], errors='coerce')
    numeric = values[fields]
    if (numeric.isna().any().any() or not np.isfinite(numeric.to_numpy()).all() or
            not (values[['open', 'high', 'low', 'close']] > 0).all().all() or
            not (values[['volume', 'amount']] >= 0).all().all() or
            not (values['high'] >= values[['open', 'low', 'close']].max(axis=1)).all() or
            not (values['low'] <= values[['open', 'high', 'close']].min(axis=1)).all()):
        raise ValueError('分钟行情含无效价格或成交数据')
    snapshot = uuid4().hex
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'minute_snapshots_v5', 'minute_bars_v5'}:
            raise ValueError('只能写入独立分钟研究数据库')
        conn.execute('''CREATE TABLE IF NOT EXISTS minute_snapshots_v5 (
            id TEXT PRIMARY KEY, code TEXT NOT NULL, source TEXT NOT NULL,
            retrieved_at TEXT NOT NULL, frequency TEXT NOT NULL, adjustment TEXT NOT NULL,
            time_semantics TEXT NOT NULL, volume_unit TEXT NOT NULL, amount_unit TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS minute_bars_v5 (
            id TEXT NOT NULL, market_time TEXT NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
            low REAL NOT NULL, close REAL NOT NULL, volume REAL NOT NULL, amount REAL NOT NULL,
            PRIMARY KEY(id,market_time))''')
        if conn.execute('SELECT 1 FROM minute_snapshots_v5 WHERE code=? AND source=? AND retrieved_at=?',
                        (code, source, retrieved_at.isoformat())).fetchone():
            raise ValueError('同一证券和来源的采集时间重复，无法确定版本')
        conn.execute('INSERT INTO minute_snapshots_v5 VALUES (?,?,?,?,?,?,?,?,?)',
                     (snapshot, code, source, retrieved_at.isoformat(), frequency, adjustment_recorded,
                      'provider_label_unverified', 'source_native_unverified', 'source_native_unverified'))
        rows = [(snapshot, pd.Timestamp(row.market_time).isoformat(),
                 *[float(getattr(row, field)) for field in fields]) for row in values.itertuples(index=False)]
        conn.executemany('INSERT INTO minute_bars_v5 VALUES (?,?,?,?,?,?,?,?)', rows)
    return snapshot


def minutes_as_of(path, code, *, as_of, source):
    """Read one complete snapshot available at as_of; never splice revisions."""
    if (not isinstance(as_of, datetime) or as_of.tzinfo is not None or
            not isinstance(source, str) or not source.strip()):
        raise ValueError('需要无时区北京时间和单一来源')
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        conn.execute('BEGIN')
        candidates = conn.execute('''SELECT id,retrieved_at FROM minute_snapshots_v5
            WHERE code=? AND source=? AND retrieved_at<=?
            ORDER BY retrieved_at DESC,id DESC LIMIT 2''', (code, source, as_of.isoformat())).fetchall()
        if len(candidates) > 1 and candidates[0][1] == candidates[1][1]:
            raise ValueError('同一证券来源存在相同采集时间的冲突快照')
        selected = candidates[0][0] if candidates else None
        if selected is None:
            # 2026-12-08 审查（MED 无意义查询）：as_of 之前没有任何快照时，原代码
            # 仍会拿 None 去 WHERE s.id=? 查一次（恒 0 行）。列名对了但语义是
            # 「查了一个不存在的 id」。直接返回同构空帧，省一次 IO。
            return pd.DataFrame(columns=[
                'market_time', 'open', 'high', 'low', 'close', 'volume', 'amount',
                'snapshot_id', 'source', 'retrieved_at', 'frequency',
                'adjustment_recorded', 'time_semantics', 'volume_unit', 'amount_unit',
                'adjustment'])
        result = pd.read_sql_query('''SELECT b.market_time,b.open,b.high,b.low,b.close,b.volume,b.amount,
            s.id AS snapshot_id,s.source,s.retrieved_at,s.frequency,s.adjustment AS adjustment_recorded,s.time_semantics,s.volume_unit,s.amount_unit
            FROM minute_snapshots_v5 s JOIN minute_bars_v5 b ON b.id=s.id
            WHERE s.id=? AND b.market_time<=?
            ORDER BY b.market_time''', conn,
            params=(selected, as_of.isoformat()))
        # Old rows recorded "none" without source evidence. Preserve the raw
        # field for audit, but never present that assertion as verified.
        result['adjustment'] = 'source_unverified'
        return result
