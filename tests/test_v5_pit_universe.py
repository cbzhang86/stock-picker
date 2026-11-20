import unittest
import pandas as pd
from core.pit_universe import universe_as_of


class PointInTimeUniverseTests(unittest.TestCase):
    def test_only_status_known_and_effective_at_decision_is_used(self):
        events = pd.DataFrame([
            {'code': 'A', 'effective_at': '2026-01-01', 'available_at': '2026-01-01', 'listed': True, 'st': False, 'source': 'archive'},
            {'code': 'A', 'effective_at': '2026-01-03', 'available_at': '2026-01-05', 'listed': True, 'st': True, 'source': 'archive'},
            {'code': 'B', 'effective_at': '2026-01-01', 'available_at': '2026-01-01', 'listed': True, 'st': None, 'source': 'archive'},
            {'code': 'C', 'effective_at': '2026-01-01', 'available_at': '2026-01-01', 'listed': False, 'st': False, 'source': 'archive'},
        ])
        self.assertEqual(universe_as_of(events, '2026-01-04')['code'].tolist(), ['A'])
        self.assertTrue(universe_as_of(events, '2026-01-06').empty)
