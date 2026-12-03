import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.sqlite_read_snapshot import sqlite_read_snapshot


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestV5SqliteReadIsolation(unittest.TestCase):
    def test_snapshot_reads_committed_wal_without_mutating_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "live.db"
            writer = sqlite3.connect(path)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE sample(value INTEGER)")
                writer.execute("INSERT INTO sample VALUES (7)")
                writer.commit()
                wal = path.with_name(path.name + "-wal")
                shm = path.with_name(path.name + "-shm")
                before = {item.name: item.read_bytes() for item in (path, wal, shm)}

                with sqlite_read_snapshot(path) as connection:
                    self.assertEqual(connection.execute("SELECT value FROM sample").fetchone(), (7,))

                after = {item.name: item.read_bytes() for item in (path, wal, shm)}
                self.assertEqual(after, before)
            finally:
                writer.close()

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.db"
            with self.assertRaises(FileNotFoundError):
                with sqlite_read_snapshot(path):
                    self.fail("missing database unexpectedly opened")
            self.assertFalse(path.exists())

    def test_frozen_and_audit_readers_use_private_snapshots(self):
        protected = (
            "core/intraday_coverage.py",
            "core/intraday_store.py",
            "core/ledger_comparison_v5.py",
            "core/ledger_store.py",
            "core/legacy_valuation_readonly_v5.py",
            "core/model_release_evidence_v5.py",
            "core/model_release_package_v5.py",
            "core/pit_kline_store.py",
            "core/pit_minute_store_v5.py",
            "core/pit_universe_store.py",
            "core/research_run.py",
            "core/v5_universe_cache.py",
            "scripts/audit_v5_artifacts.py",
            "scripts/audit_v5_production_acceptance.py",
            "scripts/migrate_v5_prediction_provenance.py",
            "scripts/recover_v5_report.py",
        )
        for relative in protected:
            source = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
            with self.subTest(relative=relative):
                self.assertIn("sqlite_read_snapshot", source)
                self.assertNotIn("?mode=ro", source)


if __name__ == "__main__":
    unittest.main()
