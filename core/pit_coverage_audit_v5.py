"""Read-only coverage audit for forward universe and status observations."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

from core.sqlite_read_snapshot import sqlite_read_snapshot


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _universe_data(path, as_of):
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        snapshots = conn.execute('''SELECT id,observed_at,source,count
            FROM universe_snapshot_v5 WHERE observed_at<=?
            ORDER BY observed_at,id''', (as_of.isoformat(),)).fetchall()
        codes = {}
        for snapshot, _, _, expected in snapshots:
            values = {row[0] for row in conn.execute(
                'SELECT code FROM universe_codes_v5 WHERE id=?', (snapshot,))}
            if len(values) != expected:
                raise ValueError('股票池快照计数不一致')
            codes[snapshot] = values
        return snapshots, codes


def _status_data(path, as_of):
    with sqlite_read_snapshot(path, missing_as_sqlite_error=True) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'universe_observations_v5', 'universe_events_v5'} <= tables:
            raise ValueError('状态库不含完整观察快照')
        snapshots = conn.execute('''SELECT id,observed_at,source,count
            FROM universe_observations_v5 WHERE observed_at<=?
            ORDER BY observed_at,id''', (as_of.isoformat(),)).fetchall()
        rows = {}
        for snapshot, _, _, expected in snapshots:
            values = conn.execute('''SELECT code,listed,st,suspended,delisting,raw_name
                FROM universe_events_v5 WHERE snapshot_id=? ORDER BY code''',
                                  (snapshot,)).fetchall()
            if len(values) != expected or len({row[0] for row in values}) != expected:
                raise ValueError('状态快照计数或代码唯一性异常')
            rows[snapshot] = values
        return snapshots, rows


def audit_pit_coverage(universe_db, status_db, *, as_of, expected_sessions=(),
                       max_age_seconds=1800, min_history_sessions=60):
    """Quantify what was actually observed; never infer missing history.

    Historical readiness requires an independently supplied list of expected
    exchange sessions.  Merely having N snapshots is not treated as coverage.
    """
    if (not isinstance(as_of, datetime) or as_of.tzinfo is not None or
            max_age_seconds <= 0 or min_history_sessions <= 0):
        raise ValueError('审计时点或阈值无效')
    supplied_sessions = list(expected_sessions)
    expected = sorted({_day(value) for value in supplied_sessions})
    if len(expected) != len(supplied_sessions):
        raise ValueError('预期交易日重复')
    report = {
        'schema_version': 1,
        'as_of': as_of.isoformat(),
        'universe_db': str(Path(universe_db)),
        'status_db': str(Path(status_db)),
        'forward_selection_ready': False,
        'historical_research_ready': False,
        'notices': [
            '状态仅自首次采集日起前向有效，不代表状态首次生效时间。',
            '缺失历史状态不会用当前名称、事后名册或日线成交记录回填。',
        ],
    }
    try:
        universes, universe_codes = _universe_data(universe_db, as_of)
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        report['status'] = 'universe_unavailable'
        report['reason'] = str(exc)
        return report
    try:
        statuses, status_rows = _status_data(status_db, as_of)
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        report.update({
            'status': 'status_observations_unavailable',
            'reason': str(exc),
            'universe_snapshot_count': len(universes),
            'universe_observation_dates': sorted({row[1][:10] for row in universes}),
        })
        return report
    if not universes or not statuses:
        report['status'] = 'no_observations'
        report['reason'] = '审计时点之前没有股票池或状态快照'
        return report

    universe_by_key = {(row[1], row[2]): row for row in universes}
    status_by_key = {(row[1], row[2]): row for row in statuses}
    pair_keys = sorted(universe_by_key.keys() & status_by_key.keys())
    invalid_pairs = []
    pair_dates = set()
    latest_detail = None
    for key in pair_keys:
        universe = universe_by_key[key]
        status = status_by_key[key]
        observed_at = datetime.fromisoformat(key[0])
        rows = status_rows[status[0]]
        known_core = all(row[1] in (0, 1) and row[2] in (0, 1) and
                         row[4] in (0, 1) and isinstance(row[5], str) and row[5].strip()
                         for row in rows)
        eligible = {row[0] for row in rows
                    if row[1] == 1 and row[2] == 0 and row[4] == 0}
        codes_match = eligible == universe_codes[universe[0]]
        valid = known_core and codes_match
        if not valid:
            invalid_pairs.append({
                'observed_at': key[0], 'source': key[1],
                'core_status_known': known_core, 'eligible_code_set_match': codes_match,
                'universe_count': len(universe_codes[universe[0]]),
                'status_count': len(rows), 'derived_eligible_count': len(eligible),
            })
        pair_dates.add(observed_at.date())
        latest_detail = {
            'observed_at': key[0], 'source': key[1],
            'universe_count': len(universe_codes[universe[0]]),
            'status_count': len(rows), 'derived_eligible_count': len(eligible),
            'st_count': sum(row[2] == 1 for row in rows),
            'delisting_name_count': sum(row[4] == 1 for row in rows),
            'suspension_known_count': sum(row[3] in (0, 1) for row in rows),
            'core_status_known': known_core,
            'eligible_code_set_match': codes_match,
        }

    latest_key = pair_keys[-1] if pair_keys else None
    latest_age = ((as_of - datetime.fromisoformat(latest_key[0])).total_seconds()
                  if latest_key else None)
    latest_valid = bool(latest_detail and latest_detail['core_status_known'] and
                        latest_detail['eligible_code_set_match'])
    forward_ready = bool(latest_key and latest_valid and
                         datetime.fromisoformat(latest_key[0]).date() == as_of.date() and
                         0 <= latest_age <= max_age_seconds)
    missing = sorted(set(expected) - pair_dates)
    expected_invalid = [row for row in invalid_pairs
                        if not expected or date.fromisoformat(row['observed_at'][:10]) in expected]
    history_ready = bool(len(expected) >= min_history_sessions and not missing and
                         not expected_invalid)
    report.update({
        'status': 'verified' if forward_ready else 'incomplete',
        'universe_snapshot_count': len(universes),
        'status_snapshot_count': len(statuses),
        'paired_snapshot_count': len(pair_keys),
        'paired_observation_dates': [value.isoformat() for value in sorted(pair_dates)],
        'latest_pair': latest_detail,
        'latest_pair_age_seconds': latest_age,
        'invalid_pairs': invalid_pairs,
        'expected_sessions': [value.isoformat() for value in expected],
        'missing_expected_sessions': [value.isoformat() for value in missing],
        'min_history_sessions': min_history_sessions,
        'forward_selection_ready': forward_ready,
        'historical_research_ready': history_ready,
    })
    if not forward_ready:
        report['reason'] = ('没有同源、同采集时点、同日且未过期的股票池与原始状态快照，'
                            '或二者可交易代码集合不一致')
    return report
