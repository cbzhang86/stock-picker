"""Audit selected Stock-Picker briefings in a WorkBuddy database, read-only."""
import argparse
import json
import re
import sqlite3
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.sqlite_read_snapshot import sqlite_read_snapshot


BEIJING = timezone(timedelta(hours=8))
BRIEFING = re.compile(r'\bshort_(\d{8})(?:_attempt_\d{12})?_briefing\.md\b')


def _clock(value):
    return datetime.fromtimestamp(value / 1000, BEIJING) if type(value) is int else None


def _briefing_refs(value):
    return {m[0]: m[1] for m in BRIEFING.finditer(json.dumps(value, ensure_ascii=False))}


def audit_workbuddy(db_path, automation_id, start, end):
    if start > end or not automation_id:
        raise ValueError('需要有效日期区间和指定任务')
    lower = int(datetime.combine(start, time(), tzinfo=BEIJING).timestamp() * 1000)
    upper = int(datetime.combine(end + timedelta(days=1), time(), tzinfo=BEIJING).timestamp() * 1000)
    report = []
    with sqlite_read_snapshot(db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        task = conn.execute('SELECT name,status,next_run_at FROM automations WHERE id=?', (automation_id,)).fetchone()
        if task is None:
            raise ValueError('指定任务不存在')
        pending = _clock(task['next_run_at'])
        for row in conn.execute('''SELECT thread_id,created_at,updated_at,result_success,failure_code,metadata_json,runs_json
                                   FROM automation_runs WHERE automation_id=? AND created_at>=? AND created_at<?
                                   ORDER BY created_at,thread_id''', (automation_id, lower, upper)):
            run = json.loads(row['runs_json'] or '[]')
            metadata = json.loads(row['metadata_json'] or '{}')
            started, updated = _clock(row['created_at']), _clock(row['updated_at'])
            missed = _clock(metadata.get('missedScheduledAt'))
            selected = _briefing_refs([result.get('artifacts') for result in run])
            output = _briefing_refs([result.get('output') for result in run])
            current = started.strftime('%Y%m%d')
            messages = []
            for delivery in conn.execute('''SELECT status,payload_json,finished_at,last_error_code
                                            FROM automation_delivery_outbox WHERE automation_id=? AND run_id=?''',
                                         (automation_id, row['thread_id'])):
                sent_at = _clock(delivery['finished_at'])
                messages.append({'host_status': delivery['status'], 'recorded_finish': sent_at.isoformat() if sent_at else None,
                                 'error_code': delivery['last_error_code'],
                                 'payload_briefing_references': sorted(_briefing_refs(delivery['payload_json']))})
            report.append({'run_recorded_at': started.isoformat(), 'run_updated_at': updated.isoformat() if updated else None,
                           'kind': metadata.get('runKind'), 'missed_scheduled_at': missed.isoformat() if missed else None,
                           'reported_success': row['result_success'] == 1, 'failure_code': row['failure_code'],
                           'selected_briefing_artifacts': sorted(selected), 'output_briefing_references': sorted(output),
                           'previous_day_briefing_references': sorted(name for name, day in {**selected, **output}.items()
                                                                       if day < current),
                           'current_day_selected_briefings': sorted(name for name, day in selected.items() if day == current),
                           'delivery_records': messages})
    return {'task': task['name'], 'task_status': task['status'], 'next_run_at': pending.isoformat() if pending else None,
            'start': start.isoformat(), 'end': end.isoformat(), 'runs': report,
            'notice': '仅核对宿主运行、选择的文件和推送记录。推送成功无法证明收件时间或实际阅读。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--automation-id', required=True)
    parser.add_argument('--start', type=date.fromisoformat, required=True)
    parser.add_argument('--end', type=date.fromisoformat, required=True)
    args = parser.parse_args()
    print(json.dumps(audit_workbuddy(args.db, args.automation_id, args.start, args.end), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
