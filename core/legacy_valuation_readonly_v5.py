"""Conservative historical valuation lookup; never upgrades legacy provenance."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


def valuation_as_of(path, code, decision_time):
    """Read latest recorded value already fetched by decision_time.

    Same-day replacement may have destroyed an earlier version. Absence of a
    row is not proof that a value was unavailable in the original session.
    The legacy table lacks quote source and market timestamp; returned values
    remain unverified and are not suitable for formal live decisions.
    """
    if (not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() or
            not isinstance(decision_time, datetime) or decision_time.tzinfo is not None):
        raise ValueError('证券代码或决策时间无效')
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute('''SELECT date, code, pe, pb, total_mv, circ_mv, fetched_at
            FROM valuation_snapshot WHERE code=? AND date(date)=date AND date<=? AND fetched_at IS NOT NULL
              AND datetime(fetched_at)>=datetime(date||' 00:00:00')
              AND datetime(fetched_at)<=datetime(?)
            ORDER BY date DESC, datetime(fetched_at) DESC, fetched_at DESC''',
            (code, decision_time.date().isoformat(), decision_time.isoformat()))
        row = None
        for candidate in rows:
            try:
                fetched = datetime.fromisoformat(candidate[6])
            except (TypeError, ValueError):
                continue
            # SQLite datetime() truncates fractional seconds. Recheck using
            # exact Python timestamps before admitting a same-second record.
            if fetched.tzinfo is None and fetched <= decision_time:
                row = candidate
                break
    if row is None:
        return None
    return dict(zip(('date', 'code', 'pe', 'pb', 'total_mv', 'circ_mv', 'fetched_at'), row),
                provenance='legacy_unverified')
