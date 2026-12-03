import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.verify_v5_isolated import (
    PROJECT_ROOT,
    _should_exclude,
    snapshot_project,
)


class TestV5IsolatedVerifier(unittest.TestCase):
    def test_excludes_transient_and_version_control_files(self):
        excluded = [
            Path(".git/config"),
            Path("core/__pycache__/x.pyc"),
            Path("data/cache/job.lock"),
            Path("data/db/live.db-wal"),
            Path("data/db/live.db-shm"),
        ]
        for path in excluded:
            with self.subTest(path=path):
                self.assertTrue(_should_exclude(path))
        self.assertFalse(_should_exclude(Path("data/weights/v1.json")))
        self.assertFalse(_should_exclude(Path("data/db/live.db")))

    def test_snapshot_uses_consistent_sqlite_backup_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            destination = root / "snapshot"
            (source / "data").mkdir(parents=True)
            db_path = source / "data" / "sample.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, value TEXT)")
                connection.execute("INSERT INTO events(value) VALUES ('frozen')")
                connection.commit()
                sidecars_before = {
                    path.name: path.read_bytes()
                    for path in db_path.parent.glob(f"{db_path.name}-*")
                }
                (source / "data" / "job.lock").write_text("pid", encoding="utf-8")
                (source / "README.md").write_text("source", encoding="utf-8")

                databases = snapshot_project(source, destination)
                sidecars_after = {
                    path.name: path.read_bytes()
                    for path in db_path.parent.glob(f"{db_path.name}-*")
                }
            finally:
                connection.close()

            self.assertEqual([item["relative_path"] for item in databases], ["data/sample.db"])
            self.assertEqual(databases[0]["quick_check"], "ok")
            copied = sqlite3.connect(destination / "data" / "sample.db")
            try:
                self.assertEqual(copied.execute("SELECT value FROM events").fetchone()[0], "frozen")
            finally:
                copied.close()
            self.assertFalse((destination / "data" / "job.lock").exists())
            self.assertEqual((source / "README.md").read_text(encoding="utf-8"), "source")
            self.assertEqual(sidecars_before, sidecars_after)

    def test_plan_mode_is_read_only_and_lists_both_suites(self):
        script = PROJECT_ROOT / "scripts" / "verify_v5_isolated.py"
        before = {path.name for path in Path(tempfile.gettempdir()).glob("stock-picker-v5-*")}
        result = subprocess.run(
            [sys.executable, str(script), "--plan"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        after = {path.name for path in Path(tempfile.gettempdir()).glob("stock-picker-v5-*")}
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual([suite["name"] for suite in payload["suites"]], ["v5", "full"])
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
