"""Explicit V5 migration.

Stop all writers before backup and migration. Verify the backup independently.
To roll back, stop writers, preserve the post-migration database and WAL, then
restore the verified backup with SQLite's backup API. This restores a point-in-
time snapshot: reconcile any later records before restoring. Do not delete WAL
files while a connection is open. This tool is never invoked automatically.
"""
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.sqlite_read_snapshot import sqlite_read_snapshot


def migrate(db_path, backup_path):
    db, backup = Path(db_path), Path(backup_path)
    if not db.is_file() or backup.exists() or db.resolve() == backup.resolve():
        raise ValueError('源数据库必须存在且备份路径必须是新的独立文件')
    with closing(sqlite3.connect(str(db))) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='predictions'").fetchone() is None:
            raise ValueError('源数据库缺少 predictions 表')
        conn.execute('SELECT id, date, code, mode FROM predictions LIMIT 0')
        # Keep the writer lock from before backup until the migration commits.
        # A separate read connection can back up the last committed state,
        # including committed WAL pages, while the writer lock is held.
        backup.touch(exist_ok=False)
        with sqlite_read_snapshot(db, missing_as_sqlite_error=True) as src, \
                closing(sqlite3.connect(str(backup))) as dst:
            src.backup(dst)
            if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('备份校验失败')
        conn.execute('''CREATE TABLE IF NOT EXISTS prediction_provenance_v5 (
            prediction_id INTEGER PRIMARY KEY REFERENCES predictions(id),
            quote_cutoff TEXT NOT NULL, source TEXT NOT NULL,
            created_at TEXT NOT NULL)''')
        provenance_columns = {row[1] for row in conn.execute('PRAGMA table_info(prediction_provenance_v5)')}
        if 'quote_source_time' not in provenance_columns:
            conn.execute('ALTER TABLE prediction_provenance_v5 ADD COLUMN quote_source_time TEXT')
        if 'quote_received_at' not in provenance_columns:
            conn.execute('ALTER TABLE prediction_provenance_v5 ADD COLUMN quote_received_at TEXT')
        if 'scheduler_run_id' not in provenance_columns:
            conn.execute('ALTER TABLE prediction_provenance_v5 ADD COLUMN scheduler_run_id TEXT')
        if 'intraday_snapshot_received_at' not in provenance_columns:
            conn.execute('ALTER TABLE prediction_provenance_v5 ADD COLUMN intraday_snapshot_received_at TEXT')
        conn.execute('''CREATE TABLE IF NOT EXISTS recommendation_outbox_v5 (
            date TEXT PRIMARY KEY, report_text TEXT NOT NULL,
            briefing_text TEXT NOT NULL, created_at TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS recommendation_artifacts_v5 (
            date TEXT PRIMARY KEY REFERENCES recommendation_outbox_v5(date),
            report_path TEXT NOT NULL, briefing_path TEXT NOT NULL,
            report_sha256 TEXT NOT NULL, briefing_sha256 TEXT NOT NULL,
            recorded_at TEXT NOT NULL)''')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--backup', required=True)
    args = parser.parse_args()
    migrate(args.db, args.backup)
