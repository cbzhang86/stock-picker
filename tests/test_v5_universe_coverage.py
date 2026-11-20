import unittest
import pandas as pd
from core.pit_universe import status_coverage_as_of


class UniverseCoverageTests(unittest.TestCase):
    def test_unknown_late_and_missing_status_are_not_treated_as_known(self):
        rows = pd.DataFrame([
            {'code': '600000', 'effective_at': '2026-11-10 09:00', 'available_at': '2026-11-10 09:01', 'listed': True, 'st': False, 'source': 'x'},
            {'code': '000001', 'effective_at': '2026-11-10 09:00', 'available_at': '2026-11-10 09:01', 'listed': True, 'st': None, 'source': 'x'},
            {'code': '000002', 'effective_at': '2026-11-10 09:00', 'available_at': '2026-11-10 15:00', 'listed': True, 'st': False, 'source': 'x'}])
        kwargs = {'expected_codes': ['600000', '000001', '000002'], 'expected_source': 'independent',
                  'expected_available_at': '2026-11-10 09:00'}
        result = status_coverage_as_of(rows, '2026-11-10 14:50', **kwargs)
        self.assertEqual(result['known_count'], 1)
        self.assertEqual(result['unknown_codes'], ['000001', '000002'])
        self.assertEqual(result['eligible_count'], 1)
        with self.assertRaises(ValueError):
            status_coverage_as_of(rows, '2026-11-10 14:50', **{**kwargs, 'expected_available_at': '2026-11-10 15:00'})
