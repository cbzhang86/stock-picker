import tempfile
import unittest
import io
import json
import os
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
import pandas as pd
from reports.daily_report import DailyReportGenerator
from scripts.eod_stock_picker import _post_commit_release_reason


def short_results(output):
    prefix = 'V5_SHORT_RESULT '
    return [json.loads(line[len(prefix):]) for line in output.getvalue().splitlines() if line.startswith(prefix)]


class ReportPreservationTests(unittest.TestCase):
    def test_fresh_committed_report_is_written_and_audited_end_to_end(self):
        from scripts import eod_stock_picker as eod
        from feedback.tracker import PredictionTracker
        from scripts.migrate_v5_prediction_provenance import migrate
        from scripts.audit_v5_artifacts import audit_artifacts
        now = datetime(2026, 11, 10, 14, 56, 30)
        rec = {'code': '000001', 'quote_cutoff': '20261110145600', 'ask1_price': 10,
               'quote_source_time': '20261110145600', 'quote_received_at': '2026-11-10T14:56:01'}
        with tempfile.TemporaryDirectory() as d:
            old = os.getcwd()
            try:
                os.chdir(d)
                db = str(Path(d) / 'research.db')
                tracker = PredictionTracker(db)
                migrate(db, str(Path(d) / 'before.db'))
                engine = MagicMock()
                engine.get_all_quotes.return_value = pd.DataFrame()
                optimizer = MagicMock()
                optimizer.check_and_report.return_value = None
                output = io.StringIO()
                with patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short']), \
                     patch.object(eod, 'load_config', return_value={}), \
                     patch.object(eod, 'run_short_term', return_value=[rec]), \
                     patch.object(eod, 'generate_market_briefing') as full_briefing, \
                     patch.object(eod, 'DataEngine', return_value=engine) as new_engine, \
                     patch.object(eod, 'PredictionTracker', return_value=tracker), \
                     patch.object(eod, 'WeightsOptimizer', return_value=optimizer), \
                     patch('reports.backtest_report.generate_daily_report', return_value='正式报告'), \
                     patch('core.drift_monitor.DriftMonitor', side_effect=RuntimeError('offline fixture')), \
                     patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
                     patch('core.trading_calendar.beijing_now', return_value=now), redirect_stdout(output):
                    eod.main()
                self.assertIn('000001', output.getvalue())
                self.assertIn('目标在下一交易日', output.getvalue())
                result_record, = short_results(output)
                self.assertEqual(result_record['status'], 'formal')
                self.assertEqual(result_record['quote_cutoff'], '20261110145600')
                self.assertTrue(Path(result_record['briefing_path']).is_file())
                full_briefing.assert_not_called()
                new_engine.assert_not_called()
                optimizer.check_and_report.assert_not_called()
                result = audit_artifacts(db, '2026-11-10')
                self.assertEqual(result['status'], 'verified_local_files')
                self.assertEqual(result['quote_window_check'], 'in_window')
                self.assertEqual(result['quote_evidence_check'], 'verified')
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("UPDATE prediction_provenance_v5 SET quote_received_at='2026-11-10T14:56:30.001'")
                self.assertEqual(audit_artifacts(db, '2026-11-10')['quote_evidence_check'], 'invalid')
                # A valid older quote must not mask another quote from the future.
                with closing(sqlite3.connect(db)) as conn, conn:
                    cur = conn.execute("""INSERT INTO predictions(date,code,mode)
                                          VALUES ('2026-11-10','000002','short')""")
                    conn.execute("""INSERT INTO prediction_provenance_v5
                                  (prediction_id,quote_cutoff,source,created_at) VALUES (?, ?, ?, ?)""",
                                 (cur.lastrowid, '20261110145631', 'tencent_quote', '2026-11-10 14:56:30'))
                result = audit_artifacts(db, '2026-11-10')
                self.assertEqual(result['status'], 'verified_local_files')
                self.assertEqual(result['quote_window_check'], 'outside_window_or_stale')
            finally:
                os.chdir(old)

    def test_crossing_deadline_after_commit_does_not_publish_stale_signal(self):
        from scripts import eod_stock_picker as eod
        state = {'now': datetime(2026, 11, 10, 14, 56, 30)}
        rec = {'code': '000001', 'quote_cutoff': '20261110145600', 'ask1_price': 10,
               'quote_received_at': '2026-11-10T14:56:01'}
        def commit(*args, **kwargs):
            state['now'] = datetime(2026, 11, 10, 14, 57)
            return True
        with tempfile.TemporaryDirectory() as d:
            old = os.getcwd()
            try:
                os.chdir(d)
                generator = MagicMock()
                generator.save_report.return_value = str(Path(d) / 'attempt.md')
                engine = MagicMock()
                engine.get_all_quotes.return_value = pd.DataFrame()
                output = io.StringIO()
                with patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short']), \
                     patch.object(eod, 'load_config', return_value={}), \
                     patch.object(eod, 'run_short_term', return_value=[rec]), \
                     patch.object(eod, 'generate_market_briefing', return_value='推荐 000001'), \
                     patch.object(eod, 'DataEngine', return_value=engine), \
                     patch.object(eod, 'DailyReportGenerator', return_value=generator), \
                     patch.object(eod, '_record_short_predictions', side_effect=commit) as recorded, \
                     patch('reports.backtest_report.generate_daily_report', return_value='正式报告'), \
                     patch('core.drift_monitor.DriftMonitor', side_effect=RuntimeError('offline fixture')), \
                     patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
                     patch('core.trading_calendar.beijing_now', side_effect=lambda: state['now']), \
                     redirect_stdout(output):
                    eod.main()
                recorded.assert_called_once()
                saved = generator.save_report.call_args
                self.assertIn('skip_reason', saved.args[0][0])
                self.assertIsNotNone(saved.kwargs['attempt_id'])
                self.assertIn('正式推荐状态：未发布', output.getvalue())
                self.assertIn('000001', output.getvalue())
                self.assertIn('时效熔断', output.getvalue())
            finally:
                os.chdir(old)

    def test_committed_recommendation_must_still_be_timely_before_output(self):
        recs = [{'code': '000001', 'quote_cutoff': '20261110145600'}]
        with patch('core.trading_calendar.is_trading_day_readonly', return_value=True):
            self.assertIsNone(_post_commit_release_reason(recs, '2026-11-10', datetime(2026, 11, 10, 14, 56, 30)))
            self.assertIn('尾盘推荐时段', _post_commit_release_reason(recs, '2026-11-10', datetime(2026, 11, 10, 14, 57)))
            stale = [{'code': '000001', 'quote_cutoff': '20261110145000'}]
            self.assertIn('过期', _post_commit_release_reason(stale, '2026-11-10', datetime(2026, 11, 10, 14, 56)))
            self.assertIn('交易日', _post_commit_release_reason(recs, '2026-11-09', datetime(2026, 11, 10, 14, 56)))

    def test_model_stop_generates_audit_report_without_full_market_briefing(self):
        from scripts import eod_stock_picker as eod
        quotes = pd.DataFrame([{'code': '600000', 'price': 10, 'quote_time': '20261110144958',
                                'quote_received_at': '2026-11-10T14:49:59', 'pct_chg': 2, 'amount': 2e8}])
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
             patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short', '--out', str(Path(d) / 'result.md')]), \
             patch.object(eod, 'load_config', return_value={}), \
             patch.object(eod, 'run_short_term', return_value=[{'skip_reason': '模型口径熔断',
                                                               '_reference_quotes': quotes}]), \
             patch.object(eod, 'generate_market_briefing') as full_briefing, \
             patch.object(eod, 'DataEngine') as engine, \
             patch.object(eod, '_record_short_predictions') as record, \
             patch.object(eod, 'DailyReportGenerator', return_value=DailyReportGenerator(d)), \
             patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)), \
             redirect_stdout(output):
            eod.main()
            self.assertIn('模型口径熔断', (Path(d) / 'result.md').read_text(encoding='utf-8'))
            result, = short_results(output)
            self.assertEqual(result['status'], 'reference')
            briefing = Path(result['briefing_path']).read_text(encoding='utf-8')
            self.assertIn('同一行情日有效样本 1 只', briefing)
            self.assertIn('样本涨跌分布：上涨 1', briefing)
            self.assertIn('600000', briefing)
        full_briefing.assert_not_called()
        engine.assert_not_called()
        record.assert_not_called()

    def test_shadow_candidates_are_not_published_when_clock_is_in_window(self):
        from scripts import eod_stock_picker as eod
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
             patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short']), \
             patch.object(eod, 'load_config', return_value={}), \
             patch.object(eod, 'run_short_term', return_value=[{'code': '600001', 'shadow': True,
                                                               'shadow_reason': '市场风控停推'}]), \
             patch.object(eod, '_record_short_predictions') as record, \
             patch.object(eod, 'DailyReportGenerator', return_value=DailyReportGenerator(d)), \
             patch('core.trading_calendar.beijing_now', return_value=datetime(2026, 11, 10, 14, 50)), \
             redirect_stdout(output):
            eod.main()
            result, = short_results(output)
            self.assertEqual(result['status'], 'reference')
            briefing = Path(result['briefing_path']).read_text(encoding='utf-8')
            self.assertIn('市场风控停推', briefing)
            self.assertNotIn('600001', briefing)
        record.assert_not_called()

    def test_late_start_creates_reference_without_formal_scoring_or_db_publication(self):
        from scripts import eod_stock_picker as eod
        now = datetime(2026, 11, 10, 15, 11)
        quotes = pd.DataFrame([
            {'code': '000001', 'price': 10, 'quote_time': '20261110150000',
             'quote_received_at': '2026-11-10T15:10:50', 'pct_chg': 2, 'amount': 2e8},
            {'code': '600000', 'price': 50, 'quote_time': '20261110151200',
             'quote_received_at': '2026-11-10T15:12:02', 'pct_chg': 5, 'amount': 3e8},
        ])
        engine = MagicMock()
        engine.get_all_quotes.side_effect = [quotes, OSError('offline')]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
             patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short']), \
             patch.object(eod, 'load_config', return_value={}), \
             patch.object(eod, 'run_short_term') as score, patch.object(eod, 'PredictionTracker') as tracker, \
             patch.object(eod, 'DataEngine', return_value=engine) as reference_engine, \
             patch.object(eod, 'DailyReportGenerator', return_value=DailyReportGenerator(d)), \
             redirect_stdout(output):
            for second in (0, 1):
                with patch('core.trading_calendar.beijing_now', return_value=now.replace(second=second)):
                    eod.main()
            reports = sorted(Path(d).glob('*_briefing.md'))
            self.assertEqual(len(reports), 2)
            late = reports[0].read_text(encoding='utf-8')
            self.assertIn('正式推荐状态：未发布', late)
            self.assertIn('2026-11-10 15:00:00', late)
            self.assertIn('000001', late)
            self.assertNotIn('600000', late)
            self.assertIn('未获取到带有效时间戳的报价', reports[1].read_text(encoding='utf-8'))
            self.assertFalse((Path(d) / 'short_20261110.md').exists())
            records = short_results(output)
            self.assertEqual([item['status'] for item in records], ['reference', 'reference'])
            self.assertEqual([Path(item['briefing_path']) for item in records], reports)
        self.assertEqual([entry.kwargs for entry in reference_engine.call_args_list],
                         [{'initialize_legacy': False}, {'initialize_legacy': False}])
        score.assert_not_called()
        tracker.assert_not_called()

    def test_crossing_deadline_during_file_audit_only_exposes_new_reference(self):
        from scripts import eod_stock_picker as eod

        state = {'now': datetime(2026, 11, 10, 14, 56, 30)}
        rec = {'code': '000001', 'quote_cutoff': '20261110145600', 'ask1_price': 10,
               'quote_received_at': '2026-11-10T14:56:01'}
        tracker = MagicMock()

        def verify(*args):
            state['now'] = datetime(2026, 11, 10, 14, 57)

        tracker.record_short_artifacts.side_effect = verify
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
             patch.object(sys, 'argv', ['eod_stock_picker.py', '--mode', 'short']), \
             patch.object(eod, 'load_config', return_value={}), \
             patch.object(eod, 'run_short_term', return_value=[rec]), \
             patch.object(eod, '_record_short_predictions', return_value=True), \
             patch.object(eod, 'PredictionTracker', return_value=tracker), \
             patch.object(eod, 'DailyReportGenerator', return_value=DailyReportGenerator(d)), \
             patch('reports.backtest_report.generate_daily_report', return_value='正式报告'), \
             patch('scripts.eod_stock_picker.os.path.exists', wraps=os.path.exists) as exists, \
             patch('core.trading_calendar.is_trading_day_readonly', return_value=True), \
             patch('core.trading_calendar.beijing_now', side_effect=lambda: state['now']), redirect_stdout(output):
            real_exists = os.path.lexists
            exists.side_effect = lambda path: False if os.fspath(path).startswith('data') else real_exists(path)
            eod.main()
            result, = short_results(output)
            self.assertEqual(result['status'], 'reference')
            self.assertIsNone(result['quote_cutoff'])
            self.assertIn('_attempt_', result['briefing_path'])
            self.assertIn('正式推荐状态：未发布', Path(result['briefing_path']).read_text(encoding='utf-8'))
            self.assertEqual((Path(d) / 'short_20261110.md').read_text(encoding='utf-8'), '正式报告')

    def test_existing_daily_report_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            generator = DailyReportGenerator(d)
            generator._today_str = lambda: '20261110'
            path = Path(generator.save_report([], 'short'))
            original = path.read_bytes()
            with self.assertRaises(FileExistsError):
                generator.save_report([{'skip_reason': 'another run'}], 'short')
            self.assertEqual(path.read_bytes(), original)

    def test_failed_attempt_does_not_occupy_daily_report(self):
        with tempfile.TemporaryDirectory() as d:
            generator = DailyReportGenerator(d)
            generator._today_str = lambda: '20261110'
            attempt = Path(generator.save_report([{'skip_reason': '数据过期'}], 'short', attempt_id='093001000000'))
            daily = Path(generator.save_report([], 'short'))
            self.assertNotEqual(attempt, daily)
            self.assertTrue(attempt.exists() and daily.exists())
