import unittest

from scripts.audit_v5_baostock_roster import audit_roster_snapshot


class BaoStockRosterAuditTests(unittest.TestCase):
    def test_historical_name_mismatch_does_not_erase_matching_suspension(self):
        snapshot = {'date': '2026-06-02', 'retrieved_at': '2026-11-20T15:55:00', 'rows': [
            {'code': 'sz.002200', 'code_name': '交投生态', 'tradeStatus': '0'},
            {'code': 'sh.000001', 'code_name': '上证综合指数', 'tradeStatus': '1'},
            {'code': 'sz.000001', 'code_name': '平安银行', 'tradeStatus': '1'},
        ]}
        reference = [{'date': '2026-06-02', 'code': 'sz.002200', 'present': True,
                      'tradeStatus': '0', 'code_name': '*ST交投', 'source': 'issuer fixture'}]
        report = audit_roster_snapshot(snapshot, reference)
        self.assertEqual(report['provider_rows'], 3)
        self.assertEqual(report['exchange_counts'], {'sz': 2, 'sh': 1})
        self.assertEqual(report['checks'][0]['different_fields'], ['code_name'])

    def test_retrospective_join_keeps_unknown_codes_and_ignores_current_listing_flag(self):
        symbols = ['sz.002680', 'sh.000001', 'sz.000001', 'sh.510300', 'sz.002200', 'sh.600000', 'sh.688548']
        snapshot = {'date': '2019-11-21', 'retrieved_at': '2026-11-20T15:55:00',
                    'rows': [{'code': code, 'tradeStatus': '1'} for code in symbols]}
        master = {'retrieved_at': '2026-11-20T16:00:00', 'rows': [
            {'code': 'sz.002680', 'type': '1', 'ipoDate': '2010-01-01', 'outDate': '2019-11-27', 'status': '0'},
            {'code': 'sh.000001', 'type': '2'},
            {'code': 'sh.510300', 'type': '5'},
            {'code': 'sz.002200', 'type': '7'},
            {'code': 'sh.600000', 'type': '1'},
            {'code': 'sh.688548', 'type': '1', 'ipoDate': '2021-01-01'},
        ]}
        types = audit_roster_snapshot(snapshot, [], security_master=master)['retrospective_security_types']
        self.assertEqual(types['matched_rows'], 6)
        self.assertEqual(types['by_exchange']['sz']['provider_stock_date_compatible'], 1)
        self.assertEqual(types['by_exchange']['sh']['provider_type_2'], 1)
        self.assertEqual(types['by_exchange']['sh']['provider_type_5'], 1)
        self.assertEqual(types['review_codes'], {'missing_from_master': ['sz.000001'],
                         'unknown_type': ['sz.002200'], 'stock_date_uncertain': ['sh.600000'],
                         'stock_date_conflict': ['sh.688548']})

    def test_duplicate_security_keys_are_rejected_in_master(self):
        snapshot = {'date': '2019-11-21', 'retrieved_at': '2026-11-20T15:55:00', 'rows': []}
        master = {'retrieved_at': '2026-11-20T16:00:00', 'rows': [{'code': 'sz.000001'}] * 2}
        with self.assertRaisesRegex(ValueError, '代码无效或重复'):
            audit_roster_snapshot(snapshot, [], security_master=master)

    def test_roster_keeps_official_exclusion_even_when_provider_marks_it_trading(self):
        snapshot = {'date': '2019-11-21', 'retrieved_at': '2026-11-20T15:55:00',
                    'rows': [{'code': 'sz.002680', 'tradeStatus': '1'}]}
        event = {'code': 'sz.002680', 'restriction': 'delisting', 'active': True,
                 'effective_date': '2019-10-16', 'published_date': '2019-10-08', 'source': 'fixture announcement'}
        report = audit_roster_snapshot(snapshot, [], exchange_events=[event])
        self.assertEqual(report['exchange_exclusions_at_1450'], [{**event, 'known_by': '2019-10-09T00:00:00',
                         'provider_present': True, 'provider_trade_status': '1'}])
