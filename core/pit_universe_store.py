"""Append-only observed listing, risk, suspension and delisting state."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pandas as pd

from core.exchange_status_v5 import exchange_exclusions_as_of
from core.pit_universe import universe_as_of
from core.sqlite_read_snapshot import sqlite_read_snapshot


_ALLOWED_TABLES = {'universe_events_v5', 'universe_observations_v5'}


def _validate_status(*, code, effective_at, available_at, listed, st, source,
                     suspended, delisting):
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
            not isinstance(source, str) or not source.strip() or
            not isinstance(effective_at, datetime) or effective_at.tzinfo is not None or
            not isinstance(available_at, datetime) or available_at.tzinfo is not None or
            any(value is not None and type(value) is not bool
                for value in (listed, st, suspended, delisting))):
        raise ValueError('证券状态代码、来源、时间或标记无效')


def _ensure_schema(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables - _ALLOWED_TABLES:
        raise ValueError('只能写入独立的历史状态数据库')
    conn.execute('''CREATE TABLE IF NOT EXISTS universe_events_v5 (
        code TEXT NOT NULL, effective_at TEXT NOT NULL, available_at TEXT NOT NULL,
        listed INTEGER, st INTEGER, source TEXT NOT NULL,
        suspended INTEGER, delisting INTEGER,
        raw_name TEXT, snapshot_id TEXT,
        PRIMARY KEY(code,effective_at,available_at))''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(universe_events_v5)')}
    additions = {
        'suspended': 'INTEGER', 'delisting': 'INTEGER',
        'raw_name': 'TEXT', 'snapshot_id': 'TEXT',
    }
    for field, kind in additions.items():
        if field not in columns:
            conn.execute(f'ALTER TABLE universe_events_v5 ADD COLUMN {field} {kind}')
    conn.execute('''CREATE TABLE IF NOT EXISTS universe_observations_v5 (
        id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, source TEXT NOT NULL,
        count INTEGER NOT NULL, UNIQUE(observed_at,source))''')


def append_status(path, *, code, effective_at, available_at, listed, st, source,
                  suspended=None, delisting=None):
    _validate_status(code=code, effective_at=effective_at, available_at=available_at,
                     listed=listed, st=st, source=source, suspended=suspended,
                     delisting=delisting)
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_schema(conn)
        conn.execute('''INSERT INTO universe_events_v5
            (code,effective_at,available_at,listed,st,source,suspended,delisting,raw_name,snapshot_id)
            VALUES (?,?,?,?,?,?,?,?,NULL,NULL)''',
                     (code, effective_at.isoformat(), available_at.isoformat(), listed, st,
                      source, suspended, delisting))


def append_observed_statuses(path, rows, *, observed_at, source):
    """Persist one complete provider observation without inventing event dates.

    ``effective_at`` and ``available_at`` both equal the observation time.  The
    store therefore supports forward decisions only; it does not assert when a
    name or risk-warning state first became effective.
    """
    if (not isinstance(observed_at, datetime) or observed_at.tzinfo is not None or
            not isinstance(source, str) or not source.strip()):
        raise ValueError('状态快照来源或采集时间无效')
    records = list(rows)
    if not records:
        raise ValueError('状态快照为空')
    codes = []
    normalized = []
    for row in records:
        if not isinstance(row, dict):
            raise ValueError('状态快照记录无效')
        code = row.get('code')
        name = row.get('name')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('状态快照缺少原始名称')
        values = {field: row.get(field) for field in ('listed', 'st', 'suspended', 'delisting')}
        _validate_status(code=code, effective_at=observed_at, available_at=observed_at,
                         source=source, **values)
        codes.append(code)
        normalized.append((code, observed_at.isoformat(), observed_at.isoformat(),
                           values['listed'], values['st'], source, values['suspended'],
                           values['delisting'], name.strip()))
    if len(codes) != len(set(codes)):
        raise ValueError('状态快照证券重复')
    snapshot_id = uuid4().hex
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_schema(conn)
        conn.execute('INSERT INTO universe_observations_v5 VALUES (?,?,?,?)',
                     (snapshot_id, observed_at.isoformat(), source, len(normalized)))
        conn.executemany('''INSERT INTO universe_events_v5
            (code,effective_at,available_at,listed,st,source,suspended,delisting,raw_name,snapshot_id)
            VALUES (?,?,?,?,?,?,?,?,?,?)''',
                         [record + (snapshot_id,) for record in normalized])
    return snapshot_id


def known_status_as_of(path, decision_time):
    if not isinstance(decision_time, datetime) or decision_time.tzinfo is not None:
        raise ValueError('需要无时区北京时间')
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        conn.execute('BEGIN')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(universe_events_v5)')}
        optional = ', '.join(field if field in columns else f'NULL AS {field}'
                             for field in ('suspended', 'delisting', 'raw_name', 'snapshot_id'))
        return pd.read_sql_query(f'''SELECT code,effective_at,available_at,listed,st,source,{optional}
            FROM universe_events_v5 WHERE effective_at<=? AND available_at<=?
            ORDER BY code,effective_at,available_at''', conn,
            params=(decision_time.isoformat(), decision_time.isoformat()))


def eligible_universe_as_of(path, decision_time, *, require_execution_status=False, exchange_events=()):
    """Apply documented exchange exclusions independently of provider state."""
    candidates = universe_as_of(known_status_as_of(path, decision_time), decision_time,
                                require_execution_status=require_execution_status)
    excluded = {row['code'].split('.')[1] for row in exchange_exclusions_as_of(exchange_events, decision_time)}
    return candidates.loc[~candidates['code'].isin(excluded)].copy()
