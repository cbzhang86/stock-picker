"""Recover historical audit copies from the V5 transactional outbox.

Recovered content is explicitly stale and must not be used as a live signal.
Existing files are never overwritten. This command does not submit orders.
"""
import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.sqlite_read_snapshot import sqlite_read_snapshot


def recover(db_path, report_dir, day):
    parsed = date.fromisoformat(day)
    if parsed.isoformat() != day:
        raise ValueError('日期须为 YYYY-MM-DD')
    with sqlite_read_snapshot(db_path, missing_as_sqlite_error=True) as conn:
        row = conn.execute('SELECT report_text,briefing_text,created_at FROM recommendation_outbox_v5 WHERE date=?',
                           (day,)).fetchone()
    if row is None:
        raise ValueError('未找到可恢复的报告')
    base = Path(report_dir)
    base.mkdir(parents=True, exist_ok=True)
    prefix = f'历史审计恢复：生成于 {row[2]}；内容已过期，不得作为实时交易信号。\n\n'
    targets = [(base / f"short_{parsed:%Y%m%d}_recovered.md", prefix + row[0]),
               (base / f"short_{parsed:%Y%m%d}_recovered_briefing.md", prefix + row[1])]
    for path, content in targets:
        try:
            with path.open('x', encoding='utf-8', newline='') as fh:
                fh.write(content)
        except FileExistsError:
            if path.read_bytes() != content.encode('utf-8'):
                raise FileExistsError(f'恢复文件已存在且内容不同: {path}')
    return [str(path) for path, _ in targets]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--report-dir', required=True)
    parser.add_argument('--date', required=True)
    args = parser.parse_args()
    for output in recover(args.db, args.report_dir, args.date):
        print(output)
