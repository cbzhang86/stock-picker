"""Append-only observed listing, risk, suspension and delisting state."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd

from core.exchange_status_v5 import exchange_exclusions_as_of
from core.pit_universe import universe_as_of
from core.sqlite_read_snapshot import sqlite_read_snapshot


def append_status(path, *, code, effective_at, available_at, listed, st, source,
                  suspended=None, delisting=None):
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
            not isinstance(source, str) or not source.strip() or
            not isinstance(effective_at, datetime) or effective_at.tzinfo is not None or
            not isinstance(available_at, datetime) or available_at.tzinfo is not None or
            any(value is not None and type(value) is not bool for value in (listed, st, suspended, delisting))):
        raise ValueError('证券状态代码、来源、时间或标记无效')
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'universe_events_v5'}:
            raise ValueError('只能写入独立的历史状态数据库')
        conn.execute('''CREATE TABLE IF NOT EXISTS universe_events_v5 (
            code TEXT NOT NULL, effective_at TEXT NOT NULL, available_at TEXT NOT NULL,
            listed INTEGER, st INTEGER, source TEXT NOT NULL,
            suspended INTEGER, delisting INTEGER,
            PRIMARY KEY(code,effective_at,available_at))''')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(universe_events_v5)')}
        for field in ('suspended', 'delisting'):
            if field not in columns:
                conn.execute(f'ALTER TABLE universe_events_v5 ADD COLUMN {field} INTEGER')
        conn.execute('''INSERT INTO universe_events_v5
            (code,effective_at,available_at,listed,st,source,suspended,delisting) VALUES (?,?,?,?,?,?,?,?)''',
                     (code, effective_at.isoformat(), available_at.isoformat(), listed, st, source, suspended, delisting))


def known_status_as_of(path, decision_time):
    if not isinstance(decision_time, datetime) or decision_time.tzinfo is not None:
        raise ValueError('需要无时区北京时间')
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        conn.execute('BEGIN')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(universe_events_v5)')}
        flags = ', '.join(field if field in columns else f'NULL AS {field}' for field in ('suspended', 'delisting'))
        return pd.read_sql_query(f'''SELECT code,effective_at,available_at,listed,st,source,{flags}
            FROM universe_events_v5 WHERE effective_at<=? AND available_at<=?
            ORDER BY code,effective_at,available_at''', conn,
            params=(decision_time.isoformat(), decision_time.isoformat()))


def eligible_universe_as_of(path, decision_time, *, require_execution_status=False, exchange_events=()):
    """Apply documented exchange exclusions independently of provider state."""
    candidates = universe_as_of(known_status_as_of(path, decision_time), decision_time,
                                require_execution_status=require_execution_status)
    excluded = {row['code'].split('.')[1] for row in exchange_exclusions_as_of(exchange_events, decision_time)}
    return candidates.loc[~candidates['code'].isin(excluded)].copy()
