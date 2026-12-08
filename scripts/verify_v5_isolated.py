#!/usr/bin/env python3
"""Run the V5 and full regression suites in a disposable project snapshot.

The production checkout contains live SQLite databases, caches and scheduler
state.  Running the test suite there is unsafe because several integration
tests intentionally write those paths.  This command creates a separate
snapshot, uses SQLite's backup API for a transactionally consistent copy of
every database, runs the requested suites in that snapshot, and retains logs
and a machine-readable manifest outside the project tree.

Examples::

    python scripts/verify_v5_isolated.py
    python scripts/verify_v5_isolated.py --suite full --keep-workspace
    python scripts/verify_v5_isolated.py --plan
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
EXCLUDED_DIRS = {".git", ".pytest_cache", "__pycache__"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
EXCLUDED_NAMES = {"Thumbs.db"}
LOCK_SUFFIX = ".lock"
TEST_COUNT_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s")
SMOKE_COUNT_RE = re.compile(r"TOTAL\s+PASS\s+(\d+)\s+FAIL\s+(\d+)")
SUITE_TIMEOUT_SECONDS = {
    "v5": 600,
    "full": 900,
    "smoke": 600,
}


def _write_console(line: str, stream=None) -> None:
    """Stream child output even when the host console cannot encode Unicode."""
    stream = stream or sys.stdout
    try:
        stream.write(line)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        safe = line.encode(encoding, errors="backslashreplace").decode(encoding)
        stream.write(safe)
    stream.flush()


def _beijing_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_sqlite(path: Path) -> bool:
    return path.suffix.lower() in SQLITE_SUFFIXES


def _should_exclude(relative: Path) -> bool:
    if any(part in EXCLUDED_DIRS for part in relative.parts):
        return True
    name = relative.name
    return (
        name in EXCLUDED_NAMES
        or name.endswith(("-wal", "-shm", "-journal"))
        or name.lower().endswith(LOCK_SUFFIX)
        or relative.suffix.lower() in EXCLUDED_SUFFIXES
    )


def _sqlite_signature(path: Path) -> tuple:
    signature = []
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-journal")):
        try:
            stat = candidate.stat()
            signature.append((candidate.name, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            signature.append((candidate.name, None, None))
    return tuple(signature)


def _backup_sqlite(source: Path, destination: Path) -> dict:
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Opening a source WAL database with mode=ro can still create -wal/-shm on
    # Windows.  immutable=1 avoids that write but ignores uncheckpointed WAL
    # frames.  Copy the main file and WAL to a private staging directory,
    # verify the source file signatures did not move during the copy, then use
    # SQLite's backup API from that private, writable staging copy.
    last_signature = None
    with tempfile.TemporaryDirectory(prefix=".sqlite-stage-", dir=destination.parent) as tmp:
        staged = Path(tmp) / source.name
        for attempt in range(3):
            signature_before = _sqlite_signature(source)
            journal = Path(f"{source}-journal")
            if journal.exists() and journal.stat().st_size:
                last_signature = signature_before
                time.sleep(0.05)
                continue
            shutil.copy2(source, staged)
            source_wal = Path(f"{source}-wal")
            staged_wal = Path(f"{staged}-wal")
            if source_wal.exists() and source_wal.stat().st_size:
                shutil.copy2(source_wal, staged_wal)
            elif staged_wal.exists():
                staged_wal.unlink()
            signature_after = _sqlite_signature(source)
            if signature_before == signature_after:
                break
            last_signature = signature_after
            time.sleep(0.05)
        else:
            raise RuntimeError(
                f"SQLite source changed during three snapshot attempts: {source}: {last_signature}"
            )

        source_conn = sqlite3.connect(staged, timeout=30)
        try:
            destination_conn = sqlite3.connect(destination)
            try:
                source_conn.backup(destination_conn)
                row = destination_conn.execute("PRAGMA quick_check").fetchone()
                quick_check = row[0] if row else "missing_result"
            finally:
                destination_conn.close()
        finally:
            source_conn.close()
    if quick_check != "ok":
        raise RuntimeError(f"SQLite snapshot failed quick_check: {source}: {quick_check}")
    return {
        "relative_path": None,
        "size_bytes": destination.stat().st_size,
        "snapshot_sha256": _sha256(destination),
        "quick_check": quick_check,
    }


def snapshot_project(source_root: Path, destination_root: Path) -> list[dict]:
    """Copy a project tree without locks or SQLite sidecar races."""
    source_root = source_root.resolve()
    destination_root = destination_root.resolve()
    if destination_root == source_root or source_root in destination_root.parents:
        raise ValueError("snapshot destination must be outside the source project")
    destination_root.mkdir(parents=True, exist_ok=False)
    databases: list[dict] = []
    for current, dirnames, filenames in os.walk(source_root):
        current_path = Path(current)
        relative_dir = current_path.relative_to(source_root)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not _should_exclude(relative_dir / name)
        )
        target_dir = destination_root / relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename in sorted(filenames):
            relative = relative_dir / filename
            if _should_exclude(relative):
                continue
            source = source_root / relative
            destination = destination_root / relative
            if source.is_symlink():
                raise RuntimeError(f"refusing to follow project symlink: {relative}")
            if _is_sqlite(source):
                info = _backup_sqlite(source, destination)
                info["relative_path"] = relative.as_posix()
                databases.append(info)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
    return databases


def _git_metadata(source_root: Path) -> dict:
    def run(*args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=source_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            return f"ERROR({result.returncode}): {result.stderr.strip()}"
        return result.stdout.strip()

    return {
        "branch": run("branch", "--show-current"),
        "commit": run("rev-parse", "HEAD"),
        "status_porcelain": run("status", "--porcelain=v1", "--untracked-files=all").splitlines(),
    }


def _suite_commands(suite: str) -> Iterable[tuple[str, list[str]]]:
    if suite in {"v5", "all"}:
        yield "v5", [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-p",
            "test_v5*.py",
            "-t",
            ".",
            "-q",
        ]
    if suite in {"full", "all"}:
        yield "full", [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-t",
            ".",
            "-q",
        ]
    if suite in {"smoke", "all"}:
        yield "smoke", [sys.executable, "scripts/verify_runtime_smoke.py"]


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Stop the entire isolated suite tree without touching production jobs."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    else:
        try:
            os.killpg(process.pid, 15)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _run_suite(
    name: str,
    command: list[str],
    workspace: Path,
    artifacts: Path,
    *,
    timeout_seconds: float | None = None,
) -> dict:
    log_path = artifacts / f"{name}.log"
    env = os.environ.copy()
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "STOCK_PICKER_ISOLATED_TEST_ROOT": str(workspace),
    })
    started = _beijing_now()
    timeout_seconds = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(SUITE_TIMEOUT_SECONDS[name])
    )
    popen_options = {}
    if os.name == "nt":
        popen_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_options["start_new_session"] = True
    process = subprocess.Popen(
        command,
        cwd=workspace,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **popen_options,
    )
    captured: list[str] = []
    assert process.stdout is not None
    timed_out = False

    def stream_output(log) -> None:
        for line in process.stdout:
            captured.append(line)
            log.write(line)
            log.flush()
            _write_console(line)

    with log_path.open("w", encoding="utf-8", newline="\n") as log:
        reader = threading.Thread(target=stream_output, args=(log,), daemon=True)
        reader.start()
        try:
            return_code = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            message = f"\nTIMEOUT: suite exceeded {timeout_seconds:g} seconds; terminating process tree.\n"
            captured.append(message)
            log.write(message)
            log.flush()
            _write_console(message)
            _terminate_process_tree(process)
            return_code = process.returncode if process.returncode is not None else -1
        reader.join(timeout=10)
        if reader.is_alive():
            process.stdout.close()
            reader.join(timeout=2)
        else:
            process.stdout.close()
    finished = _beijing_now()
    output = "".join(captured)
    match = TEST_COUNT_RE.search(output)
    smoke_match = SMOKE_COUNT_RE.search(output)
    test_count = int(match.group(1)) if match else None
    if smoke_match:
        test_count = int(smoke_match.group(1)) + int(smoke_match.group(2))
    return {
        "name": name,
        "command": command,
        "return_code": return_code,
        # 2026-12-08 审查（MED 假阳性）：原判定只看退出码，套件一个用例都没跑
        # （例如发现 0 项测试、导入失败但退出码 0）也会记 passed。
        # 明确报到 0 个用例视为失败；拿不到计数（None）时保留旧行为。
        "passed": (return_code == 0 and not timed_out
                   and test_count != 0),
        "timed_out": timed_out,
        "timeout_seconds": timeout_seconds,
        "test_count": test_count,
        "reported_seconds": float(match.group(2)) if match else None,
        "wall_seconds": round((finished - started).total_seconds(), 3),
        "started_at_beijing": started.isoformat(),
        "finished_at_beijing": finished.isoformat(),
        "log": str(log_path),
        "log_sha256": _sha256(log_path),
    }


def _safe_cleanup(workspace: Path) -> None:
    resolved = workspace.resolve()
    temp_root = Path(tempfile.gettempdir()).resolve()
    if temp_root not in resolved.parents or not resolved.name.startswith("stock-picker-v5-verify-"):
        raise RuntimeError(f"refusing to remove unexpected path: {resolved}")
    shutil.rmtree(resolved)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("v5", "full", "smoke", "all"), default="all")
    parser.add_argument("--source-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--artifacts-dir", type=Path)
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument(
        "--plan",
        action="store_true",
        help="print the commands and paths without creating or running anything",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source_root = args.source_root.resolve()
    token = f"{_beijing_now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    temp_root = Path(tempfile.gettempdir()).resolve()
    workspace = temp_root / f"stock-picker-v5-verify-{token}"
    artifacts = (
        args.artifacts_dir.resolve()
        if args.artifacts_dir
        else temp_root / f"stock-picker-v5-artifacts-{token}"
    )
    commands = list(_suite_commands(args.suite))
    if args.plan:
        print(json.dumps({
            "source_root": str(source_root),
            "workspace": str(workspace),
            "artifacts": str(artifacts),
            "suites": [{"name": name, "command": command} for name, command in commands],
        }, ensure_ascii=False, indent=2))
        return 0

    if not (source_root / "tests").is_dir() or not (source_root / "scripts").is_dir():
        print(f"invalid source root: {source_root}", file=sys.stderr)
        return 2
    if artifacts.exists():
        print(f"artifacts directory already exists: {artifacts}", file=sys.stderr)
        return 2
    artifacts.mkdir(parents=True)

    manifest = {
        "schema_version": 1,
        "started_at_beijing": _beijing_now().isoformat(),
        "source_root": str(source_root),
        "workspace": str(workspace),
        "artifacts": str(artifacts),
        "requested_suite": args.suite,
        "source_git_before": _git_metadata(source_root),
        "sqlite_snapshots": [],
        "suites": [],
        "passed": False,
    }
    manifest_path = artifacts / "manifest.json"
    exit_code = 1
    try:
        print(f"Creating isolated snapshot: {workspace}", flush=True)
        manifest["sqlite_snapshots"] = snapshot_project(source_root, workspace)
        for name, command in commands:
            print(f"\n=== {name.upper()} regression ===", flush=True)
            result = _run_suite(name, command, workspace, artifacts)
            manifest["suites"].append(result)
            if not result["passed"]:
                break
        manifest["source_git_after"] = _git_metadata(source_root)
        manifest["passed"] = (
            len(manifest["suites"]) == len(commands)
            and all(result["passed"] for result in manifest["suites"])
        )
        manifest["source_status_unchanged"] = (
            manifest["source_git_before"] == manifest["source_git_after"]
        )
        exit_code = 0 if manifest["passed"] and manifest["source_status_unchanged"] else 1
    except Exception as exc:
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        print(manifest["error"], file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        manifest["finished_at_beijing"] = _beijing_now().isoformat()
        manifest["exit_code"] = exit_code
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if workspace.exists() and not args.keep_workspace and exit_code == 0:
            _safe_cleanup(workspace)
            manifest["workspace_removed"] = True
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        else:
            manifest["workspace_removed"] = False
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
    print(f"\nArtifacts: {artifacts}")
    print(f"Result: {'PASS' if exit_code == 0 else 'FAIL'}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
