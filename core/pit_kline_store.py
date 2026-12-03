"""Append-only point-in-time daily prices in a dedicated V5 database.

Raw prices only. `available_at` is when this exact observation was actually
available to this system; retroactive downloads do not establish prior access.
"""
import sqlite3
from contextlib import closing
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path

from core.sqlite_read_snapshot import sqlite_read_snapshot


def append_price(path, *, code, market_time, available_at, source, close):
    if not code or not source or not isinstance(market_time, datetime) or not isinstance(available_at, datetime):
        raise ValueError('代码、来源和时间必须完整')
    if market_time.tzinfo is not None or available_at.tzinfo is not None or market_time.time() < time(15):
        raise ValueError('日线必须为北京时间收盘后的无时区时间')
    price = Decimal(str(close))
    if available_at < market_time or not price.is_finite() or price <= 0:
        raise ValueError('行情价格或可用时间无效')
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'daily_prices_v5'}:
            raise ValueError('只能写入独立的 V5 时点行情库')
        conn.execute('''CREATE TABLE IF NOT EXISTS daily_prices_v5 (
            code TEXT NOT NULL, market_time TEXT NOT NULL, available_at TEXT NOT NULL,
            source TEXT NOT NULL, close_raw TEXT NOT NULL,
            PRIMARY KEY(code,market_time,available_at,source))''')
        conn.execute('INSERT INTO daily_prices_v5 VALUES (?,?,?,?,?)',
                     (str(code), market_time.isoformat(), available_at.isoformat(), str(source), str(price)))


def prices_as_of(path, code, decision_time, *, source):
    if not isinstance(decision_time, datetime) or decision_time.tzinfo is not None:
        raise ValueError('决策时间必须为无时区北京时间')
    if not source:
        raise ValueError('必须指定单一来源，避免混合行情口径')
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        rows = conn.execute('''SELECT market_time,available_at,source,close_raw FROM daily_prices_v5
            WHERE code=? AND market_time<=? AND available_at<=? AND source=?
            ORDER BY market_time,available_at,source''',
            (str(code), decision_time.isoformat(), decision_time.isoformat(), source)).fetchall()
    by_day = {}
    for m, a, s, p in rows:
        market_time, available_at = datetime.fromisoformat(m), datetime.fromisoformat(a)
        candidate = {'market_time': market_time, 'available_at': available_at,
                     'source': s, 'close': Decimal(p)}
        day = market_time.date()
        previous = by_day.get(day)
        if previous is None or (available_at, market_time) > (previous['available_at'], previous['market_time']):
            by_day[day] = candidate
    return [by_day[day] for day in sorted(by_day)]
