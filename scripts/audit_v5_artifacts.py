"""Read-only audit of local V5 report artifacts; not proof of delivery."""
import argparse
import hashlib
import sqlite3
import sys
from datetime import date, datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.sqlite_read_snapshot import sqlite_read_snapshot


def _audit_snapshot_link(intraday_db_path, provenance):
    if not provenance or any(not row[4] or not row[5] for row in provenance):
        return 'missing'
    run_ids = {row[4] for row in provenance}
    snapshot_times = {row[5] for row in provenance}
    if len(run_ids) != 1 or len(snapshot_times) != 1:
        return 'invalid'
    try:
        with sqlite_read_snapshot(intraday_db_path, missing_as_sqlite_error=True) as conn:
            snapshot = conn.execute('''SELECT received_codes,decision_eligible
                FROM intraday_snapshots_v5 WHERE received_at=? AND scheduler_run_id=?''',
                (next(iter(snapshot_times)), next(iter(run_ids)))).fetchone()
            if snapshot is None or snapshot[1] != 1:
                return 'invalid'
            quote_columns = {row[1] for row in conn.execute('PRAGMA table_info(intraday_quotes_v5)')}
            received_expr = ('COALESCE(quote_received_at,received_at)'
                             if 'quote_received_at' in quote_columns else 'received_at')
            rows = conn.execute(f'''SELECT code,source_time,{received_expr}
                FROM intraday_quotes_v5 WHERE received_at=?''',
                (next(iter(snapshot_times)),)).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return 'invalid'
    if len(rows) != snapshot[0]:
        return 'invalid'
    by_code = {row[0]: row[1:] for row in rows}
    return ('verified' if all(by_code.get(row[0]) == (row[2], row[3]) for row in provenance)
            else 'invalid')


def audit_artifacts(db_path, day, intraday_db_path=None):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('日期须为 YYYY-MM-DD')
    with sqlite_read_snapshot(db_path, missing_as_sqlite_error=True) as conn:
        conn.execute('BEGIN')
        outbox = conn.execute('SELECT report_text,briefing_text,created_at FROM recommendation_outbox_v5 WHERE date=?',
                              (day,)).fetchone()
        if outbox is None:
            return {'status': 'no_outbox', 'date': day}
        artifact = conn.execute('''SELECT report_path,briefing_path,report_sha256,briefing_sha256,recorded_at
                                   FROM recommendation_artifacts_v5 WHERE date=?''', (day,)).fetchone()
        columns = {row[1] for row in conn.execute('PRAGMA table_info(prediction_provenance_v5)')}
        timestamps = ('v.quote_source_time, v.quote_received_at'
                      if {'quote_source_time', 'quote_received_at'} <= columns else 'NULL, NULL')
        links = ('v.scheduler_run_id, v.intraday_snapshot_received_at'
                 if {'scheduler_run_id', 'intraday_snapshot_received_at'} <= columns else 'NULL, NULL')
        cutoffs = conn.execute(f'''SELECT p.code,v.quote_cutoff,{timestamps},{links} FROM predictions p
                                  LEFT JOIN prediction_provenance_v5 v ON v.prediction_id=p.id
                                  WHERE p.date=? AND p.mode='short' ''', (day,)).fetchall()
    if artifact is None:
        return {'status': 'committed_no_artifacts', 'date': day, 'committed_at': outbox[2]}
    expected = [hashlib.sha256(text.encode('utf-8')).hexdigest() for text in outbox[:2]]
    if list(artifact[2:4]) != expected:
        return {'status': 'artifact_record_mismatch', 'date': day, 'recorded_at': artifact[4]}
    try:
        current = [hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in artifact[:2]]
    except OSError:
        return {'status': 'artifact_missing_or_unreadable', 'date': day, 'recorded_at': artifact[4]}
    window, oldest_age, evidence = 'unknown', None, 'missing'
    try:
        committed = datetime.fromisoformat(outbox[2])
        recorded = datetime.fromisoformat(artifact[4])
        source_times = [datetime.strptime(row[1], '%Y%m%d%H%M%S') for row in cutoffs]
        if committed.tzinfo is None and recorded.tzinfo is None and source_times:
            oldest_age = max((recorded - source).total_seconds() for source in source_times)
            window = ('in_window' if committed.date().isoformat() == recorded.date().isoformat() == day and
                      time(14, 45) <= committed.time() <= recorded.time() < time(14, 57) and
                      all(source.date() == committed.date() and source <= committed for source in source_times) and
                      oldest_age <= 120
                      else 'outside_window_or_stale')
            # 2026-12-08 审查（MED 假阳性）：原写法只在「所有行都有回执」时才进分支，
            # 部分行缺回执就直接留 'missing'（应判 'invalid'）；且 zip 会静默截断，
            # 行数不一致时仍可能全 True。改为逐条校验 + 显式长度对齐。
            # 三态语义：一行回执都没有 = missing（证据没落，属未采集）；
            # 有行缺回执/时点对不上 = invalid（落了但不合格，属真问题）。
            _has_receipt = [bool(row[2] and row[3]) for row in cutoffs]
            if cutoffs and any(_has_receipt):
                evidence = 'invalid'
                if all(_has_receipt):
                    observed = [(datetime.strptime(row[2], '%Y%m%d%H%M%S'),
                                 datetime.fromisoformat(row[3])) for row in cutoffs]
                    if (len(observed) == len(source_times) and
                            all(received.tzinfo is None and cutoff <= source <= received <= committed
                                for cutoff, (source, received) in zip(source_times, observed))):
                        evidence = 'verified'
    except (ValueError, TypeError, OverflowError):
        pass
    snapshot_evidence = ('not_checked' if intraday_db_path is None
                         else _audit_snapshot_link(intraday_db_path, cutoffs))
    return {'status': 'verified_local_files' if current == expected else 'artifact_content_changed',
            'date': day, 'committed_at': outbox[2], 'recorded_at': artifact[4],
            'report_path': artifact[0], 'briefing_path': artifact[1],
            'quote_window_check': window, 'quote_evidence_check': evidence,
            'snapshot_evidence_check': snapshot_evidence,
            'oldest_quote_age_seconds': oldest_age}


if __name__ == '__main__':
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--date', required=True)
    parser.add_argument('--intraday-db')
    args = parser.parse_args()
    result = audit_artifacts(args.db, args.date, args.intraday_db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['status'] == 'verified_local_files' and
                     result.get('quote_window_check') == 'in_window' and
                     result.get('quote_evidence_check') == 'verified' and
                     (not args.intraday_db or result.get('snapshot_evidence_check') == 'verified') else 1)
