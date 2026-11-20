"""Read-only audit of local V5 report artifacts; not proof of delivery."""
import argparse
import hashlib
import sqlite3
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path


def audit_artifacts(db_path, day):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('日期须为 YYYY-MM-DD')
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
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
        cutoffs = conn.execute(f'''SELECT v.quote_cutoff, {timestamps} FROM predictions p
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
        source_times = [datetime.strptime(row[0], '%Y%m%d%H%M%S') for row in cutoffs]
        if committed.tzinfo is None and recorded.tzinfo is None and source_times:
            oldest_age = max((recorded - source).total_seconds() for source in source_times)
            window = ('in_window' if committed.date().isoformat() == recorded.date().isoformat() == day and
                      time(14, 45) <= committed.time() <= recorded.time() < time(14, 57) and
                      all(source.date() == committed.date() and source <= committed for source in source_times) and
                      oldest_age <= 120
                      else 'outside_window_or_stale')
            if all(row[1] and row[2] for row in cutoffs):
                evidence = 'invalid'
                observed = [(datetime.strptime(row[1], '%Y%m%d%H%M%S'), datetime.fromisoformat(row[2]))
                            for row in cutoffs]
                if all(received.tzinfo is None and cutoff <= source <= received <= committed
                       for cutoff, (source, received) in zip(source_times, observed)):
                    evidence = 'verified'
    except (ValueError, TypeError, OverflowError):
        pass
    return {'status': 'verified_local_files' if current == expected else 'artifact_content_changed',
            'date': day, 'committed_at': outbox[2], 'recorded_at': artifact[4],
            'report_path': artifact[0], 'briefing_path': artifact[1],
            'quote_window_check': window, 'quote_evidence_check': evidence,
            'oldest_quote_age_seconds': oldest_age}


if __name__ == '__main__':
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--date', required=True)
    args = parser.parse_args()
    result = audit_artifacts(args.db, args.date)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['status'] == 'verified_local_files' and
                     result.get('quote_window_check') == 'in_window' and
                     result.get('quote_evidence_check') == 'verified' else 1)
