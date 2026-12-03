"""Freeze reviewed research inputs into a non-releasing V5 evidence draft."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from core.ledger_comparison_v5 import compare_ledger_runs
from core.model_release_evidence_v5 import audit_model_release_evidence


_REVIEW_REASONS = {
    '分年度复核未通过', '分市场状态复核未通过',
    '多重检验未审阅', '尚未人工批准模型放行',
}


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _metadata(source_db, candidate_id, baseline_id):
    uri = Path(source_db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute('SELECT run_id,metadata FROM ledger_runs_v5 WHERE run_id IN (?,?)',
                            (candidate_id, baseline_id)).fetchall()
    if len(rows) != 2 or {row[0] for row in rows} != {candidate_id, baseline_id}:
        raise ValueError('研究账本缺少候选或基准运行')
    values = {run_id: json.loads(raw) for run_id, raw in rows}
    if any(not isinstance(values.get(run_id), dict) for run_id in (candidate_id, baseline_id)):
        raise ValueError('研究账本元数据无效')
    return values


def _backup(source_db, destination):
    source_uri = Path(source_db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(source_uri, uri=True)) as source, \
            closing(sqlite3.connect(destination)) as target:
        source.backup(target)
        if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('冻结账本完整性检查失败')


def create_model_release_draft(source_db, output_dir, *, candidate_id, baseline_id,
                               point_in_time_verified, minimum_oos_days=60,
                               is_trading_day=None, seed=0):
    """Create a new immutable-input package; all human review flags remain false."""
    if (not candidate_id or not baseline_id or candidate_id == baseline_id or
            isinstance(minimum_oos_days, bool) or not isinstance(minimum_oos_days, int) or
            minimum_oos_days < 1):
        raise ValueError('候选、基准或最少 OOS 天数无效')
    if point_in_time_verified is not True:
        raise ValueError('冻结证据前必须完成人工 Point-in-Time 与样本隔离复核')
    source_db = Path(source_db).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    if output_dir.exists():
        raise FileExistsError(str(output_dir))
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_dir.with_name(f'.{output_dir.name}.{uuid4().hex}.tmp')
    temporary.mkdir()
    try:
        ledger_name, report_name = 'ledger_snapshot_v5.db', 'comparison_report_v5.json'
        evidence_name = 'model_release_evidence_draft_v5.json'
        ledger_path, report_path = temporary / ledger_name, temporary / report_name
        _backup(source_db, ledger_path)
        metadata = _metadata(ledger_path, candidate_id, baseline_id)
        candidate = metadata[candidate_id]
        if is_trading_day is None:
            from core.trading_calendar import is_trading_day_readonly
            is_trading_day = is_trading_day_readonly
        report = compare_ledger_runs(
            ledger_path, candidate_id, baseline_id, is_trading_day=is_trading_day,
            execution_verified=True, point_in_time_verified=True,
            min_days=minimum_oos_days, seed=seed)
        if report.get('passed') is not True or report.get('reasons') != []:
            raise ValueError('冻结快照上的候选/基准比较未通过: ' +
                             '; '.join(report.get('reasons') or ['未知原因']))
        ledger_hash = _sha256(ledger_path)
        report['ledger_snapshot_sha256'] = ledger_hash
        report_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
                               encoding='utf-8')
        comparison = report['comparison']
        draft = {
            'version': 2,
            'created_at': datetime.now().isoformat(),
            'model_id': candidate.get('strategy_version'),
            'candidate_run_id': candidate_id,
            'baseline_run_id': baseline_id,
            'feature_spec_hash': candidate.get('feature_spec_hash'),
            'oos_start': report.get('oos_start'),
            'oos_end': report.get('oos_end'),
            'ledger_snapshot_path': str((output_dir / ledger_name).resolve()),
            'ledger_snapshot_sha256': ledger_hash,
            'comparison_report_path': str((output_dir / report_name).resolve()),
            'comparison_report_sha256': _sha256(report_path),
            'ledger_comparison_passed': True,
            'execution_verified': True,
            'point_in_time_verified': True,
            'annual_review_passed': False,
            'regime_review_passed': False,
            'multiple_testing_reviewed': False,
            'manual_release_approved': False,
            'oos_trading_days': report.get('oos_trading_days'),
            'net_expectancy': report.get('candidate_daily_net_expectancy'),
            'relative_ci_low': comparison.get('ci_low'),
        }
        # Validate with temporary artifact paths, then restore the final paths
        # before atomically publishing the new directory.
        check = {**draft, 'ledger_snapshot_path': str(ledger_path.resolve()),
                 'comparison_report_path': str(report_path.resolve())}
        check_path = temporary / evidence_name
        check_path.write_text(json.dumps(check, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
                              encoding='utf-8')
        ready, reasons, _ = audit_model_release_evidence(
            check_path, minimum_oos_days=minimum_oos_days)
        if ready or set(reasons) != _REVIEW_REASONS:
            raise ValueError('冻结证据仍有非人工复核缺项: ' + '; '.join(reasons))
        check_path.write_text(json.dumps(draft, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
                              encoding='utf-8')
        os.replace(temporary, output_dir)
        return output_dir / evidence_name
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
