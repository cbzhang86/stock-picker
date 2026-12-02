import sqlite3
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
from unittest.mock import patch

from feedback.tracker import PredictionTracker
from scripts.migrate_v5_prediction_provenance import migrate
from scripts.recover_v5_report import recover
from scripts.audit_v5_artifacts import audit_artifacts


class BatchAtomicityTests(unittest.TestCase):
    def test_artifact_audit_verifies_exact_scheduler_snapshot_link(self):
        import pandas as pd
        from scripts.collect_intraday_quotes import store_snapshot
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            predictions, snapshots = root / 'predictions.db', root / 'intraday.db'
            tracker = PredictionTracker(str(predictions))
            migrate(predictions, root / 'before.db')
            snapshot_at = datetime(2026, 11, 10, 14, 50, 1)
            frame = pd.DataFrame([{'code': '000001', 'quote_time': '20261110145000',
                                   'quote_received_at': '2026-11-10T14:50:00', 'price': 10,
                                   'volume': 100, 'amount': 1000, 'bid1_price': 9.99,
                                   'bid1_qty_raw': 1, 'ask1_price': 10.01, 'ask1_qty_raw': 2}])
            frame.attrs['expected_codes'] = 1
            store_snapshot(snapshots, frame, snapshot_at, scheduler_run_id='run-1',
                           decision_eligible=True, require_row_receipts=True)
            recommendation = {'code': '000001', 'quote_cutoff': '20261110145000',
                              'quote_source_time': '20261110145000',
                              'quote_received_at': '2026-11-10T14:50:00',
                              'scheduler_run_id': 'run-1',
                              'intraday_snapshot_received_at': snapshot_at.isoformat()}
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50, 2)):
                tracker.log_short_batch('2026-11-10', [recommendation],
                                        report_text='report', briefing_text='brief')
            report, brief = root / 'report.md', root / 'brief.md'
            report.write_text('report', encoding='utf-8')
            brief.write_text('brief', encoding='utf-8')
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50, 3)):
                tracker.record_short_artifacts('2026-11-10', str(report), str(brief))
            result = audit_artifacts(predictions, '2026-11-10', snapshots)
            self.assertEqual(result['snapshot_evidence_check'], 'verified')
            with closing(sqlite3.connect(snapshots)) as conn, conn:
                conn.execute('UPDATE intraday_snapshots_v5 SET decision_eligible=0')
            self.assertEqual(audit_artifacts(predictions, '2026-11-10', snapshots)
                             ['snapshot_evidence_check'], 'invalid')

    def test_artifact_receipt_requires_both_exact_outbox_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            migrate(path, str(Path(d) / 'before.db'))
            self.assertEqual(audit_artifacts(path, '2026-11-10')['status'], 'no_outbox')
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)):
                tracker.log_short_batch('2026-11-10', [{'code': '000001', 'quote_cutoff': '20261110144900'}],
                                        report_text='报告\r\n内容', briefing_text='简报\n内容')
            self.assertEqual(audit_artifacts(path, '2026-11-10')['status'], 'committed_no_artifacts')
            report, brief = Path(d) / 'report.md', Path(d) / 'brief.md'
            report.write_bytes('报告\r\n内容'.encode('utf-8'))
            brief.write_bytes('incorrect'.encode('utf-8'))
            with self.assertRaises(ValueError):
                tracker.record_short_artifacts('2026-11-10', str(report), str(brief))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM recommendation_artifacts_v5').fetchone()[0], 0)
            brief.write_bytes('简报\n内容'.encode('utf-8'))
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 51)):
                self.assertTrue(tracker.record_short_artifacts('2026-11-10', str(report), str(brief)))
                self.assertFalse(tracker.record_short_artifacts('2026-11-10', str(report), str(brief)))
            with closing(sqlite3.connect(path)) as conn:
                recorded = conn.execute('SELECT recorded_at,report_sha256 FROM recommendation_artifacts_v5').fetchone()
            self.assertEqual(recorded[0], '2026-11-10T14:51:00')
            self.assertEqual(len(recorded[1]), 64)
            audit = audit_artifacts(path, '2026-11-10')
            self.assertEqual(audit['status'], 'verified_local_files')
            self.assertEqual(audit['quote_window_check'], 'in_window')
            self.assertEqual(audit['quote_evidence_check'], 'missing')
            self.assertEqual(audit['oldest_quote_age_seconds'], 120)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE recommendation_artifacts_v5 SET recorded_at='2026-11-10T14:57:00'")
            self.assertEqual(audit_artifacts(path, '2026-11-10')['quote_window_check'], 'outside_window_or_stale')
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE recommendation_artifacts_v5 SET recorded_at='2026-11-10T14:51:00'")
            report.write_bytes(b'changed')
            self.assertEqual(audit_artifacts(path, '2026-11-10')['status'], 'artifact_content_changed')
            with self.assertRaises(ValueError):
                tracker.record_short_artifacts('2026-11-10', str(report), str(brief))
            report.unlink()
            self.assertEqual(audit_artifacts(path, '2026-11-10')['status'], 'artifact_missing_or_unreadable')

    def test_migration_backup_includes_committed_wal_and_restores_history(self):
        with tempfile.TemporaryDirectory() as d:
            path, backup, restored = (str(Path(d) / name) for name in ('live.db', 'before.db', 'restore.db'))
            tracker = PredictionTracker(path)
            with closing(sqlite3.connect(path)) as writer:
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('PRAGMA wal_autocheckpoint=0')
                writer.execute("INSERT INTO predictions (date,code,name,mode,score,rating,buy_price,model_version,factor_scores,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               ('2026-11-10', '000001', 'test', 'short', 1, '', 10, 'v1', '{}', '2026-11-10 14:50:00'))
                writer.commit()
                self.assertTrue(Path(path + '-wal').exists())
                connect = sqlite3.connect
                test = self
                class ConcurrentWriteProbe(sqlite3.Connection):
                    def backup(self, target, *args, **kwargs):
                        with closing(connect(path, timeout=0)) as competing:
                            with test.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                                competing.execute('BEGIN IMMEDIATE')
                        return super().backup(target, *args, **kwargs)

                def open_connection(database, **kwargs):
                    if kwargs.get('uri'):
                        kwargs['factory'] = ConcurrentWriteProbe
                    return connect(database, **kwargs)

                with patch('scripts.migrate_v5_prediction_provenance.sqlite3.connect', side_effect=open_connection):
                    migrate(path, backup)
                with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(restored)) as dst:
                    src.backup(dst)
                with closing(sqlite3.connect(restored)) as check:
                    self.assertEqual(check.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                    self.assertEqual(check.execute('SELECT code FROM predictions').fetchone()[0], '000001')
                    self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='recommendation_outbox_v5'").fetchone())
                    self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='recommendation_artifacts_v5'").fetchone())

    def test_freshness_checked_after_write_lock(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            migrate(path, str(Path(d) / 'before.db'))
            recs = [{'code': '000001', 'quote_cutoff': '20261110144900'}]
            with patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 53)), \
                 patch('core.trading_calendar.is_trading_day_readonly', return_value=True):
                with self.assertRaises(ValueError):
                    tracker.log_short_batch('2026-11-10', recs, report_text='report',
                                            briefing_text='briefing', validate_at_commit=True)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0], 0)

    def test_commit_requires_per_symbol_quote_receipt_at_or_before_commit(self):
        now = datetime(2026, 11, 10, 14, 50, 0, 123000)
        recommendation = {'code': '000001', 'quote_cutoff': '20261110144959',
                          'quote_source_time': '20261110145000',
                          'scheduler_run_id': 'run-1',
                          'intraday_snapshot_received_at': '2026-11-10T14:50:00.123000'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'predictions.db'
            tracker = PredictionTracker(str(path))
            migrate(path, path.with_suffix('.backup'))
            with patch('core.trading_calendar.beijing_now', return_value=now), \
                 patch('core.trading_calendar.is_trading_day_readonly', return_value=True):
                for receipt in (None, '2026-11-10T14:50:00.124'):
                    with self.assertRaises(ValueError):
                        tracker.log_short_batch('2026-11-10', [{**recommendation, 'quote_received_at': receipt}],
                                                report_text='report', briefing_text='brief', validate_at_commit=True)
                self.assertTrue(tracker.log_short_batch(
                    '2026-11-10', [{**recommendation, 'quote_received_at': now.isoformat()}],
                    report_text='report', briefing_text='brief', validate_at_commit=True))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT quote_source_time,quote_received_at,created_at,'
                                              'scheduler_run_id,intraday_snapshot_received_at '
                                              'FROM prediction_provenance_v5').fetchall(),
                                 [('20261110145000', now.isoformat(), now.isoformat(sep=' '),
                                   'run-1', '2026-11-10T14:50:00.123000')])

    def test_outbox_survives_report_failure_and_recovery_is_audit_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            migrate(path, str(Path(d) / 'before.db'))
            recs = [{'code': '000001', 'quote_cutoff': '20261110144900'}]
            with self.assertRaises(ValueError):
                tracker.log_short_batch('2026-11-10', recs)
            self.assertTrue(tracker.log_short_batch('2026-11-10', recs,
                                                   report_text='report', briefing_text='briefing'))
            recovered = recover(path, str(Path(d) / 'reports'), '2026-11-10')
            self.assertIn('不得作为实时交易信号', Path(recovered[0]).read_text(encoding='utf-8'))
            self.assertEqual(recover(path, str(Path(d) / 'reports'), '2026-11-10'), recovered)
            Path(recovered[0]).write_text('user content', encoding='utf-8')
            with self.assertRaises(FileExistsError):
                recover(path, str(Path(d) / 'reports'), '2026-11-10')
            self.assertEqual(Path(recovered[0]).read_text(encoding='utf-8'), 'user content')

    def test_missing_outbox_rolls_back_predictions(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            migrate(path, str(Path(d) / 'before.db'))
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('DROP TABLE recommendation_outbox_v5')
            with self.assertRaises(sqlite3.OperationalError):
                tracker.log_short_batch('2026-11-10', [{'code': '000001', 'quote_cutoff': '20261110144900'}],
                                        report_text='report', briefing_text='briefing')
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM predictions').fetchone()[0], 0)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM prediction_provenance_v5').fetchone()[0], 0)

    def test_migration_backup_preserves_history_and_missing_schema_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            tracker.log_prediction('2026-11-06', '000001', 'old', 'short', 1, '', 10)
            with self.assertRaises(sqlite3.OperationalError):
                tracker.log_short_batch('2026-11-10', [{'code': '000002', 'quote_cutoff': '20261110144900'}],
                                        report_text='report', briefing_text='briefing')
            backup = str(Path(d) / 'before.db')
            migrate(path, backup)
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute('select count(*) from predictions').fetchone()[0], 1)
                self.assertIsNone(conn.execute("select name from sqlite_master where name='prediction_provenance_v5'").fetchone())
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('select count(*) from predictions').fetchone()[0], 1)
            # Restore to a separate database via SQLite backup; never touch the source.
            restored = str(Path(d) / 'restored.db')
            with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(restored)) as dst:
                src.backup(dst)
            with closing(sqlite3.connect(restored)) as conn:
                self.assertEqual(conn.execute('select code from predictions').fetchone()[0], '000001')
                self.assertIsNone(conn.execute("select name from sqlite_master where name='prediction_provenance_v5'").fetchone())

    def test_invalid_row_rolls_back_and_concurrent_runs_do_not_mix(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / 'predictions.db')
            tracker = PredictionTracker(path)
            migrate(path, str(Path(d) / 'before.db'))
            with self.assertRaises(ValueError):
                tracker.log_short_batch('2026-11-10', [{'code': '000001', 'quote_cutoff': '20261110144900'}, {'code': ''}],
                                        report_text='report', briefing_text='briefing')
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM predictions').fetchone()[0], 0)
            batches = [[{'code': '000001', 'quote_cutoff': '20261110144900'}, {'code': '000002', 'quote_cutoff': '20261110144900'}],
                       [{'code': '600001', 'quote_cutoff': '20261110144900'}, {'code': '600002', 'quote_cutoff': '20261110144900'}]]
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda batch: tracker.log_short_batch('2026-11-10', batch,
                                        report_text='report', briefing_text='briefing'), batches))
            self.assertEqual(sorted(results), [False, True])
            with closing(sqlite3.connect(path)) as conn:
                codes = {r[0] for r in conn.execute('SELECT code FROM predictions')}
                self.assertEqual(conn.execute('SELECT count(*) FROM prediction_provenance_v5').fetchone()[0], 2)
            self.assertIn(codes, ({'000001', '000002'}, {'600001', '600002'}))
