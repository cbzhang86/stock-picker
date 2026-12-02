"""Read-only coverage audit for genuinely captured intraday snapshots."""
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path


def audit_snapshot_coverage(path, trading_days, *, decision_time=time(14, 50), max_age_seconds=120):
    """Report each supplied verified trading day, including days without data.

    One snapshot is assessed at a time; records from different snapshots are
    never combined to inflate coverage. Days must come from a verified calendar.
    """
    days = list(trading_days)
    if (not days or len(set(days)) != len(days) or days != sorted(days) or
            any(isinstance(d, datetime) or not hasattr(d, 'year') for d in days) or
            not isinstance(decision_time, time) or decision_time.tzinfo is not None or max_age_seconds <= 0):
        raise ValueError('需要递增且唯一的已核验交易日及有效时效阈值')
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    result = []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        for day in days:
            at = datetime.combine(day, decision_time)
            earliest = at - timedelta(seconds=max_age_seconds)
            snapshots = conn.execute('''SELECT received_at, source, expected_codes, received_codes
                FROM intraday_snapshots_v5 WHERE received_at>=? AND received_at<=?
                ORDER BY received_at DESC''', (earliest.isoformat(), at.isoformat())).fetchall()
            row = {'date': day.isoformat(), 'decision_time': at.isoformat(),
                   'snapshot_time': None, 'source': None, 'expected_codes': None,
                   'received_codes': None, 'fresh_codes': 0, 'fresh_coverage': None}
            if snapshots:
                received, source, expected, received_count = snapshots[0]
                if not isinstance(expected, int) or expected <= 0 or not isinstance(received_count, int) or received_count < 0:
                    raise ValueError('快照股票池规模不可验证')
                columns = {r[1] for r in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
                row_received = ('COALESCE(quote_received_at,received_at)'
                                if 'quote_received_at' in columns else 'received_at')
                records = conn.execute(f'''SELECT code, source_time, {row_received}
                    FROM intraday_quotes_v5 WHERE received_at=?''', (received,)).fetchall()
                if len(records) != received_count or len({r[0] for r in records}) != len(records) or len(records) > expected:
                    raise ValueError('快照记录与股票池规模不一致')
                fresh = 0
                for _, raw_time, raw_received in records:
                    try:
                        observed = datetime.strptime(str(raw_time), '%Y%m%d%H%M%S')
                        row_at = datetime.fromisoformat(raw_received)
                    except ValueError:
                        continue
                    if earliest <= observed <= at and observed <= row_at <= datetime.fromisoformat(received):
                        fresh += 1
                row.update(snapshot_time=received, source=source, expected_codes=expected,
                           received_codes=received_count, fresh_codes=fresh, fresh_coverage=fresh / expected)
            result.append(row)
    return result
