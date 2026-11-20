import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import subprocess
from scripts.v5_shadow_job import run_job


class ShadowJobTests(unittest.TestCase):
    def test_logs_failure_and_timeout_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'scripts').mkdir()
            (root / 'scripts' / 'collect_intraday_quotes.py').write_text('', encoding='utf-8')
            with patch('scripts.v5_shadow_job.subprocess.run', side_effect=subprocess.TimeoutExpired('test', 1)):
                self.assertEqual(run_job('quotes', root=root, timeout_seconds=1), 124)
            logs = list((root / 'data' / 'logs').glob('*.log'))
            self.assertEqual(len(logs), 1)
            self.assertIn('result=timeout', logs[0].read_text(encoding='utf-8'))
            self.assertFalse((root / 'data' / 'cache' / 'intraday_quotes_v5.db').exists())
