import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from core.manual_execution_ledger_v5 import (
    append_manual_event,
    audit_manual_ledger,
    initialize_manual_ledger,
    load_manual_ledger,
)


class ManualExecutionLedgerV5Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "manual.db"
        self.calendar = lambda day: day.weekday() < 5
        initialize_manual_ledger(self.db, "live", "10000", "2026-11-02T09:00:00",
                                 {"account": "paper-like actual record"})
        self.evidence = {"source": "broker_export", "reference": "local/archive.csv",
                         "sha256": "a" * 64}

    def tearDown(self):
        self.tmp.cleanup()

    def append(self, kind, at, payload, recorded=None):
        return append_manual_event(
            self.db, "live", kind, at, {**payload, "evidence": self.evidence},
            is_trading_day=self.calendar, recorded_at=recorded or "2026-11-04T08:00:00")

    def test_observed_t1_round_trip_has_net_metrics_and_hash_chain(self):
        self.append("order", "2026-11-02T14:50:00", {
            "order_id": "buy-1", "external_order_id": "B1", "code": "600000",
            "side": "buy", "signal_time": "2026-11-02T14:49:50",
            "signal_price": "10", "limit_price": "10", "quantity": 100,
            "exit_reason": "", "arrival_price": "10", "arrival_time": "2026-11-02T14:49:50",
            "recommendation": {"run_id": "tail-20261102", "rank": 1,
                               "report_sha256": "b" * 64}})
        self.append("fill", "2026-11-02T14:51:00", {
            "order_id": "buy-1", "external_fill_id": "BF1", "price": "10",
            "quantity": 100, "fee": "5", "fee_components": {
                "commission": "5", "transfer": "0", "stamp": "0",
                "other": "0", "total": "5"}})
        self.append("mark", "2026-11-02T15:01:00", {"prices": {"600000": {
            "price": "10", "market_time": "2026-11-02T15:00:00",
            "available_at": "2026-11-02T15:00:05", "source": "broker_close"}}})
        self.append("order", "2026-11-03T09:31:00", {
            "order_id": "sell-1", "external_order_id": "S1", "code": "600000",
            "side": "sell", "signal_time": "2026-11-03T09:30:30",
            "signal_price": "11", "limit_price": "10.9", "quantity": 100,
            "exit_reason": "t1_exit", "arrival_price": "11",
            "arrival_time": "2026-11-03T09:30:30", "recommendation": None})
        self.append("fill", "2026-11-03T09:32:00", {
            "order_id": "sell-1", "external_fill_id": "SF1", "price": "11",
            "quantity": 100, "fee": "6", "fee_components": {
                "commission": "5", "transfer": "0", "stamp": "1",
                "other": "0", "total": "6"}})
        final = self.append("mark", "2026-11-03T15:01:00", {"prices": {}})

        ledger, events, account = load_manual_ledger(self.db, "live", self.calendar)
        self.assertEqual(len(events), 6)
        self.assertEqual(account["last_event_hash"], final["event_hash"])
        self.assertEqual(ledger.closed_lots[0]["net_pnl"], 89)
        audit = audit_manual_ledger(self.db, "live", self.calendar)
        self.assertTrue(audit["hash_chain_valid"])
        self.assertTrue(audit["evidence_complete"])
        self.assertEqual(audit["closed_lot_metrics"]["win_rate"], 1.0)
        self.assertEqual(audit["portfolio_performance"]["fees"], 11.0)
        self.assertFalse(audit["model_performance_inference_allowed"])
        self.assertFalse(audit["t1_discipline"]["cohorts"][0]["missing_t1_sell_attempt"])

    def test_tampering_and_invalid_evidence_are_rejected(self):
        self.append("order", "2026-11-02T14:50:00", {
            "order_id": "buy-1", "external_order_id": "B1", "code": "600000",
            "side": "buy", "signal_time": "2026-11-02T14:49:50",
            "signal_price": "10", "limit_price": "10", "quantity": 100,
            "recommendation": None})
        with closing(sqlite3.connect(self.db)) as conn, conn:
            raw = conn.execute("SELECT payload_json FROM manual_ledger_events_v5").fetchone()[0]
            payload = json.loads(raw)
            payload["quantity"] = 200
            conn.execute("UPDATE manual_ledger_events_v5 SET payload_json=?",
                         (json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")),))
        with self.assertRaisesRegex(ValueError, "摘要不匹配"):
            load_manual_ledger(self.db, "live", self.calendar)

    def test_tail_deletion_is_detected_by_account_anchor(self):
        self.append("order", "2026-11-02T14:50:00", {
            "order_id": "buy-1", "external_order_id": "B1", "code": "600000",
            "side": "buy", "signal_time": "2026-11-02T14:49:50",
            "signal_price": "10", "limit_price": "10", "quantity": 100,
            "recommendation": None})
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM manual_ledger_events_v5 WHERE ledger_id='live' AND sequence=0")
        with self.assertRaisesRegex(ValueError, "尾部锚点"):
            load_manual_ledger(self.db, "live", self.calendar)

    def test_missing_links_and_fee_breakdown_remain_explicit(self):
        no_hash = {"source": "manual", "reference": "ticket", "sha256": None}
        append_manual_event(self.db, "live", "order", "2026-11-02T14:50:00", {
            "order_id": "buy-1", "external_order_id": "B1", "code": "600000",
            "side": "buy", "signal_time": "2026-11-02T14:49:50",
            "signal_price": "10", "limit_price": "10", "quantity": 100,
            "recommendation": None, "evidence": no_hash}, is_trading_day=self.calendar,
            recorded_at="2026-11-02T16:00:00")
        append_manual_event(self.db, "live", "fill", "2026-11-02T14:51:00", {
            "order_id": "buy-1", "external_fill_id": "BF1", "price": "10",
            "quantity": 100, "fee": "5", "fee_components": None,
            "evidence": no_hash}, is_trading_day=self.calendar,
            recorded_at="2026-11-02T16:00:00")
        audit = audit_manual_ledger(self.db, "live", self.calendar)
        self.assertEqual(audit["buy_orders_without_recommendation_link"], ["buy-1"])
        self.assertEqual(audit["events_without_evidence_file_hash"], [0, 1])
        self.assertEqual(audit["fills_without_fee_breakdown"], [1])
        self.assertFalse(audit["evidence_complete"])

    def test_rejects_duplicate_account_and_recorded_time_before_event(self):
        with self.assertRaises(sqlite3.IntegrityError):
            initialize_manual_ledger(self.db, "live", "1", "2026-11-02T09:00:00")
        with self.assertRaisesRegex(ValueError, "recorded_at"):
            self.append("order", "2026-11-02T14:50:00", {
                "order_id": "x", "external_order_id": "x", "code": "600000",
                "side": "buy", "signal_time": "2026-11-02T14:49:00",
                "signal_price": "10", "limit_price": "10", "quantity": 100,
                "recommendation": None}, recorded="2026-11-02T14:00:00")

    def test_cli_initializes_and_audits_without_broker_connection(self):
        path = Path(self.tmp.name) / "cli.db"
        script = Path(__file__).resolve().parents[1] / "scripts" / "v5_manual_trade_ledger.py"
        init = subprocess.run(
            [sys.executable, str(script), "--db", str(path), "init",
             "--ledger-id", "cli", "--initial-cash", "10000",
             "--created-at", "2026-11-02T09:00:00"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        self.assertEqual(init.returncode, 0, init.stderr)
        audit = subprocess.run(
            [sys.executable, str(script), "--db", str(path), "audit",
             "--ledger-id", "cli"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False)
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertFalse(json.loads(audit.stdout)["evidence_complete"])


if __name__ == "__main__":
    unittest.main()
