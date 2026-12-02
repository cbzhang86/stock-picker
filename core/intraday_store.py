"""Read recorded V5 observations as they were available at a decision time."""
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd


def read_quote_history(path, code, start_date, as_of):
    """Read one symbol without creating a database or admitting late arrivals.

    Times are naive Asia/Shanghai timestamps, matching the snapshot collector.
    A missing or invalid database raises instead of manufacturing history.
    """
    at = pd.Timestamp(as_of)
    start = pd.Timestamp(start_date)
    if pd.isna(at) or pd.isna(start) or at.tzinfo is not None or start.tzinfo is not None or start.date() > at.date():
        raise ValueError('需要有效的北京时间和历史起点')
    code = str(code)
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError('证券代码必须为六位数字')
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
        row_received = ('COALESCE(q.quote_received_at,q.received_at)'
                        if 'quote_received_at' in columns else 'q.received_at')
        return pd.read_sql_query(f'''SELECT q.code, q.source_time, {row_received} AS received_at,
            q.price, q.volume, q.amount, q.bid1_price, q.bid1_qty_raw,
            q.ask1_price, q.ask1_qty_raw, s.source, s.volume_unit,
            s.amount_unit, s.depth_unit
            FROM intraday_quotes_v5 q JOIN intraday_snapshots_v5 s
              ON q.received_at = s.received_at
            WHERE q.code = ? AND q.source_time >= ? AND q.source_time <= ?
              AND q.received_at <= ? AND {row_received} <= ?
            ORDER BY q.source_time, {row_received}''', conn,
            params=(code, start.strftime('%Y%m%d') + '000000',
                    at.strftime('%Y%m%d%H%M%S'), at.isoformat(), at.isoformat()))
