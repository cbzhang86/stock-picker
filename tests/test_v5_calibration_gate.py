import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class LegacyCalibrationGateTests(unittest.TestCase):
    def test_apply_cannot_write_even_with_legacy_acknowledgement(self):
        root = Path(__file__).resolve().parents[1]
        weights = root / 'data' / 'weights' / 'v1.json'
        before = hashlib.sha256(weights.read_bytes()).hexdigest()
        for extra in ([], ['--accept-ic-objective'], ['--accept-ic-objective', '--method', 'icir']):
            result = subprocess.run([sys.executable, str(root / 'scripts' / 'calibrate_weights.py'),
                                     '--apply', *extra], capture_output=True, text=True,
                                    encoding='utf-8', errors='replace', timeout=300)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn('不修改生产权重', result.stdout)
            self.assertEqual(hashlib.sha256(weights.read_bytes()).hexdigest(), before)
        result = subprocess.run([sys.executable, str(root / 'scripts' / 'calibrate_weights.py'),
                                 '--out', str(weights)], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=300)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(hashlib.sha256(weights.read_bytes()).hexdigest(), before)

    def test_monthly_review_does_not_instruct_weight_changes(self):
        import scripts.monthly_review as monthly
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'oos.json'
            source.write_text(json.dumps({'result': {'factors': {'momentum': {'daily_ics': {
                '2026-01-05': .05, '2026-02-05': .04, '2026-03-05': .03}}}}}), encoding='utf-8')
            weights = root / 'weights.json'
            weights.write_text(json.dumps({'short': {'momentum': .5}}), encoding='utf-8')
            old_report = root / f"monthly_review_{monthly.datetime.now().strftime('%Y-%m')}.md"
            old_report.write_text('保留历史内容', encoding='utf-8')
            with patch.object(monthly, 'REPORTS', str(root)), patch.object(monthly, 'WEIGHTS', str(weights)), \
                    patch.object(sys, 'argv', ['monthly_review', '--report', str(source)]):
                self.assertEqual(monthly.main(), 0)
            report_path = next(path for path in root.glob('monthly_review_*.md') if path != old_report)
            report = report_path.read_text(encoding='utf-8')
            self.assertIn('不应据此修改生产权重', report)
            self.assertNotIn('审批后执行', report)
            self.assertEqual(old_report.read_text(encoding='utf-8'), '保留历史内容')
            self.assertEqual(json.loads(weights.read_text(encoding='utf-8'))['short']['momentum'], .5)
