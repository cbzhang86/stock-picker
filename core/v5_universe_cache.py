"""Short-lived observed current-universe snapshots; not a historical universe."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from core.sqlite_read_snapshot import sqlite_read_snapshot


def append_universe(path, codes, *, observed_at, source):
    if (not isinstance(observed_at, datetime) or observed_at.tzinfo is not None or
            not isinstance(source, str) or not source.strip() or not codes or
            len(codes) != len(set(codes)) or any(not isinstance(c, str) or len(c) != 6 or
            not c.isascii() or not c.isdigit() for c in codes)):
        raise ValueError('股票池、来源或采集时间无效')
    snapshot = uuid4().hex
    with closing(sqlite3.connect(str(path))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        tables = {x[0] for x in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'universe_snapshot_v5', 'universe_codes_v5'}:
            raise ValueError('只能使用独立的股票池快照库')
        conn.execute('''CREATE TABLE IF NOT EXISTS universe_snapshot_v5
                     (id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, source TEXT NOT NULL, count INTEGER NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS universe_codes_v5
                     (id TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(id,code))''')
        if conn.execute('SELECT 1 FROM universe_snapshot_v5 WHERE observed_at=?',
                        (observed_at.isoformat(),)).fetchone():
            raise ValueError('股票池采集时间重复，无法确定快照版本')
        conn.execute('INSERT INTO universe_snapshot_v5 VALUES (?,?,?,?)',
                     (snapshot, observed_at.isoformat(), source, len(codes)))
        conn.executemany('INSERT INTO universe_codes_v5 VALUES (?,?)', [(snapshot, code) for code in codes])
    return snapshot


def read_universe(path, *, as_of, max_age_seconds=1800):
    if not isinstance(as_of, datetime) or as_of.tzinfo is not None or max_age_seconds <= 0:
        raise ValueError('股票池时点或时效无效')
    path = Path(path)
    if not path.is_file():
        return None
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        rows = conn.execute('''SELECT id,observed_at,source,count FROM universe_snapshot_v5
            WHERE observed_at<=? ORDER BY observed_at DESC,id DESC LIMIT 2''', (as_of.isoformat(),)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0][1] == rows[1][1]:
            raise ValueError('股票池存在采集时间冲突，无法确定快照版本')
        snapshot, raw_time, source, expected = rows[0]
        observed = datetime.fromisoformat(raw_time)
        age = (as_of - observed).total_seconds()
        if observed.date() != as_of.date() or not 0 <= age <= max_age_seconds or not source:
            return None
        codes = [r[0] for r in conn.execute('SELECT code FROM universe_codes_v5 WHERE id=? ORDER BY code', (snapshot,))]
        if (len(codes) != expected or not codes or any(len(c) != 6 or not c.isascii() or
                                                        not c.isdigit() for c in codes)):
            raise ValueError('股票池快照不完整')
        return {'codes': codes, 'observed_at': observed, 'source': source, 'snapshot_id': snapshot}
