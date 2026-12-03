"""Read-only integrity audit for one scheduled tail shadow cohort."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from core.sqlite_read_snapshot import sqlite_read_snapshot
from core.tail_shadow_v5 import feature_spec_digest, score_frame_from_spec


def audit_tail_shadow_collection(intraday_db, shadow_db, scheduler_run_id):
    if not isinstance(scheduler_run_id, str) or not scheduler_run_id.strip():
        raise ValueError('调度运行标识无效')
    try:
        with sqlite_read_snapshot(intraday_db) as conn:
            snapshots = conn.execute('''SELECT received_at,decision_eligible,received_codes
                FROM intraday_snapshots_v5 WHERE scheduler_run_id=?''',
                (scheduler_run_id,)).fetchall()
            quote_frame = pd.read_sql_query(
                'SELECT * FROM intraday_quotes_v5 WHERE received_at=? ORDER BY code',
                conn, params=(snapshots[0][0],)) if len(snapshots) == 1 else pd.DataFrame()
    except (OSError, ValueError, sqlite3.Error):
        return {'status': 'intraday_database_unavailable'}
    if len(snapshots) != 1:
        return {'status': 'snapshot_missing' if not snapshots else 'snapshot_ambiguous'}
    received_at, eligible, received_codes = snapshots[0]
    if eligible != 1:
        return {'status': 'not_applicable', 'snapshot_received_at': received_at,
                'reason': 'snapshot_not_decision_eligible'}
    try:
        with sqlite_read_snapshot(shadow_db) as conn:
            runs = conn.execute('''SELECT snapshot_received_at,feature_spec_hash,
                feature_spec_json,input_rows,scored_rows,model_count
                FROM tail_shadow_runs_v5 WHERE scheduler_run_id=?''',
                (scheduler_run_id,)).fetchall()
            scores = conn.execute('''SELECT model_id,code,rank,score,signal_time,
                feature_available_at FROM tail_shadow_scores_v5
                WHERE scheduler_run_id=? ORDER BY model_id,rank,code''',
                (scheduler_run_id,)).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return {'status': 'shadow_database_unavailable',
                'snapshot_received_at': received_at}
    if len(runs) != 1:
        return {'status': 'shadow_run_missing' if not runs else 'shadow_run_ambiguous',
                'snapshot_received_at': received_at}
    shadow_at, spec_hash, spec_json, input_rows, scored_rows, model_count = runs[0]
    if (shadow_at != received_at or not spec_hash or not spec_json or
            not isinstance(input_rows, int) or not isinstance(scored_rows, int) or
            not isinstance(model_count, int) or not 0 < scored_rows <= input_rows <= received_codes or
            model_count <= 0):
        return {'status': 'shadow_run_invalid', 'snapshot_received_at': received_at}
    try:
        spec = json.loads(spec_json)
        declared_models = spec['models']
        digest_matches = feature_spec_digest(spec) == spec_hash
    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
        declared_models, digest_matches = None, False
    if not digest_matches or not isinstance(declared_models, dict) or not declared_models:
        return {'status': 'feature_spec_invalid', 'snapshot_received_at': received_at}
    models = {}
    for model_id, code, rank, score, signal_time, available_at in scores:
        models.setdefault(model_id, []).append((code, rank, score, signal_time, available_at))
    if len(models) != model_count:
        return {'status': 'model_count_mismatch', 'snapshot_received_at': received_at}
    if set(models) != set(declared_models):
        return {'status': 'feature_spec_invalid', 'snapshot_received_at': received_at}
    for rows in models.values():
        try:
            times_valid = all(
                row[3] == received_at and
                datetime.fromisoformat(row[4]) <= datetime.fromisoformat(row[3])
                for row in rows)
            scores_valid = all(type(row[2]) in (int, float) and math.isfinite(row[2])
                               for row in rows)
        except (TypeError, ValueError):
            times_valid = scores_valid = False
        if (len(rows) != scored_rows or [row[1] for row in rows] != list(range(1, scored_rows + 1)) or
                len({row[0] for row in rows}) != scored_rows or
                any(not isinstance(row[0], str) or len(row[0]) != 6 or
                    not row[0].isascii() or not row[0].isdigit() for row in rows) or
                not times_valid or not scores_valid):
            return {'status': 'score_rows_invalid', 'snapshot_received_at': received_at}
    try:
        expected_panel, expected_rows = score_frame_from_spec(quote_frame, received_at, spec)
    except (TypeError, ValueError, KeyError, ArithmeticError):
        return {'status': 'score_replay_unavailable', 'snapshot_received_at': received_at}
    expected_codes = len({row[1] for row in expected_rows})
    if len(expected_panel) != input_rows or expected_codes != scored_rows or len(expected_rows) != len(scores):
        return {'status': 'score_replay_mismatch', 'snapshot_received_at': received_at}
    expected = {(row[0], row[1]): row[2:] for row in expected_rows}
    for model_id, code, rank, score, signal_time, available_at in scores:
        replay = expected.get((model_id, code))
        if (replay is None or replay[0] != rank or float(replay[1]) != float(score) or
                replay[2] != signal_time or replay[3] != available_at):
            return {'status': 'score_replay_mismatch', 'snapshot_received_at': received_at}
    return {'status': 'verified', 'snapshot_received_at': received_at,
            'models': sorted(models), 'scored_codes': scored_rows,
            'score_rows': len(scores), 'feature_spec_hash': spec_hash}


def audit_tail_shadow_history(intraday_db, shadow_db, start, end):
    """Audit every eligible snapshot and every stored shadow run in an interval."""
    if not isinstance(start, date) or not isinstance(end, date) or start > end:
        raise ValueError('影子审计区间无效')
    bounds = (start.isoformat(), end.isoformat())
    try:
        with sqlite_read_snapshot(intraday_db) as conn:
            eligible = conn.execute('''SELECT scheduler_run_id FROM intraday_snapshots_v5
                WHERE decision_eligible=1 AND substr(received_at,1,10) BETWEEN ? AND ?''',
                bounds).fetchall()
        with sqlite_read_snapshot(shadow_db) as conn:
            stored = conn.execute('''SELECT scheduler_run_id FROM tail_shadow_runs_v5
                WHERE substr(snapshot_received_at,1,10) BETWEEN ? AND ?''', bounds).fetchall()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f'影子历史数据库不可用: {exc}') from exc
    run_ids = {row[0] for row in eligible} | {row[0] for row in stored}
    if any(not isinstance(run_id, str) or not run_id.strip() for run_id in run_ids):
        raise ValueError('影子历史存在无效调度运行标识')
    return [{'scheduler_run_id': run_id,
             **audit_tail_shadow_collection(intraday_db, shadow_db, run_id)}
            for run_id in sorted(run_ids)]
